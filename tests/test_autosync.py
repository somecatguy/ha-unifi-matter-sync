"""v0.4.0: optional automatic sync, off by default. Fakes and timers only."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification as pn
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er, issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync.autosync import AutoSync, auto_interval
from custom_components.unifi_matter_sync.const import (
    AUTO_NOTIFICATION_ID,
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_AUTO_SYNC_PAUSED,
    ISSUE_CERTIFICATE_CHANGED,
    NOTIFICATION_ID,
    OPT_AUTO_SYNC,
    OPT_AUTO_SYNC_INTERVAL,
    OPT_HEALTH_INTERVAL,
    OPT_HEALTH_POLLING,
    OPT_IGNORED_DEVICES,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.unifi.api import (
    AddResult,
    AddStatus,
    MatterNode,
    UnifiAddInProgress,
    UnifiAddOutcomeUnknown,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiCommissioningFailed,
    UnifiConnectionError,
    UnifiWriteUnsupported,
)

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_MANUAL_CODE,
    FAKE_QR_CODE,
    FakeMatterClient,
    FakeUnifiClient,
    code_leaks,
    configure_confirming,
    flat_schema,
)

# These tests cover what an automatic run does once an add is allowed; the
# #62 debounce (two runs, ten minutes) is tested on its own in
# test_autosync_debounce.py, so here one run settles an absence.
pytestmark = pytest.mark.usefixtures("single_auto_observation")

FIVE = timedelta(minutes=5)
HOUR = timedelta(hours=1)
UNIFI_FACTORY = "custom_components.unifi_matter_sync.async_create_unifi_client"


def _auto(entry: MockConfigEntry) -> AutoSync:
    auto: AutoSync = entry.runtime_data.auto_sync
    return auto


async def _set(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _runs(entry: MockConfigEntry) -> list[str | None]:
    runs: list[str | None] = []
    auto = _auto(entry)
    auto.async_add_listener(lambda: runs.append(auto.state.result))
    return runs


@pytest.fixture
async def api_auto(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    """Write mode api with automatic sync on (first run 5 minutes away)."""
    await _set(
        hass,
        setup_integration,
        **{CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True},
    )
    return setup_integration


# ------------------------------------------------------------ scheduling


async def test_off_by_default_schedules_nothing(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Thread health polling has its own schedule and tests; off here so that
    # any UniFi call would come from automatic sync.
    await _set(hass, setup_integration, **{OPT_HEALTH_POLLING: False})
    assert _auto(setup_integration).scheduled is False
    await _advance(hass, freezer, timedelta(days=2))
    assert fake_unifi.calls == ["login"]
    assert setup_integration.runtime_data.coordinator.update_interval is None


async def test_first_run_after_5_minutes_then_every_interval(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    runs = _runs(setup_integration)
    await _set(hass, setup_integration, **{OPT_AUTO_SYNC: True})
    assert _auto(setup_integration).scheduled is True
    await _advance(hass, freezer, timedelta(minutes=4, seconds=59))
    assert runs == []
    await _advance(hass, freezer, timedelta(seconds=1))
    assert runs == ["report"]
    await _advance(hass, freezer, HOUR - timedelta(seconds=1))
    assert runs == ["report"]
    await _advance(hass, freezer, timedelta(seconds=1))
    await _advance(hass, freezer, HOUR)
    assert runs == ["report", "report", "report"]


async def test_changing_the_interval_reschedules(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    runs = _runs(setup_integration)
    await _set(
        hass, setup_integration, **{OPT_AUTO_SYNC: True, OPT_AUTO_SYNC_INTERVAL: "15"}
    )
    await _advance(hass, freezer, FIVE)
    await _advance(hass, freezer, timedelta(minutes=15))
    assert len(runs) == 2
    await _set(hass, setup_integration, **{OPT_AUTO_SYNC_INTERVAL: "360"})
    await _advance(hass, freezer, FIVE)
    assert len(runs) == 3
    await _advance(hass, freezer, timedelta(minutes=15))
    await _advance(hass, freezer, timedelta(hours=5))
    assert len(runs) == 3
    await _advance(hass, freezer, timedelta(minutes=45))
    assert len(runs) == 4


async def test_unrelated_option_change_does_not_reschedule(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    runs = _runs(setup_integration)
    await _set(hass, setup_integration, **{OPT_AUTO_SYNC: True})
    await _advance(hass, freezer, timedelta(minutes=4))
    await _set(hass, setup_integration, **{OPT_IGNORED_DEVICES: ["9"]})
    await _advance(hass, freezer, timedelta(minutes=1))
    assert len(runs) == 1


@pytest.mark.parametrize(
    ("key", "expected"),
    [("15", 15), ("60", 60), ("360", 360), ("1440", 1440), ("7", 60), (None, 60)],
)
def test_interval_choices(key: str | None, expected: int) -> None:
    options = {} if key is None else {OPT_AUTO_SYNC_INTERVAL: key}
    assert auto_interval(options) == timedelta(minutes=expected)


async def test_toggling_off_cancels(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Health polling off, so every UniFi call here is automatic sync.
    await _set(
        hass, setup_integration, **{OPT_AUTO_SYNC: True, OPT_HEALTH_POLLING: False}
    )
    await _advance(hass, freezer, FIVE)
    calls = len(fake_unifi.calls)
    await _set(hass, setup_integration, **{OPT_AUTO_SYNC: False})
    assert _auto(setup_integration).scheduled is False
    await _advance(hass, freezer, timedelta(days=1))
    assert len(fake_unifi.calls) == calls


async def test_unload_cancels(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _set(hass, setup_integration, **{OPT_AUTO_SYNC: True})
    auto = _auto(setup_integration)
    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    assert setup_integration.state is ConfigEntryState.NOT_LOADED
    assert auto.scheduled is False
    calls = len(fake_unifi.calls)
    await _advance(hass, freezer, timedelta(days=1))
    assert len(fake_unifi.calls) == calls


async def test_busy_lock_skips_the_tick(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    runs = _runs(setup_integration)
    await _set(hass, setup_integration, **{OPT_AUTO_SYNC: True})
    manager = setup_integration.runtime_data.sync_manager
    async with manager.async_exclusive():
        await _advance(hass, freezer, FIVE)
    assert runs == []
    assert "info" not in fake_unifi.calls
    # The schedule survives: the next interval runs.
    await _advance(hass, freezer, HOUR)
    assert runs == ["report"]


async def test_runs_never_overlap(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    release = asyncio.Event()
    fake_unifi.on_add = release.wait
    freezer.tick(FIVE)
    async_fire_time_changed(hass)
    # The fabric reads run in gathered tasks that block_till_done does not
    # track, so wait (bounded) until the run holds at the add.
    for _ in range(100):
        await hass.async_block_till_done()
        if fake_unifi.calls.count("add"):
            break
        await asyncio.sleep(0)
    assert fake_unifi.calls.count("add") == 1
    task = _auto(api_auto)._task
    freezer.tick(HOUR)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert _auto(api_auto)._task is task
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert fake_unifi.calls.count("add") == 1


async def test_manual_runs_have_no_delay(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
) -> None:
    runs = _runs(setup_integration)
    await _set(hass, setup_integration, **{OPT_AUTO_SYNC: True})
    response = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert response is not None and response["missing"] == 1
    assert setup_integration.runtime_data.coordinator.data is not None
    assert runs == []


# ------------------------------------------------------------ what a tick does


async def test_report_only_means_plan_only(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _set(
        hass,
        setup_integration,
        **{CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY, OPT_AUTO_SYNC: True},
    )
    await _advance(hass, freezer, FIVE)
    assert _auto(setup_integration).state.result == "report"
    assert "add" not in fake_unifi.calls
    assert fake_matter_client.open_calls == []
    assert setup_integration.runtime_data.coordinator.data.missing_count == 1
    assert NOTIFICATION_ID in pn._async_get_or_create_notifications(hass)


async def test_api_adds_exactly_one_device_per_tick(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {"node_id": 21, "name": "Extra A", "vendor": "Ex", "model": "EXTRA A"},
            {"node_id": 22, "name": "Extra B", "vendor": "Ex", "model": "EXTRA B"},
        ],
    )
    freezer.tick(HOUR)  # past the pending window of the new nodes
    await _set(hass, api_auto, **{OPT_AUTO_SYNC: False})
    await _set(hass, api_auto, **{OPT_AUTO_SYNC: True})
    await _advance(hass, freezer, FIVE)
    assert fake_unifi.add_names == ["Globe lamp"]
    await _advance(hass, freezer, HOUR)
    assert fake_unifi.add_names == ["Globe lamp", "Extra A"]
    await _advance(hass, freezer, HOUR)
    assert fake_unifi.add_names == ["Globe lamp", "Extra A", "Extra B"]
    assert len(fake_matter_client.open_calls) == 3
    assert all(
        args == ((n,), {})
        for args, n in zip(fake_matter_client.open_call_args, (6, 21, 22), strict=True)
    )


async def test_success_keeps_adds_enabled_and_notifies(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _advance(hass, freezer, FIVE)
    store = api_auto.runtime_data.store
    assert store.auto_pause is None
    assert "6" in store.added
    assert _auto(api_auto).state.result == "added"
    notes = pn._async_get_or_create_notifications(hass)
    assert notes[AUTO_NOTIFICATION_ID]["message"] == "Globe lamp: added"
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED) is None


FAILURES = [
    pytest.param(
        {"add": UnifiCommissioningFailed("COMMISSIONING_REJECTED")},
        "failed",
        "COMMISSIONING_REJECTED",
        id="failed",
    ),
    pytest.param(
        {"open": RuntimeError("synthetic")}, "window_failed", None, id="window"
    ),
    pytest.param(
        {"add": UnifiAddOutcomeUnknown("UnifiConnectionError", 1000101)},
        "outcome_unknown",
        None,
        id="unknown",
    ),
    pytest.param(
        {"add": AddResult(success=False, node_id=1000101, status=AddStatus.TIMEOUT)},
        "timeout",
        None,
        id="timeout",
    ),
    pytest.param({"add": RuntimeError("synthetic")}, "error", None, id="error"),
    pytest.param(
        {"add": UnifiWriteUnsupported("http_403")},
        "write_unsupported",
        "http_403",
        id="write_unsupported",
    ),
]


def _script(
    failure: dict[str, Any], fake_unifi: FakeUnifiClient, matter: FakeMatterClient
) -> None:
    if "add" in failure:
        fake_unifi.add_outcomes = [failure["add"]]
    if "open" in failure:
        matter.open_exc = failure["open"]


@pytest.mark.parametrize(("failure", "reason", "code"), FAILURES)
async def test_each_failure_pauses_adds_and_reports_keep_running(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
    failure: dict[str, Any],
    reason: str,
    code: str | None,
) -> None:
    _script(failure, fake_unifi, fake_matter_client)
    await _advance(hass, freezer, FIVE)
    store = api_auto.runtime_data.store
    assert store.auto_pause == {"reason": reason, "code": code}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED)
    assert issue is not None
    # Issue 16: every entry specific issue names its entry.
    assert issue.translation_placeholders == {
        "reason": reason,
        "code": code or "none",
        "entry": "UniFi Matter Sync",
    }
    note = pn._async_get_or_create_notifications(hass)[AUTO_NOTIFICATION_ID]
    assert note["message"].startswith(
        f"Globe lamp: {reason}" + (f" ({code})" if code else "")
    )
    assert "synthetic" not in note["message"]
    adds = fake_unifi.calls.count("add")
    opens = len(fake_matter_client.open_calls)

    # Later runs only report; the failed device is also blocked as before.
    fake_matter_client.open_exc = None
    await _advance(hass, freezer, HOUR + timedelta(minutes=31))
    assert _auto(api_auto).state.result == "report"
    assert fake_unifi.calls.count("add") == adds
    assert len(fake_matter_client.open_calls) == opens

    # The pause survives a reload.
    with patch(UNIFI_FACTORY, return_value=fake_unifi):
        assert await hass.config_entries.async_reload(api_auto.entry_id)
        await hass.async_block_till_done()
    assert api_auto.runtime_data.store.auto_pause == {"reason": reason, "code": code}
    await _advance(hass, freezer, FIVE)
    assert fake_unifi.calls.count("add") == adds

    # Resume: the settings show the toggle off; saving it on resumes.
    result = await hass.config_entries.options.async_init(api_auto.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    schema = flat_schema(result["data_schema"])
    default = next(k for k in schema if k == OPT_AUTO_SYNC).default()
    assert default is False
    result = await configure_confirming(
        hass,
        result["flow_id"],
        {CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert api_auto.runtime_data.store.auto_pause is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED) is None
    assert api_auto.options[OPT_AUTO_SYNC] is True


async def test_in_progress_elsewhere_does_not_pause(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.add_outcomes = [UnifiAddInProgress()]
    await _advance(hass, freezer, FIVE)
    assert api_auto.runtime_data.store.auto_pause is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED) is None
    # The next run retries and adds.
    await _advance(hass, freezer, HOUR)
    assert fake_unifi.add_names == ["Globe lamp", "Globe lamp"]
    assert "6" in api_auto.runtime_data.store.added


async def test_saving_off_while_paused_keeps_the_pause(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # #40: before, any save cleared the pause and deleted its repair issue,
    # even when the user only changed another setting. Now only saving
    # Automatic sync on resumes.
    fake_unifi.add_outcomes = [UnifiCommissioningFailed("COMMISSIONING_REJECTED")]
    await _advance(hass, freezer, FIVE)
    pause = {"reason": "failed", "code": "COMMISSIONING_REJECTED"}
    assert api_auto.runtime_data.store.auto_pause == pause
    result = await hass.config_entries.options.async_init(api_auto.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_WRITE_MODE: WRITE_MODE_API, OPT_HEALTH_INTERVAL: 10},
    )
    await hass.async_block_till_done()
    assert api_auto.runtime_data.store.auto_pause == pause
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED)
    assert issue is not None
    assert issue.translation_placeholders == {
        "reason": "failed",
        "code": "COMMISSIONING_REJECTED",
        "entry": "UniFi Matter Sync",
    }
    assert api_auto.options[OPT_AUTO_SYNC] is False
    assert api_auto.options[OPT_HEALTH_INTERVAL] == 10
    assert _auto(api_auto).scheduled is False


# ------------------------------------------------- never added automatically


async def test_present_offline_is_never_auto_added(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.matter_nodes = [
        MatterNode(1000300, "1000300", "COMMISSIONED", None, 1, 2, "LAMPA Globe 1521lm")
    ]
    await _advance(hass, freezer, FIVE)
    assert _auto(api_auto).state.result == "nothing_added"
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_sleepy_device_is_never_auto_added(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Only the sleepy remote (node 7) is left as a candidate.
    await _set(hass, api_auto, **{OPT_IGNORED_DEVICES: ["6"]})
    await _advance(hass, freezer, FIVE)
    report = api_auto.runtime_data.coordinator.data
    remote = next(r for r in report.results if r.node.node_id == 7)
    assert remote.reason is not None and remote.reason.value == "sleepy"
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_unconfirmed_missing_is_never_auto_added(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Two Globe orphans would make it present_offline; one orphan for two
    # Globes makes both missing_unconfirmed.
    await _set(hass, api_auto, **{OPT_IGNORED_DEVICES: []})
    fake_unifi.matter_nodes = [
        MatterNode(1000300, "1000300", "COMMISSIONED", None, 1, 2, "LAMPA Globe 1521lm")
    ]
    matter_entry = hass.config_entries.async_entries("matter")[0]
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": 11,
                "name": "Second globe",
                "vendor": "IKEA of Sweden",
                "model": "LAMPA Globe 1521lm",
            }
        ],
    )
    freezer.tick(HOUR)
    await _advance(hass, freezer, FIVE)
    report = api_auto.runtime_data.coordinator.data
    assert sum(1 for r in report.results if r.unconfirmed) == 2
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_latched_tick_only_reports(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await api_auto.runtime_data.store.async_latch_write("http_403", "11.0.104")
    await _advance(hass, freezer, FIVE)
    assert _auto(api_auto).state.result == "report"
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_version_gate_blocks_auto_adds(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.version = "99.0.1"
    await _set(hass, api_auto, allow_untested_version=True)
    await _advance(hass, freezer, FIVE)
    assert _auto(api_auto).state.result == "blocked"
    assert fake_matter_client.open_calls == []
    assert api_auto.runtime_data.store.auto_pause is None


# ------------------------------------------------------------ robustness


async def test_failing_tick_keeps_the_schedule(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    runs = _runs(setup_integration)
    await _set(hass, setup_integration, **{OPT_AUTO_SYNC: True})
    fake_unifi.info_exc = UnifiConnectionError("synthetic detail")
    await _advance(hass, freezer, FIVE)
    assert runs == ["error"]
    assert "synthetic detail" not in caplog.text
    fake_unifi.info_exc = None
    await _advance(hass, freezer, HOUR)
    assert runs == ["error", "report"]


async def test_matter_unavailable_tick_is_an_error_not_a_pause(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_matter_client.get_nodes_exc = RuntimeError("synthetic")
    await _advance(hass, freezer, FIVE)
    assert _auto(api_auto).state.result == "error"
    assert api_auto.runtime_data.store.auto_pause is None


@pytest.mark.parametrize(
    ("error", "issue"),
    [(UnifiAuthError(), None), (UnifiCertificateChanged(), ISSUE_CERTIFICATE_CHANGED)],
)
async def test_auth_errors_start_reauth(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
    error: Exception,
    issue: str | None,
) -> None:
    await _set(hass, setup_integration, **{OPT_AUTO_SYNC: True})
    fake_unifi.info_exc = error
    await _advance(hass, freezer, FIVE)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
    if issue:
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue)
    assert _auto(setup_integration).state.result == "error"


# ------------------------------------------------------------ visibility


async def test_sensor_and_notifications_hold_no_secrets(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{api_auto.entry_id}_last_auto_sync"
    )
    assert entity_id
    state = hass.states.get(entity_id)
    assert state is not None and state.state == "unknown"
    await _advance(hass, freezer, FIVE)
    state = hass.states.get(entity_id)
    assert state is not None and state.state != "unknown"
    assert state.attributes["device_class"] == "timestamp"
    assert state.attributes["result"] == "added"
    assert state.attributes["adds_paused"] is False
    texts = [json.dumps(dict(state.attributes), default=str)]
    texts += [
        n["message"] for n in pn._async_get_or_create_notifications(hass).values()
    ]
    diag = await async_get_config_entry_diagnostics(hass, api_auto)
    assert diag["auto_sync"]["enabled"] is True
    assert diag["auto_sync"]["last_result"] == "added"
    texts.append(json.dumps(diag, default=str))
    for text in texts:
        assert FAKE_MANUAL_CODE not in text
        assert FAKE_QR_CODE not in text
        assert code_leaks(text) == []
        assert "fd00" not in text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("COMMISSIONING_REJECTED", "COMMISSIONING_REJECTED"),
        ("unknown_status:OTHER", "unknown_status:OTHER"),
        ("bad code with spaces", "OTHER"),
        ("x" * 65, "OTHER"),
        (42, "OTHER"),
    ],
)
def test_sanitize_code(value: object, expected: str | None) -> None:
    from custom_components.unifi_matter_sync.autosync import sanitize_code

    assert sanitize_code(value) == expected


async def test_auth_error_during_an_auto_add_reauths_and_pauses(
    hass: HomeAssistant,
    api_auto: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.add_outcomes = [
        UnifiAddOutcomeUnknown("UnifiAuthError", 1000101, cause=UnifiAuthError())
    ]
    await _advance(hass, freezer, FIVE)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
    assert api_auto.runtime_data.store.auto_pause == {
        "reason": "outcome_unknown",
        "code": None,
    }


async def test_write_mode_from_setup_data_is_honoured(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Write mode api chosen at setup (entry data), options never saved.
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, CONF_WRITE_MODE: WRITE_MODE_API},
        options={OPT_AUTO_SYNC: True},
    )
    with patch(UNIFI_FACTORY, return_value=fake_unifi):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    await _advance(hass, freezer, FIVE)
    assert fake_unifi.add_names == ["Globe lamp"]
