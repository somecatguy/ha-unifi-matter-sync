# ruff: noqa: F811
"""Scope and service resolution fixes for the 1.1 review. Fakes only."""

from __future__ import annotations

from pathlib import Path

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import yaml

from custom_components.unifi_matter_sync.const import (
    CONF_THREAD_NETWORK,
    DOMAIN,
    ISSUE_THREAD_SCOPE,
    ISSUE_THREAD_SCOPE_RENAMED,
    OPT_IGNORED_DEVICES,
)
from custom_components.unifi_matter_sync.scope import other_entries, scope_view

from .fakes import FakeMatterClient, FakeUnifiClient, fixture_thread_networks
from .test_multi_entry import (  # noqa: F401
    _set_network,
    _sync,
    entry_b,
    scope_b,
    two_entries,
    unifi_b,
)

ROOT = Path(__file__).parents[1]


class _Loader(yaml.SafeLoader):
    """Safe loader that tolerates the blueprint !input tag."""


_Loader.add_constructor("!input", lambda loader, node: loader.construct_scalar(node))


def _issue_ids(hass: HomeAssistant) -> set[str]:
    return {i for d, i in ir.async_get(hass).issues if d == DOMAIN}


# ------------------------------------------------------------ #102 and #120


async def test_disabled_entry_does_not_count(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    ha_nodes: dict[int, str],
) -> None:
    entry_a, entry_b = two_entries
    assert scope_view(hass, entry_a).multi
    assert await hass.config_entries.async_set_disabled_by(
        entry_b.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert other_entries(hass, entry_a.entry_id) == []
    assert not scope_view(hass, entry_a).multi
    # No config_entry_id and no device: no longer ambiguous.
    assert "devices" in await _sync(hass)


async def test_failing_entry_still_counts_for_scope_but_not_resolution(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
) -> None:
    entry_a, entry_b = two_entries
    await hass.config_entries.async_unload(entry_b.entry_id)
    assert entry_b.state is ConfigEntryState.NOT_LOADED
    # Still counted for the scope (it may come back) ...
    assert scope_view(hass, entry_a).multi
    # ... but the one loaded entry serves a call without config_entry_id.
    assert "devices" in await _sync(hass)
    await hass.config_entries.async_unload(entry_a.entry_id)
    with pytest.raises(ServiceValidationError) as err:
        await _sync(hass)
    assert err.value.translation_key == "entry_ambiguous"


async def test_unscoped_entry_next_to_disabled_one_may_write(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
) -> None:
    entry_a, entry_b = two_entries
    hass.config_entries.async_update_entry(
        entry_a, data={**entry_a.data, CONF_THREAD_NETWORK: None}
    )
    assert scope_view(hass, entry_a).write_block() is not None
    await hass.config_entries.async_set_disabled_by(
        entry_b.entry_id, ConfigEntryDisabler.USER
    )
    assert scope_view(hass, entry_a).write_block() is None


# ------------------------------------------------------------ #106 and #116


async def test_share_code_works_when_owner_is_ambiguous(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    # Node 1 reports no Thread network name: no entry can be told to own it.
    _set_network(fake_matter_client, 1, None)
    response = await hass.services.async_call(
        DOMAIN,
        "generate_share_code",
        {"device_id": ha_nodes[1], "confirm": True},
        blocking=True,
        return_response=True,
    )
    assert response is not None and response["manual_code"]
    assert [c[0] for c in fake_matter_client.open_calls] == [1]


async def test_share_code_still_refuses_a_bad_entry_id(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "generate_share_code",
            {"device_id": ha_nodes[1], "confirm": True, "config_entry_id": "nope"},
            blocking=True,
            return_response=True,
        )
    assert err.value.translation_key == "entry_not_found"
    assert fake_matter_client.open_calls == []


# ------------------------------------------------------------------- #103


async def test_renamed_thread_network_raises_a_repair_issue(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    entry = setup_integration
    fake_unifi.thread_networks = fixture_thread_networks()
    listed = fake_unifi.thread_networks[0].name
    health = entry.runtime_data.health
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_THREAD_NETWORK: listed}
    )
    await health.async_refresh()
    assert ISSUE_THREAD_SCOPE_RENAMED not in _issue_ids(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_THREAD_NETWORK: "RenamedAway"}
    )
    await health.async_refresh()
    assert ISSUE_THREAD_SCOPE_RENAMED in _issue_ids(hass)
    assert ISSUE_THREAD_SCOPE not in _issue_ids(hass)
    # Reconfigured back: the issue clears at the next poll.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_THREAD_NETWORK: listed}
    )
    await health.async_refresh()
    assert ISSUE_THREAD_SCOPE_RENAMED not in _issue_ids(hass)


async def test_empty_network_list_does_not_raise_the_issue(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    entry = setup_integration
    fake_unifi.thread_networks = []
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_THREAD_NETWORK: "Anything"}
    )
    await entry.runtime_data.health.async_refresh()
    assert ISSUE_THREAD_SCOPE_RENAMED not in _issue_ids(hass)


# ------------------------------------------------------------------- #107


def test_missing_blueprint_has_an_entry_filter() -> None:
    path = ROOT / "blueprints/automation/unifi_matter_sync/missing_device.yaml"
    text = path.read_text()
    data = yaml.load(text, Loader=_Loader)
    entry_input = data["blueprint"]["input"]["config_entry"]
    assert entry_input["selector"] == {"config_entry": {"integration": DOMAIN}}
    assert "trigger.event.data.entry_id == config_entry" in text
    assert "config_entry_attr(trigger.event.data.entry_id, 'title')" in text


# ------------------------------------------------------------------- #112


async def test_options_nodes_are_limited_to_the_entry_scope(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    ha_nodes: dict[int, str],
) -> None:
    entry_a, entry_b = two_entries
    result = await hass.config_entries.options.async_init(entry_a.entry_id)
    flow = hass.config_entries.options._progress[result["flow_id"]]
    ids_a = {n.node_id for n in await flow._async_nodes()}
    assert 6 not in ids_a and 1 in ids_a
    # A node of the other network that is already stored stays selectable.
    nodes = await flow._async_nodes()
    assert nodes is not None
    key_6 = next(n.key for n in await _all_nodes(hass, flow) if n.node_id == 6)
    hass.config_entries.async_update_entry(
        entry_a, options={OPT_IGNORED_DEVICES: [key_6]}
    )
    assert 6 in {n.node_id for n in await flow._async_nodes()}
    result_b = await hass.config_entries.options.async_init(entry_b.entry_id)
    flow_b = hass.config_entries.options._progress[result_b["flow_id"]]
    assert {n.node_id for n in await flow_b._async_nodes()} == {6}


async def _all_nodes(hass: HomeAssistant, flow: object) -> list:  # type: ignore[type-arg]
    from custom_components.unifi_matter_sync import matter_source

    return list(await matter_source.async_get_nodes(hass))
