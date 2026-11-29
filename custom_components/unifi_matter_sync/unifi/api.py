"""Frozen UniFi contract: dataclasses, exceptions and the client Protocol.

This module defines what the rest of the integration may ask of UniFi. It
intentionally contains no destructive operations (no delete, remove, forget,
unadopt or rename). A contract test enforces this.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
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
    """A write operation was requested but is not supported in this version."""


class UnifiCommissioningFailed(UnifiError):
    """Adding a Matter device to UniFi failed."""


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


@dataclass(frozen=True, slots=True)
class AddResult:
    """Result of adding a Matter device to UniFi (v0.2 and later)."""

    success: bool
    thread_client_id: str | None = None
    message: str = ""


@runtime_checkable
class UnifiClientProtocol(Protocol):
    """Operations the integration may perform against UniFi."""

    async def async_login(self) -> None:
        """Authenticate and establish a session."""

    async def async_get_controller_info(self) -> UnifiControllerInfo:
        """Return controller id and Network application version."""

    async def async_list_thread_clients(self) -> list[UnifiThreadClient]:
        """Return all Matter Thread clients known to UniFi."""

    async def async_probe_write_support(self) -> bool:
        """Return whether adding Matter devices is supported. Never mutates."""

    async def async_add_matter_device(
        self, share_code: MatterShareCode, name: str
    ) -> AddResult:
        """Add a Matter device to UniFi (not available in v0.1)."""

    async def async_close(self) -> None:
        """Release resources."""
