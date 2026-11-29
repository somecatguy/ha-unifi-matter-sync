"""Data models shared by matching, sync and the entities."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from .unifi.api import UnifiThreadClient


@dataclass(frozen=True, slots=True)
class HaMatterNode:
    """One Matter node as known to Home Assistant (one per node, not device)."""

    node_id: int
    name: str
    vendor: str
    model: str
    available: bool
    is_sleepy: bool
    is_bridge: bool
    is_thread: bool
    is_test_node: bool
    ha_device_id: str | None
    added_at: datetime | None = None

    @property
    def key(self) -> str:
        """Return the node id as the string key used in options and storage."""
        return str(self.node_id)


class MatchState(StrEnum):
    """Result state for one HA node."""

    MATCHED = "matched"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"
    SKIPPED = "skipped"


class MatchStrength(StrEnum):
    """How a match was established, strongest first."""

    MANUAL = "manual"
    STORED = "stored"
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


@dataclass(frozen=True, slots=True)
class MatchOutcome:
    """Full matching output."""

    results: tuple[MatchResult, ...]
    only_in_unifi: tuple[UnifiThreadClient, ...]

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

    def count(self, state: MatchState) -> int:
        """Return how many results have the given state."""
        return sum(1 for r in self.results if r.state is state)

    @property
    def missing_count(self) -> int:
        """Return the number of HA nodes missing in UniFi."""
        return self.count(MatchState.MISSING)
