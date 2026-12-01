"""Shared entity helpers for the service device entities."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN
from .coordinator import UnifiMatterSyncConfigEntry
from .scope import entry_ids


def device_name_keys(
    entry: UnifiMatterSyncConfigEntry, key: str
) -> tuple[str, dict[str, str] | None]:
    """Return the device translation key and placeholders for an entry.

    An entry created next to another one (issue 16) names its devices after
    its label, so entity ids tell the entries apart. Any other entry keeps
    the original names, so its entity ids never change.
    """
    label = entry_ids(entry).label
    if label is None:
        return key, None
    return f"{key}_entry", {"entry": label}


def service_device_info(entry: UnifiMatterSyncConfigEntry) -> DeviceInfo:
    """Return the service device for this entry (name from the translations)."""
    key, placeholders = device_name_keys(entry, "service")
    info = DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        translation_key=key,
        entry_type=DeviceEntryType.SERVICE,
    )
    if placeholders is not None:
        info["translation_placeholders"] = placeholders
    return info
