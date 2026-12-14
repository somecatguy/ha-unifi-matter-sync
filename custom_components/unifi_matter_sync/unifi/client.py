"""UniFi Network client with two guarded writes: add a device, name a node.

The writes are adding a Matter device and setting the name of one Matter node.

Safety properties:
- TLS is always pinned to a SHA-256 certificate fingerprint. There is no
  option to disable verification.
- Only GET, POST and one PUT exist, and only the (method, path) pairs in
  endpoints.ALLOWED_REQUESTS can be sent. The only POSTs are the login and
  the Matter add. The only PUT sets the name of one node, with a digits only
  node id in the path and a body that is exactly {"name": <str>}.
- The name PUT is sent once and never retried, whatever the answer.
- The add is single flight, sends exactly one POST (one more only after a
  401, which means the first was not processed) and never auto retries. A
  lost response is reconciled by diffing the node list.
- A read only GET is retried exactly once, after a short pause, when it
  fails with a connection class error (connect, reset, timeout, TLS
  handshake). Nothing else is retried: not the add POST, not the login POST
  (apart from the re-login after a 401), not a fingerprint mismatch, not an
  HTTP status. The retry never logs in, so the login throttle and the 429
  circuit breaker see exactly what they saw before.
- Response bodies are never logged. Only status codes, stage names and error
  class names.
- Only the fields needed are parsed; setup code keys are never read, and the
  manual pairing code never appears in a log line or an exception.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
import hashlib
import json
import logging
import re
import ssl
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from . import endpoints
from .api import (
    AddAttempt,
    AddResult,
    AddStatus,
    MatterNode,
    MatterShareCode,
    ParentKind,
    ThreadBorderRouter,
    ThreadFabric,
    ThreadNetwork,
    UnifiAddInProgress,
    UnifiAddOutcomeUnknown,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiCommissioningFailed,
    UnifiConnectionError,
    UnifiControllerInfo,
    UnifiError,
    UnifiInvalidSetupCode,
    UnifiNameOutcomeUnknown,
    UnifiNameRefused,
    UnifiRateLimited,
    UnifiSessionExpired,
    UnifiThreadClient,
    UnifiWriteUnsupported,
    clean_ext_pan_id,
    clean_node_name,
    manual_code_tag,
    masked_code_tag,
    sanitize_error_code,
    sanitize_status,
)

_LOGGER = logging.getLogger(__name__)

LOGIN_MIN_INTERVAL = 60.0
LOGIN_CIRCUIT_SECONDS = 15 * 60.0
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)
# A console response larger than this is refused unread (4 MiB). Real lists are
# a few hundred kilobytes at most.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# More records than this in one list is treated as an unexpected payload.
MAX_LIST_RECORDS = 5000
# Anything a parser can raise on a hostile or broken record. They are all
# turned into the UniFi error contract at the client boundary.
_PARSE_ERRORS: tuple[type[BaseException], ...] = (
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    OverflowError,
    ArithmeticError,
    RecursionError,
)
_BODY_ERRORS: tuple[type[BaseException], ...] = (
    *_PARSE_ERRORS,
    aiohttp.ContentTypeError,
)

# Read only requests may be sent once more after a connection class error.
READ_ONLY_METHODS: frozenset[str] = frozenset({"GET"})
READ_RETRY_PAUSE = 2.0
# Errors that say the transport failed, not the console. A fingerprint
# mismatch is also a ClientConnectionError; it is caught before these.
_CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
    aiohttp.ClientConnectionError,
    TimeoutError,
)

# Stage names used in log lines. Fixed words only, never data.
STAGE_CONNECT = "connect"
STAGE_TLS = "tls"
STAGE_LOGIN = "login"
STAGE_REQUEST = "request"

HEADER_CSRF = "x-csrf-token"
HEADER_CSRF_UPDATED = "x-updated-csrf-token"
TOKEN_COOKIE = "TOKEN"  # noqa: S105 - cookie name, not a secret

# Matter add flow.
POLL_INTERVAL = 5.0
ADD_TIMEOUT_GRACE = 30.0
MANUAL_CODE_LENGTH = 11
_WRITE_UNSUPPORTED_STATUSES = frozenset({403, 404, 405})
_CODE_SEPARATORS = str.maketrans("", "", " -")

# Single flight for the whole process: a second add is refused, never queued.
_ADD_LOCK = asyncio.Lock()


class _DeliveryUncertain(UnifiConnectionError):
    """The request may have reached the console, but no response arrived."""


class _InvalidBody(UnifiConnectionError):
    """A success status came with a body that is not JSON."""


# Keys copied into UnifiThreadClient.raw. No MACs, addresses or codes.
_RAW_ALLOWLIST = frozenset(
    {
        "id",
        "type",
        "name",
        "display_name",
        "model_name",
        "status",
        "network_name",
        "thread_network_name",
        "network_id",
        "thread_network_id",
        "channel",
        "signal",
        "signal_dbm",
        "last_rssi",
        "first_seen",
        "last_seen",
        "uplink_name",
        "parent_name",
        "uplink_tbr_name",
        "border_router_name",
        "connection_type",
    }
)


def normalize_fingerprint(value: str) -> str:
    """Return a lowercase hex SHA-256 fingerprint without separators."""
    cleaned = value.replace(":", "").replace(" ", "").strip().lower()
    if len(cleaned) != 64 or any(c not in "0123456789abcdef" for c in cleaned):
        raise ValueError("invalid sha256 fingerprint")
    return cleaned


def format_fingerprint(value: str) -> str:
    """Return a fingerprint as colon separated uppercase pairs for display."""
    hexed = normalize_fingerprint(value).upper()
    return ":".join(hexed[i : i + 2] for i in range(0, len(hexed), 2))


async def async_fetch_fingerprint(host: str, port: int, timeout: float = 10.0) -> str:
    """Fetch the server certificate and return its SHA-256 fingerprint.

    The certificate is not trusted by this call. The fingerprint is shown to
    the user, who must compare it out of band before it is pinned.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        async with asyncio.timeout(timeout):
            _reader, writer = await asyncio.open_connection(
                host, port, ssl=ctx, server_hostname=host
            )
    except (OSError, TimeoutError, ssl.SSLError) as err:
        raise UnifiConnectionError(type(err).__name__) from None
    try:
        ssl_object = writer.get_extra_info("ssl_object")
        der = ssl_object.getpeercert(binary_form=True) if ssl_object else None
    finally:
        writer.close()
    if not der:
        raise UnifiConnectionError("no certificate")
    return hashlib.sha256(der).hexdigest()


