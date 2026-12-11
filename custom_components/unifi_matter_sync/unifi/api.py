"""Frozen UniFi contract: dataclasses, exceptions and the client Protocol.

This module defines what the rest of the integration may ask of UniFi. It
intentionally contains no destructive operations (no delete, remove, forget
or unadopt). The only writes are adding one Matter device and setting the name
of one Matter node. A contract test enforces this.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import hashlib
import hmac
import re
import secrets
from typing import Any, Protocol, runtime_checkable
import unicodedata

from .endpoints import NODE_NAME_MAX_LENGTH

_ERROR_CODE = re.compile(r"[A-Z0-9_]{1,64}")
_ONLINE_STATUSES = frozenset({"online", "connected"})
_OFFLINE_STATUSES = frozenset({"offline", "disconnected"})
_STATUS = re.compile(r"[A-Z_]{1,32}")


def sanitize_error_code(value: object) -> str | None:
    """Return a UniFi error code if it is [A-Z0-9_]{1,64}, else "OTHER"."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and _ERROR_CODE.fullmatch(value):
        return value
    return "OTHER"


# UniFi returns the setup code of a node masked: seven asterisks and the last
# four digits. Those four digits are compared only through a keyed hash whose
# key lives in memory for this process, so no digit is ever kept, logged or
# stored, and a tag means nothing outside this process.
_MASKED_CODE = re.compile(r"\*{7}([0-9]{4})")
_MANUAL_CODE = re.compile(r"[0-9]{11}")
_TAG_KEY = secrets.token_bytes(32)


def _suffix_tag(suffix: str) -> str:
    return hmac.new(_TAG_KEY, suffix.encode(), hashlib.sha256).hexdigest()


def masked_code_tag(value: object) -> str | None:
    """Return the tag of a masked UniFi setup code, None for any other shape."""
    if isinstance(value, str) and (match := _MASKED_CODE.fullmatch(value)):
        return _suffix_tag(match.group(1))
    return None


def manual_code_tag(code: object) -> str | None:
    """Return the tag of the last four digits of an 11 digit manual code."""
    if isinstance(code, str):
        cleaned = code.replace("-", "").replace(" ", "")
        if _MANUAL_CODE.fullmatch(cleaned):
            return _suffix_tag(cleaned[-4:])
    return None


def clean_node_name(value: object) -> str:
    """Return a node name that is safe to send, or raise UnifiInvalidName.

    Trimmed, not empty, no control, format or line separator characters, and
    at most NODE_NAME_MAX_LENGTH characters. The limit is a conservative
    guess: UniFi's real limit is not known. Nothing is truncated or repaired,
    because a changed name would not be the name the user chose.
    """
    if not isinstance(value, str):
        raise UnifiInvalidName("empty")
    text = value.strip()
    if not text:
        raise UnifiInvalidName("empty")
    if any(
        unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp")
        for ch in text
    ):
        raise UnifiInvalidName("control_characters")
    if len(text) > NODE_NAME_MAX_LENGTH:
        raise UnifiInvalidName("too_long")
    return text


def sanitize_status(value: object) -> str:
    """Return a status string if it is [A-Z_]{1,32}, else "OTHER"."""
    if isinstance(value, str) and _STATUS.fullmatch(value):
        return value
    return "OTHER"


class UnifiError(Exception):
    """Base error for the UniFi client."""


class UnifiAuthError(UnifiError):
    """Credentials were rejected or the session could not be re-established."""


class UnifiConnectionError(UnifiError):
    """The controller could not be reached or answered unexpectedly."""


class UnifiRateLimited(UnifiError):
    """Login is throttled locally or by the controller (HTTP 429)."""


class UnifiSessionExpired(UnifiRateLimited):
    """A 401 needed a fresh login, but logins are throttled for a minute."""


class UnifiWriteUnsupported(UnifiError):
    """Adding devices is not supported by this console, role or version.

    `reason` is a short machine readable string such as "http_403",
    "unexpected_response" or "unknown_status". It never contains a code.
    """

    def __init__(self, reason: str = "unsupported") -> None:
        """Store the reason."""
        super().__init__(reason)
        self.reason = reason


