"""Opt in re-adding of devices that disappeared from UniFi (add record, missing).

Fakes and synthetic data only. Real values: 3 consecutive automatic reports
with the device's own IPv6 evidence, a 6 hour rest after an attempt, give up
after 3 failed attempts, one add per run.
"""

from __future__ import annotations

from datetime import timedelta
import ipaddress
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import (
    AUTO_ADD_MIN_SPAN,
    CONF_WRITE_MODE,
    DOMAIN,
    OPT_IGNORED_DEVICES,
    OPT_READD_DISAPPEARED,
    OPT_SLEEPY_MODELS,
    READD_COOLDOWN,
    READD_MAX_ATTEMPTS,
    READD_MIN_RUNS,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from custom_components.unifi_matter_sync.issues import readd_failed_key
from custom_components.unifi_matter_sync.matching import MatchConfig, match_nodes
from custom_components.unifi_matter_sync.models import (
    ApplyOutcome,
    HaMatterNode,
    MatchResult,
    MatchState,
)
from custom_components.unifi_matter_sync.sync import (
    ADD_RECORD_REPORT_MESSAGE,
    READD_WHY,
    SyncManager,
)
from custom_components.unifi_matter_sync.unifi.api import (
    UnifiCommissioningFailed,
    UnifiThreadClient,
)

from .fakes import FakeMatterClient, FakeUnifiClient, commissioned_nodes

GLOBE = 6
GLOBE_KEY = "6"
PLUG = 4
FIFTEEN = timedelta(minutes=15)
OWN_ADDRESS = "fd00:db8:c:3:aaaa:bbbb:cccc:dddd"
OTHER_ADDRESS = "fd00:db8:c:3:aaaa:bbbb:cccc:eeee"


def _packed(text: str) -> list[int]:
    return list(ipaddress.IPv6Address(text).packed)


def _give_address(fake: FakeMatterClient, node_id: int, text: str) -> None:
    node = next(n for n in fake.nodes if n.node_id == node_id)
    node.node_data.attributes["0/51/0"] = [{6: [_packed(text)], 7: 4}]


def test_constants() -> None:
    assert READD_MIN_RUNS == 3
    assert timedelta(hours=6) == READD_COOLDOWN
    assert READD_MAX_ATTEMPTS == 3


@pytest.fixture
async def readd_entry(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> MockConfigEntry:
    """Write mode api, re-add on, Globe lamp added before and gone from UniFi."""
    fake_unifi.matter_nodes = commissioned_nodes(fake_unifi.clients)
    _give_address(fake_matter_client, GLOBE, OWN_ADDRESS)
    hass.config_entries.async_update_entry(
        setup_integration,
        options={
            **setup_integration.options,
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_READD_DISAPPEARED: True,
        },
    )
    await hass.async_block_till_done()
    await setup_integration.runtime_data.store.async_record_added(
        GLOBE_KEY, dt_util.utcnow(), 1000050, "11.0.104", "1000050"
    )
    return setup_integration


def _manager(entry: MockConfigEntry) -> SyncManager:
    manager: SyncManager = entry.runtime_data.sync_manager
    return manager


async def _auto(
    entry: MockConfigEntry, freezer: FrozenDateTimeFactory, wait: timedelta = FIFTEEN
) -> Any:
    """One automatic write run, a wait later (the manager, not the timer)."""
    freezer.tick(wait)
    return await _manager(entry).async_apply(
        None, max_devices=1, confirm=True, automatic=True
    )


def _globe(applied: Any) -> Any:
    return next(d for d in applied.devices if d.node.node_id == GLOBE)


def _globe_result(entry: MockConfigEntry) -> MatchResult:
    report = entry.runtime_data.coordinator.data
    return next(r for r in report.results if r.node.node_id == GLOBE)


async def _report(entry: MockConfigEntry) -> MatchResult:
    report = await _manager(entry).async_plan()
    return next(r for r in report.results if r.node.node_id == GLOBE)


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    ids = entry.runtime_data.sync_manager.ids
    return ir.async_get(hass).async_get_issue(DOMAIN, ids.readd_issue(GLOBE_KEY))


# ------------------------------------------------------------- matching


def _node(node_id: int, addresses: tuple[str, ...] = ()) -> HaMatterNode:
    return HaMatterNode(
        node_id=node_id,
        name=f"Lamp {node_id}",
        vendor="V",
        model="M",
        available=True,
        is_sleepy=False,
        is_bridge=False,
        is_thread=True,
        is_test_node=False,
        ha_device_id=None,
        thread_confirmed=True,
        ipv6_addresses=addresses,
    )


def test_matching_tells_no_evidence_from_evidence_and_no_match() -> None:
    other = UnifiThreadClient(
        "9", "Other", "X", "Y", None, "online", None, ipv6_addresses=(OTHER_ADDRESS,)
    )
    outcome = match_nodes(
        [_node(1, (OWN_ADDRESS,)), _node(2)], [other], MatchConfig(), []
    )
    by_id = {r.node.node_id: r for r in outcome.results}
    assert by_id[1].state is MatchState.MISSING
    assert by_id[1].own_evidence is True
    assert by_id[2].state is MatchState.MISSING
    assert by_id[2].own_evidence is False


# ---------------------------------------------------- the happy path


async def test_off_by_default_an_add_record_is_never_added_again(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        readd_entry, options={**readd_entry.options, OPT_READD_DISAPPEARED: False}
    )
    await hass.async_block_till_done()
    for _ in range(READD_MIN_RUNS + 2):
        applied = await _auto(readd_entry, freezer)
    assert _globe(applied).outcome is ApplyOutcome.ALREADY_ADDED
    assert "add" not in fake_unifi.calls
    assert ADD_RECORD_REPORT_MESSAGE in (await _report(readd_entry)).message


async def test_added_again_on_the_third_consecutive_report(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    store = readd_entry.runtime_data.store
    old = store.added[GLOBE_KEY]
    first = await _auto(readd_entry, freezer)
    assert _globe(first).outcome is ApplyOutcome.NOT_SETTLED
    assert "(1 so far)" in _globe(first).message
    second = await _auto(readd_entry, freezer)
    assert _globe(second).outcome is ApplyOutcome.NOT_SETTLED
    assert "3 automatic reports in a row" in _globe(second).message
    assert "add" not in fake_unifi.calls
    third = await _auto(readd_entry, freezer)
    assert _globe(third).outcome is ApplyOutcome.ADDED
    assert fake_unifi.add_names == ["Globe lamp"]
    assert len(fake_matter_client.open_calls) == 1
    # The new add replaced the record, and nothing is left of the attempt.
    assert store.added[GLOBE_KEY].added_at > old.added_at
    assert store.added[GLOBE_KEY].unifi_node_id != old.unifi_node_id
    assert store.readd == {}
    assert _issue(hass, readd_entry) is None


async def test_the_report_says_it_will_be_added_again(
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    minute = timedelta(minutes=1)
    row = await _report(readd_entry)
    assert row.state is MatchState.MISSING
    assert "will be added again after 3 automatic reports" in row.message
    assert "(0 so far)" in row.message
    await _auto(readd_entry, freezer, minute)
    assert "(1 so far)" in (await _report(readd_entry)).message
    await _auto(readd_entry, freezer, minute)
    applied = await _auto(readd_entry, freezer, minute)
    # Three reports counted, but their span is under 10 minutes.
    assert _globe(applied).outcome is ApplyOutcome.NOT_SETTLED
    assert "(3 so far)" in (await _report(readd_entry)).message
    freezer.tick(AUTO_ADD_MIN_SPAN)
    assert "by the next write run" in (await _report(readd_entry)).message
    assert "add" not in fake_unifi.calls


async def test_the_sync_action_adds_it_once_automatic_reports_were_seen(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    manual = {"dry_run": False, "confirm": True}
    await hass.services.async_call(DOMAIN, "sync", manual, blocking=True)
    assert "add" not in fake_unifi.calls
    for _ in range(READD_MIN_RUNS):
        freezer.tick(FIFTEEN)
        await _manager(readd_entry).async_plan(automatic=True)
    assert "add" not in fake_unifi.calls
    await hass.services.async_call(DOMAIN, "sync", manual, blocking=True)
    assert fake_unifi.add_names == ["Globe lamp"]


# ----------------------------------------------------- every condition


async def test_no_evidence_is_never_added_again(
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    node = next(n for n in fake_matter_client.nodes if n.node_id == GLOBE)
    del node.node_data.attributes["0/51/0"]
    for _ in range(READD_MIN_RUNS + 2):
        applied = await _auto(readd_entry, freezer)
    assert _globe(applied).outcome is ApplyOutcome.ALREADY_ADDED
    assert READD_WHY["no_evidence"] in _globe(applied).message
    assert "add" not in fake_unifi.calls
    row = await _report(readd_entry)
    assert row.own_evidence is False
    assert "reports no IPv6 address of its own" in row.message


async def test_node_list_unreadable_holds_it_and_restarts_the_count(
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _auto(readd_entry, freezer)
    await _auto(readd_entry, freezer)
    fake_unifi.nodes_exc = RuntimeError("unreadable")
    held = await _auto(readd_entry, freezer)
    assert "add" not in fake_unifi.calls
    assert "could not be read" in _globe(held).message
    fake_unifi.nodes_exc = None
    assert _globe(await _auto(readd_entry, freezer)).outcome is (
        ApplyOutcome.NOT_SETTLED
    )
    assert "add" not in fake_unifi.calls
    await _auto(readd_entry, freezer)
    assert _globe(await _auto(readd_entry, freezer)).outcome is ApplyOutcome.ADDED


async def test_node_list_unreadable_is_said_in_the_report(
    readd_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.nodes_exc = RuntimeError("unreadable")
    row = await _report(readd_entry)
    assert "not added again because" in row.message
    assert "node list could not be read" in row.message


async def test_console_uptime_guard_holds_it(
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.started_at = dt_util.utcnow() + timedelta(minutes=3)
    for _ in range(READD_MIN_RUNS):
        applied = await _auto(readd_entry, freezer, timedelta(minutes=1))
    assert "restarted recently" in _globe(applied).message
    assert "add" not in fake_unifi.calls
    fake_unifi.started_at = None
    applied = await _auto(readd_entry, freezer)
    assert "did not report its uptime" in _globe(applied).message
    assert "add" not in fake_unifi.calls


async def test_unavailable_device_is_not_added_again(
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    node = next(n for n in fake_matter_client.nodes if n.node_id == GLOBE)
    node.available = False
    for _ in range(READD_MIN_RUNS + 1):
        await _auto(readd_entry, freezer)
    assert "add" not in fake_unifi.calls
    assert _manager(readd_entry)._streaks.get(GLOBE_KEY) is None


async def test_ignored_device_is_not_added_again(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        readd_entry, options={**readd_entry.options, OPT_IGNORED_DEVICES: [GLOBE_KEY]}
    )
    await hass.async_block_till_done()
    for _ in range(READD_MIN_RUNS + 1):
        await _auto(readd_entry, freezer)
    assert "add" not in fake_unifi.calls


async def test_sleepy_device_is_not_added_again(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        readd_entry,
        options={**readd_entry.options, OPT_SLEEPY_MODELS: ["LAMPA Globe"]},
    )
    await hass.async_block_till_done()
    for _ in range(READD_MIN_RUNS + 1):
        await _auto(readd_entry, freezer)
    assert "add" not in fake_unifi.calls


async def test_blocker_keywords_for_conditions_the_matcher_hides(
    hass: HomeAssistant, readd_entry: MockConfigEntry
) -> None:
    """The matcher already skips these rows; the gate checks them again."""
    manager = _manager(readd_entry)
    nodes = {n.node_id: n for n in await matter_source.async_get_nodes(hass)}
    base = MatchResult(nodes[GLOBE], MatchState.MISSING, own_evidence=True)
    now = dt_util.utcnow()
    assert manager._readd_blocker(base, None, now) is None

    def blocker(**changes: Any) -> str | None:
        from dataclasses import replace

        node = replace(nodes[GLOBE], **changes.pop("node", {}))
        result = replace(base, node=node, **changes)
        return manager._readd_blocker(result, changes.pop("hold", None), now)

    assert blocker(node={"available": False}) == "unavailable"
    assert blocker(node={"is_sleepy": True}) == "sleepy"
    assert blocker(unconfirmed=True) == "unconfirmed"
    assert blocker(own_evidence=False) == "no_evidence"
    assert manager._readd_blocker(base, "uptime_unknown", now) == "uptime_unknown"
    hass.config_entries.async_update_entry(
        readd_entry, options={**readd_entry.options, OPT_IGNORED_DEVICES: [GLOBE_KEY]}
    )
    manager.update_options(readd_entry.options)
    assert manager._readd_blocker(base, None, now) == "ignored"


async def test_write_mode_report_only_never_adds_and_says_why(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        readd_entry,
        options={**readd_entry.options, CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY},
    )
    await hass.async_block_till_done()
    for _ in range(READD_MIN_RUNS + 1):
        freezer.tick(FIFTEEN)
        await _manager(readd_entry).async_plan(automatic=True)
    assert "add" not in fake_unifi.calls
    assert "write mode is not api" in (await _report(readd_entry)).message


async def test_write_latch_blocks_it_like_any_add(
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await readd_entry.runtime_data.store.async_latch_write("http_403", "11.0.104")
    for _ in range(READD_MIN_RUNS + 1):
        freezer.tick(FIFTEEN)
        with pytest.raises(ServiceValidationError):
            await _manager(readd_entry).async_apply(
                None, max_devices=1, confirm=True, automatic=True
            )
    assert "add" not in fake_unifi.calls
    assert "write mode is switched off" in (await _report(readd_entry)).message


async def test_manual_mapping_is_never_added_again(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        readd_entry,
        options={**readd_entry.options, "manual_mappings": {GLOBE_KEY: "424242"}},
    )
    await hass.async_block_till_done()
    for _ in range(READD_MIN_RUNS + 1):
        applied = await _auto(readd_entry, freezer)
    assert _globe(applied).outcome is ApplyOutcome.MAPPED_CLIENT_ABSENT
    assert "add" not in fake_unifi.calls


# ----------------------------------------- scope change, option toggle


async def test_scope_change_restarts_the_count(
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _auto(readd_entry, freezer)
    await _auto(readd_entry, freezer)
    # What the reconfigure flow calls when the Thread network scope changes.
    _manager(readd_entry).clear_streaks()
    assert _globe(await _auto(readd_entry, freezer)).outcome is (
        ApplyOutcome.NOT_SETTLED
    )
    assert "add" not in fake_unifi.calls
    await _auto(readd_entry, freezer)
    assert _globe(await _auto(readd_entry, freezer)).outcome is ApplyOutcome.ADDED


async def test_switching_the_option_on_restarts_the_count(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        readd_entry, options={**readd_entry.options, OPT_READD_DISAPPEARED: False}
    )
    await hass.async_block_till_done()
    await _auto(readd_entry, freezer)
    await _auto(readd_entry, freezer)
    await _auto(readd_entry, freezer)
    hass.config_entries.async_update_entry(
        readd_entry, options={**readd_entry.options, OPT_READD_DISAPPEARED: True}
    )
    await hass.async_block_till_done()
    assert _globe(await _auto(readd_entry, freezer)).outcome is (
        ApplyOutcome.NOT_SETTLED
    )
    assert "add" not in fake_unifi.calls


# ----------------------------------------------- one add per run


async def test_one_add_per_run_and_new_devices_first(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # The plug is gone from UniFi too and was added before.
    fake_unifi.clients = [c for c in fake_unifi.clients if c.name != "PLUGG smart plug"]
    fake_unifi.matter_nodes = commissioned_nodes(fake_unifi.clients)
    _give_address(fake_matter_client, PLUG, OTHER_ADDRESS)
    await readd_entry.runtime_data.store.async_record_added(
        str(PLUG), dt_util.utcnow(), 1000051, "11.0.104", "1000051"
    )
    for _ in range(READD_MIN_RUNS - 1):
        await _auto(readd_entry, freezer)
    applied = await _auto(readd_entry, freezer)
    outcomes = {d.node.node_id: d.outcome for d in applied.devices}
    assert outcomes[PLUG] is ApplyOutcome.ADDED
    assert outcomes[GLOBE] is ApplyOutcome.NOT_ATTEMPTED
    assert fake_unifi.add_names == ["PLUGG smart plug"]


# ------------------------------------------- cooldown, give up, issue


async def _settle(entry: MockConfigEntry, freezer: FrozenDateTimeFactory) -> None:
    for _ in range(READD_MIN_RUNS - 1):
        await _auto(entry, freezer)


async def test_a_failed_attempt_rests_the_device_for_six_hours(
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    store = readd_entry.runtime_data.store
    await _settle(readd_entry, freezer)
    fake_unifi.add_outcomes = [UnifiCommissioningFailed("FAILED")]
    failed = await _auto(readd_entry, freezer)
    assert _globe(failed).outcome is ApplyOutcome.FAILED
    assert store.readd[GLOBE_KEY].attempts == 1
    assert store.readd[GLOBE_KEY].last_code == "FAILED"
    # The old add record stays after a failure.
    assert store.added[GLOBE_KEY].unifi_node_id == 1000050
    # Within the rest nothing is tried, and the message says why.
    freezer.tick(timedelta(hours=2))
    resting = await _auto(readd_entry, freezer)
    assert _globe(resting).outcome is ApplyOutcome.ALREADY_ADDED
    assert "less than 6 hours ago" in _globe(resting).message
    assert (await _report(readd_entry)).message.count("less than 6 hours ago") == 1
    assert fake_unifi.calls.count("add") == 1
    # After the rest, and a fresh run of reports, it is tried again and works.
    freezer.tick(READD_COOLDOWN)
    assert _globe(await _auto(readd_entry, freezer)).outcome is ApplyOutcome.ADDED
    assert fake_unifi.calls.count("add") == 2
    assert store.readd == {}


async def test_given_up_after_three_failed_attempts_with_a_repair_issue(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    store = readd_entry.runtime_data.store
    await _settle(readd_entry, freezer)
    for attempt in range(1, READD_MAX_ATTEMPTS + 1):
        fake_unifi.add_outcomes = [UnifiCommissioningFailed("COMMISSIONING_REJECTED")]
        failed = await _auto(readd_entry, freezer, READD_COOLDOWN)
        assert _globe(failed).outcome is ApplyOutcome.FAILED
        assert store.readd[GLOBE_KEY].attempts == attempt
        if attempt < READD_MAX_ATTEMPTS:
            assert _issue(hass, readd_entry) is None
    issue = _issue(hass, readd_entry)
    assert issue is not None
    # The cause is named: a refused commissioning means a stale fabric.
    assert issue.translation_key == "readd_failed_rejected"
    assert issue.translation_placeholders["name"] == "Globe lamp"
    assert issue.translation_placeholders["attempts"] == "3"
    # No more attempts, however long it waits.
    again = await _auto(readd_entry, freezer, READD_COOLDOWN * 4)
    assert _globe(again).outcome is ApplyOutcome.ALREADY_ADDED
    assert "attempts failed" in _globe(again).message
    assert fake_unifi.calls.count("add") == READD_MAX_ATTEMPTS
    assert "attempts failed" in (await _report(readd_entry)).message
    # The issue is raised again from the stored state (it is not persistent).
    ir.async_delete_issue(
        hass, DOMAIN, readd_entry.runtime_data.sync_manager.ids.readd_issue(GLOBE_KEY)
    )
    await _report(readd_entry)
    assert _issue(hass, readd_entry) is not None


@pytest.mark.parametrize(
    ("outcome", "code", "key"),
    [
        ("failed", "COMMISSIONING_REJECTED", "readd_failed_rejected"),
        ("failed", "FAILED", "readd_failed_failed"),
        ("failed", None, "readd_failed_failed"),
        ("window_failed", None, "readd_failed_window"),
        ("timeout", None, "readd_failed_unknown"),
        ("outcome_unknown", None, "readd_failed_unknown"),
        ("error", None, "readd_failed_failed"),
    ],
)
def test_the_repair_issue_names_the_cause(
    outcome: str, code: str | None, key: str
) -> None:
    assert readd_failed_key(outcome, code) == key


async def test_the_issue_clears_when_the_device_is_matched_again(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    store = readd_entry.runtime_data.store
    await _settle(readd_entry, freezer)
    for _ in range(READD_MAX_ATTEMPTS):
        fake_unifi.add_outcomes = [UnifiCommissioningFailed("FAILED")]
        await _auto(readd_entry, freezer, READD_COOLDOWN)
    assert _issue(hass, readd_entry) is not None
    # UniFi lists the device again, under its name.
    fake_unifi.clients.append(
        UnifiThreadClient(
            "1000300",
            "Globe lamp",
            "IKEA of Sweden",
            "LAMPA Globe 1521lm",
            "COMMISSIONED",
            "online",
            None,
        )
    )
    fake_unifi.matter_nodes = commissioned_nodes(fake_unifi.clients)
    row = await _report(readd_entry)
    assert row.state is MatchState.MATCHED
    assert _issue(hass, readd_entry) is None
    assert store.readd == {}
    assert GLOBE_KEY in store.added


async def test_clearing_the_add_record_clears_the_state_and_the_issue(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    store = readd_entry.runtime_data.store
    await _settle(readd_entry, freezer)
    for _ in range(READD_MAX_ATTEMPTS):
        fake_unifi.add_outcomes = [UnifiCommissioningFailed("FAILED")]
        await _auto(readd_entry, freezer, READD_COOLDOWN)
    assert _issue(hass, readd_entry) is not None
    # The options form's "Clear add records for these devices".
    result = await hass.config_entries.options.async_init(readd_entry.entry_id)
    form = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    done = await hass.config_entries.options.async_configure(
        form["flow_id"], {"clear_add_records": [GLOBE_KEY]}
    )
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert GLOBE_KEY not in store.added
    assert store.readd == {}
    assert _issue(hass, readd_entry) is None


async def test_manual_clearing_still_stops_a_waiting_device(
    readd_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _auto(readd_entry, freezer)
    await readd_entry.runtime_data.store.async_clear_add_records([GLOBE_KEY], [])
    assert GLOBE_KEY not in readd_entry.runtime_data.store.added
    # Without its record it is an ordinary new device, held by the normal
    # debounce of 2 reports (the run before the clear already counted), not
    # by the 3 reports of a re-add.
    applied = await _auto(readd_entry, freezer)
    assert _globe(applied).outcome is ApplyOutcome.ADDED


# ------------------------------------------------------ store, sensor


async def test_readd_state_survives_a_store_reload(
    hass: HomeAssistant, readd_entry: MockConfigEntry
) -> None:
    from custom_components.unifi_matter_sync.store import MappingStore

    store = readd_entry.runtime_data.store
    now = dt_util.utcnow()
    await store.async_note_readd_attempt(GLOBE_KEY, now)
    await store.async_note_readd_failure(GLOBE_KEY, "failed", "FAILED")
    reloaded = MappingStore(hass, readd_entry.entry_id)
    await reloaded.async_load()
    state = reloaded.readd[GLOBE_KEY]
    assert (state.attempts, state.last_outcome, state.last_code) == (
        1,
        "failed",
        "FAILED",
    )
    assert state.last_attempt == now


async def test_the_sensor_counts_three_reports_for_a_device_with_a_record(
    hass: HomeAssistant,
    readd_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        readd_entry, options={**readd_entry.options, "auto_sync": True}
    )
    await hass.async_block_till_done()
    auto = readd_entry.runtime_data.auto_sync
    freezer.tick(FIFTEEN)
    await auto.async_run()
    (globe,) = [d for d in auto.state.devices if d["name"] == "Globe lamp"]
    assert (globe["outcome"], globe["observations"]) == ("not_settled", 1)
    first_earliest = dt_util.parse_datetime(globe["earliest_add"])
    assert first_earliest is not None
    # Three reports are needed, so the earliest add is the third run: two
    # more intervals (at the default interval of one hour) after this one.
    assert first_earliest - dt_util.utcnow() == timedelta(hours=2)
