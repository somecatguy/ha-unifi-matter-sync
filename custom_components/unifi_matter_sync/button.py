"""Dry-run button: runs the read-only report."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import UnifiMatterSyncConfigEntry, UnifiMatterSyncCoordinator
from .entity import service_device_info

# A press sends UniFi requests: one press at a time.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the dry-run button."""
    async_add_entities([DryRunButton(entry.runtime_data.coordinator, entry)])


class DryRunButton(CoordinatorEntity[UnifiMatterSyncCoordinator], ButtonEntity):
    """Run the report without changing anything."""

    _attr_has_entity_name = True
    _attr_translation_key = "dry_run"

    def __init__(
        self, coordinator: UnifiMatterSyncCoordinator, entry: UnifiMatterSyncConfigEntry
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_dry_run"
        self._attr_device_info = service_device_info(entry)

    @property
    def available(self) -> bool:
        """Stay pressable after a failed report so it can be retried."""
        return True

    async def async_press(self) -> None:
        """Run the read-only report; raise a translated error when it failed.

        DataUpdateCoordinator.async_refresh only logs a failure, so without
        this check a press on an unreachable console looks successful.
        """
        await self.coordinator.async_refresh()
        if not self.coordinator.last_update_success or self.coordinator.data is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="report_failed"
            )
