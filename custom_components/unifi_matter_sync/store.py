"""Local storage: learned mappings, the write latch and pending add attempts."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import NotRequired, TypedDict

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, STORAGE_VERSION


class WriteLatch(TypedDict):
    """Why write mode was switched off, and on which Network version."""

    reason: str
    version: str


class _PendingData(TypedDict):
    since: str
    unifi_node_id: int | None


class _StoreData(TypedDict):
    mappings: dict[str, str]
    write_latch: NotRequired[WriteLatch | None]
    pending: NotRequired[dict[str, _PendingData]]


class MappingStore:
    """Persist mappings (HA node id string to thread_client_id) in HA storage.

    Also holds the write latch (set when UniFi refuses or answers an add in an
    unexpected way) and the time of the last failed or timed out add attempt
    per HA node. No code, address or credential is ever stored here.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize the store for one config entry."""
        self._store: Store[_StoreData] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}"
        )
        self._mappings: dict[str, str] = {}
        self._write_latch: WriteLatch | None = None
        self._pending: dict[str, datetime] = {}
        self._pending_nodes: dict[str, int] = {}

    async def async_load(self) -> None:
        """Load mappings, latch and pending attempts from disk."""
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
                since = value.get("since") if isinstance(value, dict) else None
                parsed = (
                    dt_util.parse_datetime(since) if isinstance(since, str) else None
                )
                if parsed is None:
                    continue
                self._pending[str(key)] = parsed
                node_id = value.get("unifi_node_id")
                if isinstance(node_id, int) and not isinstance(node_id, bool):
                    self._pending_nodes[str(key)] = node_id

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "mappings": dict(self._mappings),
                "write_latch": self._write_latch,
                "pending": {
                    k: _PendingData(
                        since=v.isoformat(), unifi_node_id=self._pending_nodes.get(k)
                    )
                    for k, v in self._pending.items()
                },
            }
        )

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

    def pending_since(self, key: str, now: datetime, ttl: timedelta) -> datetime | None:
        """Return when a still blocking attempt for this node started."""
        started = self._pending.get(key)
        if started is not None and now - started < ttl:
            return started
        return None

    @property
    def pending_count(self) -> int:
        """Return how many nodes have a recorded add attempt."""
        return len(self._pending)

    @property
    def pending_unifi_nodes(self) -> Mapping[str, int]:
        """Return HA node key to UniFi node id for unresolved attempts."""
        return dict(self._pending_nodes)

    async def async_mark_pending(
        self, key: str, when: datetime, unifi_node_id: int | None = None
    ) -> None:
        """Record that an add attempt for this node started."""
        self._pending[key] = when
        if unifi_node_id is not None:
            self._pending_nodes[key] = unifi_node_id
        else:
            self._pending_nodes.pop(key, None)
        await self._async_save()

    async def async_clear_pending(self, key: str | None = None) -> None:
        """Clear one pending attempt, or all of them when key is None."""
        if key is None:
            if not self._pending:
                return
            self._pending.clear()
            self._pending_nodes.clear()
        else:
            self._pending_nodes.pop(key, None)
            if self._pending.pop(key, None) is None:
                return
        await self._async_save()
