"""Shared helpers for the Thread health entities.

Per device entities attach to the existing Home Assistant Matter device by
setting `device_entry` (no `device_info`): since Home Assistant 2026.8 a
device belongs to one config entry, so a `device_info` with the Matter
identifiers would register a second, separate device instead of adding to
the Matter device page.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import UnifiMatterSyncConfigEntry
from .health import DeviceHealth, ThreadHealthCoordinator
from .unifi.api import ThreadNetwork

type DeviceEntityFactory = Callable[
    [ThreadHealthCoordinator, UnifiMatterSyncConfigEntry, str, dr.DeviceEntry],
    Iterable[Entity],
]


def thread_network_device_info(entry: UnifiMatterSyncConfigEntry) -> DeviceInfo:
    """Return the 'Thread network' device owned by this config entry."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_thread_network")},
        translation_key="thread_network",
    )


@callback
def async_setup_device_entities(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: DeviceEntityFactory,
) -> None:
    """Add entities for every matched device now and after each poll."""
    coordinator = entry.runtime_data.health
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        data = coordinator.data
        if data is None:
            return
        registry = dr.async_get(hass)
        new: list[Entity] = []
        for key, health in data.devices.items():
            if key in known:
                continue
            device = registry.async_get(health.ha_device_id)
            if not isinstance(device, dr.DeviceEntry):
                continue
            known.add(key)
            new.extend(factory(coordinator, entry, key, device))
        if new:
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class ThreadDeviceEntity(CoordinatorEntity[ThreadHealthCoordinator]):
    """Base for entities on an existing Matter device page."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ThreadHealthCoordinator,
        entry: UnifiMatterSyncConfigEntry,
        node_key: str,
        device: dr.DeviceEntry,
        key: str,
    ) -> None:
        """Attach to the existing device; the unique id holds no address."""
        super().__init__(coordinator)
        self._node_key = node_key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{node_key}_{key}"
        self.device_entry = device

    @property
    def health(self) -> DeviceHealth | None:
        """Return this device's health from the last poll, if it matched."""
        data = self.coordinator.data
        if data is None:
            return None
        return data.devices.get(self._node_key)

    @property
    def available(self) -> bool:
        """Unavailable when UniFi is unreachable or the client vanished."""
        return super().available and self.health is not None


class ThreadNetworkEntity(CoordinatorEntity[ThreadHealthCoordinator]):
    """Base for entities on the 'Thread network' device."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ThreadHealthCoordinator,
        entry: UnifiMatterSyncConfigEntry,
        key: str,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = thread_network_device_info(entry)

    @property
    def networks(self) -> tuple[ThreadNetwork, ...]:
        """Return the networks of the last poll (empty when unknown)."""
        data = self.coordinator.data
        return (data.networks or ()) if data is not None else ()

    @property
    def available(self) -> bool:
        """Unavailable when UniFi is unreachable or no network is listed."""
        return super().available and bool(self.networks)
