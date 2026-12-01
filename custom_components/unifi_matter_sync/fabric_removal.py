"""Guarded removal of a stale UniFi fabric (issue 15): target selection.

The ONE feature of this integration that changes a device. Pure Python: it
picks the fabric to remove from one fresh fabric table and judges the table
read again afterwards. The checks around it (opt in, confirm, freshly
computed stale_unifi_fabric, no pending attempt, no add record, not sleepy,
available) are in SyncManager.async_remove_stale_fabric.

Selection rules, every one fails closed:
- every entry must have a readable fabric index (1 to 254, no duplicates)
  and a readable vendor id; any unreadable entry refuses;
- Home Assistant's own fabric must be identified positively: the cached
  CurrentFabricIndex names exactly one entry and that entry's fabric id
  equals the Matter server's fabric id; its vendor id must not be UniFi's;
- exactly one entry has UniFi's vendor id (5587), and it is not Home
  Assistant's; zero or several refuse. Labels and vendor names never count.

Fabric indexes never leave this module and SyncManager: they are not logged,
stored or returned.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from homeassistant.exceptions import ServiceValidationError

from .const import DOMAIN
from .matter_source import UNIFI_VENDOR_ID, FabricTable


class RemovalResult(StrEnum):
    """Verified outcome of one removal call."""

    # Dry run: every check passed, nothing was sent.
    WOULD_REMOVE = "would_remove"
    # The table read after the command holds no UniFi fabric any more and
    # still holds Home Assistant's own.
    REMOVED = "removed"
    # The table read after the command still holds UniFi's fabric.
    NOT_REMOVED = "not_removed"
    # The table could not be read (or parsed) after the command.
    UNKNOWN = "unknown"


def refuse(key: str, **placeholders: str) -> ServiceValidationError:
    """Return a translated refusal. Nothing was sent when this is raised."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=f"remove_fabric_{key}",
        translation_placeholders=placeholders or None,
    )


def select_unifi_fabric(table: FabricTable | None) -> tuple[int, int]:
    """Return (stale UniFi fabric index, Home Assistant's index), or refuse."""
    if table is None or not table.entries:
        raise refuse("table_unknown")
    indexes = [entry.index for entry in table.entries]
    if any(index is None for index in indexes) or len(set(indexes)) != len(indexes):
        raise refuse("table_unknown")
    if any(entry.vendor_id is None for entry in table.entries):
        raise refuse("table_unknown")
    own_index = table.own_index
    own = [e for e in table.entries if e.index == own_index]
    if (
        own_index is None
        or len(own) != 1
        or own[0].server_fabric_id is not True
        or own[0].vendor_id == UNIFI_VENDOR_ID
    ):
        raise refuse("own_unknown")
    unifi = [e for e in table.entries if e.vendor_id == UNIFI_VENDOR_ID]
    if not unifi:
        raise refuse("none")
    if len(unifi) > 1:
        raise refuse("several")
    target = unifi[0].index
    if target is None or target == own_index:
        # Unreachable after the checks above; kept as a last line of defence.
        raise refuse("own_unknown")
    return target, own_index


def verify_removed(after: FabricTable | None, own_index: int) -> RemovalResult:
    """Judge the table read after the command. Never assumes success."""
    if after is None:
        return RemovalResult.UNKNOWN
    if any(e.index is None or e.vendor_id is None for e in after.entries):
        return RemovalResult.UNKNOWN
    if any(e.vendor_id == UNIFI_VENDOR_ID for e in after.entries):
        return RemovalResult.NOT_REMOVED
    if not any(e.index == own_index for e in after.entries):
        # Home Assistant's own fabric is not there: not a state to call done.
        return RemovalResult.UNKNOWN
    return RemovalResult.REMOVED


RESULT_MESSAGES: dict[RemovalResult, str] = {
    RemovalResult.WOULD_REMOVE: (
        "Dry run: this device would have UniFi's stale fabric (vendor id "
        "5587) removed. Nothing was sent. This assumes your only UniFi console "
        "is the one in this entry: a fabric of a second console looks the same. "
        "Call again with dry_run false and confirm true to remove it."
    ),
    RemovalResult.REMOVED: (
        "UniFi's stale fabric was removed from the device; a fresh read of "
        "its fabric table confirms it. Run the report by hand to see the "
        "device as missing."
    ),
    RemovalResult.NOT_REMOVED: (
        "A fresh read of the device's fabric table still shows UniFi's "
        "fabric. It was not retried. Check the device's fabrics in Home "
        "Assistant (device menu, Manage fabrics)."
    ),
    RemovalResult.UNKNOWN: (
        "The device's fabric table could not be read after the command, so "
        "the result is unknown. It was not retried. Check the device's "
        "fabrics in Home Assistant (device menu, Manage fabrics)."
    ),
}


@dataclass(frozen=True, slots=True)
class FabricRemovalReport:
    """What one removal call returns. No fabric index, fabric id or node id."""

    name: str
    result: RemovalResult
    error_class: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the service response."""
        return {
            "name": self.name,
            "result": self.result.value,
            "dry_run": self.result is RemovalResult.WOULD_REMOVE,
            "error": self.error_class,
            "message": RESULT_MESSAGES[self.result],
        }
