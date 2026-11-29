"""Local storage: mappings, add records, the write latch and pending attempts."""

from __future__ import annotations

from collections.abc import Mapping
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


@dataclass(frozen=True, slots=True)
class PendingAttempt:
    """An add attempt for one HA node.

    `unresolved` means the POST may have reached UniFi but the outcome is not
    known. Such an attempt never expires: only reconcile or an explicit clear
    in the options releases it. A resolved attempt (UniFi said FAILED) blocks
    for the pending TTL only.
    """

    since: datetime
    unifi_node_id: int | None = None
    unresolved: bool = True


@dataclass(frozen=True, slots=True)
class AddRecord:
    """A permanent record that this integration added a node to UniFi."""

    added_at: datetime
    unifi_node_id: int | None
    version: str | None


class _StoreData(TypedDict):
    mappings: dict[str, str]
    write_latch: NotRequired[WriteLatch | None]
    pending: NotRequired[dict[str, dict[str, Any]]]
    added: NotRequired[dict[str, dict[str, Any]]]
    write_history: NotRequired[bool]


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
        self._pending: dict[str, PendingAttempt] = {}
        self._added: dict[str, AddRecord] = {}
        self._write_history = False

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

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "mappings": dict(self._mappings),
                "write_latch": self._write_latch,
                "pending": {
                    k: {
                        "since": v.since.isoformat(),
                        "unifi_node_id": v.unifi_node_id,
                        "unresolved": v.unresolved,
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

    async def async_clear_add_records(self) -> None:
        """Forget add records and stored mappings (user action in options)."""
        if not self._added and not self._mappings:
            return
        self._added.clear()
        self._mappings.clear()
        await self._async_save()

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

    async def async_clear_pending(self, key: str | None = None) -> None:
        """Clear one pending attempt, or all of them when key is None."""
        if key is None:
            if not self._pending:
                return
            self._pending.clear()
        elif self._pending.pop(key, None) is None:
            return
        await self._async_save()
