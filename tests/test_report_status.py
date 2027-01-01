"""Report status sensor and blocked attributes of the missing sensor (PR F)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    OPT_ALLOW_UNTESTED_VERSION,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.models import (
    BLOCK_FABRIC_CHANGED,
    BLOCK_FABRIC_UNKNOWN,
    BLOCK_SCOPE_WRITE,
    BLOCK_UNTESTED_VERSION,
    BLOCK_UNTESTED_VERSION_WRITE,
    BLOCK_WRITE_LATCHED,
    SyncReport,
)
from custom_components.unifi_matter_sync.sensor import (
    REPORT_STATUSES,
    MissingInUnifiSensor,
    report_status,
)

from .fakes import FakeUnifiClient
from .test_sync import _entity_id, _press

FORBIDDEN = ("fd00:db8", "02:00:5e", "1000001", "FAKE", "192.0.2", "MT:")


def _missing(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    state = hass.states.get(_entity_id(hass, entry, "missing_in_unifi", "sensor"))
    assert state is not None
    return state


def _status(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    state = hass.states.get(_entity_id(hass, entry, "report_status", "sensor"))
    assert state is not None
    return state.state


async def test_not_run_before_any_report(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    assert _status(hass, setup_integration) == "not_run"
    state = _missing(hass, setup_integration)
    assert state.state == "unknown"
    assert "blocked" not in state.attributes


async def test_ok_report_adds_blocked_false(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _press(hass, setup_integration)
    assert _status(hass, setup_integration) == "ok"
    state = _missing(hass, setup_integration)
    assert state.state == "1"
    assert state.attributes["blocked"] is False
    assert state.attributes["missing_devices"] == ["Globe lamp"]
    assert "last_report" in state.attributes
    assert "blocked_reason" not in state.attributes


async def test_untested_version_blocked(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.version = "11.9.999"
    await _press(hass, setup_integration)
    report = setup_integration.runtime_data.coordinator.data
    assert report.blocked_key == BLOCK_UNTESTED_VERSION
    assert _status(hass, setup_integration) == "blocked_untested_version"
    state = _missing(hass, setup_integration)
    # State semantics are unchanged: unknown when blocked.
    assert state.state == "unknown"
    assert state.attributes["blocked"] is True
    assert state.attributes["blocked_reason"] == "untested_version"
    assert state.attributes["controller_version"] == "11.9.999"
    assert "last_report" in state.attributes
    assert "missing_devices" not in state.attributes
    # The free text reason is not an attribute value.
    assert "untested. Enable" not in str(dict(state.attributes))

    # Allowing the untested version for reports gives an ok report.
    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_ALLOW_UNTESTED_VERSION: True}
    )
    await hass.async_block_till_done()
    await _press(hass, setup_integration)
    assert _status(hass, setup_integration) == "ok"
    assert _missing(hass, setup_integration).attributes["blocked"] is False


async def test_write_block_keeps_read_semantics(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    """A write only block still hides the count and reports blocked_write."""
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    await _press(hass, setup_integration)
    assert _status(hass, setup_integration) == "ok"
    assert _missing(hass, setup_integration).state == "1"

    fake_unifi.version = "11.9.998"
    hass.config_entries.async_update_entry(
        setup_integration,
        options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_ALLOW_UNTESTED_VERSION: True},
    )
    await hass.async_block_till_done()
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"dry_run": False, "confirm": True},
        blocking=True,
        return_response=True,
    )
    assert response["blocked_reason"]
    report = setup_integration.runtime_data.coordinator.data
    assert report.blocked_key == BLOCK_UNTESTED_VERSION_WRITE
    assert _status(hass, setup_integration) == "blocked_write"
    state = _missing(hass, setup_integration)
    assert state.state == "unknown"
    assert state.attributes["blocked"] is True
    assert state.attributes["blocked_reason"] == "untested_version_write"
    assert state.attributes["controller_version"] == "11.9.998"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (BLOCK_UNTESTED_VERSION, "blocked_untested_version"),
        (BLOCK_UNTESTED_VERSION_WRITE, "blocked_write"),
        (BLOCK_WRITE_LATCHED, "blocked_write"),
        (BLOCK_SCOPE_WRITE, "blocked_write"),
        (BLOCK_FABRIC_UNKNOWN, "blocked_other"),
        (BLOCK_FABRIC_CHANGED, "blocked_other"),
        (None, "blocked_other"),
    ],
)
async def test_every_block_key_maps_to_a_status(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    key: str | None,
    expected: str,
) -> None:
    await _press(hass, setup_integration)
    coordinator = setup_integration.runtime_data.coordinator
    blocked = replace(coordinator.data, blocked_reason="why", blocked_key=key)
    assert report_status(blocked) == expected
    assert expected in REPORT_STATUSES
    coordinator.async_set_updated_data(blocked)
    await hass.async_block_till_done()
    assert _status(hass, setup_integration) == expected
    state = _missing(hass, setup_integration)
    assert state.state == "unknown"
    assert state.attributes["blocked_reason"] == (key or "other")


def test_status_of_plain_reports() -> None:
    assert report_status(None) == "not_run"
    ok = SyncReport(created_at=datetime.now(UTC), controller_version=None)
    assert report_status(ok) == "ok"


async def test_status_sensor_is_diagnostic_and_enabled(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    entity_id = _entity_id(hass, setup_integration, "report_status", "sensor")
    reg = er.async_get(hass).async_get(entity_id)
    assert reg is not None
    assert reg.entity_category is EntityCategory.DIAGNOSTIC
    assert reg.disabled_by is None
    assert reg.unique_id == f"{setup_integration.entry_id}_report_status"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["options"] == REPORT_STATUSES


def test_last_report_is_not_recorded() -> None:
    assert "last_report" in MissingInUnifiSensor._unrecorded_attributes


async def test_no_identifiers_in_attributes(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await _press(hass, setup_integration)
    texts = [str(dict(_missing(hass, setup_integration).attributes))]
    fake_unifi.version = "11.9.999"
    await _press(hass, setup_integration)
    texts.append(str(dict(_missing(hass, setup_integration).attributes)))
    texts.append(
        str(
            hass.states.get(
                _entity_id(hass, setup_integration, "report_status", "sensor")
            )
        )
    )
    for text in texts:
        for forbidden in FORBIDDEN:
            assert forbidden not in text
