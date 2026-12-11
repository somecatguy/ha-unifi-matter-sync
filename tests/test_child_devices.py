"""Issue 159: Matter child devices (Home Assistant 2026.12 and later).

HA 2026.12 splits some nodes into child devices, for example one per socket
of a power strip. A child resolves to its node for the per node actions,
names and the node to device mapping stay on the node device, and bridged
devices stay refused. The real 2026.12 registry is not in this harness: the
child entries are fakes shaped like ChildDeviceEntry (see conftest).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import DOMAIN

from .conftest import FakeChildDevice, add_child, child_identifier
from .fakes import FAKE_FABRIC, FakeMatterClient

OTHER_FABRIC = "00000000000000BB"
HALL = 1  # fixture node "Hall lamp"
DESK = 2  # fixture node "Desk lamp"
BRIDGE = 10  # fixture bridge node


def _fabric_known(client: FakeMatterClient) -> None:
    client.server_info = SimpleNamespace(  # type: ignore[attr-defined]
        compressed_fabric_id=int(FAKE_FABRIC, 16)
    )


def _refused(hass: HomeAssistant, device_id: str) -> None:
    with pytest.raises(ServiceValidationError) as err:
        matter_source.node_id_for_device(hass, device_id)
    assert err.value.translation_key == "device_not_matter"
    assert not matter_source.is_child_device(hass, device_id)


async def test_child_resolves_to_its_node(
    hass: HomeAssistant,
    ha_nodes: dict[int, str],
    fake_children: dict[str, FakeChildDevice],
    fake_matter_client: FakeMatterClient,
) -> None:
    child = add_child(fake_children, ha_nodes[HALL], HALL, 2)
    # Fabric taken from the registry, then from server_info: same answer.
    assert matter_source.node_id_for_device(hass, child) == HALL
    _fabric_known(fake_matter_client)
    assert matter_source.node_id_for_device(hass, child) == HALL
    assert matter_source.is_child_device(hass, child)
    # The node device itself is unchanged and is not a child.
    assert matter_source.node_id_for_device(hass, ha_nodes[HALL]) == HALL
    assert not matter_source.is_child_device(hass, ha_nodes[HALL])
    assert not matter_source.is_child_device(hass, "no-such-device")


async def test_child_without_matter_keeps_resolving(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_children: dict[str, FakeChildDevice],
) -> None:
    # Matter unavailable: the fabric is unknown, as for a node device.
    child = add_child(fake_children, ha_nodes[HALL], HALL)
    matter_entry.runtime_data = SimpleNamespace(adapter=None)
    assert matter_source.node_id_for_device(hass, child) == HALL


@pytest.mark.parametrize(
    "case",
    [
        "no_parent",
        "parent_missing",
        "parent_is_other_node",
        "parent_is_itself",
        "parent_is_child",
        "parent_of_other_fabric",
        "child_of_other_fabric",
        "bridged_device",
        "child_shaped_bridged_device",
        "foreign_domain",
        "bad_endpoint",
    ],
)
async def test_unsafe_children_and_bridged_devices_are_refused(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_children: dict[str, FakeChildDevice],
    fake_matter_client: FakeMatterClient,
    case: str,
) -> None:
    _fabric_known(fake_matter_client)
    registry = dr.async_get(hass)
    parent: str | None = ha_nodes[HALL]
    identifier: tuple[str, str] | None = None
    if case == "no_parent":
        # The shape of every device before 2026.12: no parent_device_id.
        parent = None
    elif case == "parent_missing":
        parent = "no-such-device"
    elif case == "parent_is_other_node":
        parent = ha_nodes[DESK]
    elif case == "parent_is_child":
        parent = add_child(fake_children, ha_nodes[HALL], HALL, 3)
    elif case == "parent_of_other_fabric":
        parent = registry.async_get_or_create(
            config_entry_id=matter_entry.entry_id,
            identifiers={
                ("matter", f"deviceid_{OTHER_FABRIC}-{HALL:016X}-MatterNodeDevice")
            },
        ).id
        identifier = child_identifier(HALL, fabric=OTHER_FABRIC)
    elif case == "child_of_other_fabric":
        identifier = child_identifier(HALL, fabric=OTHER_FABRIC)
    elif case == "bridged_device":
        # How HA names a bridged endpoint device: "-<endpoint>", no
        # MatterNodeDevice. Acting on it would act on the whole bridge node.
        identifier = ("matter", f"deviceid_{FAKE_FABRIC}-{BRIDGE:016X}-3")
        parent = ha_nodes[BRIDGE]
    elif case == "child_shaped_bridged_device":
        identifier = ("matter", f"deviceid_{FAKE_FABRIC}-{BRIDGE:016X}-3-4")
        parent = ha_nodes[BRIDGE]
    elif case == "foreign_domain":
        identifier = ("other", child_identifier(HALL)[1])
    elif case == "bad_endpoint":
        identifier = (
            "matter",
            f"deviceid_{FAKE_FABRIC}-{HALL:016X}-MatterNodeDevice-x",
        )
    child = add_child(fake_children, parent, HALL, identifier=identifier)
    if case == "parent_is_itself":
        fake_children[child] = FakeChildDevice(
            id=child,
            identifiers=fake_children[child].identifiers,
            parent_device_id=child,
        )
    _refused(hass, child)


async def test_bridged_device_in_the_registry_is_refused(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    """A real registry entry of a bridged device, with via_device to the bridge."""
    bridged = dr.async_get(hass).async_get_or_create(
        config_entry_id=matter_entry.entry_id,
        identifiers={("matter", f"deviceid_{FAKE_FABRIC}-{BRIDGE:016X}-3")},
        via_device_id=ha_nodes[BRIDGE],
        name="Bridged lamp",
    )
    _refused(hass, bridged.id)


async def test_names_and_mapping_stay_on_the_node_device(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_children: dict[str, FakeChildDevice],
) -> None:
    add_child(fake_children, ha_nodes[HALL], HALL, 1, name="Socket 1")
    add_child(fake_children, ha_nodes[HALL], HALL, 2, name="Socket 2")
    # Even a child shaped identifier in DeviceRegistry.devices (never so on
    # 2026.12) is no second claimant: the node keeps its device.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=matter_entry.entry_id,
        identifiers={child_identifier(HALL, 5)},
        name="Socket 5",
    )
    nodes = {n.node_id: n for n in await matter_source.async_get_nodes(hass)}
    assert nodes[HALL].name == "Hall lamp"
    assert nodes[HALL].ha_device_id == ha_nodes[HALL]
    assert nodes[HALL].added_at is not None
    names = {n.name for n in nodes.values()}
    assert not names & {"Socket 1", "Socket 2", "Socket 5"}


# ------------------------------------------------------------ services


async def test_share_code_for_a_child_opens_the_nodes_window(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_children: dict[str, FakeChildDevice],
    fake_matter_client: FakeMatterClient,
) -> None:
    child = add_child(fake_children, ha_nodes[HALL], HALL)
    response = await hass.services.async_call(
        DOMAIN,
        "generate_share_code",
        {"device_id": child, "confirm": True},
        blocking=True,
        return_response=True,
    )
    assert response is not None and response["manual_code"]
    assert fake_matter_client.open_call_args == [((HALL,), {})]


async def test_report_for_a_child_reports_its_node(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_children: dict[str, FakeChildDevice],
) -> None:
    child = add_child(fake_children, ha_nodes[HALL], HALL, name="Socket 1")
    response: Any = await hass.services.async_call(
        DOMAIN, "sync", {"device_id": child}, blocking=True, return_response=True
    )
    assert [d["name"] for d in response["devices"]] == ["Hall lamp"]


async def test_guide_for_a_child_names_its_node(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_children: dict[str, FakeChildDevice],
    fake_matter_client: FakeMatterClient,
) -> None:
    remote = 7  # sleepy fixture node "Remote"
    child = add_child(fake_children, ha_nodes[remote], remote, name="Button 1")
    response: Any = await hass.services.async_call(
        DOMAIN,
        "guide_sleepy_device",
        {"device_id": child},
        blocking=True,
        return_response=True,
    )
    assert response["device"] == "Remote"
    assert "Button 1" not in repr(response)
    assert fake_matter_client.open_calls == []


async def test_bridged_device_is_still_refused_by_the_services(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    matter_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    bridged = dr.async_get(hass).async_get_or_create(
        config_entry_id=matter_entry.entry_id,
        identifiers={("matter", f"deviceid_{FAKE_FABRIC}-{BRIDGE:016X}-3")},
        name="Bridged lamp",
    )
    for service, data in (
        ("generate_share_code", {"device_id": bridged.id, "confirm": True}),
        ("sync", {"device_id": bridged.id}),
        ("guide_sleepy_device", {"device_id": bridged.id}),
    ):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN, service, data, blocking=True, return_response=True
            )
        assert err.value.translation_key == "device_not_matter", service
    assert fake_matter_client.open_calls == []
