"""Shared entity helpers for the service device entities."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN
from .coordinator import UnifiMatterSyncConfigEntry


def service_device_info(entry: UnifiMatterSyncConfigEntry) -> DeviceInfo:
    """Return the service device for this entry."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="UniFi Matter Sync",
        entry_type=DeviceEntryType.SERVICE,
    )
