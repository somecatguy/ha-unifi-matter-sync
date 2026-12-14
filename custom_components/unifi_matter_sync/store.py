"""Local storage: mappings, add records, the write latch and pending attempts.

Per device records are keyed by the Matter node id, which is only unique
within one Matter fabric. They are therefore scoped to Home Assistant's
Matter fabric: the top level mappings, pending attempts, add records and the
missing set belong to the bound fabric ("fabric"), and the records of any
earlier fabric are kept, unchanged and never applied, under "other_fabrics".
The top level keeps the earlier format, so no storage version change is
needed. A store without "fabric" (written before scoping) is bound to the
first fabric that becomes known, without changing or dropping any record.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, NotRequired, TypedDict

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, STORAGE_VERSION


class WriteLatch(TypedDict):
    """Why write mode was switched off, and on which Network version."""

    reason: str
    version: str


# How far an attempt got. Before the code is handed to the UniFi client the
# stage is window_requested: nothing can have reached UniFi. From then on it
# is post_started: the POST may have been sent. Unknown or missing values
# (older stores) read as post_started, the cautious one.
STAGE_WINDOW_REQUESTED = "window_requested"
STAGE_POST_STARTED = "post_started"
_STAGES = frozenset({STAGE_WINDOW_REQUESTED, STAGE_POST_STARTED})


@dataclass(frozen=True, slots=True)
class PendingAttempt:
    """An add attempt for one HA node.

    `unresolved` means the POST may have reached UniFi but the outcome is not
    known. Such an attempt does not expire by time alone: reconcile, the
    release rules in SyncManager (an attempt that provably never reached
    UniFi) or an explicit clear in the options release it. A resolved attempt
    (UniFi said FAILED) blocks for the pending TTL only.
    """

    since: datetime
    unifi_node_id: int | None = None
    unresolved: bool = True
    # Commissioning window length of the attempt, bounds reconcile by time.
    window_seconds: int | None = None
    stage: str = STAGE_POST_STARTED


@dataclass(frozen=True, slots=True)
class AddRecord:
    """A permanent record that this integration added a node to UniFi."""

    added_at: datetime
    unifi_node_id: int | None
    version: str | None


@dataclass(frozen=True, slots=True)
class ReaddState:
    """Re-add attempts of one device that disappeared from UniFi (opt in).

    Counted when an attempt starts (so a crash mid add still rests the device
    for the cooldown). The outcome keyword and the sanitized UniFi code of
    the last failure are kept for the repair issue. Cleared by a successful
    add, when the device is matched again and when the add record is cleared.
    """

    attempts: int
    last_attempt: datetime
    last_outcome: str | None = None
    last_code: str | None = None


class AutoPause(TypedDict):
    """Why automatic adds paused: the outcome keyword and a sanitized code."""

    reason: str
    code: str | None


class _ScopeData(TypedDict):
    mappings: dict[str, str]
    pending: dict[str, dict[str, Any]]
    added: dict[str, dict[str, Any]]
    readd: NotRequired[dict[str, dict[str, Any]]]


class _StoreData(TypedDict):
    mappings: dict[str, str]
    fabric: NotRequired[str | None]
    other_fabrics: NotRequired[dict[str, _ScopeData]]
    write_latch: NotRequired[WriteLatch | None]
    auto_pause: NotRequired[AutoPause | None]
    pending: NotRequired[dict[str, dict[str, Any]]]
    added: NotRequired[dict[str, dict[str, Any]]]
    write_history: NotRequired[bool]
    last_missing: NotRequired[list[str]]
    readd: NotRequired[dict[str, dict[str, Any]]]
    known_fabrics: NotRequired[list[str] | None]
    known_fabrics_scope_name: NotRequired[str | None]
    known_fabrics_scope_id: NotRequired[str | None]


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_time(value: Any) -> datetime | None:
    return dt_util.parse_datetime(value) if isinstance(value, str) else None


def _parse_mappings(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, str)}


def _parse_pending(value: Any) -> dict[str, PendingAttempt]:
    result: dict[str, PendingAttempt] = {}
    if not isinstance(value, dict):
        return result
    for key, item in value.items():
        if not isinstance(item, dict):
            continue
        since = _parse_time(item.get("since"))
        if since is None:
            continue
        result[str(key)] = PendingAttempt(
            since=since,
            unifi_node_id=_opt_int(item.get("unifi_node_id")),
            unresolved=item.get("unresolved") is not False,
            window_seconds=_opt_int(item.get("window_seconds")),
            stage=stage
            if (stage := item.get("stage")) in _STAGES
            else STAGE_POST_STARTED,
        )
    return result


def _parse_added(value: Any) -> dict[str, AddRecord]:
    result: dict[str, AddRecord] = {}
    if not isinstance(value, dict):
        return result
    for key, item in value.items():
        if not isinstance(item, dict):
            continue
        added_at = _parse_time(item.get("added_at"))
        if added_at is None:
            continue
        version = item.get("version")
        result[str(key)] = AddRecord(
            added_at=added_at,
            unifi_node_id=_opt_int(item.get("unifi_node_id")),
            version=version if isinstance(version, str) else None,
        )
    return result


def _parse_readd(value: Any) -> dict[str, ReaddState]:
    result: dict[str, ReaddState] = {}
    if not isinstance(value, dict):
        return result
    for key, item in value.items():
        if not isinstance(item, dict):
            continue
        last = _parse_time(item.get("last_attempt"))
        attempts = _opt_int(item.get("attempts"))
        if last is None or attempts is None or attempts < 1:
            continue
        outcome, code = item.get("last_outcome"), item.get("last_code")
        result[str(key)] = ReaddState(
            attempts=attempts,
            last_attempt=last,
            last_outcome=outcome if isinstance(outcome, str) else None,
            last_code=code if isinstance(code, str) else None,
        )
    return result


def _dump_readd(readd: Mapping[str, ReaddState]) -> dict[str, dict[str, Any]]:
    return {
        k: {
            "attempts": v.attempts,
            "last_attempt": v.last_attempt.isoformat(),
            "last_outcome": v.last_outcome,
            "last_code": v.last_code,
        }
        for k, v in readd.items()
    }


def _dump_pending(pending: Mapping[str, PendingAttempt]) -> dict[str, dict[str, Any]]:
    return {
        k: {
            "since": v.since.isoformat(),
            "unifi_node_id": v.unifi_node_id,
            "unresolved": v.unresolved,
            "window_seconds": v.window_seconds,
            "stage": v.stage,
        }
        for k, v in pending.items()
    }


def _dump_added(added: Mapping[str, AddRecord]) -> dict[str, dict[str, Any]]:
    return {
        k: {
            "added_at": v.added_at.isoformat(),
            "unifi_node_id": v.unifi_node_id,
            "version": v.version,
        }
        for k, v in added.items()
    }


@dataclass(slots=True)
class _Scope:
    """The per device records of one Matter fabric."""

    mappings: dict[str, str]
    pending: dict[str, PendingAttempt]
    added: dict[str, AddRecord]
    readd: dict[str, ReaddState] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.mappings or self.pending or self.added or self.readd)


class MappingStore:
    """Persist per entry state in HA storage.

    Holds the HA node id string to thread_client_id mappings, permanent add
    records, the write latch, pending add attempts and a flag that a write was
    ever attempted. No code, address or credential is ever stored here.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize the store for one config entry."""
        self._store: Store[_StoreData] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}"
        )
        self._mappings: dict[str, str] = {}
        self._write_latch: WriteLatch | None = None
        self._auto_pause: AutoPause | None = None
        self._pending: dict[str, PendingAttempt] = {}
        self._added: dict[str, AddRecord] = {}
        self._readd: dict[str, ReaddState] = {}
        self._write_history = False
        self._last_missing: frozenset[str] = frozenset()
        # Baseline of the fabrics UniFi lists (fabric keys: vendor id and a
        # label hash, never a label). None until the first health poll that
        # sees a fabric list.
        self._known_fabrics: frozenset[str] | None = None
        # The scope (site and Thread network) the baseline belongs to, as
        # hashes (drift.fabric_scope); None for a baseline stored without one.
        self._known_fabrics_scope: tuple[str, str | None] | None = None
        # The Matter fabric the top level records belong to; None until one
        # is known (a store from before scoping, or a new one).
        self._fabric: str | None = None
        # Records of earlier fabrics: kept, never applied.
        self._other: dict[str, _Scope] = {}

    async def async_load(self) -> None:
        """Load everything from disk, ignoring malformed entries."""
        data = await self._store.async_load()
        if not isinstance(data, dict):
            return
        self._mappings = _parse_mappings(data.get("mappings"))
        latch = data.get("write_latch")
        if isinstance(latch, dict):
            self._write_latch = WriteLatch(
                reason=str(latch.get("reason", "unknown")),
                version=str(latch.get("version", "unknown")),
            )
        pause = data.get("auto_pause")
        if isinstance(pause, dict):
            code = pause.get("code")
            self._auto_pause = AutoPause(
                reason=str(pause.get("reason", "unknown")),
                code=code if isinstance(code, str) else None,
            )
        self._pending = _parse_pending(data.get("pending"))
        self._added = _parse_added(data.get("added"))
        self._readd = _parse_readd(data.get("readd"))
        fabric = data.get("fabric")
        self._fabric = fabric if isinstance(fabric, str) and fabric else None
        other = data.get("other_fabrics")
        if isinstance(other, dict):
            for key, scope in other.items():
                if not isinstance(key, str) or not isinstance(scope, dict):
                    continue
                parsed = _Scope(
                    _parse_mappings(scope.get("mappings")),
                    _parse_pending(scope.get("pending")),
                    _parse_added(scope.get("added")),
                    _parse_readd(scope.get("readd")),
                )
                if parsed:
                    self._other[key] = parsed
        self._write_history = data.get("write_history") is True
        last_missing = data.get("last_missing")
        if isinstance(last_missing, list):
            self._last_missing = frozenset(
                str(k) for k in last_missing if isinstance(k, str)
            )
        known_fabrics = data.get("known_fabrics")
        if isinstance(known_fabrics, list):
            self._known_fabrics = frozenset(
                k for k in known_fabrics if isinstance(k, str)
            )
        scope_name = data.get("known_fabrics_scope_name")
        scope_id = data.get("known_fabrics_scope_id")
        if isinstance(scope_name, str) and scope_name:
            self._known_fabrics_scope = (
                scope_name,
                scope_id if isinstance(scope_id, str) and scope_id else None,
            )

    async def async_remove(self) -> None:
        """Delete the storage file (the config entry is being removed)."""
        await self._store.async_remove()

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "mappings": dict(self._mappings),
                "write_latch": self._write_latch,
                "auto_pause": self._auto_pause,
                "pending": _dump_pending(self._pending),
                "added": _dump_added(self._added),
                "readd": _dump_readd(self._readd),
                "write_history": self._write_history,
                "last_missing": sorted(self._last_missing),
                "known_fabrics": sorted(self._known_fabrics)
                if self._known_fabrics is not None
                else None,
                "known_fabrics_scope_name": self._known_fabrics_scope[0]
                if self._known_fabrics_scope is not None
                else None,
                "known_fabrics_scope_id": self._known_fabrics_scope[1]
                if self._known_fabrics_scope is not None
                else None,
                "fabric": self._fabric,
                "other_fabrics": {
                    fabric: {
                        "mappings": dict(scope.mappings),
                        "pending": _dump_pending(scope.pending),
                        "added": _dump_added(scope.added),
                        "readd": _dump_readd(scope.readd),
                    }
                    for fabric, scope in self._other.items()
                },
            }
        )

    # --------------------------------------------------------------- fabric

    @property
    def fabric(self) -> str | None:
        """Return the Matter fabric the per device records belong to."""
        return self._fabric

    @property
    def other_fabric_count(self) -> int:
        """Return how many earlier fabrics still have kept records."""
        return len(self._other)

    def scoped_to(self, fabric: str | None) -> bool:
        """Return True when the records apply to nodes of this fabric.

        An unknown fabric (either side) keeps the earlier behaviour: the
        records apply. Writers must not rely on that (see SyncManager).
        """
        return fabric is None or self._fabric is None or fabric == self._fabric

    async def async_bind_fabric(self, fabric: str | None) -> bool:
        """Bind the records to the current fabric. True when it changed.

        Unknown (None): nothing changes. No fabric bound yet (a store from
        before scoping, or a new one): the existing records are taken as
        this fabric's, none is dropped. Another fabric: the current records
        are kept under the old fabric and never applied, the records kept
        for the new fabric (if it was bound before) come back, and True is
        returned. Nothing is ever deleted here.
        """
        if fabric is None or fabric == self._fabric:
            return False
        if self._fabric is None:
            self._fabric = fabric
            await self._async_save()
            return False
        current = _Scope(self._mappings, self._pending, self._added, self._readd)
        if current:
            if (kept := self._other.get(self._fabric)) is not None:
                # Not reachable in normal use; never lose either side.
                current = _Scope(
                    {**current.mappings, **kept.mappings},
                    {**current.pending, **kept.pending},
                    {**current.added, **kept.added},
                    {**current.readd, **kept.readd},
                )
            self._other[self._fabric] = current
        restored = self._other.pop(fabric, None) or _Scope({}, {}, {})
        self._mappings = restored.mappings
        self._pending = restored.pending
        self._added = restored.added
        self._readd = restored.readd
        self._last_missing = frozenset()
        self._fabric = fabric
        await self._async_save()
        return True

    @property
    def claimed_unifi_node_ids(self) -> frozenset[int]:
        """Return the UniFi node ids that a record of any fabric claims.

        Reconcile never adopts these for an attempt, so a node added for a
        device of an earlier fabric is never taken as a new add.
        """
        claimed: set[int] = set()
        scopes = [_Scope(self._mappings, self._pending, self._added)]
        scopes.extend(self._other.values())
        for scope in scopes:
            claimed.update(
                p.unifi_node_id
                for p in scope.pending.values()
                if p.unifi_node_id is not None
            )
            claimed.update(
                r.unifi_node_id
                for r in scope.added.values()
                if r.unifi_node_id is not None
            )
        return frozenset(claimed)

    # ------------------------------------------------------------- mappings

    @property
    def mappings(self) -> Mapping[str, str]:
        """Return a read-only view of the mappings."""
        return dict(self._mappings)

    async def async_update(self, mappings: Mapping[str, str]) -> bool:
        """Add or update mappings. Returns True when anything changed."""
        changed = {k: v for k, v in mappings.items() if self._mappings.get(k) != v}
        if not changed:
            return False
        self._mappings.update(changed)
        await self._async_save()
        return True

    async def async_drop_mappings(self, keys: Iterable[str]) -> int:
        """Drop the stored mappings of the given nodes. Returns how many."""
        removed = [k for k in set(keys) if self._mappings.pop(k, None) is not None]
        if removed:
            await self._async_save()
        return len(removed)

    # ---------------------------------------------------------- add records

    @property
    def added(self) -> Mapping[str, AddRecord]:
        """Return the permanent add records by HA node key."""
        return dict(self._added)

    async def async_record_added(
        self,
        key: str,
        when: datetime,
        unifi_node_id: int | None,
        version: str | None,
        thread_client_id: str | None,
    ) -> None:
        """Record a successful add, its mapping (if known) and clear pending."""
        was_readd = self._readd.pop(key, None) is not None
        self._added[key] = AddRecord(when, unifi_node_id, version)
        if thread_client_id:
            self._mappings[key] = thread_client_id
        elif was_readd:
            # The mapping of the earlier add points at a client that is gone.
            self._mappings.pop(key, None)
        self._pending.pop(key, None)
        await self._async_save()

    async def async_clear_add_records(
        self, keys: Iterable[str], active_client_ids: Iterable[str] | None
    ) -> None:
        """Forget add records and stale mappings of the given nodes only.

        A mapping whose client is still in the active client list is kept.
        When that list is unknown (None), every mapping is kept.
        """
        active = frozenset(active_client_ids) if active_client_ids is not None else None
        changed = False
        for key in keys:
            if self._added.pop(key, None) is not None:
                changed = True
            if self._readd.pop(key, None) is not None:
                changed = True
            client_id = self._mappings.get(key)
            if client_id is not None and active is not None and client_id not in active:
                del self._mappings[key]
                changed = True
        if changed:
            await self._async_save()

    # ---------------------------------------------------------------- re-add

    @property
    def readd(self) -> Mapping[str, ReaddState]:
        """Return the re-add attempt state by HA node key."""
        return dict(self._readd)

    async def async_note_readd_attempt(self, key: str, when: datetime) -> None:
        """Count one re-add attempt that is about to open a window."""
        previous = self._readd.get(key)
        self._readd[key] = ReaddState(
            attempts=(previous.attempts if previous else 0) + 1, last_attempt=when
        )
        await self._async_save()

    async def async_note_readd_failure(
        self, key: str, outcome: str, code: str | None
    ) -> None:
        """Keep why the last re-add attempt failed (outcome keyword, code)."""
        state = self._readd.get(key)
        if state is None:
            return
        self._readd[key] = ReaddState(state.attempts, state.last_attempt, outcome, code)
        await self._async_save()

    async def async_clear_readd(self, *keys: str) -> list[str]:
        """Forget the re-add state of the given nodes. Returns the keys cleared."""
        removed = [k for k in keys if self._readd.pop(k, None) is not None]
        if removed:
            await self._async_save()
        return removed

    # ------------------------------------------------------------ auto pause

    @property
    def auto_pause(self) -> AutoPause | None:
        """Return why automatic adds are paused, or None."""
        return self._auto_pause

    async def async_pause_auto(self, reason: str, code: str | None) -> None:
        """Pause automatic adds (persisted, survives restarts)."""
        self._auto_pause = AutoPause(reason=reason, code=code)
        await self._async_save()

    async def async_clear_auto_pause(self) -> bool:
        """Resume automatic adds. Returns True when they were paused."""
        if self._auto_pause is None:
            return False
        self._auto_pause = None
        await self._async_save()
        return True

    # ---------------------------------------------------------------- latch

    @property
    def write_latch(self) -> WriteLatch | None:
        """Return the write latch, or None when write mode is not latched off."""
        return self._write_latch

    async def async_latch_write(self, reason: str, version: str) -> None:
        """Latch write mode off for this entry."""
        self._write_latch = WriteLatch(reason=reason, version=version)
        await self._async_save()

    async def async_clear_write_latch(self) -> bool:
        """Clear the write latch. Returns True when it was set."""
        if self._write_latch is None:
            return False
        self._write_latch = None
        await self._async_save()
        return True

    # -------------------------------------------------------- write history

    @property
    def has_write_history(self) -> bool:
        """Return True once any add POST may have been sent from this entry."""
        return self._write_history

    async def async_mark_write_history(self) -> None:
        """Remember that an add POST may be sent."""
        if not self._write_history:
            self._write_history = True
            await self._async_save()

    # ------------------------------------------------------- missing set

    @property
    def last_missing(self) -> frozenset[str]:
        """Return the node keys that were missing in the last report."""
        return self._last_missing

    async def async_set_last_missing(self, keys: Iterable[str]) -> None:
        """Persist the missing set so a restart does not fire the event again."""
        new = frozenset(keys)
        if new != self._last_missing:
            self._last_missing = new
            await self._async_save()

    # -------------------------------------------------------- known fabrics

    @property
    def known_fabrics(self) -> frozenset[str] | None:
        """Return the fabric baseline, None before it was taken."""
        return self._known_fabrics

    @property
    def known_fabrics_scope(self) -> tuple[str, str | None] | None:
        """Return the scope hashes of the baseline, None when not stored."""
        return self._known_fabrics_scope

    async def async_set_known_fabrics(
        self,
        keys: Iterable[str],
        *,
        scope: tuple[str, str | None] | None = None,
    ) -> None:
        """Persist the fabric baseline (keys only, never a label).

        Without `scope` the stored scope is kept (the repair fix flow).
        """
        new = frozenset(keys)
        tag = scope if scope is not None else self._known_fabrics_scope
        if new != self._known_fabrics or tag != self._known_fabrics_scope:
            self._known_fabrics = new
            self._known_fabrics_scope = tag
            await self._async_save()

    async def async_clear_known_fabrics(self) -> None:
        """Drop the fabric baseline and its scope."""
        if self._known_fabrics is not None or self._known_fabrics_scope is not None:
            self._known_fabrics = None
            self._known_fabrics_scope = None
            await self._async_save()

    # -------------------------------------------------------------- pending

    @property
    def pending(self) -> Mapping[str, PendingAttempt]:
        """Return pending attempts by HA node key."""
        return dict(self._pending)

    def is_blocked(self, key: str, now: datetime, ttl: timedelta) -> bool:
        """Return True when a pending attempt blocks a new window."""
        attempt = self._pending.get(key)
        if attempt is None:
            return False
        return attempt.unresolved or now - attempt.since < ttl

    @property
    def pending_count(self) -> int:
        """Return how many nodes have a recorded add attempt."""
        return len(self._pending)

    async def async_set_pending(self, key: str, attempt: PendingAttempt) -> None:
        """Record or replace the pending attempt for this node."""
        self._pending[key] = attempt
        await self._async_save()

    async def async_clear_pending(self, *keys: str) -> None:
        """Clear the pending attempts of the given nodes only."""
        removed = [k for k in keys if self._pending.pop(k, None) is not None]
        if removed:
            await self._async_save()
