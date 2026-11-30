"""Thread health sensors: per matched device and for the Thread network."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import UnifiMatterSyncConfigEntry
from .display import display_name
from .health import HealthData, ThreadHealthCoordinator
from .health_entity import (
    ThreadDeviceEntity,
    ThreadNetworkEntity,
    async_setup_device_entities,
)
from .topology import build_forest, render_markdown_tree, render_mermaid


def _device_sensors(
    coordinator: ThreadHealthCoordinator,
    entry: UnifiMatterSyncConfigEntry,
    node_key: str,
    device: dr.DeviceEntry,
) -> Iterable[Entity]:
    return (
        ThreadSignalSensor(coordinator, entry, node_key, device, "thread_signal"),
        ThreadParentSensor(coordinator, entry, node_key, device, "thread_parent"),
        ThreadLastSeenSensor(coordinator, entry, node_key, device, "thread_last_seen"),
    )


def async_setup_health_sensors(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the Thread network sensors and the per device sensors."""
    coordinator = entry.runtime_data.health
    async_add_entities(
        [
            ThreadChannelSensor(coordinator, entry, "thread_channel"),
            ThreadDeviceCountSensor(coordinator, entry, "thread_device_count"),
            ThreadBorderRoutersOnlineSensor(
                coordinator, entry, "thread_border_routers_online"
            ),
        ]
    )
    async_setup_device_entities(
        hass, entry, async_add_entities, _device_sensors, Platform.SENSOR
    )


class ThreadSignalSensor(ThreadDeviceEntity, SensorEntity):
    """Signal strength UniFi reports for the device, in dBm."""

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> int | None:
        """Return the signal in dBm."""
        health = self.health
        return health.signal_dbm if health else None


class ThreadParentSensor(ThreadDeviceEntity, SensorEntity):
    """Name of the router or border router the device hangs off."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def native_value(self) -> str | None:
        """Return the parent display name (never a MAC or id)."""
        health = self.health
        return health.parent_name if health else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return only the kind of parent."""
        health = self.health
        kind = health.parent_kind if health else None
        return {"parent_type": kind.value if kind else None}


class ThreadLastSeenSensor(ThreadDeviceEntity, SensorEntity):
    """When UniFi last saw the device."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def native_value(self) -> datetime | None:
        """Return the last seen time."""
        health = self.health
        return health.last_seen if health else None


class ThreadChannelSensor(ThreadNetworkEntity, SensorEntity):
    """Channel of the Thread network (the one with the most devices)."""

    # Large and derived: keep them out of the recorder database.
    _unrecorded_attributes = frozenset({"topology_mermaid", "topology_tree"})

    @property
    def native_value(self) -> int | None:
        """Return the channel."""
        data = self.coordinator.data
        primary = data.primary_network if data else None
        return primary.channel if primary else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the network name and how many networks UniFi lists."""
        data = self.coordinator.data
        primary = data.primary_network if data else None
        return {
            "network_name": display_name(primary.name) if primary else None,
            "network_count": len(self.networks),
            **self._topology_attributes(data),
        }

    @staticmethod
    def _topology_attributes(data: HealthData | None) -> dict[str, str]:
        """Return the drawable topology (names, signal and offline only)."""
        if data is None:
            return {}
        forest = build_forest(data.topology_nodes, data.topology_routers)
        return {
            "topology_mermaid": render_mermaid(forest),
            "topology_tree": render_markdown_tree(forest),
        }


class ThreadDeviceCountSensor(ThreadNetworkEntity, SensorEntity):
    """Devices on all Thread networks, as UniFi counts them."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        """Return the total, unknown when no network reports a count."""
        counts = [n.device_count for n in self.networks if n.device_count is not None]
        return sum(counts) if counts else None


class ThreadBorderRoutersOnlineSensor(ThreadNetworkEntity, SensorEntity):
    """Border routers UniFi reports as fresh, over all Thread networks."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int:
        """Return the number of fresh border routers."""
        return sum(n.border_routers_online for n in self.networks)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return border router names, models and reachability only."""
        routers = [r for n in self.networks for r in n.border_routers]
        return {
            "border_routers_total": len(routers),
            "border_routers": [
                {
                    "name": display_name(r.name),
                    "model": display_name(r.model_name) if r.model_name else None,
                    "online": r.online,
                }
                for r in routers
            ],
        }
