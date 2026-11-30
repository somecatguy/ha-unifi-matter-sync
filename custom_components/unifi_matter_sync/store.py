"""Local storage: mappings, add records, the write latch and pending attempts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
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


class AutoPause(TypedDict):
    """Why automatic adds paused: the outcome keyword and a sanitized code."""

    reason: str
    code: str | None


class _StoreData(TypedDict):
    mappings: dict[str, str]
    write_latch: NotRequired[WriteLatch | None]
    auto_pause: NotRequired[AutoPause | None]
    pending: NotRequired[dict[str, dict[str, Any]]]
    added: NotRequired[dict[str, dict[str, Any]]]
    write_history: NotRequired[bool]
    last_missing: NotRequired[list[str]]


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_time(value: Any) -> datetime | None:
    return dt_util.parse_datetime(value) if isinstance(value, str) else None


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
        self._write_history = False
        self._last_missing: frozenset[str] = frozenset()

    async def async_load(self) -> None:
        """Load everything from disk, ignoring malformed entries."""
        data = await self._store.async_load()
        if not isinstance(data, dict):
            return
        mappings = data.get("mappings")
        if isinstance(mappings, dict):
            self._mappings = {
                str(k): str(v) for k, v in mappings.items() if isinstance(v, str)
            }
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
        pending = data.get("pending")
        if isinstance(pending, dict):
            for key, value in pending.items():
                if not isinstance(value, dict):
                    continue
                since = _parse_time(value.get("since"))
                if since is None:
                    continue
                self._pending[str(key)] = PendingAttempt(
                    since=since,
                    unifi_node_id=_opt_int(value.get("unifi_node_id")),
                    unresolved=value.get("unresolved") is not False,
                    window_seconds=_opt_int(value.get("window_seconds")),
                    stage=stage
                    if (stage := value.get("stage")) in _STAGES
                    else STAGE_POST_STARTED,
                )
        added = data.get("added")
        if isinstance(added, dict):
            for key, value in added.items():
                if not isinstance(value, dict):
                    continue
                added_at = _parse_time(value.get("added_at"))
                if added_at is None:
                    continue
                version = value.get("version")
                self._added[str(key)] = AddRecord(
                    added_at=added_at,
                    unifi_node_id=_opt_int(value.get("unifi_node_id")),
                    version=version if isinstance(version, str) else None,
                )
        self._write_history = data.get("write_history") is True
        last_missing = data.get("last_missing")
        if isinstance(last_missing, list):
            self._last_missing = frozenset(
                str(k) for k in last_missing if isinstance(k, str)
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
                "pending": {
                    k: {
                        "since": v.since.isoformat(),
                        "unifi_node_id": v.unifi_node_id,
                        "unresolved": v.unresolved,
                        "window_seconds": v.window_seconds,
                        "stage": v.stage,
                    }
                    for k, v in self._pending.items()
                },
                "added": {
                    k: {
                        "added_at": v.added_at.isoformat(),
                        "unifi_node_id": v.unifi_node_id,
                        "version": v.version,
                    }
                    for k, v in self._added.items()
                },
                "write_history": self._write_history,
                "last_missing": sorted(self._last_missing),
            }
        )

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
        self._added[key] = AddRecord(when, unifi_node_id, version)
        if thread_client_id:
            self._mappings[key] = thread_client_id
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
            client_id = self._mappings.get(key)
            if client_id is not None and active is not None and client_id not in active:
                del self._mappings[key]
                changed = True
        if changed:
            await self._async_save()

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
