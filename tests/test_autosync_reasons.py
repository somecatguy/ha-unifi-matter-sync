"""Issue 78: the Last automatic sync sensor says why a run added nothing.

Run level hold and adds off reasons, and per missing device the outcome,
the reason, the observation count and the earliest time the debounce allows
an add. Names are sanitised, nothing else identifies a device. Fakes and
synthetic data only.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync.autosync import (
    MAX_EXPLAINED_DEVICES,
    earliest_add,
    explain_run,
)
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    OPT_AUTO_SYNC,
    OPT_AUTO_SYNC_INTERVAL,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from custom_components.unifi_matter_sync.models import (
    ApplyOutcome,
    DeviceApplyResult,
    HaMatterNode,
    MatchResult,
    MatchState,
    SyncReport,
)
from custom_components.unifi_matter_sync.sensor import LastAutoSyncSensor
from custom_components.unifi_matter_sync.sync import (
    ADD_RECORD_MESSAGE,
    ADD_RECORD_REPORT_MESSAGE,
)
from custom_components.unifi_matter_sync.unifi.api import UnifiConnectionError

from .fakes import FakeMatterClient, FakeUnifiClient, code_leaks, commissioned_nodes

FIVE = timedelta(minutes=5)
FIFTEEN = timedelta(minutes=15)
GLOBE = "6"


async def _set(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _attrs(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_last_auto_sync"
    )
    assert entity_id
    state = hass.states.get(entity_id)
    assert state is not None
    return dict(state.attributes)


def _device(attrs: dict[str, Any], name: str) -> dict[str, Any]:
    return next(d for d in attrs["devices"] if d["name"] == name)


@pytest.fixture
async def auto15(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> MockConfigEntry:
    """Write mode api, automatic sync every 15 minutes, healthy console."""
    fake_unifi.matter_nodes = commissioned_nodes(fake_unifi.clients)
    await _set(
        hass,
        setup_integration,
        **{
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_AUTO_SYNC: True,
            OPT_AUTO_SYNC_INTERVAL: "15",
        },
    )
    return setup_integration


async def test_first_run_explains_the_debounce(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    porch = next(n for n in fake_matter_client.nodes if n.node_id == 5)
    porch.available = False
    await _advance(hass, freezer, FIVE)
    attrs = _attrs(hass, auto15)
    assert attrs["result"] == "nothing_added"
    assert attrs["hold_reason"] is None
    assert attrs["adds_off_reason"] is None
    globe = _device(attrs, "Globe lamp")
    run_at = auto15.runtime_data.auto_sync.state.last_run
    assert globe == {
        "name": "Globe lamp",
        "outcome": "not_settled",
        "reason": "debounce",
        "observations": 1,
        "earliest_add": (run_at + FIFTEEN).isoformat(),
    }
    # Sleepy and unavailable Thread devices are listed with their reason.
    assert _device(attrs, "Remote")["reason"] == "sleepy"
    # Battery powered and offline: the sleepy rule comes first.
    assert _device(attrs, "Smoke detector")["reason"] == "sleepy"
    # An offline mains powered Thread device is listed as unavailable.
    assert _device(attrs, "Porch lamp")["reason"] == "unavailable"
    assert attrs["devices_not_listed"] == 0
    # The next run, at that time, adds it.
    await _advance(hass, freezer, FIFTEEN)
    attrs = _attrs(hass, auto15)
    assert fake_unifi.add_names == ["Globe lamp"]
    assert _device(attrs, "Globe lamp")["outcome"] == "added"
    assert _device(attrs, "Globe lamp")["earliest_add"] is None


@pytest.mark.parametrize(
    ("setup", "hold"),
    [
        ("restarted", "console_restarted"),
        ("uptime", "uptime_unknown"),
        ("node_list", "node_list_unreadable"),
        ("empty", "empty_node_list"),
        ("fabric", "no_fabric"),
        ("untested", "blocked"),
    ],
)
async def test_each_hold_reason_is_shown(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
    setup: str,
    hold: str,
) -> None:
    if setup == "restarted":
        fake_unifi.started_at = dt_util.utcnow()
    elif setup == "uptime":
        fake_unifi.started_at = None
    elif setup == "node_list":
        fake_unifi.nodes_exc = UnifiConnectionError("synthetic")
    elif setup == "empty":
        fake_unifi.matter_nodes = []
    elif setup == "untested":
        fake_unifi.version = "0.0.1"
    with (
        patch(
            "custom_components.unifi_matter_sync.matter_source.current_fabric",
            return_value=None,
        )
        if setup == "fabric"
        else patch.dict({})
    ):
        await _advance(hass, freezer, FIVE)
    attrs = _attrs(hass, auto15)
    assert attrs["hold_reason"] == hold
    assert attrs["result"] in ("nothing_added", "blocked")
    assert "add" not in fake_unifi.calls
    if setup != "untested":
        globe = _device(attrs, "Globe lamp")
        assert globe["outcome"] == "not_settled"
        assert globe["reason"] == hold
        assert globe["observations"] == 0
        assert globe["earliest_add"] is not None


async def test_add_record_is_explained_on_the_sensor_and_in_the_report(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    store = auto15.runtime_data.store
    await store.async_record_added(GLOBE, dt_util.utcnow(), None, "11.0.104", None)
    await _advance(hass, freezer, FIVE)
    attrs = _attrs(hass, auto15)
    globe = _device(attrs, "Globe lamp")
    assert (globe["outcome"], globe["reason"]) == ("skipped", "add_record")
    assert globe["earliest_add"] is None
    report = auto15.runtime_data.coordinator.data
    assert f"Globe lamp: already_added, {ADD_RECORD_MESSAGE}" in report.apply_lines
    # A plain report says it in the device row as well.
    response = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert response is not None
    row = next(d for d in response["devices"] if d["name"] == "Globe lamp")
    assert ADD_RECORD_REPORT_MESSAGE in row["message"]
    assert "add" not in fake_unifi.calls


@pytest.mark.parametrize(
    ("change", "off"),
    [
        ({CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY}, "report_only"),
        ("pause", "adds_paused"),
        ("latch", "write_latched"),
    ],
)
async def test_adds_off_reason_and_debounce_are_shown(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    change: Any,
    off: str,
) -> None:
    store = auto15.runtime_data.store
    if change == "pause":
        await store.async_pause_auto("failed", None)
    elif change == "latch":
        await store.async_latch_write("http_403", "11.0.104")
    else:
        await _set(hass, auto15, **change)
    await _advance(hass, freezer, FIVE)
    attrs = _attrs(hass, auto15)
    assert attrs["result"] == "report"
    assert attrs["adds_off_reason"] == off
    assert attrs["hold_reason"] is None
    globe = _device(attrs, "Globe lamp")
    assert (globe["outcome"], globe["reason"]) == ("skipped", off)
    assert globe["observations"] == 1
    assert globe["earliest_add"] is not None


async def test_attributes_hold_no_ids_codes_or_addresses(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _advance(hass, freezer, FIVE)
    text = json.dumps(_attrs(hass, auto15), default=str)
    assert code_leaks(text) == []
    assert "fd00" not in text
    for device in _attrs(hass, auto15)["devices"]:
        assert set(device) == {
            "name",
            "outcome",
            "reason",
            "observations",
            "earliest_add",
        }


def test_device_list_is_kept_out_of_the_recorder() -> None:
    assert "devices" in LastAutoSyncSensor._unrecorded_attributes


# ------------------------------------------------------------------ unit


NOW = datetime(2026, 1, 1, 12, 0, tzinfo=dt_util.UTC)


def _node(node_id: int, name: str) -> HaMatterNode:
    return HaMatterNode(
        node_id=node_id,
        name=name,
        vendor="Example Co",
        model="EXAMPLE MODEL",
        available=True,
        is_sleepy=False,
        is_bridge=False,
        is_thread=True,
        is_test_node=False,
        ha_device_id=None,
    )


class _Manager:
    def __init__(self, hold: str | None = None) -> None:
        self.auto_hold = hold

    def auto_observations(self, key: str) -> tuple[int, datetime | None]:
        return (1, NOW) if key == "1" else (0, None)

    def readd_waiting(self, key: str) -> bool:
        return False

    def add_skip_reason(self, result: MatchResult, now: datetime) -> Any:
        if result.node.node_id == 2:
            return DeviceApplyResult(result.node, ApplyOutcome.PENDING_RETRY)
        return None


def _report(results: list[MatchResult], blocked: str | None = None) -> SyncReport:
    return SyncReport(
        created_at=NOW,
        controller_version="11.0.104",
        results=tuple(results),
        blocked_reason=blocked,
    )


def test_earliest_add() -> None:
    hour = timedelta(hours=1)
    assert earliest_add(1, NOW, NOW, FIFTEEN) == NOW + FIFTEEN
    assert earliest_add(0, None, NOW, FIFTEEN) == NOW + 2 * FIFTEEN
    assert earliest_add(0, None, NOW, timedelta(minutes=5)) == NOW + timedelta(
        minutes=15
    )
    assert earliest_add(2, NOW, NOW + FIVE, FIVE) == NOW + 2 * FIVE
    assert earliest_add(1, NOW, NOW, hour) == NOW + hour


def test_report_run_rows_are_explained() -> None:
    results = [
        MatchResult(_node(1, "Lamp [one](x)"), MatchState.MISSING),
        MatchResult(_node(2, "Pending lamp"), MatchState.MISSING),
        MatchResult(_node(3, "Unsure lamp"), MatchState.MISSING, unconfirmed=True),
        MatchResult(_node(4, "Stale lamp"), MatchState.STALE_UNIFI_FABRIC),
        MatchResult(_node(5, "Fine lamp"), MatchState.MATCHED),
        MatchResult(_node(6, "Bridge"), MatchState.SKIPPED),
    ]
    hold, devices, cut = explain_run(
        _Manager(),  # type: ignore[arg-type]
        _report(results),
        None,
        "report_only",
        NOW,
        FIFTEEN,
    )
    assert hold is None and cut == 0
    summary = [(d["name"], d["outcome"], d["reason"]) for d in devices]
    assert summary == [
        ("Lamp one x", "skipped", "report_only"),
        ("Pending lamp", "skipped", "pending_attempt"),
        ("Unsure lamp", "skipped", "missing_unconfirmed"),
        ("Stale lamp", "stale_unifi_fabric", None),
    ]
    assert devices[0]["earliest_add"] == (NOW + FIFTEEN).isoformat()


def test_blocked_write_run_and_held_rows() -> None:
    results = [MatchResult(_node(1, "Lamp"), MatchState.MISSING)]
    hold, devices, _ = explain_run(
        _Manager(),  # type: ignore[arg-type]
        _report(results, blocked="synthetic"),
        (),
        None,
        NOW,
        FIFTEEN,
    )
    assert hold == "blocked"
    assert [(d["outcome"], d["reason"]) for d in devices] == [
        ("not_settled", "blocked")
    ]


def test_write_run_outcomes_and_the_cap() -> None:
    nodes = [_node(100 + i, f"Lamp {i}") for i in range(MAX_EXPLAINED_DEVICES + 5)]
    devices = (
        DeviceApplyResult(nodes[0], ApplyOutcome.FAILED, error_code="SYNTHETIC"),
        DeviceApplyResult(nodes[1], ApplyOutcome.FABRIC_UNKNOWN),
        DeviceApplyResult(nodes[2], ApplyOutcome.NOT_ATTEMPTED),
        DeviceApplyResult(nodes[3], ApplyOutcome.NOT_SETTLED),
        *(DeviceApplyResult(n, ApplyOutcome.ALREADY_ADDED) for n in nodes[4:]),
    )
    results = [MatchResult(n, MatchState.MISSING) for n in nodes]
    hold, listed, cut = explain_run(
        _Manager("console_restarted"),  # type: ignore[arg-type]
        _report(results),
        devices,
        None,
        NOW,
        FIFTEEN,
    )
    assert hold == "console_restarted"
    assert len(listed) == MAX_EXPLAINED_DEVICES
    assert cut == 5
    assert [(d["outcome"], d["reason"]) for d in listed[:5]] == [
        ("failed", None),
        ("fabric_unknown", None),
        ("skipped", "one_add_per_run"),
        ("not_settled", "console_restarted"),
        ("skipped", "add_record"),
    ]
    assert "SYNTHETIC" not in json.dumps(listed)


async def test_run_with_auto_sync_off_says_so(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    auto = setup_integration.runtime_data.auto_sync
    await auto.async_run()
    assert auto.state.result == "report"
    assert auto.state.adds_off_reason == "auto_sync_off"


def test_earliest_add_is_a_lower_bound_on_the_span() -> None:
    """With the shortest interval the span never binds: two runs decide."""
    interval = timedelta(minutes=15)
    assert earliest_add(0, None, NOW, interval) == NOW + 2 * interval
    assert earliest_add(1, NOW - interval, NOW, interval) == NOW + interval
    # A longer span than the run spacing still waits for it.
    assert earliest_add(1, NOW - timedelta(minutes=1), NOW, interval) == NOW + interval