class UnifiCommissioningFailed(UnifiError):
    """Adding a Matter device to UniFi failed. Nothing is deleted.

    `latch_reason` is set when the add answer itself was unusable, so write
    mode must be switched off now that the outcome is known.
    """

    def __init__(
        self,
        error_code: str | None = None,
        node_id: int | None = None,
        latch_reason: str | None = None,
    ) -> None:
        """Store the sanitized UniFi error code and the UniFi node id."""
        code = sanitize_error_code(error_code)
        super().__init__(code or "commissioning failed")
        self.error_code = code
        self.node_id = node_id
        self.latch_reason = latch_reason


class UnifiAddOutcomeUnknown(UnifiError):
    """The add POST may have been accepted, but the outcome is not known.

    Raised for every error after the POST that is not a terminal status. The
    caller must keep the device blocked until it reconciles the node list.
    `cause` is the underlying UniFi error, when there is one.
    """

    def __init__(
        self,
        reason: str,
        node_id: int | None = None,
        *,
        post_sent: bool = True,
        latch_reason: str | None = None,
        cause: UnifiError | None = None,
    ) -> None:
        """Store what is known about the add."""
        super().__init__(reason)
        self.reason = reason
        self.node_id = node_id
        self.post_sent = post_sent
        self.latch_reason = latch_reason
        self.cause = cause


class UnifiAddInProgress(UnifiError):
    """Another add is already queued or commissioning, so nothing was sent."""


class UnifiInvalidSetupCode(UnifiError):
    """The manual pairing code is not 11 digits. Nothing was sent."""


class UnifiInvalidName(UnifiError):
    """A node name is empty, too long or holds control characters.

    Nothing was sent. `reason` is a fixed word: "empty", "too_long" or
    "control_characters". The name itself is never part of the error.
    """

    def __init__(self, reason: str) -> None:
        """Store the reason."""
        super().__init__(reason)
        self.reason = reason


class UnifiNameRefused(UnifiError):
    """UniFi refused the name change (403, 404 or 405). Nothing was changed.

    The account role may be too low, or this Network version has no such
    route. `reason` is "http_403", "http_404" or "http_405". Never retried.
    """

    def __init__(self, reason: str) -> None:
        """Store the reason."""
        super().__init__(reason)
        self.reason = reason


class UnifiNameOutcomeUnknown(UnifiError):
    """The name PUT was sent, but the outcome is not known.

    Raised for an unexpected status (not 2xx and not a refusal) or a lost
    response. The caller must read the node list to see what happened. The
    PUT is never repeated. `reason` is a fixed word or "http_<status>".
    """

    def __init__(self, reason: str) -> None:
        """Store the reason."""
        super().__init__(reason)
        self.reason = reason


class UnifiCertificateChanged(UnifiError):
    """The controller TLS certificate no longer matches the pinned fingerprint."""


@dataclass(frozen=True, slots=True)
class UnifiControllerInfo:
    """Basic controller information."""

    controller_id: str
    version: str
    site: str
    # Seconds since the Network application started, from the sysinfo
    # response that is already read ("uptime"). None when it is missing or
    # not a non negative integer. Believed, not verified live, to restart
    # with the Network application.
    uptime: int | None = None


class ParentKind(StrEnum):
    """What a Thread client hangs off in the mesh."""

    BORDER_ROUTER = "border_router"
    THREAD_DEVICE = "thread_device"


