"""#58: stored state is scoped to Home Assistant's Matter fabric.

Synthetic fabric ids only. Which fabric Home Assistant uses, that registry
entries of another fabric never mix into a node, and that the store keeps
and scopes its records (including the migration of an unscoped store).
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_WRITE_UNSUPPORTED,
    LATCH_FABRIC_CHANGED,
    OPT_WRITE_HISTORY,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.models import (
    ApplyOutcome,
    MatchState,
    MatchStrength,
)
from custom_components.unifi_matter_sync.store import MappingStore, PendingAttempt
from custom_components.unifi_matter_sync.sync import FABRIC_UNKNOWN_BLOCK, SyncManager
from custom_components.unifi_matter_sync.unifi.api import (
    AddResult,
    AddStatus,
    MatterNode,
)

from .conftest import add_ha_nodes
from .fakes import FAKE_FABRIC, OUR_CODE_TAG, FakeMatterClient, FakeUnifiClient

OLD_FABRIC = "00000000000000BB"
SERVER_FABRIC_INT = 0x00000000000000CC
SERVER_FABRIC = "00000000000000CC"


def _register(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fabric: str,
    node_id: int,
    name: str,
) -> str:
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=matter_entry.entry_id,
        identifiers={("matter", f"deviceid_{fabric}-{node_id:016X}-MatterNodeDevice")},
        name=name,
        manufacturer=f"{name} vendor",
        model=f"{name} model",
    )
    return device.id


async def test_fabric_from_server_info(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    add_ha_nodes(hass, matter_entry, fake_matter_client, [{"node_id": 5}])
    fake_matter_client.server_info = SimpleNamespace(  # type: ignore[attr-defined]
        compressed_fabric_id=SERVER_FABRIC_INT
    )
    # server_info wins over the registry (that is what HA formats itself).
    assert matter_source.current_fabric(hass) == SERVER_FABRIC


@pytest.mark.parametrize("value", [None, True, 0, -1, 2**64, "CC", 1.5])
async def test_unusable_server_info_falls_back_to_registry(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    value: object,
) -> None:
    add_ha_nodes(hass, matter_entry, fake_matter_client, [{"node_id": 5}])
    fake_matter_client.server_info = SimpleNamespace(  # type: ignore[attr-defined]
        compressed_fabric_id=value
    )
    assert matter_source.current_fabric(hass) == FAKE_FABRIC


async def test_hostile_server_info_is_unknown_not_an_error(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    class Hostile:
        @property
        def compressed_fabric_id(self) -> int:
            raise RuntimeError("synthetic")

    fake_matter_client.server_info = Hostile()  # type: ignore[attr-defined]
    # No registry entries either: unknown.
    assert matter_source.current_fabric(hass) is None


async def test_registry_fallback_needs_one_fabric(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    add_ha_nodes(hass, matter_entry, fake_matter_client, [{"node_id": 5}])
    assert matter_source.current_fabric(hass) == FAKE_FABRIC
    # An old fabric's device with the same node id: the registry cannot tell.
    _register(hass, matter_entry, OLD_FABRIC, 5, "Old plug")
    assert matter_source.current_fabric(hass) is None
    # Registry entries of nodes the server no longer has do not count.
    fake_matter_client.nodes.clear()
    assert matter_source.current_fabric(hass) is None


async def test_get_nodes_error_is_unknown(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.get_nodes_exc = RuntimeError("synthetic")
    assert matter_source.current_fabric(hass) is None


async def test_names_never_mix_between_fabrics(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    # New fabric: node 5 is "New plug". The registry still has the old
    # fabric's node 5 ("Old plug"), registered later so it would win a
    # last-one-wins lookup.
    ids = add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [{"node_id": 5, "name": "New plug", "vendor": "New", "model": "N1"}],
    )
    _register(hass, matter_entry, OLD_FABRIC, 5, "Old plug")

    # Fabric known from server_info: only the current fabric's device counts.
    fake_matter_client.server_info = SimpleNamespace(  # type: ignore[attr-defined]
        compressed_fabric_id=int(FAKE_FABRIC, 16)
    )
    (node,) = await matter_source.async_get_nodes(hass)
    assert (node.name, node.vendor, node.model) == ("New plug", "New", "N1")
    assert node.ha_device_id == ids[5]
    created = dr.async_get(hass).async_get(ids[5])
    assert created is not None and node.added_at == created.created_at

    # Fabric unknown: the conflicting node id maps to no registry device at
    # all, so neither name nor created_at is borrowed from the other fabric.
    del fake_matter_client.server_info  # type: ignore[attr-defined]
    (node,) = await matter_source.async_get_nodes(hass)
    # Name and vendor come from the node's own data, never "Old plug".
    assert (node.name, node.vendor) == ("N1", "New")
    assert node.ha_device_id is None
    assert node.added_at is None


async def test_target_of_another_fabric_is_refused(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    ids = add_ha_nodes(hass, matter_entry, fake_matter_client, [{"node_id": 5}])
    old = _register(hass, matter_entry, OLD_FABRIC, 7, "Old plug")
    assert matter_source.node_id_for_device(hass, ids[5]) == 5
    with pytest.raises(ServiceValidationError):
        matter_source.node_id_for_device(hass, old)


async def test_target_without_matter_keeps_old_behaviour(
    hass: HomeAssistant, matter_entry: MockConfigEntry
) -> None:
    # Matter unavailable: the fabric is unknown and the id is parsed as before.
    device = _register(hass, matter_entry, OLD_FABRIC, 7, "Plug")
    matter_entry.runtime_data = SimpleNamespace(adapter=None)
    assert matter_source.node_id_for_device(hass, device) == 7


# ------------------------------------------------------------------ store

STORE_KEY = f"{DOMAIN}.entry-1"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
NEW_FABRIC = "00000000000000DD"


def _legacy_store(hass_storage: dict[str, Any]) -> None:
    """A store as v0.7.x wrote it: no fabric, records keyed by node id."""
    hass_storage[STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": STORE_KEY,
        "data": {
            "mappings": {"5": "1000005"},
            "write_latch": None,
            "auto_pause": None,
            "pending": {
                "7": {
                    "since": NOW.isoformat(),
                    "unifi_node_id": None,
                    "unresolved": True,
                    "window_seconds": 300,
                    "stage": "post_started",
                }
            },
            "added": {
                "5": {
                    "added_at": NOW.isoformat(),
                    "unifi_node_id": 1000105,
                    "version": "11.0.104",
                }
            },
            "write_history": True,
            "last_missing": ["7"],
        },
    }


async def _loaded(hass: HomeAssistant) -> MappingStore:
    store = MappingStore(hass, "entry-1")
    await store.async_load()
    return store


async def test_legacy_store_keeps_every_record_while_fabric_unknown(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    _legacy_store(hass_storage)
    store = await _loaded(hass)
    assert store.fabric is None
    assert await store.async_bind_fabric(None) is False
    # Behaves as before: the records apply.
    assert store.scoped_to(FAKE_FABRIC) is True
    assert store.mappings == {"5": "1000005"}
    assert set(store.added) == {"5"}
    assert set(store.pending) == {"7"}
    assert store.last_missing == frozenset({"7"})


async def test_migration_binds_legacy_records_to_the_current_fabric(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    _legacy_store(hass_storage)
    store = await _loaded(hass)
    assert await store.async_bind_fabric(FAKE_FABRIC) is False
    assert store.fabric == FAKE_FABRIC
    await hass.async_block_till_done()

    reloaded = await _loaded(hass)
    assert reloaded.fabric == FAKE_FABRIC
    # Every record survives the migration, unchanged.
    assert reloaded.mappings == {"5": "1000005"}
    assert reloaded.added["5"].unifi_node_id == 1000105
    assert reloaded.pending["7"] == PendingAttempt(NOW, None, True, 300)
    assert reloaded.last_missing == frozenset({"7"})
    assert reloaded.has_write_history is True
    # The top level keeps the earlier format (readable by v0.7.x).
    data = hass_storage[STORE_KEY]["data"]
    assert data["mappings"] == {"5": "1000005"}
    assert set(data["added"]) == {"5"}
    assert set(data["pending"]) == {"7"}


async def test_old_fabric_records_never_apply_to_a_new_fabric(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    _legacy_store(hass_storage)
    store = await _loaded(hass)
    await store.async_bind_fabric(FAKE_FABRIC)
    # The Matter server was reset: new fabric, node ids start again.
    assert await store.async_bind_fabric(NEW_FABRIC) is True
    assert store.scoped_to(NEW_FABRIC) is True
    assert store.scoped_to(FAKE_FABRIC) is False
    assert store.mappings == {}
    assert store.added == {}
    assert store.pending == {}
    assert store.last_missing == frozenset()
    assert store.other_fabric_count == 1
    # Kept and still claimed: reconcile never adopts the old node.
    assert store.claimed_unifi_node_ids == frozenset({1000105})
    await hass.async_block_till_done()

    reloaded = await _loaded(hass)
    assert reloaded.fabric == NEW_FABRIC
    assert reloaded.added == {}
    assert reloaded.mappings == {}
    assert reloaded.claimed_unifi_node_ids == frozenset({1000105})
    # Same fabric again: no change.
    assert await reloaded.async_bind_fabric(NEW_FABRIC) is False

    # Back to the old fabric (a restored Matter server): its records return
    # and the new fabric's records are kept in turn.
    await reloaded.async_record_added("3", NOW, 1000103, "11.0.104", None)
    assert await reloaded.async_bind_fabric(FAKE_FABRIC) is True
    assert reloaded.mappings == {"5": "1000005"}
    assert set(reloaded.added) == {"5"}
    assert set(reloaded.pending) == {"7"}
    assert reloaded.claimed_unifi_node_ids == frozenset({1000103, 1000105})


async def test_fabric_change_without_records_keeps_nothing(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    store = await _loaded(hass)
    await store.async_bind_fabric(FAKE_FABRIC)
    assert await store.async_bind_fabric(NEW_FABRIC) is True
    assert store.other_fabric_count == 0


async def test_malformed_other_fabrics_are_ignored(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    _legacy_store(hass_storage)
    data = hass_storage[STORE_KEY]["data"]
    data["fabric"] = FAKE_FABRIC
    data["other_fabrics"] = {
        "bad": "x",
        OLD_FABRIC: {"mappings": {}, "pending": {}, "added": {}},
        NEW_FABRIC: {"mappings": {"1": "c1"}, "pending": [], "added": None},
    }
    store = await _loaded(hass)
    assert store.other_fabric_count == 1
    assert await store.async_bind_fabric(NEW_FABRIC) is True
    assert store.mappings == {"1": "c1"}


# ------------------------------------------------------------ sync manager

GLOBE = 6


def _server_fabric(client: FakeMatterClient, fabric: str) -> None:
    client.server_info = SimpleNamespace(  # type: ignore[attr-defined]
        compressed_fabric_id=int(fabric, 16)
    )


async def _api(hass: HomeAssistant, entry: MockConfigEntry) -> SyncManager:
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    manager: SyncManager = entry.runtime_data.sync_manager
    return manager


def _globe(report: Any) -> Any:
    return next(r for r in report.results if r.node.node_id == GLOBE)


async def test_records_of_an_old_fabric_never_apply_and_the_change_latches(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    manager = await _api(hass, setup_integration)
    store: MappingStore = setup_integration.runtime_data.store
    _server_fabric(fake_matter_client, FAKE_FABRIC)
    await manager.async_plan()
    assert store.fabric == FAKE_FABRIC
    # Old fabric: Globe (node 6) was added and mapped to a UniFi client.
    await store.async_record_added("6", NOW, 1000105, "11.0.104", "1000005")
    report = await manager.async_plan()
    assert _globe(report).state is MatchState.MATCHED
    assert _globe(report).strength is MatchStrength.STORED

    # Matter server reset: new fabric, a new device got node id 6.
    _server_fabric(fake_matter_client, NEW_FABRIC)
    applied = await manager.async_apply(None, confirm=True)
    # The change latched write mode in the same run: nothing was opened.
    assert store.write_latch is not None
    assert store.write_latch["reason"] == LATCH_FABRIC_CHANGED
    assert applied.report.blocked_reason is not None
    assert "add" not in fake_unifi.calls
    assert fake_matter_client.open_calls == []
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED)
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["reason"] == LATCH_FABRIC_CHANGED

    # The old record and mapping no longer attach to the new node 6.
    report = await manager.async_plan()
    assert _globe(report).strength is not MatchStrength.STORED
    assert "6" not in store.added
    # Kept, not lost.
    assert store.other_fabric_count == 1
    assert 1000105 in store.claimed_unifi_node_ids


async def test_reconcile_never_adopts_a_node_an_old_fabric_record_claims(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    manager = await _api(hass, setup_integration)
    store: MappingStore = setup_integration.runtime_data.store
    # Old fabric: an add record for UniFi node 1000150.
    _server_fabric(fake_matter_client, OLD_FABRIC)
    await manager.async_plan()
    await store.async_record_added("3", NOW, 1000150, "11.0.104", None)
    # New fabric (reviewed: latch cleared), then an add whose outcome is lost.
    _server_fabric(fake_matter_client, FAKE_FABRIC)
    await manager.async_plan()
    assert await store.async_clear_write_latch() is True
    fake_unifi.add_outcomes = [
        AddResult(success=False, node_id=None, status=AddStatus.TIMEOUT)
    ]
    await manager.async_apply(None, confirm=True)
    pending = store.pending["6"]
    since_ms = int(pending.since.timestamp() * 1000)
    # The only node created during the attempt, with our code suffix, is
    # the one the old fabric's record claims: it is never adopted.
    fake_unifi.matter_nodes = [
        MatterNode(
            1000150,
            "1000150",
            "COMMISSIONED",
            None,
            since_ms + 1000,
            None,
            setup_code_tag=OUR_CODE_TAG,
        )
    ]
    result = await manager.async_apply(None, confirm=True)
    (globe,) = [d for d in result.devices if d.node.node_id == GLOBE]
    assert globe.outcome is ApplyOutcome.PENDING_RETRY
    assert "6" not in store.added
    assert len(fake_matter_client.open_calls) == 1


async def test_report_only_fabric_change_does_not_latch(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    manager: SyncManager = setup_integration.runtime_data.sync_manager
    store: MappingStore = setup_integration.runtime_data.store
    await manager.async_plan()
    assert store.fabric == FAKE_FABRIC
    _server_fabric(fake_matter_client, NEW_FABRIC)
    await manager.async_plan()
    assert store.fabric == NEW_FABRIC
    assert store.write_latch is None


async def test_unknown_fabric_blocks_writes_and_learns_nothing(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    matter_entry: MockConfigEntry,
) -> None:
    manager = await _api(hass, setup_integration)
    store: MappingStore = setup_integration.runtime_data.store
    # A device of another fabric with the same node id: the registry cannot
    # tell which fabric is current, and server_info has no value.
    _register(hass, matter_entry, OLD_FABRIC, GLOBE, "Old globe")
    report = await manager.async_plan()
    assert report.blocked_reason is None
    assert report.missing_count >= 1
    # Nothing is stored while the fabric is unknown (no learned mapping).
    assert store.mappings == {}
    assert store.fabric is None
    applied = await manager.async_apply(None, confirm=True)
    assert applied.report.blocked_reason == FABRIC_UNKNOWN_BLOCK
    assert "add" not in fake_unifi.calls
    assert fake_matter_client.open_calls == []

    # Known again: the same run adds as before, and learns.
    _server_fabric(fake_matter_client, FAKE_FABRIC)
    await manager.async_apply(None, confirm=True)
    assert fake_unifi.add_names == ["Globe lamp"]
    assert store.mappings


async def test_unknown_fabric_skips_reconcile(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    matter_entry: MockConfigEntry,
) -> None:
    manager = await _api(hass, setup_integration)
    store: MappingStore = setup_integration.runtime_data.store
    await store.async_set_pending(
        "7", PendingAttempt(dt_util.utcnow(), None, unresolved=True)
    )
    _register(hass, matter_entry, OLD_FABRIC, GLOBE, "Old globe")
    calls = len(fake_unifi.calls)
    await manager.async_apply(None, confirm=True)
    # The plan reads the node list once; reconcile (a second read) is skipped.
    assert fake_unifi.calls[calls:].count("nodes") == 1
    assert set(store.pending) == {"7"}


async def test_legacy_store_records_still_apply_after_upgrade(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    ha_nodes: dict[int, str],
) -> None:
    # v0.7.x store: Globe (node 6) was added by this integration.
    key = f"{DOMAIN}.{config_entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {
            "mappings": {},
            "pending": {},
            "added": {
                "6": {
                    "added_at": NOW.isoformat(),
                    "unifi_node_id": 1000105,
                    "version": "11.0.104",
                }
            },
            "write_history": True,
        },
    }
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_WRITE_HISTORY: True},
    )
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    manager: SyncManager = config_entry.runtime_data.sync_manager
    applied = await manager.async_apply(None, confirm=True)
    (globe,) = [d for d in applied.devices if d.node.node_id == GLOBE]
    assert globe.outcome is ApplyOutcome.ALREADY_ADDED
    assert "add" not in fake_unifi.calls
    store: MappingStore = config_entry.runtime_data.store
    assert store.fabric == FAKE_FABRIC
    assert store.write_latch is None


async def test_health_match_ignores_records_of_another_fabric(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    manager: SyncManager = setup_integration.runtime_data.sync_manager
    store: MappingStore = setup_integration.runtime_data.store
    _server_fabric(fake_matter_client, FAKE_FABRIC)
    await manager.async_plan()
    await store.async_update({"6": "1000005"})
    outcome = await manager.async_match_for_health(fake_unifi.clients)
    assert _globe(outcome).strength is MatchStrength.STORED
    # Changed before any report noticed it: health no longer uses them.
    _server_fabric(fake_matter_client, NEW_FABRIC)
    outcome = await manager.async_match_for_health(fake_unifi.clients)
    assert _globe(outcome).strength is not MatchStrength.STORED
    assert store.fabric == FAKE_FABRIC  # health stores nothing