def failure_stage(template: str, err: BaseException) -> str:
    """Return the fixed stage name of a transport failure, for logging only.

    tls: the TLS handshake failed (never a fingerprint mismatch, which is
    handled before). connect: no connection was established. Otherwise the
    connection existed and the login or the request itself failed.
    """
    if isinstance(err, aiohttp.ClientSSLError | ssl.SSLError):
        return STAGE_TLS
    if isinstance(err, aiohttp.ClientConnectorError | aiohttp.ConnectionTimeoutError):
        return STAGE_CONNECT
    return STAGE_LOGIN if template == endpoints.LOGIN else STAGE_REQUEST


def _operation(method: str, template: str) -> str:
    """Return a fixed word for what was being sent, for logging only."""
    if template == endpoints.LOGIN:
        return "login"
    if method == endpoints.METHOD_PUT:
        return "name"
    return "read" if method in READ_ONLY_METHODS else "add"


def _csrf_from_jwt(token: str | None) -> str | None:
    """Extract the csrfToken claim from an unverified JWT payload."""
    if not token:
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except ValueError, IndexError, TypeError:
        return None
    value = claims.get("csrfToken") if isinstance(claims, dict) else None
    return value if isinstance(value, str) and value else None


def _as_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _as_opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_opt_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


_MAC = re.compile(r"[0-9A-Fa-f]{2}([:-]?)(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}")
# Plausible Thread signal range in dBm; anything else is treated as missing.
_SIGNAL_MIN, _SIGNAL_MAX = -150, 20
# Epoch values above this are milliseconds.
_EPOCH_MS_THRESHOLD = 10**11
_EPOCH_MAX_SECONDS = 10**10


def _first(record: Mapping[str, Any], *keys: str) -> Any:
    """Return the first present, non None value among keys."""
    for key in keys:
        value = record.get(key)
        if value is not None:
            return value
    return None