@dataclass(frozen=True, slots=True)
class UnifiThreadClient:
    """A Thread client as listed by UniFi Network.

    `parent_chain` holds parent display names (never MAC addresses).
    `parent_id` is the raw parent reference (a border router MAC or another
    Thread client id): matching evidence only, excluded from repr and never
    shown. `raw` is a filtered copy of the parsed fields and is excluded from
    repr and comparisons.
    """

    thread_client_id: str
    name: str
    vendor: str
    model: str
    matter_status: str | None
    status: str | None
    first_seen: int | None
    ipv6_addresses: tuple[str, ...] = field(default=(), repr=False)
    border_router: str | None = None
    parent_chain: tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)
    # Thread health fields. All optional: UniFi does not always send them.
    signal_dbm: int | None = None
    last_seen: datetime | None = None
    parent_kind: ParentKind | None = None
    parent_id: str | None = field(default=None, repr=False)
    network_name: str | None = None

    @property
    def parent_name(self) -> str | None:
        """Return the display name of the parent, if UniFi sent one."""
        return self.parent_chain[0] if self.parent_chain else None

    @property
    def online(self) -> bool | None:
        """Return True online, False offline, None when the status is unknown."""
        status = (self.status or "").strip().casefold()
        if status in _ONLINE_STATUSES:
            return True
        if status in _OFFLINE_STATUSES:
            return False
        return None


@dataclass(frozen=True, slots=True)
class ThreadBorderRouter:
    """A Thread border router of one Thread network. No addresses or MACs.

    `host_name` is kept out of repr and is never shown in an entity.
    """

    name: str
    model_name: str | None = None
    host_name: str | None = field(default=None, repr=False)
    fresh: bool | None = None
    last_seen: datetime | None = None
    # The Thread version the router reports, as digits and dots (for example
    # "1.3.0" or "4"). None when UniFi sends none or an unusable value.
    thread_version: str | None = None

    @property
    def online(self) -> bool | None:
        """Return the fresh flag, the only reachability signal UniFi gives."""
        return self.fresh


@dataclass(frozen=True, slots=True)
class ThreadFabric:
    """One Matter fabric UniFi lists for a Thread network. No fabric or node id.

    `label` is the fabric label its controller chose: untrusted text, out of
    repr, shown only through display_name() and redacted in diagnostics.
    Which record field UniFi uses for it is not verified live.
    """

    label: str | None = field(default=None, repr=False)
    vendor_id: int | None = None
    vendor_name: str | None = None


_EXT_PAN_ID_HEX = re.compile(r"[0-9a-f]{16}")


