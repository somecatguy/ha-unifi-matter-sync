"""Reconfigure with the extended PAN id and the debounce reset (#128)."""

# ruff: noqa: F811 (fixtures imported from the multi entry flow tests)

from __future__ import annotations

from unittest.mock import MagicMock

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_THREAD_EXT_PAN_ID,
    CONF_THREAD_NETWORK,
    THREAD_NETWORK_ALL,
)

from .conftest import CONTROLLER_ID
from .fakes import FakeUnifiClient
from .test_multi_entry_flow import (  # noqa: F401
    BARN,
    HOME,
    _existing,
    _reconfigure,
    fetch_fp,
    flow_unifi,
    setup_unifi,
)

# The fixture ids of ExampleThread and ExampleGuest.
HOME_ID = "fd00db8000000001"
BARN_ID = "fd00db8000000002"


def _spy(entry: MockConfigEntry) -> MagicMock:
    manager = MagicMock()
    entry.runtime_data = MagicMock(sync_manager=manager)
    return manager


async def test_name_only_entry_gets_the_id_and_streaks_clear(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    # An entry from before the id was stored has the name only.
    entry = _existing(hass, **{CONF_THREAD_NETWORK: HOME})
    flow_unifi.controller_id = CONTROLLER_ID
    manager = _spy(entry)
    result = await _reconfigure(hass, entry)
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_THREAD_EXT_PAN_ID] == HOME_ID
    manager.clear_streaks.assert_called_once()


async def test_unchanged_scope_keeps_streaks_and_stored_id(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    entry = _existing(
        hass, **{CONF_THREAD_NETWORK: HOME, CONF_THREAD_EXT_PAN_ID: HOME_ID}
    )
    flow_unifi.controller_id = CONTROLLER_ID
    manager = _spy(entry)
    # The list is empty (cannot confirm the id): the stored one is kept.
    flow_unifi.thread_networks = []
    result = await _reconfigure(hass, entry)
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_THREAD_EXT_PAN_ID] == HOME_ID
    manager.clear_streaks.assert_not_called()


async def test_changing_the_network_replaces_the_id_and_clears_streaks(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    entry = _existing(
        hass, **{CONF_THREAD_NETWORK: HOME, CONF_THREAD_EXT_PAN_ID: HOME_ID}
    )
    flow_unifi.controller_id = CONTROLLER_ID
    manager = _spy(entry)
    await _reconfigure(hass, entry, **{CONF_THREAD_NETWORK: BARN})
    assert entry.data[CONF_THREAD_NETWORK] == BARN
    assert entry.data[CONF_THREAD_EXT_PAN_ID] == BARN_ID
    manager.clear_streaks.assert_called_once()
    await _reconfigure(hass, entry, **{CONF_THREAD_NETWORK: THREAD_NETWORK_ALL})
    assert entry.data[CONF_THREAD_NETWORK] is None
    assert CONF_THREAD_EXT_PAN_ID not in entry.data


async def test_same_name_other_id_is_not_in_use(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    entry = _existing(hass)
    _existing(
        hass,
        unique_id="00000000-0000-4000-8000-0000000000bb",
        **{CONF_THREAD_NETWORK: HOME, CONF_THREAD_EXT_PAN_ID: BARN_ID},
    )
    flow_unifi.controller_id = CONTROLLER_ID
    result = await _reconfigure(hass, entry, **{CONF_THREAD_NETWORK: HOME})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_THREAD_EXT_PAN_ID] == HOME_ID
