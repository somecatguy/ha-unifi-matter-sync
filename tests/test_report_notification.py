"""#41: automatic runs update the report notification only on change."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    NOTIFICATION_ID,
    OPT_AUTO_SYNC,
    OPT_HEALTH_POLLING,
    OPT_IGNORED_DEVICES,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)

from .fakes import FakeUnifiClient

FIVE = timedelta(minutes=5)
HOUR = timedelta(hours=1)


async def _set(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _note(hass: HomeAssistant) -> dict[str, Any] | None:
    return pn._async_get_or_create_notifications(hass).get(NOTIFICATION_ID)


def _dismiss(hass: HomeAssistant) -> None:
    pn.async_dismiss(hass, NOTIFICATION_ID)
    assert _note(hass) is None


async def _press(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entity_id = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{entry.entry_id}_dry_run"
    )
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()


async def _report_only_auto(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await _set(
        hass,
        entry,
        **{
            CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY,
            OPT_AUTO_SYNC: True,
            OPT_HEALTH_POLLING: False,
        },
    )


async def test_unchanged_automatic_reports_do_not_recreate_the_notification(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _report_only_auto(hass, setup_integration)
    # First automatic run: the missing set is new, so it is published once.
    await _advance(hass, freezer, FIVE)
    assert setup_integration.runtime_data.coordinator.data.missing_count == 1
    assert _note(hass) is not None
    _dismiss(hass)
    for _ in range(3):
        await _advance(hass, freezer, HOUR)
        assert setup_integration.runtime_data.auto_sync.state.result == "report"
        assert _note(hass) is None
    # A manual run always updates it.
    await _press(hass, setup_integration)
    assert _note(hass) is not None


async def test_automatic_run_with_a_changed_missing_set_updates_it(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _report_only_auto(hass, setup_integration)
    await _advance(hass, freezer, FIVE)
    _dismiss(hass)
    # Ignoring the missing device changes the missing set.
    await _set(hass, setup_integration, **{OPT_IGNORED_DEVICES: ["6"]})
    await _advance(hass, freezer, HOUR)
    assert setup_integration.runtime_data.coordinator.data.missing_count == 0
    note = _note(hass)
    assert note is not None
    assert note["message"].startswith("No device is clearly missing")


async def test_blocked_reason_change_updates_it_once(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _report_only_auto(hass, setup_integration)
    await _advance(hass, freezer, FIVE)
    _dismiss(hass)
    fake_unifi.version = "11.9.999"
    await _advance(hass, freezer, HOUR)
    assert setup_integration.runtime_data.coordinator.data.blocked_reason
    assert _note(hass) is not None
    _dismiss(hass)
    await _advance(hass, freezer, HOUR)
    assert _note(hass) is None
    # Unblocked again: published once more.
    fake_unifi.version = "11.0.104"
    await _advance(hass, freezer, HOUR)
    assert not setup_integration.runtime_data.coordinator.data.blocked_reason
    assert _note(hass) is not None


@pytest.mark.usefixtures("single_auto_observation")
async def test_automatic_write_run_without_an_attempt_is_quiet(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Write mode api: the first automatic run adds the missing device, which
    # always publishes. Later runs with nothing to add stay quiet.
    await _set(
        hass,
        setup_integration,
        **{CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True},
    )
    await _advance(hass, freezer, FIVE)
    assert fake_unifi.add_names == ["Globe lamp"]
    note = _note(hass)
    assert note is not None
    assert "Write run" in note["message"]
    _dismiss(hass)
    for _ in range(2):
        await _advance(hass, freezer, HOUR)
        assert setup_integration.runtime_data.auto_sync.state.result == (
            "nothing_added"
        )
        assert _note(hass) is None
    assert fake_unifi.add_names == ["Globe lamp"]


async def test_manual_service_run_always_updates_it(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
) -> None:
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    assert _note(hass) is not None
    _dismiss(hass)
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    assert _note(hass) is not None
