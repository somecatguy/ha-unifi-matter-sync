"""Binary sensors: Thread connectivity, link alerts, border routers, fabrics."""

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
from .display import display_name
from .health import ThreadHealthCoordinator, fabric_labels
from .health_entity import (
    ThreadDeviceEntity,
    ThreadNetworkEntity,
    async_setup_device_entities,
)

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
        ThreadWeakLinkSensor(coordinator, entry, node_key, device, "thread_weak_link"),
        ThreadParentFlappingSensor(
            coordinator, entry, node_key, device, "thread_parent_flapping"
        ),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the network sensors, and connectivity per matched device."""
    coordinator = entry.runtime_data.health
    async_add_entities(
        [
            ThreadBorderRouterStaleSensor(
                coordinator, entry, "thread_border_router_stale"
            ),
            ThreadUnknownFabricSensor(coordinator, entry, "thread_unknown_fabric"),
        ]
    )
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


class ThreadWeakLinkSensor(ThreadDeviceEntity, BinarySensorEntity):
    """On when the signal stayed below the threshold for several polls in a row.

    Needs the link_alerts option and is disabled by default; unknown while the
    option is off. The state is kept in memory only, so it starts over after
    a restart.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def is_on(self) -> bool | None:
        """Return the weak link verdict, unknown while link alerts are off."""
        health = self.health
        return health.weak_link if health else None


class ThreadParentFlappingSensor(ThreadDeviceEntity, BinarySensorEntity):
    """On when the device changed parent too often within the window.

    Needs the link_alerts option and is disabled by default. Shows how often
    the parent changed, never which parent it was.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def is_on(self) -> bool | None:
        """Return the flapping verdict, unknown while link alerts are off."""
        health = self.health
        return health.parent_flapping if health else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the number of parent changes in the window."""
        health = self.health
        return {
            "parent_changes_window": health.parent_changes_window if health else None
        }


class ThreadBorderRouterStaleSensor(ThreadNetworkEntity, BinarySensorEntity):
    """On when a border router is not fresh or was last seen over 30 minutes ago.

    Disabled by default. The only entity with a border router last seen
    time; it changes every poll, so it is kept out of the recorder.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = frozenset({"border_routers"})

    @property
    def _verdicts(self) -> tuple[bool | None, ...]:
        data = self.coordinator.data
        return data.routers_stale if data is not None else ()

    @property
    def is_on(self) -> bool | None:
        """Return True when any router is stale, None when none can tell."""
        verdicts = self._verdicts
        if any(v is True for v in verdicts):
            return True
        if any(v is False for v in verdicts):
            return False
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the stale count and, per router, its name and last seen."""
        routers = [r for n in self.networks for r in n.border_routers]
        verdicts = self._verdicts
        return {
            "stale_count": sum(1 for v in verdicts if v is True),
            "border_routers": [
                {
                    "name": display_name(r.name),
                    "stale": stale,
                    "last_seen": r.last_seen.isoformat() if r.last_seen else None,
                }
                for r, stale in zip(routers, verdicts, strict=False)
            ],
        }


class ThreadUnknownFabricSensor(ThreadNetworkEntity, BinarySensorEntity):
    """On when UniFi lists a Matter fabric that is not in the stored baseline.

    Disabled by default. The baseline is taken silently from the first poll
    that sees at least one fabric. Unknown while no network lists fabrics.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    # Fabric labels are not history worth keeping.
    _unrecorded_attributes = frozenset({"unknown_fabrics"})

    @property
    def is_on(self) -> bool | None:
        """Return True when an unknown fabric is listed."""
        data = self.coordinator.data
        unknown = data.unknown_fabrics if data is not None else None
        return bool(unknown) if unknown is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the display safe labels of the unknown fabrics, capped."""
        data = self.coordinator.data
        unknown = (data.unknown_fabrics if data is not None else None) or ()
        return {
            "unknown_count": len(unknown),
            "unknown_fabrics": fabric_labels(unknown),
        }
