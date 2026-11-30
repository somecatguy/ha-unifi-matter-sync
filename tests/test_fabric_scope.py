"""#58: stored state is scoped to Home Assistant's Matter fabric.

Synthetic fabric ids only. Which fabric Home Assistant uses, that registry
entries of another fabric never mix into a node, and that the store keeps
and scopes its records (including the migration of an unscoped store).
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import DOMAIN
from custom_components.unifi_matter_sync.store import MappingStore, PendingAttempt

from .conftest import add_ha_nodes
from .fakes import FAKE_FABRIC, FakeMatterClient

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
