"""Read-only UniFi Network client (v0.1).

Safety properties:
- TLS is always pinned to a SHA-256 certificate fingerprint. There is no
  option to disable verification.
- Only the (method, path) pairs in endpoints.ALLOWED_REQUESTS can be sent.
- Response bodies are never logged. Only status codes and error class names.
- Only the fields needed are parsed; setup code style keys are never read.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Mapping
import hashlib
import json
import logging
import ssl
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from . import endpoints
from .api import (
    AddResult,
    MatterShareCode,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
    UnifiControllerInfo,
    UnifiError,
    UnifiRateLimited,
    UnifiThreadClient,
    UnifiWriteUnsupported,
)

_LOGGER = logging.getLogger(__name__)

LOGIN_MIN_INTERVAL = 60.0
LOGIN_CIRCUIT_SECONDS = 15 * 60.0
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)

HEADER_CSRF = "x-csrf-token"
HEADER_CSRF_UPDATED = "x-updated-csrf-token"
TOKEN_COOKIE = "TOKEN"  # noqa: S105 - cookie name, not a secret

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
    )


class UnifiClient:
    """Read-only UniFi Network client with fingerprint pinning."""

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
        self._csrf: str | None = None
        self._logged_in = False
        self._last_login: float | None = None
        self._circuit_until: float | None = None

    def _url(self, template: str) -> str:
        path = template.format(site=quote(self._site, safe=""))
        return f"https://{self._host}:{self._port}{path}"

    async def _send(
        self, method: str, template: str, payload: dict[str, Any] | None = None
    ) -> tuple[int, Any]:
        """Send one allowed request and return (status, parsed json or None)."""
        if (method, template) not in endpoints.ALLOWED_REQUESTS:
            raise UnifiError("request not allowed in v0.1")
        headers: dict[str, str] = {"Accept": "application/json"}
        if method != "GET" and self._csrf:
            headers[HEADER_CSRF] = self._csrf
        try:
            async with self._session.request(
                method,
                self._url(template),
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
                if resp.status != 200:
                    return resp.status, None
                try:
                    return resp.status, await resp.json(content_type=None)
                except ValueError, aiohttp.ContentTypeError:
                    raise UnifiConnectionError("invalid response") from None
        except aiohttp.ServerFingerprintMismatch:
            _LOGGER.warning("UniFi certificate fingerprint mismatch")
            raise UnifiCertificateChanged from None
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("UniFi request failed: %s", type(err).__name__)
            raise UnifiConnectionError(type(err).__name__) from None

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

    async def _get(self, template: str) -> Any:
        if not self._logged_in:
            await self.async_login()
        status, data = await self._send("GET", template)
        if status == 401:
            _LOGGER.debug("UniFi session expired, logging in again")
            self._logged_in = False
            await self.async_login()
            status, data = await self._send("GET", template)
            if status == 401:
                self._logged_in = False
                raise UnifiAuthError("session rejected after re-login")
        if status in (403,):
            raise UnifiAuthError("access denied")
        if status != 200:
            raise UnifiConnectionError(f"HTTP {status}")
        return data

    async def async_get_controller_info(self) -> UnifiControllerInfo:
        """Return controller id and Network version from stat/sysinfo."""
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
        return UnifiControllerInfo(
            controller_id=controller_id, version=version, site=self._site
        )

    async def async_list_thread_clients(self) -> list[UnifiThreadClient]:
        """Return all MATTER_THREAD clients from the V2 active clients list."""
        data = await self._get(endpoints.ACTIVE_CLIENTS)
        if isinstance(data, Mapping):
            data = data.get("data")
        if not isinstance(data, list):
            raise UnifiConnectionError("unexpected clients payload")
        result: list[UnifiThreadClient] = []
        for record in data:
            if isinstance(record, Mapping) and (client := parse_thread_client(record)):
                result.append(client)
        _LOGGER.debug("UniFi returned %s thread clients", len(result))
        return result

    async def async_probe_write_support(self) -> bool:
        """Return False: v0.1 never writes and never probes write endpoints."""
        return False

    async def async_add_matter_device(
        self, share_code: MatterShareCode, name: str
    ) -> AddResult:
        """Not available in v0.1."""
        raise UnifiWriteUnsupported("adding devices is not available in v0.1")

    async def async_close(self) -> None:
        """Release the dedicated session.

        Home Assistant created the session and shares its connector, so it must
        be detached, never closed. Closing triggers a Home Assistant warning
        and can break other integrations that use the same connector.
        """
        if self._owns_session and not self._session.closed:
            self._session.detach()
