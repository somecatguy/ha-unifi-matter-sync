"""Events, repairs, notify target and sensor attributes for missing devices."""

from __future__ import annotations

from datetime import timedelta
import json
import logging
import re
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.helpers import entity_registry as er, issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    EVENT_CHANGED,
    ISSUE_MISSING_SUMMARY,
    MAX_MISSING_ISSUES,
    OPT_AUTO_SYNC,
    OPT_IGNORED_DEVICES,
    OPT_NOTIFY_SERVICE,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.events import issue_id
from custom_components.unifi_matter_sync.models import (
    ApplyOutcome,
    DeviceApplyResult,
    SyncReport,
)
from custom_components.unifi_matter_sync.store import MappingStore
from custom_components.unifi_matter_sync.unifi.api import (
    AddResult,
    AddStatus,
    UnifiCommissioningFailed,
)

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_MANUAL_CODE,
    FAKE_PIN,
    FAKE_QR_CODE,
    FakeMatterClient,
    FakeUnifiClient,
)

GLOBE = "Globe lamp"
GLOBE_MODEL = "LAMPA Globe 1521lm"
NOTIFY = "notify.mobile_app_phone"


def _entity_id(hass: HomeAssistant, entry: MockConfigEntry, domain: str) -> str:
    suffix = "dry_run" if domain == "button" else "missing_in_unifi"
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{entry.entry_id}_{suffix}"
    )
    assert entity_id
    return entity_id


async def _report(hass: HomeAssistant, entry: MockConfigEntry) -> SyncReport:
    """The manual path: the sync service in dry run (coordinator refresh)."""
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    await hass.async_block_till_done()
    data = entry.runtime_data.coordinator.data
    assert isinstance(data, SyncReport)
    return data


async def _apply(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"dry_run": False, "confirm": True, **data},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    await hass.async_block_till_done()
    return dict(response)


def _issue_ids(hass: HomeAssistant) -> set[str]:
    return {i for d, i in ir.async_get(hass).issues if d == DOMAIN}


def _missing_issue_ids(hass: HomeAssistant) -> set[str]:
    return {i for i in _issue_ids(hass) if i.startswith("missing_")}


def _set_options(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})


def _add_nodes(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
    specs: list[dict[str, Any]],
) -> None:
    """Add nodes, then move past the pending window so they are evaluated."""
    add_ha_nodes(hass, matter_entry, client, specs)
    freezer.tick(timedelta(hours=1))


@pytest.fixture
def events(hass: HomeAssistant) -> list[Event]:
    return async_capture_events(hass, EVENT_CHANGED)


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    _set_options(hass, setup_integration, **{CONF_WRITE_MODE: WRITE_MODE_API})
    await hass.async_block_till_done()
    return setup_integration


# ------------------------------------------------------------------ events


async def test_event_fires_on_first_report_and_payload_shape(
    hass: HomeAssistant, setup_integration: MockConfigEntry, events: list[Event]
) -> None:
    assert events == []
    await _report(hass, setup_integration)
    assert len(events) == 1
    assert events[0].data == {
        "entry_id": setup_integration.entry_id,
        "reason": "missing_changed",
        "missing": [{"name": GLOBE, "model": GLOBE_MODEL, "state": "missing"}],
        "new_missing": [GLOBE],
    }


async def test_event_not_fired_on_unchanged_repeat(
    hass: HomeAssistant, setup_integration: MockConfigEntry, events: list[Event]
) -> None:
    await _report(hass, setup_integration)
    await _report(hass, setup_integration)
    await _report(hass, setup_integration)
    assert len(events) == 1


async def test_event_fires_when_set_changes_both_ways(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    await _report(hass, setup_integration)
    _add_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        freezer,
        [{"node_id": 30, "name": "Zebra lamp", "vendor": "Example Co", "model": "Z1"}],
    )
    await _report(hass, setup_integration)
    assert len(events) == 2
    assert events[1].data["new_missing"] == ["Zebra lamp"]
    assert [m["name"] for m in events[1].data["missing"]] == [GLOBE, "Zebra lamp"]
    # Shrinking the set fires too, with nothing new.
    _set_options(hass, setup_integration, **{OPT_IGNORED_DEVICES: ["6"]})
    await hass.async_block_till_done()
    await _report(hass, setup_integration)
    assert len(events) == 3
    assert events[2].data["new_missing"] == []
    assert [m["name"] for m in events[2].data["missing"]] == ["Zebra lamp"]


