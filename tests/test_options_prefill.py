"""The options form shows the saved settings (sections, suggested values)."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv
import probatio
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    OPT_ALLOW_FABRIC_REMOVAL,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    OPT_AUTO_SYNC_INTERVAL,
    OPT_FABRIC_ALERTS,
    OPT_HEALTH_INTERVAL,
    OPT_HEALTH_POLLING,
    OPT_HEALTH_READ_NODES,
    OPT_IGNORED_DEVICES,
    OPT_LINK_ALERTS,
    OPT_NAME_SYNC,
    OPT_NOTIFY_SERVICE,
    OPT_ONLY_UNIFI_CONSOLE,
    OPT_PARENT_FLAP_CHANGES,
    OPT_PARENT_FLAP_WINDOW_MINUTES,
    OPT_READD_DISAPPEARED,
    OPT_SLEEPY_MODELS,
    OPT_WEAK_SIGNAL_DBM,
    OPT_WEAK_SIGNAL_POLLS,
    WRITE_MODE_API,
)

# Deliberately not the defaults, so a form that shows defaults fails.
SAVED: dict[str, Any] = {
    CONF_WRITE_MODE: WRITE_MODE_API,
    OPT_AUTO_SYNC: True,
    OPT_AUTO_SYNC_INTERVAL: "360",
    OPT_NOTIFY_SERVICE: "notify.mobile_app_phone",
    OPT_HEALTH_POLLING: False,
    OPT_HEALTH_INTERVAL: 17,
    OPT_HEALTH_READ_NODES: True,
    OPT_FABRIC_ALERTS: True,
    OPT_LINK_ALERTS: True,
    OPT_WEAK_SIGNAL_DBM: -85,
    OPT_WEAK_SIGNAL_POLLS: 4,
    OPT_PARENT_FLAP_CHANGES: 5,
    OPT_PARENT_FLAP_WINDOW_MINUTES: 30,
    OPT_IGNORED_DEVICES: ["6"],
    OPT_SLEEPY_MODELS: ["My Sleepy Sensor"],
    OPT_ALLOW_UNTESTED_VERSION: True,
    OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
    OPT_NAME_SYNC: True,
    OPT_READD_DISAPPEARED: True,
    OPT_ALLOW_FABRIC_REMOVAL: True,
    OPT_ONLY_UNIFI_CONSOLE: True,
}
SECTION_OF = {
    CONF_WRITE_MODE: "sync",
    OPT_AUTO_SYNC: "sync",
    OPT_AUTO_SYNC_INTERVAL: "sync",
    OPT_NOTIFY_SERVICE: "sync",
    OPT_HEALTH_POLLING: "health",
    OPT_HEALTH_INTERVAL: "health",
    OPT_HEALTH_READ_NODES: "health",
    OPT_FABRIC_ALERTS: "health",
    OPT_LINK_ALERTS: "health",
    OPT_WEAK_SIGNAL_DBM: "health",
    OPT_WEAK_SIGNAL_POLLS: "health",
    OPT_PARENT_FLAP_CHANGES: "health",
    OPT_PARENT_FLAP_WINDOW_MINUTES: "health",
    OPT_IGNORED_DEVICES: "devices",
    OPT_SLEEPY_MODELS: "devices",
    OPT_ALLOW_UNTESTED_VERSION: "advanced",
    OPT_ALLOW_UNTESTED_VERSION_WRITE: "advanced",
    OPT_NAME_SYNC: "advanced",
    OPT_READD_DISAPPEARED: "advanced",
    OPT_ALLOW_FABRIC_REMOVAL: "advanced",
    OPT_ONLY_UNIFI_CONSOLE: "advanced",
}


def serialize(form: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the form schema as the frontend receives it (flow REST/websocket)."""
    return probatio.to_field_list(  # type: ignore[no-any-return]
        form["data_schema"], custom_serializer=cv.custom_serializer
    )


