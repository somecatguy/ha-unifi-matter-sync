"""Upgrade of an existing single entry install (issue 16). Fakes only.

The maintainer's live install has one entry from before issue 16 with a live
store. After the upgrade nothing may be lost or renamed: the unique id, the
entry data, the store, every entity id, the repair issue ids and the
notification ids stay the original ones. No migration runs.
"""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import patch

from homeassistant.components import persistent_notification as pn
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    DOMAIN,
    ISSUE_AUTO_SYNC_PAUSED,
    ISSUE_WRITE_UNSUPPORTED,
    NOTIFICATION_ID,
)
from custom_components.unifi_matter_sync.events import issue_id

from .conftest import CONTROLLER_ID, ENTRY_DATA
from .fakes import FAKE_FABRIC, FakeUnifiClient

UNIFI_FACTORY = "custom_components.unifi_matter_sync.async_create_unifi_client"
ADDED_AT = "2026-11-01T10:00:00+00:00"
OLD_STORE: dict[str, Any] = {
    "mappings": {"5": "1000005"},
    "fabric": FAKE_FABRIC,
    "other_fabrics": {
        "00000000000000BB": {"mappings": {"9": "1000009"}, "pending": {}, "added": {}}
    },
    "write_latch": {"reason": "http_403", "version": "11.0.104"},
    "auto_pause": {"reason": "failed", "code": "COMMISSIONING_REJECTED"},
    "pending": {},
    "added": {
        "4": {
            "added_at": ADDED_AT,
            "unifi_node_id": 2000004,
            "version": "11.0.104",
        }
    },
    "write_history": True,
    "last_missing": ["6"],
}
# Entity ids as an install from before issue 16 has them, one renamed by
# the user.
OLD_ENTITIES = {
    ("sensor", "missing_in_unifi"): "sensor.unifi_matter_sync_missing_in_unifi",
    ("sensor", "last_auto_sync"): "sensor.my_renamed_last_auto_sync",
    ("sensor", "thread_channel"): "sensor.thread_network_channel",
    ("button", "dry_run"): "button.unifi_matter_sync_run_report_dry_run",
    ("button", "doctor"): "button.unifi_matter_sync_run_setup_doctor",
}


async def test_old_single_entry_keeps_everything(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
) -> None:
    # Exactly the shape of an entry created before issue 16: no Thread
    # network scope, no entry label, the console id as unique id.
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="UniFi Matter Sync",
        unique_id=CONTROLLER_ID,
        data=dict(ENTRY_DATA),
        options={"write_history": True},
        version=1,
    )
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": copy.deepcopy(OLD_STORE),
    }
    registry = er.async_get(hass)
    for (domain, suffix), entity_id in OLD_ENTITIES.items():
        registry.async_get_or_create(
            domain,
            DOMAIN,
            f"{entry.entry_id}_{suffix}",
            config_entry=entry,
            suggested_object_id=entity_id.split(".", 1)[1],
        )
    old_data = dict(entry.data)

    with patch(UNIFI_FACTORY, return_value=fake_unifi):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        # Entry: same unique id, data, version; no label, no scope added.
        assert entry.unique_id == CONTROLLER_ID
        assert dict(entry.data) == old_data
        assert entry.version == 1
        assert entry.title == "UniFi Matter Sync"

        # Store: every record is still there, in memory and on disk.
        store = entry.runtime_data.store
        assert dict(store.mappings) == {"5": "1000005"}
        assert set(store.added) == {"4"}
        assert store.added["4"].unifi_node_id == 2000004
        assert store.write_latch == {"reason": "http_403", "version": "11.0.104"}
        assert store.auto_pause == {
            "reason": "failed",
            "code": "COMMISSIONING_REJECTED",
        }
        assert store.has_write_history
        assert store.last_missing == frozenset({"6"})
        assert store.other_fabric_count == 1
        assert hass_storage[key]["data"]["added"] == OLD_STORE["added"]

        # Entity ids: none changed, none was added twice.
        for (domain, suffix), entity_id in OLD_ENTITIES.items():
            assert (
                registry.async_get_entity_id(
                    domain, DOMAIN, f"{entry.entry_id}_{suffix}"
                )
                == entity_id
            )
        assert not any(
            e.entity_id.endswith("_2")
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        )
        # Devices keep their original translated names (no label).
        devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        assert {d.name for d in devices} <= {"UniFi Matter Sync", "Thread network"}

        # Repair issue ids: the original global ones, recreated from the store.
        issues = {i for d, i in ir.async_get(hass).issues if d == DOMAIN}
        assert {ISSUE_AUTO_SYNC_PAUSED, ISSUE_WRITE_UNSUPPORTED} <= issues
        assert not any(i.endswith(entry.entry_id) for i in issues)

        # A report: the original notification id and missing issue id.
        await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
        await hass.async_block_till_done()
        notes = pn._async_get_or_create_notifications(hass)
        assert NOTIFICATION_ID in notes
        assert notes[NOTIFICATION_ID]["title"] == "UniFi Matter Sync report"
        issues = {i for d, i in ir.async_get(hass).issues if d == DOMAIN}
        assert issue_id("6") in issues
        assert issue_id("6") == "missing_device_" + issue_id("6")[-12:]
        # Every Matter Thread node is compared, as before (no scope).
        report = entry.runtime_data.coordinator.data
        assert report.out_of_scope == 0
        assert report.missing_count == 1

        # And a reload changes nothing either.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert dict(entry.data) == old_data
        # The report may learn name matches; the old mapping is still there.
        assert entry.runtime_data.store.mappings["5"] == "1000005"
        assert set(entry.runtime_data.store.added) == {"4"}
