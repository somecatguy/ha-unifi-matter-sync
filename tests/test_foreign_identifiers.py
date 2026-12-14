"""Issue 175: other integrations register identifiers that are not two-part.

Some integrations put a 3-tuple in the device registry. Unpacking every
identifier into (domain, value) then raised ValueError and broke the
settings step and the Thread health poll. Foreign identifiers are skipped.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source

from .conftest import add_ha_nodes
from .fakes import FAKE_FABRIC, FakeMatterClient

NODE = 7
THREE_PART: Any = ("other_integration", "SYNTHETIC-ID-1", "Variant")


def _add_foreign_device(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    return (
        dr.async_get(hass)
        .async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={THREE_PART},
            name="Foreign device",
        )
        .id
    )


async def test_registry_identities_skip_three_part_identifiers(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    add_ha_nodes(hass, matter_entry, fake_matter_client, [{"node_id": NODE}])
    _add_foreign_device(hass, matter_entry)
    found = matter_source._registry_identities(hass)
    assert [(fabric, node) for fabric, node, _ in found] == [(FAKE_FABRIC, NODE)]


async def test_node_id_for_device_skips_three_part_identifiers(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    ids = add_ha_nodes(hass, matter_entry, fake_matter_client, [{"node_id": NODE}])
    foreign = _add_foreign_device(hass, matter_entry)
    # A foreign device is simply not a Matter node.
    with pytest.raises(ServiceValidationError):
        matter_source.node_id_for_device(hass, foreign)
    # A Matter device that also carries a 3-part identifier still resolves.
    registry = dr.async_get(hass)
    device = registry.async_get(ids[NODE])
    assert device is not None
    registry.async_update_device(
        ids[NODE], new_identifiers={*device.identifiers, (*THREE_PART[:2], "Other")}
    )
    assert matter_source.node_id_for_device(hass, ids[NODE]) == NODE


async def test_nodes_load_with_a_three_part_identifier_in_the_registry(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    add_ha_nodes(
        hass, matter_entry, fake_matter_client, [{"node_id": NODE, "name": "Lamp"}]
    )
    _add_foreign_device(hass, matter_entry)
    nodes = {n.node_id: n for n in await matter_source.async_get_nodes(hass)}
    assert nodes[NODE].ha_device_id


async def test_settings_step_opens_with_a_three_part_identifier(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    add_ha_nodes(hass, setup_integration, fake_matter_client, [{"node_id": NODE}])
    _add_foreign_device(hass, setup_integration)
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["step_id"] == "settings"
    assert not result.get("errors")
