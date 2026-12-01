"""#40: options Settings step without Matter, pause handling, not loaded entry."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_AUTO_SYNC_PAUSED,
    OPT_AUTO_SYNC,
    OPT_CLEAR_ADD_RECORDS,
    OPT_CLEAR_PENDING,
    OPT_HEALTH_INTERVAL,
    OPT_IGNORED_DEVICES,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from custom_components.unifi_matter_sync.issues import async_create_auto_paused_issue
from custom_components.unifi_matter_sync.store import PendingAttempt
from custom_components.unifi_matter_sync.unifi.api import UnifiConnectionError

from .fakes import FakeMatterClient, FakeUnifiClient, flat_schema

UNIFI_FACTORY = "custom_components.unifi_matter_sync.async_create_unifi_client"


async def _open_settings(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    return result  # type: ignore[no-any-return]


def _keys(result: dict[str, Any]) -> set[str]:
    return {str(k) for k in flat_schema(result["data_schema"])}


def _select_options(result: dict[str, Any], key: str) -> list[dict[str, str]]:
    field = next(k for k in flat_schema(result["data_schema"]) if str(k) == key)
    selector = flat_schema(result["data_schema"])[field]
    return list(selector.config["options"])


# ------------------------------------------------- Matter not available


async def test_settings_without_matter_shows_the_form_and_saves(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration,
        options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_IGNORED_DEVICES: ["6"]},
    )
    await hass.async_block_till_done()
    await setup_integration.runtime_data.store.async_set_pending(
        "3", PendingAttempt(since=dt_util.utcnow())
    )
    fake_matter_client.get_nodes_exc = RuntimeError("down")
    result = await _open_settings(hass, setup_integration)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "settings"
    # A note in the description, not a form error (nothing was submitted).
    assert not result["errors"]
    assert result["description_placeholders"]["notice"].startswith(
        "The Matter device list is not available"
    )
    # Stored keys are still shown, by node number.
    assert _select_options(result, OPT_IGNORED_DEVICES) == [
        {"value": "6", "label": "node 6"}
    ]
    assert _select_options(result, OPT_CLEAR_PENDING) == [
        {"value": "3", "label": "node 3"}
    ]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY, OPT_IGNORED_DEVICES: ["6"]},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert setup_integration.options[CONF_WRITE_MODE] == WRITE_MODE_REPORT_ONLY
    assert setup_integration.options[OPT_IGNORED_DEVICES] == ["6"]
    assert setup_integration.runtime_data.sync_manager.write_enabled is False


async def test_settings_with_matter_has_no_form_error(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    result = await _open_settings(hass, setup_integration)
    assert result["errors"] == {}
    labels = [o["label"] for o in _select_options(result, OPT_IGNORED_DEVICES)]
    assert any("Hall lamp" in label for label in labels)


# ------------------------------------------------------------ pause


async def _pause(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.config_entries.async_update_entry(
        entry, options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True}
    )
    await hass.async_block_till_done()
    await entry.runtime_data.store.async_pause_auto("timeout", None)
    async_create_auto_paused_issue(hass, "timeout", None)


def _pause_issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED)


async def test_unrelated_save_while_paused_keeps_pause_and_issue(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _pause(hass, setup_integration)
    result = await _open_settings(hass, setup_integration)
    default = next(
        k for k in flat_schema(result["data_schema"]) if k == OPT_AUTO_SYNC
    ).default()
    assert default is False
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_AUTO_SYNC: False,
            OPT_HEALTH_INTERVAL: 15,
        },
    )
    await hass.async_block_till_done()
    assert setup_integration.runtime_data.store.auto_pause == {
        "reason": "timeout",
        "code": None,
    }
    assert _pause_issue(hass) is not None
    assert setup_integration.options[OPT_HEALTH_INTERVAL] == 15


async def test_saving_auto_sync_on_while_paused_resumes(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _pause(hass, setup_integration)
    result = await _open_settings(hass, setup_integration)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True}
    )
    await hass.async_block_till_done()
    assert setup_integration.runtime_data.store.auto_pause is None
    assert _pause_issue(hass) is None
    assert setup_integration.options[OPT_AUTO_SYNC] is True


# ------------------------------------------------------- not loaded


@pytest.fixture
async def retry_entry(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
) -> MockConfigEntry:
    client = FakeUnifiClient()
    client.login_exc = UnifiConnectionError()
    config_entry.add_to_hass(hass)
    with patch(UNIFI_FACTORY, return_value=client):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    return config_entry


async def test_not_loaded_hides_the_clears_and_still_saves(
    hass: HomeAssistant, retry_entry: MockConfigEntry
) -> None:
    result = await _open_settings(hass, retry_entry)
    assert result["type"] is FlowResultType.FORM
    assert not result["errors"]
    assert result["description_placeholders"]["notice"].startswith(
        "The integration is not loaded"
    )
    keys = _keys(result)
    assert OPT_CLEAR_PENDING not in keys
    assert OPT_CLEAR_ADD_RECORDS not in keys
    assert CONF_WRITE_MODE in keys
    with patch(UNIFI_FACTORY, return_value=FakeUnifiClient()):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert retry_entry.options[CONF_WRITE_MODE] == WRITE_MODE_REPORT_ONLY


@pytest.mark.parametrize("key", [OPT_CLEAR_PENDING, OPT_CLEAR_ADD_RECORDS])
async def test_not_loaded_refuses_a_clear(
    hass: HomeAssistant, retry_entry: MockConfigEntry, key: str
) -> None:
    # A clear can not be dropped silently any more: the field is not there.
    result = await _open_settings(hass, retry_entry)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY, key: ["3"]}
        )


async def test_loaded_entry_offers_the_clears(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    keys = _keys(await _open_settings(hass, setup_integration))
    assert {OPT_CLEAR_PENDING, OPT_CLEAR_ADD_RECORDS} <= keys
