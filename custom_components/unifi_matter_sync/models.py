"""Data models shared by matching, sync and the entities."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from .unifi.api import UnifiThreadClient


@dataclass(frozen=True, slots=True)
class HaMatterNode:
    """One Matter node as known to Home Assistant (one per node, not device)."""

    # Identifiers are hidden from repr so a logged node never exposes them.
    node_id: int = field(repr=False)
    name: str
    vendor: str
    model: str
    available: bool
    is_sleepy: bool
    is_bridge: bool
    is_thread: bool
    is_test_node: bool
    ha_device_id: str | None = field(repr=False)
    added_at: datetime | None = None
    # True only when the NetworkCommissioning feature map says Thread. The
    # report treats an unknown transport as Thread; write mode never does.
    thread_confirmed: bool = False
    # OperationalCredentials SupportedFabrics (0/62/2) and CommissionedFabrics
    # (0/62/3), when Home Assistant has them.
    supported_fabrics: int | None = None
    commissioned_fabrics: int | None = None
    # Stable IPv6 addresses the node reports for its Thread interface
    # (GeneralDiagnostics NetworkInterfaces, 0/51/0), canonical lowercase
    # text. Link-local, RLOC and other unstable forms are excluded. Empty when
    # nothing could be read. Matching evidence only: never logged or shown.
    ipv6_addresses: tuple[str, ...] = field(default=(), repr=False)
    # OperationalCredentials Fabrics (0/62/1): True when the node's fabric
    # table holds UniFi's fabric, False when it is readable without it, None
    # when it could not be read. Only this boolean and the number of entries
    # are kept, never a fabric id, key, node id or label.
    unifi_fabric: bool | None = None
    fabric_count: int | None = None

    @property
    def fabrics_full(self) -> bool:
        """Return True when the device reports no free fabric slot."""
        return (
            self.supported_fabrics is not None
            and self.commissioned_fabrics is not None
            and self.commissioned_fabrics >= self.supported_fabrics
        )

    @property
    def key(self) -> str:
        """Return the node id as the string key used in options and storage."""
        return str(self.node_id)


class MatchState(StrEnum):
    """Result state for one HA node."""

    MATCHED = "matched"
    # UniFi lists a commissioned node of this model without a live Thread
    # client: the device is probably known to UniFi. Never added.
    PRESENT_OFFLINE = "present_offline"
    MISSING = "missing"
    # Would be MISSING, but the device's own fabric table still holds UniFi's
    # fabric. Never added and no window is opened; the user removes the stale
    # fabric by hand. The integration never removes a fabric itself.
    STALE_UNIFI_FABRIC = "stale_unifi_fabric"
    AMBIGUOUS = "ambiguous"
    SKIPPED = "skipped"


class MatchStrength(StrEnum):
    """How a match was established, strongest first."""

    MANUAL = "manual"
    STORED = "stored"
    IPV6 = "ipv6"
    NAME = "name"


class SkipReason(StrEnum):
    """Why a node was not evaluated."""

    UNAVAILABLE = "unavailable"
    NOT_THREAD = "not_thread"
    BRIDGE = "bridge"
    TEST_NODE = "test_node"
    IGNORED = "ignored"
    SLEEPY = "sleepy"
    PENDING = "pending"


@dataclass(frozen=True, slots=True)
class MatchResult:
    """Matching outcome for one HA node."""

    node: HaMatterNode
    state: MatchState
    strength: MatchStrength | None = None
    reason: SkipReason | None = None
    thread_client_id: str | None = None
    message: str = ""
    # MISSING, but IPv6 pairing in this bucket means the absence is not
    # confirmed by this node's own evidence: reported, never added.
    unconfirmed: bool = False


@dataclass(frozen=True, slots=True)
class Ipv6Evidence:
    """How many nodes and clients had usable IPv6 evidence. Counts only."""

    nodes: int = 0
    nodes_total: int = 0
    clients: int = 0
    clients_total: int = 0

    def summary(self) -> str:
        """Return the one line text used in the report and the response."""
        return (
            f"IPv6 evidence for {self.nodes} of {self.nodes_total} Matter nodes "
            f"and {self.clients} of {self.clients_total} UniFi clients"
        )

    def as_dict(self) -> dict[str, int | str]:
        """Return the counts for the service response and diagnostics."""
        return {
            "matter_nodes": self.nodes,
            "matter_nodes_total": self.nodes_total,
            "unifi_clients": self.clients,
            "unifi_clients_total": self.clients_total,
            "summary": self.summary(),
        }


@dataclass(frozen=True, slots=True)
class FabricEvidence:
    """How many nodes had a readable fabric table. Counts only."""

    readable: int = 0
    nodes_total: int = 0
    unifi_present: int = 0
    stale: int = 0

    def summary(self) -> str:
        """Return the one line text used in the report and the response."""
        return (
            f"Fabric table readable on {self.readable} of {self.nodes_total} "
            f"Matter nodes, UniFi fabric present on {self.unifi_present}, "
            f"stale UniFi fabric on {self.stale}"
        )

    def as_dict(self) -> dict[str, int | str]:
        """Return the counts for the service response and diagnostics."""
        return {
            "readable": self.readable,
            "matter_nodes_total": self.nodes_total,
            "unifi_fabric_present": self.unifi_present,
            "stale_unifi_fabric": self.stale,
            "summary": self.summary(),
        }


@dataclass(frozen=True, slots=True)
class MatchOutcome:
    """Full matching output."""

    results: tuple[MatchResult, ...]
    only_in_unifi: tuple[UnifiThreadClient, ...]
    ipv6_evidence: Ipv6Evidence = field(default_factory=Ipv6Evidence)
    # Commissioned UniFi nodes without a live Thread client (count only).
    orphan_nodes: int = 0
    fabric_evidence: FabricEvidence = field(default_factory=FabricEvidence)

    def by_state(self, state: MatchState) -> list[MatchResult]:
        """Return results with the given state."""
        return [r for r in self.results if r.state is state]


@dataclass(frozen=True, slots=True)
class SyncReport:
    """A report produced by SyncManager.async_plan."""

    created_at: datetime
    controller_version: str | None
    blocked_reason: str | None = None
    results: tuple[MatchResult, ...] = ()
    only_in_unifi: tuple[UnifiThreadClient, ...] = ()
    targeted_device_id: str | None = None
    warnings: tuple[str, ...] = field(default=())
    apply_lines: tuple[str, ...] = field(default=())
    ipv6_evidence: Ipv6Evidence | None = None
    orphan_nodes: int = 0
    # False when the UniFi Matter node list could not be read for this plan.
    node_list_available: bool = True
    fabric_evidence: FabricEvidence | None = None

    def count(self, state: MatchState) -> int:
        """Return how many results have the given state."""
        return sum(1 for r in self.results if r.state is state)

    @property
    def missing_count(self) -> int:
        """Return the number of HA nodes missing in UniFi."""
        return self.count(MatchState.MISSING)


class ApplyOutcome(StrEnum):
    """Per device outcome of a write run."""

    ADDED = "added"
    ALREADY_PRESENT = "already_present"
    ALREADY_ADDED = "already_added"
    MAPPED_CLIENT_ABSENT = "mapped_client_absent"
    THREAD_NOT_CONFIRMED = "thread_not_confirmed"
    FABRICS_FULL = "fabrics_full"
    STALE_UNIFI_FABRIC = "stale_unifi_fabric"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NOT_MISSING = "not_missing"
    PENDING_RETRY = "pending_retry"
    TIMEOUT = "timeout"
    FAILED = "failed"
    WINDOW_FAILED = "window_failed"
    MISSING_UNCONFIRMED = "missing_unconfirmed"
    IN_PROGRESS_ELSEWHERE = "in_progress_elsewhere"
    WRITE_UNSUPPORTED = "write_unsupported"
    ERROR = "error"
    NOT_ATTEMPTED = "not_attempted"


@dataclass(frozen=True, slots=True)
class DeviceApplyResult:
    """What happened to one HA node in a write run. Never holds a code."""

    node: HaMatterNode
    outcome: ApplyOutcome
    error_code: str | None = None
    unifi_node_id: int | None = None
    message: str = ""
    reauth_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ApplyReport:
    """Result of SyncManager.async_apply."""

    report: SyncReport
    devices: tuple[DeviceApplyResult, ...] = ()
    aborted: bool = False
    latched_reason: str | None = None
    guidance: tuple[str, ...] = ()
    reauth_reason: str | None = None
