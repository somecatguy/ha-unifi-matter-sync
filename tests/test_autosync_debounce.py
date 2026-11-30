"""#62: automatic adds are debounced; manual runs are not. Fakes and timers.

Real debounce values: two consecutive automatic runs that confirm a device
missing, at least 10 minutes apart, the same UniFi node count, no console
restart in between and a console uptime of at least 15 minutes.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync.const import (
    AUTO_ADD_MIN_RUNS,
    AUTO_ADD_MIN_SPAN,
    CONF_WRITE_MODE,
    CONSOLE_MIN_UPTIME,
    DOMAIN,
    OPT_AUTO_SYNC,
    OPT_AUTO_SYNC_INTERVAL,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.models import ApplyOutcome, MatchState
from custom_components.unifi_matter_sync.unifi.api import (
    MatterNode,
    UnifiConnectionError,
)

from .fakes import FakeMatterClient, FakeUnifiClient, commissioned_nodes

FIVE = timedelta(minutes=5)
FIFTEEN = timedelta(minutes=15)
HOUR = timedelta(hours=1)
GLOBE = 6


def test_defaults() -> None:
    assert AUTO_ADD_MIN_RUNS == 2
    assert timedelta(minutes=10) == AUTO_ADD_MIN_SPAN
    assert timedelta(minutes=15) == CONSOLE_MIN_UPTIME


async def _set(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _globe_outcome(entry: MockConfigEntry) -> str | None:
    report = entry.runtime_data.coordinator.data
    for line in report.apply_lines:
        if line.startswith("Globe lamp: "):
            return str(line.removeprefix("Globe lamp: "))
    return None


def _globe_state(entry: MockConfigEntry) -> MatchState:
    report = entry.runtime_data.coordinator.data
    return next(r.state for r in report.results if r.node.node_id == GLOBE)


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


def _globe_node(client: FakeMatterClient) -> Any:
    return next(n for n in client.nodes if n.node_id == GLOBE)


async def test_missing_in_one_run_only_is_not_added(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _advance(hass, freezer, FIVE)
    assert _globe_state(auto15) is MatchState.MISSING
    assert _globe_outcome(auto15) == ApplyOutcome.NOT_SETTLED.value
    assert "add" not in fake_unifi.calls
    assert fake_matter_client.open_calls == []
    # The run still published its report and nothing paused.
    assert auto15.runtime_data.store.auto_pause is None
    assert auto15.runtime_data.auto_sync.state.result == "nothing_added"


async def test_missing_in_two_runs_15_minutes_apart_is_added_once(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _advance(hass, freezer, FIVE)
    assert "add" not in fake_unifi.calls
    await _advance(hass, freezer, FIFTEEN)
    assert fake_unifi.add_names == ["Globe lamp"]
    assert len(fake_matter_client.open_calls) == 1
    assert "6" in auto15.runtime_data.store.added


async def test_a_run_in_between_that_does_not_confirm_restarts_the_count(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Missing, then not confirmed missing (a transient state, here the node
    # is unavailable for one run), then missing again: two runs in total,
    # but not consecutive, so no add.
    await _advance(hass, freezer, FIVE)
    _globe_node(fake_matter_client).available = False
    await _advance(hass, freezer, FIFTEEN)
    assert _globe_state(auto15) is MatchState.SKIPPED
    _globe_node(fake_matter_client).available = True
    await _advance(hass, freezer, FIFTEEN)
    assert _globe_outcome(auto15) == ApplyOutcome.NOT_SETTLED.value
    assert "add" not in fake_unifi.calls
    await _advance(hass, freezer, FIFTEEN)
    assert fake_unifi.add_names == ["Globe lamp"]


async def test_two_runs_less_than_10_minutes_apart_are_not_enough(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    manager = auto15.runtime_data.sync_manager
    await _set(hass, auto15, **{OPT_AUTO_SYNC: False})
    await manager.async_apply(None, max_devices=1, confirm=True, automatic=True)
    freezer.tick(timedelta(minutes=9))
    applied = await manager.async_apply(
        None, max_devices=1, confirm=True, automatic=True
    )
    (globe,) = [d for d in applied.devices if d.node.node_id == GLOBE]
    assert globe.outcome is ApplyOutcome.NOT_SETTLED
    assert "2 in a row at least 10 minutes apart" in globe.message
    freezer.tick(timedelta(minutes=1))
    await manager.async_apply(None, max_devices=1, confirm=True, automatic=True)
    assert fake_unifi.add_names == ["Globe lamp"]


async def test_recent_console_restart_holds_automatic_adds(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # The Network application started 2 minutes before the first run.
    fake_unifi.started_at = dt_util.utcnow() + timedelta(minutes=3)
    await _advance(hass, freezer, FIVE)
    report = auto15.runtime_data.coordinator.data
    assert report is not None and report.missing_count == 1
    assert _globe_outcome(auto15) == ApplyOutcome.NOT_SETTLED.value
    # Uptime 17 minutes: counts as the first observation only.
    await _advance(hass, freezer, FIFTEEN)
    assert "add" not in fake_unifi.calls
    await _advance(hass, freezer, FIFTEEN)
    assert fake_unifi.add_names == ["Globe lamp"]
    assert len(fake_matter_client.open_calls) == 1


async def test_restart_between_two_runs_restarts_the_count(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _set(hass, auto15, **{OPT_AUTO_SYNC_INTERVAL: "60"})
    await _advance(hass, freezer, FIVE)
    # Restart 40 minutes before the next run: its uptime is above the
    # threshold but shorter than the time since the first observation.
    fake_unifi.started_at = dt_util.utcnow() + timedelta(minutes=20)
    await _advance(hass, freezer, HOUR)
    assert _globe_outcome(auto15) == ApplyOutcome.NOT_SETTLED.value
    assert "add" not in fake_unifi.calls
    await _advance(hass, freezer, HOUR)
    assert fake_unifi.add_names == ["Globe lamp"]


async def test_unknown_uptime_never_adds_automatically(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.started_at = None
    for _ in range(4):
        await _advance(hass, freezer, FIFTEEN)
    assert _globe_outcome(auto15) == ApplyOutcome.NOT_SETTLED.value
    manager = auto15.runtime_data.sync_manager
    await _set(hass, auto15, **{OPT_AUTO_SYNC: False})
    applied = await manager.async_apply(
        None, max_devices=1, confirm=True, automatic=True
    )
    (globe,) = [d for d in applied.devices if d.node.node_id == GLOBE]
    assert globe.message == "no automatic add: UniFi did not report its uptime"
    assert "add" not in fake_unifi.calls
    assert fake_matter_client.open_calls == []
    assert auto15.runtime_data.coordinator.data.missing_count == 1


async def test_empty_node_list_with_thread_clients_holds(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.matter_nodes = []
    for _ in range(4):
        await _advance(hass, freezer, FIFTEEN)
    lines = auto15.runtime_data.coordinator.data.apply_lines
    assert "Globe lamp: not_settled" in lines
    assert "add" not in fake_unifi.calls
    assert fake_matter_client.open_calls == []


async def test_unreadable_node_list_holds(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    manager = auto15.runtime_data.sync_manager
    await _set(hass, auto15, **{OPT_AUTO_SYNC: False})
    await manager.async_apply(None, max_devices=1, confirm=True, automatic=True)
    fake_unifi.nodes_exc = UnifiConnectionError("synthetic")
    freezer.tick(FIFTEEN)
    held = await manager.async_apply(None, max_devices=1, confirm=True, automatic=True)
    (globe,) = [d for d in held.devices if d.node.node_id == GLOBE]
    assert globe.message == (
        "no automatic add: UniFi's Matter node list could not be read"
    )
    fake_unifi.nodes_exc = None
    freezer.tick(FIFTEEN)
    # The unreadable run ended the streak: this is observation one again.
    applied = await manager.async_apply(
        None, max_devices=1, confirm=True, automatic=True
    )
    assert "add" not in fake_unifi.calls
    (globe,) = [d for d in applied.devices if d.node.node_id == GLOBE]
    assert globe.outcome is ApplyOutcome.NOT_SETTLED


async def test_run_count_is_enforced(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # With the defaults the span already implies two runs; a higher run
    # count shows the run rule is enforced on its own.
    with patch("custom_components.unifi_matter_sync.sync.AUTO_ADD_MIN_RUNS", 3):
        await _advance(hass, freezer, FIVE)
        await _advance(hass, freezer, FIFTEEN)
        assert "add" not in fake_unifi.calls
        await _advance(hass, freezer, FIFTEEN)
        assert fake_unifi.add_names == ["Globe lamp"]


async def test_changed_node_count_restarts_the_count(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _advance(hass, freezer, FIVE)
    fake_unifi.matter_nodes.append(
        MatterNode(2100000, None, "FAILED", "SYNTHETIC", 1700000200000, None)
    )
    await _advance(hass, freezer, FIFTEEN)
    assert "add" not in fake_unifi.calls
    await _advance(hass, freezer, FIFTEEN)
    assert fake_unifi.add_names == ["Globe lamp"]


async def test_report_only_runs_count_as_observations(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Automatic reports while adds are paused still observe; after resuming
    # the absence is already settled.
    await auto15.runtime_data.store.async_pause_auto("failed", None)
    await _advance(hass, freezer, FIVE)
    await _advance(hass, freezer, FIFTEEN)
    assert "add" not in fake_unifi.calls
    await auto15.runtime_data.store.async_clear_auto_pause()
    await _advance(hass, freezer, FIFTEEN)
    assert fake_unifi.add_names == ["Globe lamp"]


async def test_manual_runs_are_not_debounced(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    # Fresh console restart and an empty node list: an automatic run would
    # hold, a manual run decides on this one report as before.
    fake_unifi.started_at = dt_util.utcnow()
    fake_unifi.matter_nodes = []
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"dry_run": False, "confirm": True},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    assert fake_unifi.add_names == ["Globe lamp"]


async def test_manual_runs_do_not_feed_the_debounce(
    hass: HomeAssistant,
    auto15: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _set(hass, auto15, **{OPT_AUTO_SYNC: False})
    manager = auto15.runtime_data.sync_manager
    await manager.async_plan()
    freezer.tick(FIFTEEN)
    await manager.async_plan()
    freezer.tick(FIFTEEN)
    applied = await manager.async_apply(
        None, max_devices=1, confirm=True, automatic=True
    )
    assert "add" not in fake_unifi.calls
    (globe,) = [d for d in applied.devices if d.node.node_id == GLOBE]
    assert globe.outcome is ApplyOutcome.NOT_SETTLED
