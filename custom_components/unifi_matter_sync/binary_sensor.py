"""Binary sensor: Thread connectivity of each matched Matter device."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import UnifiMatterSyncConfigEntry
from .health import ThreadHealthCoordinator
from .health_entity import ThreadDeviceEntity, async_setup_device_entities

# Coordinator based: no parallel update limit.
PARALLEL_UPDATES = 0


def _device_binary_sensors(
    coordinator: ThreadHealthCoordinator,
    entry: UnifiMatterSyncConfigEntry,
    node_key: str,
    device: dr.DeviceEntry,
) -> Iterable[Entity]:
    return (
        ThreadConnectivitySensor(
            coordinator, entry, node_key, device, "thread_connectivity"
        ),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up connectivity sensors for matched devices, also added later."""
    async_setup_device_entities(
        hass, entry, async_add_entities, _device_binary_sensors, Platform.BINARY_SENSOR
    )


class ThreadConnectivitySensor(ThreadDeviceEntity, BinarySensorEntity):
    """On when UniFi lists the device as online on the Thread mesh."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    # Connectivity of a helper integration is diagnostic: it stays off the
    # main page of the Matter device. Enabled by default.
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool | None:
        """Return the UniFi online status, unknown when UniFi sent none."""
        health = self.health
        return health.online if health else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the Thread network name only."""
        health = self.health
        return {"thread_network": health.network_name if health else None}
