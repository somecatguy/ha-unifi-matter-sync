"""Report generation through the button, coordinator, sensor and notification."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.components import persistent_notification as pn
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    DOMAIN,
    ISSUE_CERTIFICATE_CHANGED,
    ISSUE_MATTER_UNAVAILABLE,
    ISSUE_UNTESTED_VERSION,
    NOTIFICATION_ID,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_IGNORED_DEVICES,
    OPT_MANUAL_MAPPINGS,
)
from custom_components.unifi_matter_sync.models import MatchState, SkipReason
from custom_components.unifi_matter_sync.notify import render_report
from custom_components.unifi_matter_sync.unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
)

from .fakes import FakeMatterClient, FakeUnifiClient


def _entity_id(
    hass: HomeAssistant, entry: MockConfigEntry, suffix: str, domain: str
) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{entry.entry_id}_{suffix}"
    )
    assert entity_id
    return entity_id


async def _press(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": _entity_id(hass, entry, "dry_run", "button")},
        blocking=True,
    )
    await hass.async_block_till_done()


async def _press_failing(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    # #39: a failed report raises a translated error instead of looking done.
    with pytest.raises(HomeAssistantError) as err:
        await _press(hass, entry)
    assert err.value.translation_key == "report_failed"
    await hass.async_block_till_done()


async def test_no_report_at_startup(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    assert fake_unifi.calls == ["login"]
    state = hass.states.get(
        _entity_id(hass, setup_integration, "missing_in_unifi", "sensor")
    )
    assert state is not None and state.state == "unknown"


async def test_dry_run_report(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    with patch(
        "custom_components.unifi_matter_sync.notify.persistent_notification.async_create"
    ) as create:
        await _press(hass, setup_integration)
    report = setup_integration.runtime_data.coordinator.data
    states = {r.node.node_id: (r.state, r.reason) for r in report.results}
    assert states == {
        1: (MatchState.AMBIGUOUS, None),
        2: (MatchState.AMBIGUOUS, None),
        3: (MatchState.AMBIGUOUS, None),
        4: (MatchState.MATCHED, None),
        5: (MatchState.AMBIGUOUS, None),
        6: (MatchState.MISSING, None),
        7: (MatchState.SKIPPED, SkipReason.SLEEPY),
        8: (MatchState.SKIPPED, SkipReason.SLEEPY),
        9: (MatchState.SKIPPED, SkipReason.NOT_THREAD),
        10: (MatchState.SKIPPED, SkipReason.BRIDGE),
    }
    assert [c.thread_client_id for c in report.only_in_unifi] == ["1000005"]
    sensor = hass.states.get(
        _entity_id(hass, setup_integration, "missing_in_unifi", "sensor")
    )
    assert sensor is not None and sensor.state == "1"

    # Dry run never touches commissioning or UniFi writes.
    assert fake_matter_client.open_calls == []
    assert fake_matter_client.revoke_calls == []
    assert "add" not in fake_unifi.calls
    assert "probe" not in fake_unifi.calls

    create.assert_called_once()
    message = create.call_args.args[1]
    assert create.call_args.kwargs["notification_id"] == NOTIFICATION_ID
    assert "**Missing in UniFi (" in message
    assert "Globe lamp" in message
    assert "2 of 3 present; map manually in options" in message
    for forbidden in ("fd00:db8", "02:00:5e", "1000001", "FAKE", "192.0.2"):
        assert forbidden not in message

    # The name match was learned into local storage only.
    assert setup_integration.runtime_data.store.mappings == {"4": "1000003"}


async def test_notification_is_single_and_updated(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _press(hass, setup_integration)
    await _press(hass, setup_integration)
    current = pn._async_get_or_create_notifications(hass)
    assert list(current) == [NOTIFICATION_ID]


async def test_manual_mapping_resolves_ambiguous_g95(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration,
        options={OPT_MANUAL_MAPPINGS: {"1": "1000001", "2": "1000002"}},
    )
    await hass.async_block_till_done()
    await _press(hass, setup_integration)
    first = setup_integration.runtime_data.coordinator.data
    by_id = {r.node.node_id: r for r in first.results}
    assert by_id[1].state is MatchState.MATCHED
    assert by_id[2].state is MatchState.MATCHED
    assert by_id[3].state is MatchState.MISSING
    await _press(hass, setup_integration)
    second = setup_integration.runtime_data.coordinator.data
    assert [(r.node.node_id, r.state, r.thread_client_id) for r in first.results] == [
        (r.node.node_id, r.state, r.thread_client_id) for r in second.results
    ]
    assert render_report(first) == render_report(second)


async def test_ignored_option(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_IGNORED_DEVICES: ["6"]}
    )
    await hass.async_block_till_done()
    await _press(hass, setup_integration)
    report = setup_integration.runtime_data.coordinator.data
    assert report.missing_count == 0


async def test_untested_version_blocks_report(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.version = "11.9.999"
    await _press(hass, setup_integration)
    report = setup_integration.runtime_data.coordinator.data
    assert report.blocked_reason
    assert "list" not in fake_unifi.calls
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION)
    assert issue is not None
    assert issue.translation_placeholders == {
        "version": "11.9.999",
        "tested": "11.0.104",
        "entry": "UniFi Matter Sync",
    }
    sensor = hass.states.get(
        _entity_id(hass, setup_integration, "missing_in_unifi", "sensor")
    )
    assert sensor is not None and sensor.state == "unknown"

    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_ALLOW_UNTESTED_VERSION: True}
    )
    await hass.async_block_till_done()
    await _press(hass, setup_integration)
    report = setup_integration.runtime_data.coordinator.data
    assert report.blocked_reason is None
    assert report.warnings
    assert report.missing_count == 1
    # With the option on the issue goes: nothing is blocked any more.
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION) is None

    fake_unifi.version = "11.0.104"
    await _press(hass, setup_integration)
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION) is None


async def test_connection_error_marks_update_failed(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.list_exc = UnifiConnectionError("x")
    await _press_failing(hass, setup_integration)
    assert not setup_integration.runtime_data.coordinator.last_update_success


async def test_auth_error_starts_reauth(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.info_exc = UnifiAuthError("x")
    with patch(
        "custom_components.unifi_matter_sync.config_flow.async_fetch_fingerprint"
    ):
        await _press_failing(hass, setup_integration)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == SOURCE_REAUTH for f in flows)


async def test_certificate_change_creates_issue_and_reauth(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.info_exc = UnifiCertificateChanged()
    await _press_failing(hass, setup_integration)
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_CERTIFICATE_CHANGED)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == SOURCE_REAUTH for f in flows)


async def test_matter_unavailable_creates_issue(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.get_nodes_exc = RuntimeError("not connected")
    await _press_failing(hass, setup_integration)
    assert not setup_integration.runtime_data.coordinator.last_update_success
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_MATTER_UNAVAILABLE)
    fake_matter_client.get_nodes_exc = None
    await _press(hass, setup_integration)
    assert setup_integration.runtime_data.coordinator.last_update_success
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_MATTER_UNAVAILABLE) is None