def _as_signal(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if value != value or not _SIGNAL_MIN <= value <= _SIGNAL_MAX:  # NaN check
        return None
    return round(value)


def _as_datetime(value: Any) -> datetime | None:
    """Return a UTC datetime from epoch seconds, epoch ms or ISO text."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        if value != value or value <= 0:
            return None
        seconds = value / 1000 if value >= _EPOCH_MS_THRESHOLD else value
        if seconds >= _EPOCH_MAX_SECONDS:
            return None
        return datetime.fromtimestamp(seconds, UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


_CONTROLLER = re.compile(r"[A-Z0-9_]{1,32}")
_THREAD_VERSION = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,3}")
# A Thread network lists a handful of fabrics; more is an unexpected shape.
MAX_FABRICS = 32
_VENDOR_ID_MAX = 0xFFFF
# Longer digit strings are not a channel or vendor id (and int() of a very
# long one raises).
_SHORT_DIGITS = 8


def _short_int(text: str) -> int | None:
    """Return int(text) for a few ASCII digits only, so it can never raise."""
    return _ascii_int(text) if len(text) <= _SHORT_DIGITS else None


def _as_channel(value: Any) -> int | None:
    """Return a Thread channel (11 to 26) from an int or ASCII digits."""
    if isinstance(value, str):
        value = _short_int(value)
    channel = _as_opt_int(value)
    return channel if channel is not None and 11 <= channel <= 26 else None


def _as_controller(value: Any) -> str | None:
    """Return a controller keyword, None when unset, OTHER when unusable."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and _CONTROLLER.fullmatch(value):
        return value
    return "OTHER"


def _as_thread_version(value: Any) -> str | None:
    """Return a Thread version as digits and dots, None when unusable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if 0 <= value <= 999 else None
    if isinstance(value, str) and _THREAD_VERSION.fullmatch(value.strip()):
        return value.strip()
    return None


def _as_vendor_id(value: Any) -> int | None:
    """Return a Matter vendor id (0 to 0xFFFF) from an int or ASCII digits."""
    if isinstance(value, str):
        value = _short_int(value)
    vendor = _as_opt_int(value)
    return vendor if vendor is not None and 0 <= vendor <= _VENDOR_ID_MAX else None


def _as_count(value: Any) -> int | None:
    if isinstance(value, list):
        return len(value)
    count = _as_opt_int(value)
    return count if count is not None and count >= 0 else None


def _parent_kind(record: Mapping[str, Any], parent_id: str | None) -> ParentKind | None:
    """Return whether the parent is a border router or another Thread device."""
    if parent_id is None:
        return None
    tbr = _as_opt_str(_first(record, "uplink_tbr_mac", "border_router_mac"))
    if (tbr is not None and parent_id.casefold() == tbr.casefold()) or _MAC.fullmatch(
        parent_id
    ):
        return ParentKind.BORDER_ROUTER
    return ParentKind.THREAD_DEVICE


def normalize_manual_code(value: object) -> str:
    """Return the 11 digit manual pairing code without spaces or dashes.

    Anything else (including an MT: QR payload) is refused. The error message
    never contains the value.
    """
    if not isinstance(value, str):
        raise UnifiInvalidSetupCode("setup code must be a string")
    cleaned = value.translate(_CODE_SEPARATORS)
    if (
        len(cleaned) != MANUAL_CODE_LENGTH
        or not cleaned.isascii()
        or not cleaned.isdigit()
    ):
        raise UnifiInvalidSetupCode(
            "setup code must be an 11 digit manual pairing code"
        )
    return cleaned


def parse_matter_node(record: object) -> MatterNode:
    """Map one matter/nodes record into a MatterNode.

    Only the listed fields are read. setup_code (masked by UniFi) is reduced
    to a keyed tag of its last four digits; the value itself is not kept.
    A record without an integer node_id is an unexpected shape, and a status
    outside endpoints.KNOWN_NODE_STATUSES is unknown: both latch write mode.
    Every other field is optional and never raises: an unusable value reads
    as None. The client id is read from client_id, then thread_client_id
    (the name some tooling uses). Addresses, MACs and extended addresses are
    never read.
    """
    if not isinstance(record, Mapping):
        raise UnifiWriteUnsupported("unexpected_response")
    node_id = _as_opt_int(record.get("node_id"))
    if node_id is None:
        raise UnifiWriteUnsupported("unexpected_response")
    status = record.get("status")
    if not isinstance(status, str) or status not in endpoints.KNOWN_NODE_STATUSES:
        raise UnifiWriteUnsupported(f"unknown_status:{sanitize_status(status)}")
    client_id = _first(record, "client_id", "thread_client_id")
    if isinstance(client_id, int) and not isinstance(client_id, bool):
        client_id = str(client_id)
    has_identify = record.get("has_identify")
    return MatterNode(
        node_id=node_id,
        client_id=_as_opt_str(client_id),
        status=status,
        error_code=sanitize_error_code(record.get("error_code")),
        created_at=_as_opt_int(record.get("created_at")),
        finished_at=_as_opt_int(record.get("finished_at")),
        device_name=_as_opt_str(record.get("device_name")),
        setup_code_tag=masked_code_tag(record.get("setup_code")),
        name=_as_opt_str(record.get("name")),
        display_name=_as_opt_str(record.get("display_name")),
        channel=_as_channel(record.get("channel")),
        controller=_as_controller(record.get("controller")),
        has_identify=has_identify if isinstance(has_identify, bool) else None,
    )


async def _read_json(resp: aiohttp.ClientResponse) -> Any:
    """Read a bounded body and parse it. Raises on size, syntax or nesting.

    An empty body is None, like aiohttp's own json(). Deep nesting raises
    RecursionError, which the caller maps to an invalid body.
    """
    length = resp.headers.get("Content-Length", "")
    if length.isascii() and length.isdigit() and int(length) > MAX_RESPONSE_BYTES:
        raise ValueError("response too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise ValueError("response too large")
        chunks.append(chunk)
    body = b"".join(chunks).strip()
    if not body:
        return None
    return json.loads(body)


def _check_size(data: list[Any]) -> None:
    if len(data) > MAX_LIST_RECORDS:
        raise UnifiConnectionError("unexpected payload")


def _node_path_segment(node_id: object) -> str:
    """Return a node id as a digits only path segment, or raise UnifiError."""
    if isinstance(node_id, bool) or not isinstance(node_id, int) or node_id < 0:
        raise UnifiError("invalid node id")
    segment = str(node_id)
    if not (segment.isascii() and segment.isdigit()) or len(segment) > 18:
        raise UnifiError("invalid node id")
    return segment


def _ascii_int(text: str) -> int | None:
    """Return int(text) for ASCII digits only, else None."""
    text = text.strip()
    if text.isascii() and text.isdigit():
        return int(text)
    return None


def _add_budget(expires_at: datetime) -> float:
    """Seconds to wait for commissioning: the rest of the window plus grace."""
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    remaining = (expires_at - datetime.now(UTC)).total_seconds()
    return max(0.0, remaining) + ADD_TIMEOUT_GRACE


def parse_thread_client(record: Mapping[str, Any]) -> UnifiThreadClient | None:
    """Map one V2 active client record into a UnifiThreadClient.

    Tolerates missing keys and accepts both raw V2 names and the names used
    by common MCP tooling. Returns None for non Thread records.
    """
    if record.get("type") != endpoints.THREAD_CLIENT_TYPE:
        return None
    client_id = _as_opt_str(record.get("id")) or _as_opt_str(
        record.get("thread_client_id")
    )
    if client_id is None:
        return None
    matter = record.get("matter")
    matter = matter if isinstance(matter, Mapping) else {}
    basic = matter.get("basic_info")
    basic = basic if isinstance(basic, Mapping) else {}

    name = (
        _as_opt_str(record.get("display_name")) or _as_opt_str(record.get("name")) or ""
    )
    vendor = _as_opt_str(basic.get("vendor_name")) or _as_str(record.get("vendor"))
    model = (
        _as_opt_str(record.get("model_name"))
        or _as_opt_str(basic.get("product_name"))
        or _as_str(record.get("model"))
    )
    addresses_raw = record.get("ipv6_address")
    if addresses_raw is None:
        addresses_raw = record.get("ipv6_addresses")
    addresses = (
        tuple(a for a in addresses_raw if isinstance(a, str))
        if isinstance(addresses_raw, list)
        else ()
    )
    parent = _as_opt_str(record.get("uplink_name")) or _as_opt_str(
        record.get("parent_name")
    )
    border_router = _as_opt_str(record.get("uplink_tbr_name")) or _as_opt_str(
        record.get("border_router_name")
    )
    raw = {k: record[k] for k in _RAW_ALLOWLIST if k in record}
    parent_ref = _first(record, "uplink_id", "parent_id", "uplink_mac")
    if isinstance(parent_ref, int) and not isinstance(parent_ref, bool):
        parent_ref = str(parent_ref)
    parent_id = _as_opt_str(parent_ref)
    return UnifiThreadClient(
        thread_client_id=client_id,
        name=name,
        vendor=vendor,
        model=model,
        matter_status=_as_opt_str(matter.get("status"))
        or _as_opt_str(record.get("matter_status")),
        status=_as_opt_str(record.get("status")),
        first_seen=_as_opt_int(record.get("first_seen")),
        ipv6_addresses=addresses,
        border_router=border_router,
        parent_chain=(parent,) if parent else (),
        raw=raw,
        signal_dbm=_as_signal(_first(record, "signal", "signal_dbm", "last_rssi")),
        last_seen=_as_datetime(record.get("last_seen")),
        parent_kind=_parent_kind(record, parent_id),
        parent_id=parent_id,
        network_name=_as_opt_str(_first(record, "network_name", "thread_network_name")),
    )


def parse_border_router(record: object) -> ThreadBorderRouter | None:
    """Map one border router record. Returns None for an unusable element.

    MAC, IP and extended address keys are never read.
    """
    if not isinstance(record, Mapping):
        return None
    name = _as_opt_str(
        _first(record, "name", "display_name", "hostname", "host_name", "model_name")
    )
    if name is None:
        return None
    fresh = _first(record, "fresh", "is_fresh")
    return ThreadBorderRouter(
        name=name,
        model_name=_as_opt_str(_first(record, "model_name", "model")),
        host_name=_as_opt_str(_first(record, "hostname", "host_name")),
        fresh=fresh if isinstance(fresh, bool) else None,
        last_seen=_as_datetime(record.get("last_seen")),
        thread_version=_as_thread_version(
            _first(record, "thread_version", "threadVersion")
        ),
    )


def parse_thread_fabric(record: object) -> ThreadFabric | None:
    """Map one fabric record of a Thread network. None for an unusable element.

    Only the label, the vendor id and the vendor name are read; a fabric id,
    node id, root key or address is never read.
    """
    if not isinstance(record, Mapping):
        return None
    fabric = ThreadFabric(
        label=_as_opt_str(_first(record, "label", "fabric_label", "fabricLabel")),
        vendor_id=_as_vendor_id(_first(record, "vendor_id", "vendorId", "vendorID")),
        vendor_name=_as_opt_str(_first(record, "vendor_name", "vendorName")),
    )
    if fabric.label is None and fabric.vendor_id is None and fabric.vendor_name is None:
        return None
    return fabric


def _parse_fabrics(value: Any) -> tuple[ThreadFabric, ...] | None:
    """Return the fabrics of a network, None when there is no usable list."""
    if not isinstance(value, list) or len(value) > MAX_FABRICS:
        return None
    return tuple(f for item in value if (f := parse_thread_fabric(item)))


def parse_thread_network(record: object) -> ThreadNetwork | None:
    """Map one thread-networks record. Returns None for an unusable element.

    Only the name, extended PAN id, channel, device count, border routers
    and fabrics are read; the network key, mesh local prefix and addresses
    are not.
    """
    if not isinstance(record, Mapping):
        return None
    name = _as_opt_str(_first(record, "name", "network_name"))
    if name is None:
        return None
    routers_raw = _first(record, "border_routers", "borderRouters", "tbrs")
    routers = (
        tuple(r for item in routers_raw if (r := parse_border_router(item)))
        if isinstance(routers_raw, list)
        else ()
    )
    return ThreadNetwork(
        name=name,
        channel=_as_channel(record.get("channel")),
        device_count=_as_count(
            _first(record, "device_count", "num_devices", "devices", "clients")
        ),
        border_routers=routers,
        ext_pan_id=clean_ext_pan_id(
            _first(record, "extended_pan_id", "ext_pan_id", "extendedPanId", "xpan_id")
        ),
        fabrics=_parse_fabrics(_first(record, "fabrics", "matter_fabrics")),
    )


class UnifiClient:
    """UniFi Network client with fingerprint pinning and one guarded write."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        site: str,
        fingerprint: str,
        owns_session: bool = True,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Initialize the client. The session must be dedicated to it."""
        self._session = session
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._site = site
        self._ssl = aiohttp.Fingerprint(
            bytes.fromhex(normalize_fingerprint(fingerprint))
        )
        self._owns_session = owns_session
        self._clock = clock
        self._sleep = sleep
        self._csrf: str | None = None
        self._logged_in = False
        self._last_login: float | None = None
        self._circuit_until: float | None = None
        # True from a failed request until the next response: one warning per
        # failure episode, not one per request or retry.
        self._failing = False
        self._non_thread_ids: frozenset[str] = frozenset()

    def _url(self, template: str, node_id: str | None = None) -> str:
        parts = {"site": quote(self._site, safe="")}
        if node_id is not None:
            parts["node_id"] = node_id
        path = template.format(**parts)
        return f"https://{self._host}:{self._port}{path}"

    async def _send(
        self,
        method: str,
        template: str,
        payload: dict[str, Any] | None = None,
        node_id: str | None = None,
    ) -> tuple[int, Any]:
        """Send one allowed request and return (status, parsed json or None).

        A read only request is sent once more after READ_RETRY_PAUSE when the
        first attempt fails with a connection class error. Any other request
        is sent exactly once here. The retry never logs in, so it cannot
        count against the login throttle or the circuit breaker.
        """
        # ALLOWED_REQUESTS only holds GET, POST and the one name PUT (a
        # contract test checks it), so this one check also makes DELETE, PATCH
        # and every other PUT impossible.
        if (method, template) not in endpoints.ALLOWED_REQUESTS:
            raise UnifiError("request not allowed")
        attempts = 2 if method in READ_ONLY_METHODS else 1
        first_failure: str | None = None
        for attempt in range(1, attempts + 1):
            try:
                result = await self._send_once(method, template, payload, node_id)
            except aiohttp.ServerFingerprintMismatch:
                # The certificate changed: never retried, never reconnected.
                _LOGGER.warning("UniFi certificate fingerprint mismatch")
                raise UnifiCertificateChanged from None
            except _CONNECTION_ERRORS as err:
                stage = failure_stage(template, err)
                if attempt < attempts:
                    first_failure = f"{stage}: {type(err).__name__}"
                    _LOGGER.debug(
                        "UniFi %s failed at stage %s: %s, retrying once",
                        _operation(method, template),
                        stage,
                        type(err).__name__,
                    )
                    await self._sleep(READ_RETRY_PAUSE)
                    continue
                self._log_failure(method, template, stage, err)
                if isinstance(err, aiohttp.ClientConnectorError):
                    # The connection was never established, so nothing was sent.
                    raise UnifiConnectionError(type(err).__name__) from None
                raise _DeliveryUncertain(type(err).__name__) from None
            except aiohttp.ClientError as err:
                # Not a transport failure (for example a bad payload): no retry.
                self._log_failure(method, template, failure_stage(template, err), err)
                raise _DeliveryUncertain(type(err).__name__) from None
            if self._failing:
                self._failing = False
                _LOGGER.info("UniFi connection recovered")
            if first_failure is not None:
                _LOGGER.info(
                    "UniFi read succeeded on the retry; first attempt failed at"
                    " stage %s",
                    first_failure,
                )
            return result
        raise AssertionError("unreachable")  # pragma: no cover

    def _log_failure(
        self, method: str, template: str, stage: str, err: BaseException
    ) -> None:
        """Warn once per failure episode with the stage and class name only."""
        level = logging.DEBUG if self._failing else logging.WARNING
        self._failing = True
        _LOGGER.log(
            level,
            "UniFi %s failed at stage %s: %s",
            _operation(method, template),
            stage,
            type(err).__name__,
        )

    async def _send_once(
        self,
        method: str,
        template: str,
        payload: dict[str, Any] | None,
        node_id: str | None = None,
    ) -> tuple[int, Any]:
        """Send one request. Transport errors propagate unchanged."""
        headers: dict[str, str] = {"Accept": "application/json"}
        if method != "GET" and self._csrf:
            headers[HEADER_CSRF] = self._csrf
        async with self._session.request(
            method,
            self._url(template, node_id),
            json=payload,
            headers=headers,
            ssl=self._ssl,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        ) as resp:
            updated = resp.headers.get(HEADER_CSRF_UPDATED)
            if updated:
                self._csrf = updated
            if template == endpoints.LOGIN:
                if resp.status == 200:
                    token = resp.cookies.get(TOKEN_COOKIE)
                    self._csrf = (
                        resp.headers.get(HEADER_CSRF)
                        or _csrf_from_jwt(token.value if token else None)
                        or self._csrf
                    )
                return resp.status, None
            if not 200 <= resp.status < 300:
                return resp.status, None
            try:
                return resp.status, await _read_json(resp)
            except _BODY_ERRORS:
                raise _InvalidBody("invalid response") from None

    async def async_login(self) -> None:
        """Log in. Throttled to one attempt per 60 s, 15 min circuit on 429."""
        now = self._clock()
        if self._circuit_until is not None and now < self._circuit_until:
            raise UnifiRateLimited("login circuit open")
        if self._last_login is not None and now - self._last_login < LOGIN_MIN_INTERVAL:
            raise UnifiRateLimited("login throttled")
        self._last_login = now
        self._logged_in = False
        status, _ = await self._send(
            "POST",
            endpoints.LOGIN,
            {
                "username": self._username,
                "password": self._password,
                "rememberMe": False,
            },
        )
        _LOGGER.debug("UniFi login status %s", status)
        if status == 429:
            self._circuit_until = now + LOGIN_CIRCUIT_SECONDS
            raise UnifiRateLimited("controller rate limited login")
        if status in (401, 403):
            raise UnifiAuthError("invalid credentials")
        if status != 200:
            raise UnifiConnectionError(f"login failed with HTTP {status}")
        self._circuit_until = None
        self._logged_in = True

    async def _request(
        self,
        method: str,
        template: str,
        payload: dict[str, Any] | None = None,
        node_id: str | None = None,
    ) -> tuple[int, Any]:
        """Send with one re-login after a 401.

        A 401 means the console did not process the request, so repeating it
        once after a fresh login is safe, also for the add POST.
        """
        if not self._logged_in:
            await self.async_login()
        status, data = await self._send(method, template, payload, node_id)
        if status == 401:
            _LOGGER.debug("UniFi session expired, logging in again")
            self._logged_in = False
            try:
                await self.async_login()
            except UnifiRateLimited as err:
                raise UnifiSessionExpired(
                    "session expired and login is throttled"
                ) from err
            status, data = await self._send(method, template, payload, node_id)
            if status == 401:
                self._logged_in = False
                raise UnifiAuthError("session rejected after re-login")
        return status, data

    async def _get(self, template: str) -> Any:
        status, data = await self._request("GET", template)
        if status in (403,):
            raise UnifiAuthError("access denied")
        if status != 200:
            raise UnifiConnectionError(f"HTTP {status}")
        return data

    async def async_get_controller_info(self) -> UnifiControllerInfo:
        """Return controller id, Network version and uptime from stat/sysinfo."""
        data = await self._get(endpoints.SYSINFO)
        rows = data.get("data") if isinstance(data, Mapping) else None
        first = rows[0] if isinstance(rows, list) and rows else None
        if not isinstance(first, Mapping):
            raise UnifiConnectionError("sysinfo missing data")
        version = _as_opt_str(first.get("version"))
        if version is None:
            raise UnifiConnectionError("sysinfo missing version")
        controller_id = _as_opt_str(first.get("anonymous_controller_id")) or (
            "host-"
            + hashlib.sha256(f"{self._host}:{self._port}".encode()).hexdigest()[:16]
        )
        uptime = first.get("uptime")
        return UnifiControllerInfo(
            controller_id=controller_id,
            version=version,
            site=self._site,
            uptime=uptime
            if isinstance(uptime, int) and not isinstance(uptime, bool) and uptime >= 0
            else None,
        )

    async def async_list_thread_clients(self) -> list[UnifiThreadClient]:
        """Return all MATTER_THREAD clients from the V2 active clients list."""
        data = await self._get(endpoints.ACTIVE_CLIENTS)
        if isinstance(data, Mapping):
            data = data.get("data")
        if not isinstance(data, list):
            raise UnifiConnectionError("unexpected clients payload")
        _check_size(data)
        result: list[UnifiThreadClient] = []
        others: set[str] = set()
        try:
            for record in data:
                if not isinstance(record, Mapping):
                    continue
                if client := parse_thread_client(record):
                    result.append(client)
                elif record.get("type") != endpoints.THREAD_CLIENT_TYPE and (
                    other_id := _as_opt_str(record.get("id"))
                ):
                    others.add(other_id)
        except _PARSE_ERRORS:
            raise UnifiConnectionError("unexpected clients payload") from None
        # Kept in memory only, never logged: lets the orphan rule tell a Matter
        # over Wi-Fi or Ethernet node from an offline Thread node.
        self._non_thread_ids = frozenset(others)
        _LOGGER.debug("UniFi returned %s thread clients", len(result))
        return result

    def non_thread_client_ids(self) -> frozenset[str]:
        """Return ids of non Thread clients in the last active client list."""
        return self._non_thread_ids

    async def async_list_thread_networks(self) -> list[ThreadNetwork]:
        """Return the Thread networks from the V2 thread-networks list (GET).

        A bad element is skipped, never raised on; only a payload that is not
        a list (or a mapping holding one under data) raises.
        """
        data = await self._get(endpoints.THREAD_NETWORKS)
        if isinstance(data, Mapping):
            data = data.get("data")
        if not isinstance(data, list):
            raise UnifiConnectionError("unexpected thread networks payload")
        _check_size(data)
        try:
            result = [n for record in data if (n := parse_thread_network(record))]
        except _PARSE_ERRORS:
            raise UnifiConnectionError("unexpected thread networks payload") from None
        _LOGGER.debug("UniFi returned %s thread networks", len(result))
        return result

    async def async_list_matter_nodes(self) -> list[MatterNode]:
        """Return the UniFi Matter node list (GET only).

        403, 404 and 405 mean the console or role does not offer this, which
        raises UnifiWriteUnsupported, as does an unexpected payload shape.
        """
        status, data = await self._request("GET", endpoints.MATTER_NODES)
        if status in _WRITE_UNSUPPORTED_STATUSES:
            raise UnifiWriteUnsupported(f"http_{status}")
        if status != 200:
            raise UnifiConnectionError(f"HTTP {status}")
        if isinstance(data, Mapping):
            data = data.get("data")
        if not isinstance(data, list):
            raise UnifiWriteUnsupported("unexpected_response")
        if len(data) > MAX_LIST_RECORDS:
            raise UnifiWriteUnsupported("unexpected_response")
        try:
            nodes = [parse_matter_node(record) for record in data]
        except UnifiError:
            raise
        except _PARSE_ERRORS:
            raise UnifiWriteUnsupported("unexpected_response") from None
        _LOGGER.debug("UniFi returned %s matter nodes", len(nodes))
        return nodes

    async def async_set_matter_node_name(self, node_id: int, name: str) -> None:
        """Set the name of one Matter node: PUT {"name": <name>}, once.

        The node id must be a plain non negative integer (it becomes a path
        segment) and the name passes clean_node_name; both are checked before
        anything is sent (UnifiInvalidName, UnifiError). The body is exactly
        {"name": <name>}. A 2xx answer means accepted, whatever its body: the
        response is not verified, so the caller reads the node list to see
        whether the name changed. 403, 404 and 405 raise UnifiNameRefused.
        429 raises UnifiRateLimited. Any other status and a lost response raise
        UnifiNameOutcomeUnknown. Never retried, and not logged with the name.
        """
        segment = _node_path_segment(node_id)
        clean = clean_node_name(name)
        try:
            status, _ = await self._request(
                endpoints.METHOD_PUT,
                endpoints.MATTER_NODE,
                {"name": clean},
                segment,
            )
        except _InvalidBody:
            # A 2xx came back with a body that is not JSON: accepted.
            _LOGGER.debug("UniFi name change answered with an unreadable body")
            return
        except _DeliveryUncertain as err:
            raise UnifiNameOutcomeUnknown(type(err).__name__) from None
        _LOGGER.debug("UniFi name change status %s", status)
        if status in _WRITE_UNSUPPORTED_STATUSES:
            raise UnifiNameRefused(f"http_{status}")
        if status == 429:
            raise UnifiRateLimited("controller rate limited the name change")
        if not 200 <= status < 300:
            raise UnifiNameOutcomeUnknown(f"http_{status}")

    async def async_probe_write_support(self) -> bool:
        """Return whether the Matter node list is readable.

        This only sends a GET. The write endpoint is never probed with a POST.
        """
        try:
            await self.async_list_matter_nodes()
        except UnifiWriteUnsupported:
            return False
        return True

    async def async_add_matter_device(
        self,
        share_code: MatterShareCode,
        name: str,
        attempt: AddAttempt | None = None,
    ) -> AddResult:
        """Add one Matter device to UniFi and wait for the outcome.

        `name` is not sent: no rename endpoint is known, so UniFi picks the
        name. `attempt` is updated in place (POST maybe sent, node id, last
        status) so the caller keeps that knowledge even after a cancellation.

        Before the POST: UnifiInvalidSetupCode (bad code, nothing sent),
        UnifiAddInProgress, UnifiWriteUnsupported (403, 404, 405) and the
        usual connection and auth errors. After the POST may have been
        accepted: UnifiCommissioningFailed for a FAILED or REMOVED node, and
        UnifiAddOutcomeUnknown for every other error. Returns COMMISSIONED, or
        TIMEOUT once the window plus 30 s has passed. Nothing is ever deleted.
        """
        code = normalize_manual_code(share_code.manual_code)
        if _ADD_LOCK.locked():
            raise UnifiAddInProgress("another add is running")
        async with _ADD_LOCK:
            return await self._async_add_locked(
                code, share_code.expires_at, attempt or AddAttempt()
            )

    async def _async_add_locked(
        self, code: str, expires_at: datetime, attempt: AddAttempt
    ) -> AddResult:
        before = await self.async_list_matter_nodes()
        if any(n.status in endpoints.NODE_STATUSES_IN_PROGRESS for n in before):
            raise UnifiAddInProgress("another add is queued or commissioning")
        known = frozenset(n.node_id for n in before)
        deadline = self._clock() + _add_budget(expires_at)
        latch_reason: str | None = None
        # From here on UniFi may receive the POST, also if this task is
        # cancelled while it is in flight. Only outcomes that prove the request
        # was not processed reset this flag.
        attempt.post_sent = True
        try:
            status, data = await self._request(
                "POST", endpoints.MATTER_NODES, {"setup_code": code}
            )
        except _InvalidBody:
            # A 2xx came back, so UniFi took it. Wait for the outcome first.
            latch_reason = "unexpected_response"
        except _DeliveryUncertain:
            # Never retry: the add may have been accepted. Find it instead.
            _LOGGER.debug("UniFi add response lost, reconciling by node list")
        except UnifiSessionExpired, UnifiAuthError:
            # A 401 means not processed; the repeat was never sent or got 401.
            attempt.post_sent = False
            raise
        except UnifiConnectionError:
            # Connect error: the connection was never established.
            attempt.post_sent = False
            raise
        except UnifiError:
            raise
        except Exception as err:  # noqa: BLE001 - unknown outcome, never lost
            # Not a UniFi error (for example a session closed during unload):
            # it cannot prove the POST was not processed, so the outcome is
            # unknown. Only the class name is kept.
            raise UnifiAddOutcomeUnknown(type(err).__name__) from None
        else:
            _LOGGER.debug("UniFi add status %s", status)
            if status in _WRITE_UNSUPPORTED_STATUSES:
                attempt.post_sent = False
                raise UnifiWriteUnsupported(f"http_{status}")
            if status == 429:
                attempt.post_sent = False
                raise UnifiRateLimited("controller rate limited the add")
            if 200 <= status < 300:
                try:
                    attempt.node_id = self._accepted_node_id(data)
                except UnifiWriteUnsupported as err:
                    latch_reason = err.reason
            elif status < 500:
                attempt.post_sent = False
                raise UnifiCommissioningFailed(f"HTTP_{status}")
            # 5xx: the console may have queued it anyway, so reconcile.
        try:
            return await self._async_wait(
                attempt, known, deadline, latch_reason, manual_code_tag(code)
            )
        except UnifiCommissioningFailed, UnifiAddOutcomeUnknown:
            raise
        except UnifiError as err:
            raise UnifiAddOutcomeUnknown(
                type(err).__name__,
                attempt.node_id,
                latch_reason=err.reason
                if isinstance(err, UnifiWriteUnsupported)
                else latch_reason,
                cause=err,
            ) from None
        except Exception as err:  # noqa: BLE001 - unknown outcome, never lost
            # A non UniFi error while polling (for example RuntimeError from a
            # closed session): the add may still go on in UniFi.
            raise UnifiAddOutcomeUnknown(
                type(err).__name__, attempt.node_id, latch_reason=latch_reason
            ) from None

    @staticmethod
    def _accepted_node_id(data: Any) -> int:
        if isinstance(data, Mapping) and isinstance(data.get("data"), Mapping):
            data = data["data"]
        try:
            return parse_matter_node(data).node_id
        except UnifiError:
            raise
        except _PARSE_ERRORS:
            raise UnifiWriteUnsupported("unexpected_response") from None

    async def _async_wait(
        self,
        attempt: AddAttempt,
        known: frozenset[int],
        deadline: float,
        latch_reason: str | None,
        code_tag: str | None = None,
    ) -> AddResult:
        """Poll the node list until COMMISSIONED, FAILED, REMOVED or the deadline.

        Without a node id from the add response, a new node is adopted only
        when its masked setup code ends in the digits of the code just sent
        (compared through code_tag). A new node without that suffix is
        someone else's add and is never adopted; two with it are ambiguous.
        """
        while True:
            await self._sleep(POLL_INTERVAL)
            try:
                nodes = await self.async_list_matter_nodes()
            except UnifiSessionExpired:
                raise
            except (UnifiConnectionError, UnifiRateLimited) as err:
                _LOGGER.debug("UniFi node poll failed: %s", type(err).__name__)
                nodes = []
            if attempt.node_id is None:
                ours = [
                    n
                    for n in nodes
                    if n.node_id not in known
                    and code_tag is not None
                    and n.setup_code_tag == code_tag
                ]
                if len(ours) > 1:
                    raise UnifiAddOutcomeUnknown(
                        "reconcile_ambiguous", latch_reason=latch_reason
                    )
                if ours:
                    attempt.node_id = ours[0].node_id
            node = next((n for n in nodes if n.node_id == attempt.node_id), None)
            if node is not None:
                attempt.last_status = node.status
                _LOGGER.debug("UniFi matter node status %s", node.status)
                if node.status == endpoints.NODE_STATUS_COMMISSIONED:
                    # No fallback: matter/nodes client_id is kept only when
                    # UniFi sets it. The caller records the add either way.
                    return AddResult(
                        success=True,
                        thread_client_id=node.client_id,
                        message="commissioned",
                        node_id=node.node_id,
                        status=AddStatus.COMMISSIONED,
                        latch_reason=latch_reason,
                    )
                if node.status in endpoints.NODE_STATUSES_ENDED:
                    code = node.error_code
                    if code is None and node.status == endpoints.NODE_STATUS_REMOVED:
                        code = endpoints.ERROR_NODE_REMOVED
                    if code == endpoints.ERROR_NO_SETUP_CODE:
                        # UniFi did not find the code in the add body: the
                        # request contract changed and every add would fail.
                        latch_reason = latch_reason or endpoints.LATCH_NO_SETUP_CODE
                    raise UnifiCommissioningFailed(code, node.node_id, latch_reason)
            if self._clock() >= deadline:
                return AddResult(
                    success=False,
                    message="timed out waiting for UniFi",
                    node_id=attempt.node_id,
                    status=AddStatus.TIMEOUT,
                    latch_reason=latch_reason,
                )

    async def async_close(self) -> None:
        """Release the dedicated session.

        Home Assistant created the session and shares its connector, so it must
        be detached, never closed. Closing triggers a Home Assistant warning
        and can break other integrations that use the same connector.
        """
        if self._owns_session and not self._session.closed:
            self._session.detach()
