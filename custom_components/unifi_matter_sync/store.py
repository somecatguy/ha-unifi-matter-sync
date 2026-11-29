"""Local storage of learned HA node to UniFi thread client mappings."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypedDict

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, STORAGE_VERSION


class _StoreData(TypedDict):
    mappings: dict[str, str]


class MappingStore:
    """Persist mappings (HA node id string to thread_client_id) in HA storage."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize the store for one config entry."""
        self._store: Store[_StoreData] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}"
        )
        self._mappings: dict[str, str] = {}

    async def async_load(self) -> None:
        """Load mappings from disk."""
        data = await self._store.async_load()
        mappings = data.get("mappings") if isinstance(data, dict) else None
        if isinstance(mappings, dict):
            self._mappings = {
                str(k): str(v) for k, v in mappings.items() if isinstance(v, str)
            }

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
        await self._store.async_save({"mappings": dict(self._mappings)})
        return True
