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
from .health import (
    MAX_LISTED_FABRICS,
    HealthData,
    ThreadHealthCoordinator,
    fabric_label,
)
from .health_entity import (
    ThreadDeviceEntity,
    ThreadNetworkEntity,
    async_setup_device_entities,
)
from .topology import (
    build_forest,
    render_markdown_tree,
    render_mermaid,
    render_nodes,
)

# The networks attribute stays small: one short entry per network.
MAX_LISTED_NETWORKS = 10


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
            ThreadFabricsSensor(coordinator, entry, "thread_fabrics"),
            UnifiDriftSensor(coordinator, entry, "unifi_drift"),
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
    # A time of the last parent change: kept out of the recorder.
    _unrecorded_attributes = frozenset({"last_parent_change"})

    @property
    def native_value(self) -> str | None:
        """Return the parent display name (never a MAC or id)."""
        health = self.health
        return health.parent_name if health else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the kind of parent and, with link alerts on, its changes.

        Never a parent reference: only the kind (a border router change
        shows as a changed name and `parent_type`) and when it last changed.
        """
        health = self.health
        kind = health.parent_kind if health else None
        attrs: dict[str, Any] = {"parent_type": kind.value if kind else None}
        if health is not None and health.parent_changes_window is not None:
            changed = health.last_parent_change
            attrs["parent_changes_window"] = health.parent_changes_window
            attrs["last_parent_change"] = changed.isoformat() if changed else None
        return attrs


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
    """Channel of the Thread network, when UniFi lists one network or all agree."""

    # Large and derived: keep them out of the recorder database.
    _unrecorded_attributes = frozenset(
        {
            "topology_mermaid",
            "topology_tree",
            "topology_nodes",
            "topology_nodes_hidden",
        }
    )

    @property
    def native_value(self) -> int | None:
        """Return the channel; unknown when several networks differ.

        With several networks no single channel is right, so the state is
        unknown unless every listed network reports the same channel. The
        `networks` attribute lists the channel of each network.
        """
        channels = {n.channel for n in self.networks}
        if len(channels) == 1:
            return next(iter(channels))
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the networks UniFi lists, with the topology."""
        data = self.coordinator.data
        networks = self.networks
        return {
            # Only meaningful with exactly one network.
            "network_name": (
                display_name(networks[0].name) if len(networks) == 1 else None
            ),
            "network_count": len(networks),
            "networks": [
                {
                    "name": display_name(n.name),
                    "channel": n.channel,
                    "device_count": n.device_count,
                }
                for n in networks[:MAX_LISTED_NETWORKS]
            ],
            **self._topology_attributes(data),
        }

    @staticmethod
    def _topology_attributes(data: HealthData | None) -> dict[str, Any]:
        """Return the drawable topology (names, signal and offline only).

        `topology_nodes` is the structured form the topology card reads;
        `topology_nodes_hidden` counts the entries left out by its size cap.
        """
        if data is None:
            return {}
        forest = build_forest(data.topology_nodes, data.topology_routers)
        nodes, hidden = render_nodes(forest)
        return {
            "topology_mermaid": render_mermaid(forest),
            "topology_tree": render_markdown_tree(forest),
            "topology_nodes": nodes,
            "topology_nodes_hidden": hidden,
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
        """Return border router names, models, reachability and Thread version.

        No timestamp: last seen changes every poll and is shown only on the
        disabled by default stale binary sensor.
        """
        routers = [r for n in self.networks for r in n.border_routers]
        return {
            "border_routers_total": len(routers),
            "border_routers": [
                {
                    "name": display_name(r.name),
                    "model": display_name(r.model_name) if r.model_name else None,
                    "online": r.online,
                    "thread_version": r.thread_version,
                }
                for r in routers
            ],
        }


class ThreadFabricsSensor(ThreadNetworkEntity, SensorEntity):
    """Matter fabrics UniFi lists for the Thread network, over all networks.

    Unavailable when no network record carries a fabric list (the field is
    not verified live on every Network version).
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    # Labels change rarely but are not history worth keeping.
    _unrecorded_attributes = frozenset({"fabrics"})

    @property
    def _fabrics(self) -> list[Any] | None:
        lists = [n.fabrics for n in self.networks if n.fabrics is not None]
        return [f for fabrics in lists for f in fabrics] if lists else None

    @property
    def available(self) -> bool:
        """Unavailable when no network lists fabrics."""
        return super().available and self._fabrics is not None

    @property
    def native_value(self) -> int | None:
        """Return the number of fabrics."""
        fabrics = self._fabrics
        return len(fabrics) if fabrics is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return display safe labels and vendors only, capped."""
        fabrics = self._fabrics or []
        return {
            "fabrics": [
                {
                    "label": fabric_label(f),
                    "vendor_id": f.vendor_id,
                    "vendor_name": display_name(f.vendor_name)
                    if f.vendor_name
                    else None,
                }
                for f in fabrics[:MAX_LISTED_FABRICS]
            ],
            "fabrics_not_listed": max(0, len(fabrics) - MAX_LISTED_FABRICS),
        }


class UnifiDriftSensor(ThreadNetworkEntity, SensorEntity):
    """Disagreements between UniFi's lists and Home Assistant (drift.py).

    Needs the health_read_nodes option, so it is disabled by default and
    unavailable until a poll has read the UniFi Matter node list. Counts and
    keywords only.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def available(self) -> bool:
        """Unavailable without a drift result from the last poll."""
        data = self.coordinator.data
        return (
            self.coordinator.last_update_success
            and data is not None
            and data.drift is not None
        )

    @property
    def native_value(self) -> int | None:
        """Return the number of disagreements."""
        data = self.coordinator.data
        drift = data.drift if data is not None else None
        return drift.total if drift is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return every counter of the drift check."""
        data = self.coordinator.data
        drift = data.drift if data is not None else None
        if drift is None:
            return {}
        counts = drift.as_dict()
        counts.pop("drift")
        return counts
