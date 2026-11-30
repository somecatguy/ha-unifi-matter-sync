"""#58: stored state is scoped to Home Assistant's Matter fabric.

Synthetic fabric ids only. Matter source part: which fabric Home Assistant
uses, and that registry entries of another fabric never mix into a node.
"""

from __future__ import annotations

from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source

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
