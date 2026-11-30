"""Sensor: number of Matter Thread devices missing in UniFi."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import UnifiMatterSyncConfigEntry, UnifiMatterSyncCoordinator
from .display import display_name
from .entity import service_device_info
from .events import missing_entries
from .health_sensor import async_setup_health_sensors

# Coordinator based (and the auto sync listener): no parallel update limit.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the missing count sensor."""
    async_add_entities(
        [
            MissingInUnifiSensor(entry.runtime_data.coordinator, entry),
            LastAutoSyncSensor(entry),
        ]
    )
    async_setup_health_sensors(hass, entry, async_add_entities)


class MissingInUnifiSensor(CoordinatorEntity[UnifiMatterSyncCoordinator], SensorEntity):
    """Count of HA Matter Thread nodes reported MISSING in UniFi."""

    _attr_has_entity_name = True
    _attr_translation_key = "missing_in_unifi"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, coordinator: UnifiMatterSyncCoordinator, entry: UnifiMatterSyncConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_missing_in_unifi"
        self._attr_device_info = service_device_info(entry)

    @property
    def native_value(self) -> int | None:
        """Return the missing count, unknown until a report has run."""
        report = self.coordinator.data
        if report is None or report.blocked_reason:
            return None
        return report.missing_count

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the missing device names and when the report was made."""
        report = self.coordinator.data
        if report is None or report.blocked_reason:
            return None
        return {
            "missing_devices": [
                display_name(m["name"]) for m in missing_entries(report)
            ],
            "last_report": report.created_at.isoformat(),
        }


class LastAutoSyncSensor(SensorEntity):
    """When the last automatic sync ran, and why it added nothing.

    Attributes hold keywords, counts, times and sanitised names only, never
    an id, code or address. The per device list is bounded and kept out of
    the recorder.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "last_auto_sync"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_should_poll = False
    _unrecorded_attributes = frozenset({"devices", "devices_not_listed"})

    def __init__(self, entry: UnifiMatterSyncConfigEntry) -> None:
        """Initialize the sensor."""
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_last_auto_sync"
        self._attr_device_info = service_device_info(entry)

    async def async_added_to_hass(self) -> None:
        """Update after every automatic run."""
        self.async_on_remove(
            self._entry.runtime_data.auto_sync.async_add_listener(
                self.async_write_ha_state
            )
        )

    @property
    def native_value(self) -> datetime | None:
        """Return the time of the last automatic run, unknown before it."""
        return self._entry.runtime_data.auto_sync.state.last_run

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the result, counts, pause flag and why nothing was added."""
        data = self._entry.runtime_data
        state = data.auto_sync.state
        pause = data.store.auto_pause
        return {
            "result": state.result,
            **state.counts,
            "adds_paused": pause is not None,
            "pause_reason": pause["reason"] if pause else None,
            "hold_reason": state.hold_reason,
            "adds_off_reason": state.adds_off_reason,
            "devices": [dict(d) for d in state.devices],
            "devices_not_listed": state.devices_not_listed,
        }
