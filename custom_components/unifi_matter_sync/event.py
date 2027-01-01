"""Event entities that mirror the integration's bus events.

The bus events stay the automation interface (blueprints use them). These
entities only show the same moments in the UI and the logbook. They carry
display names, a short outcome, a sanitized UniFi error code and counts, never
a node id, an entry id or the old and new name of a rename.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import re
from typing import Any, Final

from homeassistant.components.event import EventEntity
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    EVENT_CHANGED,
    EVENT_FABRIC_REMOVED,
    EVENT_NAME_SYNCED,
    EVENT_REASON_ADD,
    EVENT_REASON_MISSING_CHANGED,
)
from .coordinator import UnifiMatterSyncConfigEntry
from .display import display_name
from .entity import service_device_info
from .unifi.api import sanitize_error_code

# Bus events only: no coordinator, no parallel update limit.
PARALLEL_UPDATES = 0

# Event types of the entities (translated under entity.event.<key>).
TYPE_MISSING_CHANGED: Final = "missing_changed"
TYPE_ADD_SUCCEEDED: Final = "add_succeeded"
TYPE_ADD_FAILED: Final = "add_failed"
TYPE_FABRIC_REMOVED: Final = "fabric_removed"
TYPE_NAME_SYNCED: Final = "name_synced"

# Lists in attributes are capped, like the missing device repairs.
MAX_LISTED: Final = 10
# An add that ended with one of these left the device in UniFi (or already
# there). Every other outcome is reported as a failed add.
_ADD_SUCCESS: Final = frozenset({"added", "already_present", "already_added"})
_TOKEN = re.compile(r"[a-z0-9_]{1,40}")
_OTHER: Final = "other"


def _token(value: object) -> str:
    """Return a short lowercase outcome word, or `other` for anything else."""
    if isinstance(value, str) and _TOKEN.fullmatch(value):
        return value
    return _OTHER


def _names(value: object) -> list[str]:
    """Return at most MAX_LISTED display names from a list of names."""
    if not isinstance(value, list):
        return []
    return [display_name(name) for name in value[:MAX_LISTED] if isinstance(name, str)]


def _missing_names(value: object) -> list[str]:
    """Return the capped names of the `missing` objects of the changed event."""
    if not isinstance(value, list):
        return []
    return [
        display_name(item.get("name", ""))
        for item in value[:MAX_LISTED]
        if isinstance(item, Mapping)
    ]


def _changed(data: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Map the changed event (missing set changed, or one add attempt)."""
    reason = data.get("reason")
    missing = data.get("missing")
    count = len(missing) if isinstance(missing, list) else 0
    if reason == EVENT_REASON_MISSING_CHANGED:
        return TYPE_MISSING_CHANGED, {
            "missing_count": count,
            "missing_devices": _missing_names(missing),
            "new_missing": _names(data.get("new_missing")),
        }
    if reason == EVENT_REASON_ADD:
        outcome = _token(data.get("outcome"))
        kind = TYPE_ADD_SUCCEEDED if outcome in _ADD_SUCCESS else TYPE_ADD_FAILED
        return kind, {
            "device": display_name(data.get("device", "")),
            "model": display_name(data.get("model") or "unknown"),
            "outcome": outcome,
            "error_code": sanitize_error_code(data.get("error_code")),
            "missing_count": count,
        }
    return None


def _fabric_removed(data: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Map the stale fabric removal event."""
    return TYPE_FABRIC_REMOVED, {
        "device": display_name(data.get("device", "")),
        "result": _token(data.get("result")),
        "error_code": sanitize_error_code(data.get("error")),
    }


def _name_synced(data: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Map the name sync event: the result only, no node id and no names."""
    return TYPE_NAME_SYNCED, {"result": _token(data.get("result"))}


Mapper = Callable[[Mapping[str, Any]], tuple[str, dict[str, Any]] | None]

# translation key -> (event types, bus event type -> mapper)
_ENTITIES: Final[dict[str, tuple[list[str], dict[str, Mapper]]]] = {
    "missing_devices": (
        [TYPE_MISSING_CHANGED, TYPE_ADD_SUCCEEDED, TYPE_ADD_FAILED],
        {EVENT_CHANGED: _changed},
    ),
    "maintenance": (
        [TYPE_FABRIC_REMOVED, TYPE_NAME_SYNCED],
        {EVENT_FABRIC_REMOVED: _fabric_removed, EVENT_NAME_SYNCED: _name_synced},
    ),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the event entities (disabled until the user enables them)."""
    async_add_entities(
        BusEventEntity(entry, key, types, mappers)
        for key, (types, mappers) in _ENTITIES.items()
    )


class BusEventEntity(EventEntity):
    """Show the integration's bus events of this entry as an event entity."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        entry: UnifiMatterSyncConfigEntry,
        key: str,
        event_types: list[str],
        mappers: dict[str, Mapper],
    ) -> None:
        """Initialize the entity."""
        self._entry_id = entry.entry_id
        self._mappers = mappers
        self._attr_translation_key = key
        self._attr_event_types = event_types
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = service_device_info(entry)

    async def async_added_to_hass(self) -> None:
        """Listen for this entry's bus events while the entity exists."""
        await super().async_added_to_hass()
        for bus_event in self._mappers:
            self.async_on_remove(
                self.hass.bus.async_listen(bus_event, self._async_handle)
            )

    @callback
    def _async_handle(self, event: Event) -> None:
        """Mirror one bus event of this entry; ignore every other entry's."""
        if event.data.get("entry_id") != self._entry_id:
            return
        mapped = self._mappers[str(event.event_type)](event.data)
        if mapped is None:
            return
        event_type, attributes = mapped
        self._trigger_event(event_type, attributes)
        self.async_write_ha_state()
