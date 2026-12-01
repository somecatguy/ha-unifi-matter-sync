"""Shared helpers for the Thread health entities.

Per device entities attach to the existing Home Assistant Matter device by
setting `device_entry` (no `device_info`): since Home Assistant 2026.8 a
device belongs to one config entry, so a `device_info` with the Matter
identifiers would register a second, separate device instead of adding to
the Matter device page.

Per device entities follow the matches: a device that stops matching shows
unavailable, and once it has matched in no successful poll for
HEALTH_STALE_AFTER its entities are removed from the entity registry. A device that matches
again later (also after it was removed and recommissioned) gets new entities
without a reload.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import UnifiMatterSyncConfigEntry
from .entity import device_name_keys
from .health import DeviceHealth, ThreadHealthCoordinator
from .unifi.api import ThreadNetwork

type DeviceEntityFactory = Callable[
    [ThreadHealthCoordinator, UnifiMatterSyncConfigEntry, str, dr.DeviceEntry],
    Iterable[Entity],
]


def thread_network_device_info(entry: UnifiMatterSyncConfigEntry) -> DeviceInfo:
    """Return the 'Thread network' device owned by this config entry."""
    key, placeholders = device_name_keys(entry, "thread_network")
    info = DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_thread_network")},
        translation_key=key,
    )
    if placeholders is not None:
        info["translation_placeholders"] = placeholders
    return info


def _device_entries(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    platform: Platform,
    node_key: str,
) -> list[er.RegistryEntry]:
    """Return this platform's registered per device entities of one node."""
    prefix = f"{entry.entry_id}_{node_key}_"
    return [
        reg_entry
        for reg_entry in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if reg_entry.domain == platform and reg_entry.unique_id.startswith(prefix)
    ]


@callback
def async_remove_device_entities(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    platform: Platform,
    node_key: str,
) -> None:
    """Remove this platform's per device entities of one node from the registry.

    Also removes entities registered by an earlier run that were never
    created in this one. The entity platform removes live entities itself
    when their registry entry goes away.
    """
    registry = er.async_get(hass)
    for reg_entry in _device_entries(hass, entry, platform, node_key):
        registry.async_remove(reg_entry.entity_id)


@callback
def _async_reattach(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    platform: Platform,
    node_key: str,
    device_id: str,
) -> None:
    """Point the entities of a node at its current Home Assistant device.

    When the Matter device is removed, Home Assistant keeps the entities of
    other config entries but sets their device to None. When the node is
    recommissioned, its entities move to the device that replaces it.
    """
    registry = er.async_get(hass)
    for reg_entry in _device_entries(hass, entry, platform, node_key):
        if reg_entry.device_id != device_id:
            registry.async_update_entity(reg_entry.entity_id, device_id=device_id)


@callback
def async_setup_device_entities(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: DeviceEntityFactory,
    platform: Platform,
) -> None:
    """Add entities for every matched device now and after each poll.

    Removes the entities of stale keys (see HealthData.stale_keys) and moves
    entities to the current device of their node when it changed.
    """
    coordinator = entry.runtime_data.health
    # Node key to the Home Assistant device id its entities attach to.
    known: dict[str, str] = {}

    @callback
    def _update() -> None:
        data = coordinator.data
        if data is None or not coordinator.last_update_success:
            return
        registry = dr.async_get(hass)
        for key in data.stale_keys:
            known.pop(key, None)
            async_remove_device_entities(hass, entry, platform, key)
        new: list[Entity] = []
        for key, health in data.devices.items():
            device = registry.async_get(health.ha_device_id)
            if not isinstance(device, dr.DeviceEntry):
                continue
            if key in known:
                _async_reattach(hass, entry, platform, key, device.id)
                known[key] = device.id
                continue
            known[key] = device.id
            new.extend(factory(coordinator, entry, key, device))
        if new:
            async_add_entities(new)

    @callback
    def _device_created(event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        # A recommissioned node can get its old device id back (the device
        # registry restores deleted devices) between two polls whose data is
        # equal, so no poll would notice: reattach when the device returns.
        if event.data["action"] != "create":
            return
        device_id = event.data["device_id"]
        for key in [k for k, d in known.items() if d == device_id]:
            _async_reattach(hass, entry, platform, key, device_id)

    _update()
    entry.async_on_unload(coordinator.async_add_listener(_update))
    entry.async_on_unload(
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _device_created)
    )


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
    # The name part of the entity id of a new registration. Entities that
    # were renamed in the UI strings keep their original id this way, so the
    # topology card default (sensor.thread_network_channel) holds for new
    # installs too. Existing registry entries never change their entity id.
    _OBJECT_ID_NAMES = {
        "thread_channel": "Channel",
        "thread_device_count": "Devices",
    }

    @property
    def suggested_object_id(self) -> str | None:
        """Return the original name based object id where the name changed."""
        return self._OBJECT_ID_NAMES.get(
            self._attr_translation_key or "", super().suggested_object_id
        )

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
