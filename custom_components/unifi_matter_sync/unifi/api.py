"""Frozen UniFi contract: dataclasses, exceptions and the client Protocol.

This module defines what the rest of the integration may ask of UniFi. It
intentionally contains no destructive operations (no delete, remove, forget,
unadopt or rename). The only write is adding one Matter device. A contract
test enforces this.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class UnifiError(Exception):
    """Base error for the UniFi client."""


class UnifiAuthError(UnifiError):
    """Credentials were rejected or the session could not be re-established."""


class UnifiConnectionError(UnifiError):
    """The controller could not be reached or answered unexpectedly."""


class UnifiRateLimited(UnifiError):
    """Login is throttled locally or by the controller (HTTP 429)."""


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
    """Adding a Matter device to UniFi failed. Nothing is deleted."""

    def __init__(
        self, error_code: str | None = None, node_id: int | None = None
    ) -> None:
        """Store the UniFi error code and the UniFi node id."""
        super().__init__(error_code or "commissioning failed")
        self.error_code = error_code
        self.node_id = node_id


class UnifiAddInProgress(UnifiError):
    """Another add is already queued or commissioning, so nothing was sent."""


class UnifiInvalidSetupCode(UnifiError):
    """The manual pairing code is not 11 digits. Nothing was sent."""


class UnifiCertificateChanged(UnifiError):
    """The controller TLS certificate no longer matches the pinned fingerprint."""


@dataclass(frozen=True, slots=True)
class UnifiControllerInfo:
    """Basic controller information."""

    controller_id: str
    version: str
    site: str


@dataclass(frozen=True, slots=True)
class UnifiThreadClient:
    """A Thread client as listed by UniFi Network.

    `parent_chain` holds parent display names (never MAC addresses).
    `raw` is a filtered copy of the parsed fields and is excluded from repr
    and comparisons.
    """

    thread_client_id: str
    name: str
    vendor: str
    model: str
    matter_status: str | None
    status: str | None
    first_seen: int | None
    ipv6_addresses: tuple[str, ...] = ()
    border_router: str | None = None
    parent_chain: tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class MatterNode:
    """A Matter node as listed by UniFi Network (matter/nodes).

    The setup_code field of the UniFi record is dropped at parse time and is
    never stored here.
    """

    node_id: int
    client_id: str | None
    status: str
    error_code: str | None
    created_at: int | None
    finished_at: int | None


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


@runtime_checkable
class UnifiClientProtocol(Protocol):
    """Operations the integration may perform against UniFi."""

    async def async_login(self) -> None:
        """Authenticate and establish a session."""

    async def async_get_controller_info(self) -> UnifiControllerInfo:
        """Return controller id and Network application version."""

    async def async_list_thread_clients(self) -> list[UnifiThreadClient]:
        """Return all Matter Thread clients known to UniFi."""

    async def async_list_matter_nodes(self) -> list[MatterNode]:
        """Return the Matter nodes UniFi is commissioning or has commissioned."""

    async def async_probe_write_support(self) -> bool:
        """Return whether the Matter node list is readable. Never mutates."""

    async def async_add_matter_device(
        self, share_code: MatterShareCode, name: str
    ) -> AddResult:
        """Add one Matter device to UniFi with a manual pairing code."""

    async def async_close(self) -> None:
        """Release resources."""
