"""Sensor: number of Matter Thread devices missing in UniFi."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .button import service_device_info
from .coordinator import UnifiMatterSyncConfigEntry, UnifiMatterSyncCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the missing count sensor."""
    async_add_entities([MissingInUnifiSensor(entry.runtime_data.coordinator, entry)])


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