def initial_data(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """Mirror the frontend's computeInitialHaFormData for these fields.

    A suggested value wins, then a default; an expandable section without
    either of its own is filled from the fields inside it.
    """
    data: dict[str, Any] = {}
    for field in fields:
        suggested = field.get("description", {}).get("suggested_value")
        if suggested is not None:
            data[field["name"]] = suggested
        elif "default" in field:
            data[field["name"]] = field["default"]
        elif field.get("type") == "expandable":
            inner = initial_data(field["schema"])
            if inner:
                data[field["name"]] = inner
    return data


async def _open(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(  # type: ignore[no-any-return]
        result["flow_id"], {"next_step_id": "settings"}
    )


async def _save_options(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.config_entries.async_update_entry(entry, options=dict(SAVED))
    await hass.async_block_till_done()


async def test_every_field_carries_its_saved_value_in_its_section(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _save_options(hass, setup_integration)
    form = await _open(hass, setup_integration)
    fields = serialize(form)
    assert [f["name"] for f in fields] == ["sync", "health", "devices", "advanced"]
    shown: dict[str, Any] = {}
    for section in fields:
        assert section["type"] == "expandable"
        # A section default would win over the fields inside it.
        assert "default" not in section
        assert "suggested_value" not in section.get("description", {})
        for field in section["schema"]:
            value = field.get("description", {}).get("suggested_value")
            assert field["name"] in SECTION_OF or field["name"].startswith("clear_")
            if value is None and "default" in field:
                value = field["default"]
            shown[field["name"]] = (section["name"], value)
    for key, expected in SAVED.items():
        assert shown[key] == (SECTION_OF[key], expected), key


async def test_frontend_initial_data_is_the_saved_options(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _save_options(hass, setup_integration)
    form = await _open(hass, setup_integration)
    data = initial_data(serialize(form))
    for key, expected in SAVED.items():
        assert data[SECTION_OF[key]][key] == expected, key


async def test_unchanged_prefilled_form_keeps_the_options_and_skips_confirm(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    # Every risky switch is already on, so none is switched on by this save.
    await _save_options(hass, setup_integration)
    before = dict(setup_integration.options)
    form = await _open(hass, setup_integration)
    submitted = initial_data(serialize(form))
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], submitted
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(result["data"]) == before


async def test_submitting_no_sections_keeps_the_options(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _save_options(hass, setup_integration)
    before = dict(setup_integration.options)
    form = await _open(hass, setup_integration)
    result = await hass.config_entries.options.async_configure(form["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(result["data"]) == before


async def test_confirm_compares_against_the_stored_options(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    # Name sync saved off: switching it on is asked about, the rest is not.
    hass.config_entries.async_update_entry(
        setup_integration, options={**SAVED, OPT_NAME_SYNC: False}
    )
    await hass.async_block_till_done()
    form = await _open(hass, setup_integration)
    submitted = initial_data(serialize(form))
    assert submitted["advanced"][OPT_NAME_SYNC] is False
    submitted["advanced"][OPT_NAME_SYNC] = True
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], submitted
    )
    assert result["step_id"] == "confirm_risky"


async def test_settings_form_with_no_saved_options_shows_the_defaults(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(setup_integration, options={})
    await hass.async_block_till_done()
    form = await _open(hass, setup_integration)
    data = initial_data(serialize(form))
    assert data["sync"][OPT_AUTO_SYNC] is False
    assert data["advanced"][OPT_NAME_SYNC] is False
    assert data["health"][OPT_HEALTH_POLLING] is True
    result = await hass.config_entries.options.async_configure(form["flow_id"], data)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][OPT_AUTO_SYNC] is False


async def test_error_form_keeps_what_was_typed(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _save_options(hass, setup_integration)
    form = await _open(hass, setup_integration)
    submitted = initial_data(serialize(form))
    submitted["sync"][OPT_NOTIFY_SERVICE] = "not a service!"
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], submitted
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]
    data = initial_data(serialize(result))
    assert data["sync"][OPT_NOTIFY_SERVICE] == "not a service!"
    assert data["advanced"][OPT_NAME_SYNC] is True


async def test_reconfigure_and_reauth_forms_prefill_flat_fields(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    """These forms have no sections: a default or suggested value is at top level."""
    entry = setup_integration
    result = await entry.start_reconfigure_flow(hass)
    fields = {f["name"]: f for f in serialize(result)}
    assert all(f.get("type") != "expandable" for f in fields.values())
    data = initial_data(list(fields.values()))
    assert data["host"] == entry.data["host"]
    assert data["username"] == entry.data["username"]

    result = await entry.start_reauth_flow(hass)
    fields = {f["name"]: f for f in serialize(result)}
    assert all(f.get("type") != "expandable" for f in fields.values())
    assert initial_data(list(fields.values()))["username"] == entry.data["username"]