def clean_ext_pan_id(value: object) -> str | None:
    """Return an extended PAN id as 16 lowercase hex digits, None if unusable.

    The Matter side reports it as an integer (Thread Network Diagnostics
    0/53/4), UniFi as a hex string, possibly with a 0x prefix or separators.
    All zero is not a real network. The id is never logged or shown.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = f"{value:016x}" if 0 < value < 1 << 64 else ""
    elif isinstance(value, str):
        text = value.strip().lower().removeprefix("0x")
        text = text.replace(":", "").replace("-", "").replace(" ", "")
    else:
        return None
    if _EXT_PAN_ID_HEX.fullmatch(text) is None or not text.strip("0"):
        return None
    return text


@dataclass(frozen=True, slots=True)
class ThreadNetwork:
    """One Thread network as listed by UniFi. No keys or addresses.

    The extended PAN id is kept only to scope entries (scope.py); it is out
    of repr, so it never reaches a log line.
    """

    name: str
    channel: int | None = None
    device_count: int | None = None
    border_routers: tuple[ThreadBorderRouter, ...] = ()
    ext_pan_id: str | None = field(default=None, repr=False)
    # The Matter fabrics UniFi lists for the network. None when the record
    # has no fabric list (older versions, or a shape that is not a list).
    fabrics: tuple[ThreadFabric, ...] | None = None

    @property
    def border_routers_online(self) -> int:
        """Return how many border routers UniFi reports as fresh."""
        return sum(1 for router in self.border_routers if router.online is True)


@dataclass(frozen=True, slots=True)
class MatterNode:
    """A Matter node as listed by UniFi Network (matter/nodes).

    The setup_code field of the UniFi record (masked by UniFi) is reduced at
    parse time to `setup_code_tag`, a keyed in memory hash of its last four
    digits (see masked_code_tag). No digit is kept; the tag is out of repr and
    comparisons and is used only to recognise the node of an add whose
    response was lost.
    """

    node_id: int
    client_id: str | None
    status: str
    error_code: str | None
    created_at: int | None
    finished_at: int | None
    # The Matter product name UniFi shows for the node (no vendor). Used only
    # to count commissioned nodes without a live Thread client per model.
    device_name: str | None = None
    setup_code_tag: str | None = field(default=None, repr=False, compare=False)
    # The names UniFi lists for the node: `name` (null until a name is set,
    # as far as observed) and `display_name` (for example "Node 1000007").
    # Untrusted text, out of repr. Which of the two shows a rename is not
    # verified, so the name sync reads both.
    name: str | None = field(default=None, repr=False)
    display_name: str | None = field(default=None, repr=False)
    # Drift check fields (read only, never decide a write). `channel` is the
    # Thread channel UniFi lists for the node (11 to 26), `controller` the
    # sanitised keyword of the controller UniFi says commissioned it (for
    # example HOME_ASSISTANT; None when UniFi sends null), `has_identify`
    # whether UniFi offers Identify. None when missing or unusable.
    channel: int | None = None
    controller: str | None = None
    has_identify: bool | None = None


@dataclass(frozen=True, slots=True)
class MatterShareCode:
    """A Matter onboarding payload from an open commissioning window.

    Every field is secret for the lifetime of the window, so repr and str
    never show any value.
    """

    manual_code: str
    qr_code: str
    setup_pin_code: int | None
    discriminator: int | None
    vendor_id: int | None
    product_id: int | None
    expires_at: datetime

    def __repr__(self) -> str:
        """Return a fully redacted representation."""
        return "MatterShareCode(<redacted>)"

    def __str__(self) -> str:
        """Return a fully redacted string."""
        return "MatterShareCode(<redacted>)"


@dataclass(slots=True)
class AddAttempt:
    """Progress of one add, updated by the client as it goes.

    The caller keeps a reference, so even after a cancellation it knows
    whether the POST may have reached UniFi, which node it became and the last
    status seen.
    """

    post_sent: bool = False
    node_id: int | None = None
    last_status: str | None = None


class AddStatus(StrEnum):
    """Terminal outcome of one add that did not raise."""

    COMMISSIONED = "commissioned"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class AddResult:
    """Result of adding a Matter device to UniFi.

    On TIMEOUT, `node_id` is the UniFi node id (when known) so a later run can
    reconcile it.
    """

    success: bool
    thread_client_id: str | None = None
    message: str = ""
    node_id: int | None = None
    status: AddStatus = AddStatus.TIMEOUT
    latch_reason: str | None = None


@runtime_checkable
class UnifiClientProtocol(Protocol):
    """Operations the integration may perform against UniFi."""

    async def async_login(self) -> None:
        """Authenticate and establish a session."""

    async def async_get_controller_info(self) -> UnifiControllerInfo:
        """Return controller id and Network application version."""

    async def async_list_thread_clients(self) -> list[UnifiThreadClient]:
        """Return all Matter Thread clients known to UniFi."""

    def non_thread_client_ids(self) -> frozenset[str]:
        """Return ids of non Thread clients in the last active client list."""

    async def async_list_matter_nodes(self) -> list[MatterNode]:
        """Return the Matter nodes UniFi is commissioning or has commissioned."""

    async def async_list_thread_networks(self) -> list[ThreadNetwork]:
        """Return the Thread networks UniFi knows (read only)."""

    async def async_probe_write_support(self) -> bool:
        """Return whether the Matter node list is readable. Never mutates."""

    async def async_add_matter_device(
        self,
        share_code: MatterShareCode,
        name: str,
        attempt: AddAttempt | None = None,
    ) -> AddResult:
        """Add one Matter device to UniFi with a manual pairing code."""

    async def async_set_matter_node_name(self, node_id: int, name: str) -> None:
        """Set the name of one Matter node (PUT, body only the name).

        Raises UnifiInvalidName before anything is sent, UnifiNameRefused for
        403, 404 and 405 and UnifiNameOutcomeUnknown for anything unexpected
        after the request left. Never retried.
        """

    async def async_close(self) -> None:
        """Release resources."""
