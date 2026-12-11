"""Reports verified tier: reports run, writes need the exact version binding.

A reports verified version (endpoints._READ_CHECKED) is injected by patching
the module globals, because the shipped tuple is empty until a version comes
with its sanitized raw capture fixtures.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync import doctor, sync
from custom_components.unifi_matter_sync.const import (
    AUTO_NOTIFICATION_ID,
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_UNTESTED_VERSION,
    ISSUE_UNTESTED_VERSION_WRITE,
    NOTIFICATION_ID,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    OPT_HEALTH_POLLING,
    OPT_MANUAL_MAPPINGS,
    OPT_NAME_SYNC,
    OPT_UNTESTED_WRITE_VERSION,
    WRITE_MODE_API,
)

from .fakes import FakeMatterClient, FakeUnifiClient

VERIFIED = "11.9.999"
FIVE = timedelta(minutes=5)
HOUR = timedelta(hours=1)

pytestmark = pytest.mark.usefixtures("single_auto_observation")


@pytest.fixture
def reports_verified(
    monkeypatch: pytest.MonkeyPatch, fake_unifi: FakeUnifiClient
) -> None:
    """Make VERIFIED a reports verified version and the console run it."""
    monkeypatch.setattr(sync, "READ_CHECKED_NETWORK_VERSIONS", frozenset({VERIFIED}))
    monkeypatch.setattr(doctor, "READ_CHECKED_NETWORK_VERSIONS", frozenset({VERIFIED}))
    fake_unifi.version = VERIFIED


async def _set(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _auto_writes(
    hass: HomeAssistant, entry: MockConfigEntry, **options: Any
) -> None:
    """Write mode api, automatic sync and name sync on, two name renames due."""
    await _set(
        hass,
        entry,
        **{
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_AUTO_SYNC: True,
            OPT_NAME_SYNC: True,
            OPT_HEALTH_POLLING: False,
            OPT_MANUAL_MAPPINGS: {"1": "1000001", "2": "1000002"},
            **options,
        },
    )


def _note(hass: HomeAssistant, notification_id: str) -> dict[str, Any] | None:
    return pn._async_get_or_create_notifications(hass).get(notification_id)


@pytest.mark.usefixtures("reports_verified")
async def test_unbound_write_toggle_never_writes_on_an_automatic_run(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # The owner case: write toggle on but never bound, report toggle off.
    await _auto_writes(
        hass,
        setup_integration,
        **{
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_ALLOW_UNTESTED_VERSION: False,
        },
    )
    await _advance(hass, freezer, FIVE)
    auto = setup_integration.runtime_data.auto_sync
    assert auto.state.result == "blocked"
    report = setup_integration.runtime_data.coordinator.data
    assert report.controller_version == VERIFIED
    assert "exactly this version" in report.blocked_reason
    # No add, no commissioning window, no name PUT.
    assert "add" not in fake_unifi.calls
    assert "set_name" not in fake_unifi.calls
    assert fake_unifi.name_calls == []
    assert fake_matter_client.open_calls == []
    # Never bound automatically, and the toggle is left as the user set it.
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options
    assert setup_integration.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is True
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION) is None
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE)

    # Later intervals stay blocked, never bind, and do not notify again.
    assert _note(hass, NOTIFICATION_ID) is not None
    pn.async_dismiss(hass, NOTIFICATION_ID)
    for _ in range(3):
        await _advance(hass, freezer, HOUR)
        assert auto.state.result == "blocked"
        assert _note(hass, NOTIFICATION_ID) is None
        assert _note(hass, AUTO_NOTIFICATION_ID) is None
    assert "add" not in fake_unifi.calls
    assert fake_unifi.name_calls == []
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options


@pytest.mark.usefixtures("reports_verified")
async def test_write_toggle_off_never_writes(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _auto_writes(hass, setup_integration)
    await _advance(hass, freezer, FIVE)
    assert setup_integration.runtime_data.auto_sync.state.result == "blocked"
    assert "add" not in fake_unifi.calls
    assert fake_unifi.name_calls == []
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options


@pytest.mark.usefixtures("reports_verified")
async def test_write_toggle_bound_to_exactly_this_version_writes(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _auto_writes(
        hass,
        setup_integration,
        **{
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_UNTESTED_WRITE_VERSION: VERIFIED,
        },
    )
    await _advance(hass, freezer, FIVE)
    assert setup_integration.runtime_data.auto_sync.state.result == "added"
    assert len(fake_unifi.add_names) == 1
    assert len(fake_unifi.name_calls) == 2
    assert setup_integration.options[OPT_UNTESTED_WRITE_VERSION] == VERIFIED
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE) is None
    )


@pytest.mark.usefixtures("reports_verified")
async def test_write_toggle_bound_to_another_version_switches_off(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _auto_writes(
        hass,
        setup_integration,
        **{
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_UNTESTED_WRITE_VERSION: "11.9.1",
        },
    )
    await _advance(hass, freezer, FIVE)
    assert "add" not in fake_unifi.calls
    assert fake_unifi.name_calls == []
    assert setup_integration.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is False
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options


@pytest.mark.usefixtures("reports_verified")
async def test_manual_report_runs_without_the_untested_toggle(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    registry = ir.async_get(hass)
    # An issue left from before the version moved into this tier is cleaned.
    fake_unifi.version = "11.9.998"
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION)
    fake_unifi.version = VERIFIED
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    report = setup_integration.runtime_data.coordinator.data
    assert not report.blocked_reason
    assert report.missing_count == 1
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION) is None
    assert "add" not in fake_unifi.calls


async def test_untested_issue_lists_the_reports_verified_versions(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync, "READ_CHECKED_NETWORK_VERSIONS", frozenset({VERIFIED}))
    fake_unifi.version = "12.0.1"
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION)
    assert issue is not None
    assert issue.translation_placeholders is not None
    tested = issue.translation_placeholders["tested"]
    assert VERIFIED in tested
    assert "11.0.104" in tested


async def _doctor(hass: HomeAssistant) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "doctor", {}, blocking=True, return_response=True
    )
    assert response is not None
    checks = {c["key"]: c for c in response["checks"]}
    return dict(checks["network_version"])


@pytest.mark.usefixtures("reports_verified")
@pytest.mark.parametrize("bound", [False, True])
async def test_doctor_reports_verified_branch(
    hass: HomeAssistant, setup_integration: MockConfigEntry, bound: bool
) -> None:
    options: dict[str, Any] = {OPT_ALLOW_UNTESTED_VERSION_WRITE: True}
    if bound:
        options[OPT_UNTESTED_WRITE_VERSION] = VERIFIED
    await _set(hass, setup_integration, **options)
    check = await _doctor(hass)
    assert check["status"] == "warning"
    assert "reports verified" in check["detail"]
    assert ("bound to it" in check["detail"]) is bound
    assert ("blocked" in check["detail"]) is not bound
