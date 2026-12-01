"""Options sections (issue 130) and the risky-setting confirmation (issue 131)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    OPT_ALLOW_FABRIC_REMOVAL,
    OPT_AUTO_SYNC,
    OPT_ONLY_UNIFI_CONSOLE,
    WRITE_MODE_API,
)

COMPONENT = Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync"


async def _open(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(  # type: ignore[no-any-return]
        result["flow_id"], {"next_step_id": "settings"}
    )


async def test_settings_form_has_four_sections_advanced_collapsed(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    form = await _open(hass, setup_integration)
    schema = form["data_schema"].schema
    assert [str(k) for k in schema] == ["sync", "health", "devices", "advanced"]
    advanced = schema[next(k for k in schema if k == "advanced")]
    assert advanced.schema.schema  # has fields
    assert advanced.options["collapsed"] is True
    fields = [str(k) for k in advanced.schema.schema]
    # The irreversible switch and its attestation come last.
    assert fields[-2:] == [OPT_ALLOW_FABRIC_REMOVAL, OPT_ONLY_UNIFI_CONSOLE]


async def test_safe_save_needs_no_confirmation(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    form = await _open(hass, setup_integration)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"sync": {OPT_AUTO_SYNC: True}}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options[OPT_AUTO_SYNC] is True


async def test_enabling_write_mode_needs_confirmation(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    form = await _open(hass, setup_integration)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"sync": {CONF_WRITE_MODE: WRITE_MODE_API}}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_risky"
    assert "adds" in result["description_placeholders"]["risks"]
    assert CONF_WRITE_MODE not in setup_integration.options
    # Not ticking the box saves nothing.
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"confirm_risky": False}
    )
    assert result["errors"] == {"base": "confirm_risky_required"}
    assert CONF_WRITE_MODE not in setup_integration.options
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"confirm_risky": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options[CONF_WRITE_MODE] == WRITE_MODE_API
    # Saving again with api already on asks nothing.
    form = await _open(hass, setup_integration)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"sync": {OPT_AUTO_SYNC: True}}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_enabling_fabric_removal_and_only_console_need_confirmation(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    form = await _open(hass, setup_integration)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            "advanced": {
                OPT_ALLOW_FABRIC_REMOVAL: True,
                OPT_ONLY_UNIFI_CONSOLE: True,
            }
        },
    )
    assert result["step_id"] == "confirm_risky"
    risks = result["description_placeholders"]["risks"]
    assert "cannot be restored" in risks
    assert "other UniFi console" in risks
    assert OPT_ALLOW_FABRIC_REMOVAL not in setup_integration.options
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"confirm_risky": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options[OPT_ALLOW_FABRIC_REMOVAL] is True
    assert setup_integration.options[OPT_ONLY_UNIFI_CONSOLE] is True
    # Both already on: a later save asks nothing, turning them off asks nothing.
    form = await _open(hass, setup_integration)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"advanced": {OPT_ONLY_UNIFI_CONSOLE: False}}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options[OPT_ONLY_UNIFI_CONSOLE] is False


def test_first_setup_text_is_current_and_short() -> None:
    for name in ("strings.json", "translations/en.json"):
        user = json.loads((COMPONENT / name).read_text(encoding="utf-8"))["config"][
            "step"
        ]["user"]
        assert "tested against fakes" not in user["description"]
        assert "View Only" in user["description"]
        assert len(user["description"].split()) < 60
        assert "write_mode" not in user["data"]


def test_swedish_glossary() -> None:
    text = (COMPONENT / "translations" / "sv.json").read_text(encoding="utf-8")
    for old in (
        "nätverksstruktur",
        "Lämna av",
        "Sovande modeller",
        "Plats (site)",
        "Omkonfigureringen",
        "Fästat fingeravtryck",
    ):
        assert old not in text, old


async def test_enabling_name_sync_needs_confirmation_and_says_who_wins(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    form = await _open(hass, setup_integration)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"advanced": {"name_sync": True}}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_risky"
    assert "overwrites the UniFi name" in result["description_placeholders"]["risks"]
    assert "name_sync" not in setup_integration.options
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"confirm_risky": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options["name_sync"] is True


async def test_enabling_readd_needs_confirmation_and_warns(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    form = await _open(hass, setup_integration)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"advanced": {"readd_disappeared": True}}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_risky"
    risks = result["description_placeholders"]["risks"]
    assert "added to UniFi again" in risks
    assert "clear its add record" in risks
    assert "readd_disappeared" not in setup_integration.options
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"confirm_risky": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options["readd_disappeared"] is True
    # Switching it off again is a safe save.
    form = await _open(hass, setup_integration)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"advanced": {"readd_disappeared": False}}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options["readd_disappeared"] is False