async def test_event_fires_when_everything_is_resolved(
    hass: HomeAssistant, setup_integration: MockConfigEntry, events: list[Event]
) -> None:
    await _report(hass, setup_integration)
    _set_options(hass, setup_integration, **{OPT_IGNORED_DEVICES: ["6"]})
    await _report(hass, setup_integration)
    assert len(events) == 2
    assert events[1].data["missing"] == []


async def test_fresh_install_with_nothing_missing_fires_nothing(
    hass: HomeAssistant, setup_integration: MockConfigEntry, events: list[Event]
) -> None:
    _set_options(hass, setup_integration, **{OPT_IGNORED_DEVICES: ["6"]})
    await _report(hass, setup_integration)
    assert events == []
    await _report(hass, setup_integration)
    assert events == []


async def test_not_refired_after_reload(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    events: list[Event],
) -> None:
    await _report(hass, setup_integration)
    assert len(events) == 1
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        assert await hass.config_entries.async_reload(setup_integration.entry_id)
        await hass.async_block_till_done()
    store = setup_integration.runtime_data.store
    assert store.last_missing == {"6"}
    await _report(hass, setup_integration)
    assert len(events) == 1


async def test_last_missing_is_persisted(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    await _report(hass, setup_integration)
    await hass.async_block_till_done()
    saved = hass_storage[f"{DOMAIN}.{setup_integration.entry_id}"]["data"]
    assert saved["last_missing"] == ["6"]
    loaded = MappingStore(hass, setup_integration.entry_id)
    await loaded.async_load()
    assert loaded.last_missing == {"6"}


async def test_button_and_direct_plan_paths_emit(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    # Button press (manual) emits.
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": _entity_id(hass, setup_integration, "button")},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert len(events) == 1
    # A direct plan, the path any scheduled caller takes, emits as well.
    _add_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        freezer,
        [{"node_id": 31, "name": "Yak lamp", "vendor": "Example Co", "model": "Y1"}],
    )
    await setup_integration.runtime_data.sync_manager.async_plan()
    await hass.async_block_till_done()
    assert len(events) == 2
    assert events[1].data["new_missing"] == ["Yak lamp"]


async def test_blocked_report_does_not_touch_state(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    events: list[Event],
) -> None:
    await _report(hass, setup_integration)
    fake_unifi.version = "99.0.0"
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    await hass.async_block_till_done()
    assert len(events) == 1
    assert setup_integration.runtime_data.store.last_missing == {"6"}
    assert issue_id("6") in _issue_ids(hass)


async def test_event_payload_has_no_leaks(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    events: list[Event],
) -> None:
    await _report(hass, api_entry)
    await _apply(hass)
    assert len(events) >= 2
    text = json.dumps([dict(e.data) for e in events])
    for secret in (FAKE_MANUAL_CODE, FAKE_QR_CODE, str(FAKE_PIN), "192.0.2.1"):
        assert secret not in text
    allowed = {
        "entry_id",
        "reason",
        "missing",
        "new_missing",
        "device",
        "model",
        "outcome",
        "error_code",
    }
    for event in events:
        assert set(event.data) <= allowed
        for item in event.data["missing"]:
            assert set(item) == {"name", "model", "state"}


# --------------------------------------------------------------- add events


async def test_add_success_fires_add_and_change_events(
    hass: HomeAssistant, api_entry: MockConfigEntry, events: list[Event]
) -> None:
    await _report(hass, api_entry)
    events.clear()
    await _apply(hass)
    reasons = [e.data["reason"] for e in events]
    assert reasons == ["missing_changed", "add"]
    assert events[0].data["missing"] == []
    assert events[1].data == {
        "entry_id": api_entry.entry_id,
        "reason": "add",
        "missing": [],
        "device": GLOBE,
        "model": GLOBE_MODEL,
        "outcome": "added",
        "error_code": None,
    }
    # The repair for the added device is gone.
    assert issue_id("6") not in _issue_ids(hass)


@pytest.mark.parametrize(
    ("script", "outcome", "error_code"),
    [
        (
            UnifiCommissioningFailed("COMMISSIONING_REJECTED", 1000101),
            "failed",
            "COMMISSIONING_REJECTED",
        ),
        (
            AddResult(success=False, node_id=1000101, status=AddStatus.TIMEOUT),
            "timeout",
            None,
        ),
    ],
)
async def test_add_failures_fire_add_event(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    events: list[Event],
    script: Any,
    outcome: str,
    error_code: str | None,
) -> None:
    await _report(hass, api_entry)
    events.clear()
    fake_unifi.add_outcomes = [script]
    await _apply(hass)
    adds = [e for e in events if e.data["reason"] == "add"]
    assert len(adds) == 1
    assert adds[0].data["outcome"] == outcome
    assert adds[0].data["error_code"] == error_code
    assert adds[0].data["device"] == GLOBE
    # Still missing, so no change event.
    assert [e.data["reason"] for e in events] == ["add"]
    assert adds[0].data["missing"] == [
        {"name": GLOBE, "model": GLOBE_MODEL, "state": "missing"}
    ]


async def test_window_failed_fires_add_event(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    events: list[Event],
) -> None:
    await _report(hass, api_entry)
    events.clear()
    fake_matter_client.open_exc = RuntimeError("synthetic")
    await _apply(hass)
    adds = [e for e in events if e.data["reason"] == "add"]
    assert [e.data["outcome"] for e in adds] == ["window_failed"]
    assert "synthetic" not in json.dumps(dict(adds[0].data))


async def test_add_error_code_is_sanitized(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    events: list[Event],
) -> None:
    fake_unifi.add_outcomes = [
        UnifiCommissioningFailed("node 1.2.3.4 at fe80::1 failed", 1000101)
    ]
    await _apply(hass)
    adds = [e for e in events if e.data["reason"] == "add"]
    assert adds[0].data["error_code"] == "OTHER"


async def test_direct_apply_path_emits_add_event(
    hass: HomeAssistant, api_entry: MockConfigEntry, events: list[Event]
) -> None:
    # The path any automatic caller takes: SyncManager.async_apply directly.
    # Nothing was missing in the previous report and nothing is at the end,
    # so only the add event fires.
    await api_entry.runtime_data.sync_manager.async_apply(None, confirm=True)
    await hass.async_block_till_done()
    assert [e.data["reason"] for e in events] == ["add"]
    assert events[0].data["outcome"] == "added"


async def test_no_add_event_without_attempt(
    hass: HomeAssistant, api_entry: MockConfigEntry, events: list[Event]
) -> None:
    _set_options(hass, api_entry, **{OPT_IGNORED_DEVICES: ["6"]})
    await hass.async_block_till_done()
    await _apply(hass)
    assert [e for e in events if e.data["reason"] == "add"] == []


# ------------------------------------------------------------------ repairs


async def test_repair_issue_lifecycle(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _report(hass, setup_integration)
    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, issue_id("6"))
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_key == "missing_device"
    assert issue.translation_placeholders == {
        "name": GLOBE,
        "model": GLOBE_MODEL,
        "entry": "UniFi Matter Sync",
    }
    assert re.fullmatch(r"missing_device_[0-9a-f]{12}", issue.issue_id)
    # Repeat keeps exactly one issue.
    await _report(hass, setup_integration)
    assert _missing_issue_ids(hass) == {issue_id("6")}
    # Skipped (ignored) clears it.
    _set_options(hass, setup_integration, **{OPT_IGNORED_DEVICES: ["6"]})
    await _report(hass, setup_integration)
    assert _missing_issue_ids(hass) == set()


async def test_repair_clears_when_device_becomes_matched(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    await _report(hass, setup_integration)
    assert issue_id("6") in _issue_ids(hass)
    _set_options(
        hass,
        setup_integration,
        manual_mappings={"6": fake_unifi.clients[0].thread_client_id},
    )
    report = await _report(hass, setup_integration)
    assert report.missing_count == 0
    assert _missing_issue_ids(hass) == set()


async def test_repair_cap_and_summary(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    _add_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        freezer,
        [
            {
                "node_id": 100 + n,
                "name": f"Spare {n}",
                "vendor": "Example Co",
                "model": f"Spare model {n}",
            }
            for n in range(24)
        ],
    )
    report = await _report(hass, setup_integration)
    assert report.missing_count == 25
    per_device = _missing_issue_ids(hass) - {ISSUE_MISSING_SUMMARY}
    assert len(per_device) == MAX_MISSING_ISSUES
    summary = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_MISSING_SUMMARY)
    assert summary is not None
    assert summary.translation_placeholders == {
        "count": "5",
        "entry": "UniFi Matter Sync",
    }
    assert summary.is_fixable is False
    # Dropping to the cap removes the summary but keeps the 20.
    _set_options(
        hass,
        setup_integration,
        **{OPT_IGNORED_DEVICES: [str(100 + n) for n in range(4)] + ["6"]},
    )
    report = await _report(hass, setup_integration)
    assert report.missing_count == 20
    assert ISSUE_MISSING_SUMMARY not in _issue_ids(hass)
    assert len(_missing_issue_ids(hass)) == 20


async def test_repairs_have_no_ids_in_text(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _report(hass, setup_integration)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id("6"))
    assert issue is not None
    blob = json.dumps(dict(issue.translation_placeholders or {}))
    for secret in (FAKE_MANUAL_CODE, FAKE_QR_CODE, "192.0.2.1"):
        assert secret not in blob


# ------------------------------------------------------------------- notify


async def test_notify_called_on_growth_only(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    _set_options(hass, setup_integration, **{OPT_NOTIFY_SERVICE: NOTIFY})
    await hass.async_block_till_done()
    await _report(hass, setup_integration)
    assert len(calls) == 1
    assert calls[0].data["message"] == f"Missing in UniFi: {GLOBE}"
    # Unchanged: no call.
    await _report(hass, setup_integration)
    assert len(calls) == 1
    # Growth: only the new device is listed.
    _add_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        freezer,
        [{"node_id": 40, "name": "Newt lamp", "vendor": "Example Co", "model": "N1"}],
    )
    await _report(hass, setup_integration)
    assert len(calls) == 2
    assert calls[1].data["message"] == "Missing in UniFi: Newt lamp"
    assert set(calls[1].data) == {"title", "message"}
    # Shrink: no call.
    _set_options(hass, setup_integration, **{OPT_IGNORED_DEVICES: ["40"]})
    await _report(hass, setup_integration)
    assert len(calls) == 2


async def test_notify_off_by_default(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    await _report(hass, setup_integration)
    assert calls == []


async def test_notify_missing_service_is_quiet(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    events: list[Event],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _set_options(hass, setup_integration, **{OPT_NOTIFY_SERVICE: "notify.gone"})
    await hass.async_block_till_done()
    report = await _report(hass, setup_integration)
    assert report.missing_count == 1
    assert len(events) == 1
    assert "Notify service not available" in caplog.text
    assert "Notify call failed" not in caplog.text
    assert not [
        r
        for r in caplog.records
        if r.name.startswith("custom_components") and r.levelno >= logging.WARNING
    ]


async def test_notify_failure_is_tolerated(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    events: list[Event],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def boom(call: ServiceCall) -> None:
        raise RuntimeError("secret detail 192.0.2.55")

    hass.services.async_register("notify", "mobile_app_phone", boom)
    _set_options(hass, setup_integration, **{OPT_NOTIFY_SERVICE: NOTIFY})
    await hass.async_block_till_done()
    report = await _report(hass, setup_integration)
    assert report.missing_count == 1
    assert len(events) == 1
    ours = "\n".join(
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("custom_components.unifi_matter_sync")
    )
    assert "Notify call failed: RuntimeError" in ours
    assert "192.0.2.55" not in ours
    assert not [
        r
        for r in caplog.records
        if r.name.startswith("custom_components") and r.levelno >= logging.WARNING
    ]


async def test_malformed_notify_value_is_ignored(
    hass: HomeAssistant, setup_integration: MockConfigEntry, events: list[Event]
) -> None:
    _set_options(hass, setup_integration, **{OPT_NOTIFY_SERVICE: "nodot"})
    await hass.async_block_till_done()
    await _report(hass, setup_integration)
    assert len(events) == 1


async def test_event_and_repairs_survive_tracker_failure(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch(
        "custom_components.unifi_matter_sync.events.MissingTracker._async_report",
        side_effect=RuntimeError("synthetic"),
    ):
        report = await _report(hass, setup_integration)
    assert report.missing_count == 1
    assert "RuntimeError" in caplog.text


async def test_add_events_failure_does_not_fail_run(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch(
        "custom_components.unifi_matter_sync.events.missing_entries",
        side_effect=RuntimeError("synthetic"),
    ):
        response = await _apply(hass)
    assert response["results"][0]["outcome"] == "added"
    assert "Add events failed" in caplog.text


# ------------------------------------------------------------------- sensor


async def test_sensor_attributes(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    entity = _entity_id(hass, setup_integration, "sensor")
    state = hass.states.get(entity)
    assert state is not None
    assert "missing_devices" not in state.attributes
    report = await _report(hass, setup_integration)
    state = hass.states.get(entity)
    assert state is not None and state.state == "1"
    assert state.attributes["missing_devices"] == [GLOBE]
    assert state.attributes["last_report"] == report.created_at.isoformat()
    _set_options(hass, setup_integration, **{OPT_IGNORED_DEVICES: ["6"]})
    await _report(hass, setup_integration)
    state = hass.states.get(entity)
    assert state is not None
    assert state.attributes["missing_devices"] == []


async def test_sensor_attributes_absent_when_blocked(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    await _report(hass, setup_integration)
    fake_unifi.version = "99.0.0"
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    await hass.async_block_till_done()
    state = hass.states.get(_entity_id(hass, setup_integration, "sensor"))
    assert state is not None
    assert "missing_devices" not in state.attributes


# ------------------------------------------------------------- options flow


async def _save_settings(
    hass: HomeAssistant, entry: MockConfigEntry, **values: Any
) -> Any:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    return await hass.config_entries.options.async_configure(result["flow_id"], values)


async def test_options_flow_saves_notify_service(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    result = await _save_settings(
        hass, setup_integration, **{OPT_NOTIFY_SERVICE: f"  {NOTIFY} "}
    )
    assert result["type"] == "create_entry"
    assert setup_integration.options[OPT_NOTIFY_SERVICE] == NOTIFY
    result = await _save_settings(hass, setup_integration, **{OPT_NOTIFY_SERVICE: ""})
    assert setup_integration.options[OPT_NOTIFY_SERVICE] == ""


async def test_options_flow_rejects_malformed_notify_service(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    result = await _save_settings(
        hass, setup_integration, **{OPT_NOTIFY_SERVICE: "not a service"}
    )
    assert result["type"] == "form"
    assert result["errors"] == {OPT_NOTIFY_SERVICE: "invalid_notify_service"}
    assert OPT_NOTIFY_SERVICE not in setup_integration.options


@pytest.mark.parametrize(
    "value",
    [
        "script.x",
        "shell_command.x",
        "homeassistant.restart",
        "notifyx.y",
        "notify.a.b",
        "Notify.x",
        "notify.",
    ],
)
async def test_options_flow_rejects_non_notify_services(
    hass: HomeAssistant, setup_integration: MockConfigEntry, value: str
) -> None:
    result = await _save_settings(
        hass, setup_integration, **{OPT_NOTIFY_SERVICE: value}
    )
    assert result["type"] == "form"
    assert result["errors"] == {OPT_NOTIFY_SERVICE: "invalid_notify_service"}
    assert OPT_NOTIFY_SERVICE not in setup_integration.options


@pytest.mark.parametrize(
    "value", ["script.x", "shell_command.x", "homeassistant.restart"]
)
async def test_stored_non_notify_target_calls_nothing(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    events: list[Event],
    value: str,
) -> None:
    domain, service = value.split(".")
    calls = async_mock_service(hass, domain, service)
    _set_options(hass, setup_integration, **{OPT_NOTIFY_SERVICE: value})
    await hass.async_block_till_done()
    report = await _report(hass, setup_integration)
    assert report.missing_count == 1
    assert len(events) == 1
    assert calls == []


async def test_repair_failure_does_not_block_the_event(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    events: list[Event],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch(
        "custom_components.unifi_matter_sync.events.ir.async_create_issue",
        side_effect=RuntimeError("synthetic"),
    ):
        report = await _report(hass, setup_integration)
    assert report.missing_count == 1
    assert len(events) == 1
    assert "repairs failed: RuntimeError" in caplog.text


async def test_add_event_error_code_is_sanitized_at_the_tracker(
    hass: HomeAssistant, setup_integration: MockConfigEntry, events: list[Event]
) -> None:
    report = await _report(hass, setup_integration)
    node = report.results[0].node
    tracker = setup_integration.runtime_data.sync_manager._tracker
    assert tracker is not None
    await tracker.async_add_attempts(
        report,
        [
            DeviceApplyResult(
                node, ApplyOutcome.FAILED, error_code="bad code 192.0.2.7 fe80::1"
            )
        ],
    )
    adds = [e for e in events if e.data["reason"] == "add"]
    assert adds[0].data["error_code"] == "OTHER"


# ------------------------------------------------------- automatic sync path


async def test_automatic_report_run_emits_the_change_event(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    _set_options(hass, setup_integration, **{OPT_AUTO_SYNC: True})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass)
    # The run is a background task; its fabric reads run in gathered tasks.
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [e.data["reason"] for e in events] == ["missing_changed"]
    assert events[0].data["new_missing"] == [GLOBE]


@pytest.mark.usefixtures("single_auto_observation")
async def test_automatic_add_run_emits_the_add_event(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    events: list[Event],
) -> None:
    _set_options(
        hass,
        setup_integration,
        **{CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True},
    )
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass)
    # The run is a background task; its fabric reads run in gathered tasks.
    await hass.async_block_till_done(wait_background_tasks=True)
    adds = [e for e in events if e.data["reason"] == "add"]
    assert [(e.data["device"], e.data["outcome"]) for e in adds] == [(GLOBE, "added")]
