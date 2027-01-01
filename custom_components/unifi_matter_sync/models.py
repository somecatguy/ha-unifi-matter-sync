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
    # True when unifi_fabric came from FabricReader's in memory cache, so the
    # reading can be up to FABRIC_CACHE_TTL old.
    fabric_cached: bool = False
    # Thread Network Diagnostics NetworkName (0/53/2) from the Matter server's
    # cache, None when the node does not report one. Decides which config
    # entry is responsible for the node (scope.py, issue 16).
    thread_network: str | None = None
    # Thread Network Diagnostics ExtendedPanId (0/53/4) as 16 hex digits, None
    # when the node does not report one. Decides the scope together with the
    # name; never logged or shown.
    thread_ext_pan_id: str | None = field(default=None, repr=False)
    # Thread Network Diagnostics Channel (0/53/0) from the Matter server's
    # cache, 11 to 26, None when not reported. Used by the drift check only.
    thread_channel: int | None = None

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
    # Would be MISSING, the device's own fabric table still holds UniFi's
    # fabric, and the run proves UniFi lost the device (node list read, every
    # node record accounted for, no conflict). Never added and no window is
    # opened; the user checks UniFi, then removes the stale fabric by hand.
    # The integration never removes a fabric itself.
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
    # More than one config entry (issue 16): the entry responsible for the
    # node is not known, or two entries claim its Thread network. A missing
    # or stale verdict is then not evidence; shown as skipped, never added.
    SCOPE_UNKNOWN = "thread_scope_unknown"
    SCOPE_SHARED = "thread_scope_shared"


@dataclass(frozen=True, slots=True)
class MatchResult:
    """Matching outcome for one HA node."""

    node: HaMatterNode
    state: MatchState
    strength: MatchStrength | None = None
    reason: SkipReason | None = None
    thread_client_id: str | None = None
    message: str = ""
    # MISSING, but the absence is not confirmed (IPv6, stored or name pairing
    # in this bucket, orphans of this model, or UniFi's fabric on the device
    # without proof that UniFi lost it): reported, never added.
    unconfirmed: bool = False
    # The node reports stable IPv6 addresses of its own, so a MISSING verdict
    # is "evidence and no match", not "no evidence". Only a device with its own
    # evidence can be added again after it disappeared from UniFi. Set by the
    # matcher; not part of equality.
    own_evidence: bool = field(default=False, compare=False)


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
class NodeClientIds:
    """How many UniFi node records name a client from the active list.

    Counts only. A low share means the node list client_id is unset or not in
    the active client id namespace, which weakens the orphan rule.
    """

    found: int = 0
    with_client_id: int = 0
    total: int = 0

    def summary(self) -> str:
        """Return the one line text used in diagnostics."""
        return (
            f"node client ids found in active client list: {self.found} of "
            f"{self.with_client_id} ({self.total} node records)"
        )

    def as_dict(self) -> dict[str, int | str]:
        """Return the counts for diagnostics."""
        return {
            "found": self.found,
            "with_client_id": self.with_client_id,
            "total": self.total,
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
    # HA node keys whose stored mapping address evidence contradicts; the
    # caller removes them from storage.
    contradicted_mappings: frozenset[str] = frozenset()
    # None when the UniFi Matter node list was not read.
    node_client_ids: NodeClientIds | None = None

    def by_state(self, state: MatchState) -> list[MatchResult]:
        """Return results with the given state."""
        return [r for r in self.results if r.state is state]


class NameAction(StrEnum):
    """What the name sync would do for one device."""

    WOULD_RENAME = "would_rename"
    ALREADY_EQUAL = "already_equal"
    SKIPPED = "skipped"


class NameSkip(StrEnum):
    """Why the name sync leaves a device alone."""

    NOT_MATCHED = "not_matched"
    MATCHED_BY_NAME = "matched_by_name"
    NO_HA_NAME = "no_ha_name"
    HA_NAME_INVALID = "ha_name_invalid"
    NO_UNIFI_NODE = "no_unifi_node"
    SEVERAL_UNIFI_NODES = "several_unifi_nodes"
    NODE_NOT_COMMISSIONED = "node_not_commissioned"


@dataclass(frozen=True, slots=True)
class NameRow:
    """One line of the name preview.

    Names are untrusted text: display_name() before showing them. The UniFi
    node id is out of repr.
    """

    node: HaMatterNode
    action: NameAction
    ha_name: str
    unifi_name: str | None = None
    unifi_node_id: int | None = field(default=None, repr=False)
    reason: NameSkip | None = None
    message: str = ""


# Stable keywords for why a report was blocked (SyncReport.blocked_key). The
# blocked_reason text stays free text; these are for entities and automations.
BLOCK_UNTESTED_VERSION = "untested_version"
BLOCK_FABRIC_UNKNOWN = "fabric_unknown"
BLOCK_FABRIC_CHANGED = "fabric_changed"
BLOCK_WRITE_LATCHED = "write_latched"
BLOCK_SCOPE_WRITE = "scope_write"
BLOCK_UNTESTED_VERSION_WRITE = "untested_version_write"


@dataclass(frozen=True, slots=True)
class SyncReport:
    """A report produced by SyncManager.async_plan."""

    created_at: datetime
    controller_version: str | None
    blocked_reason: str | None = None
    # Keyword for blocked_reason (one of the BLOCK_ constants), None when the
    # report is not blocked.
    blocked_key: str | None = None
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
    node_client_ids: NodeClientIds | None = None
    # Matter nodes of another Thread network, not compared (issue 16).
    out_of_scope: int = 0
    # The name sync preview (issue 12). None when the option is off or the
    # UniFi Matter node list was not read.
    name_rows: tuple[NameRow, ...] | None = None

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
    # The fresh fabric read right before the window did not succeed (failed,
    # timed out, node unavailable, or only the filtered cache): no window.
    FABRIC_UNKNOWN = "fabric_unknown"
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
    # Automatic runs only: the absence is not yet settled (seen in too few
    # automatic runs, too short a span, or the console restarted recently or
    # its uptime is unknown). Nothing was opened or sent; a later run decides.
    NOT_SETTLED = "not_settled"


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
