"""Issue 27: fabric tables come from get_matter_fabrics, not the filtered cache.

Fakes and synthetic data only: fake ids, fake labels, fake vendor names.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import logging
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    NOTIFICATION_ID,
    OPT_IGNORED_DEVICES,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.matching import (
    UNIFI_FABRIC_UNCONFIRMED_MESSAGE,
)
from custom_components.unifi_matter_sync.matter_source import (
    FABRIC_CACHE_TTL,
    FABRIC_READ_CONCURRENCY,
    FABRIC_READ_TIMEOUT,
    parse_fabric_data,
)

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_FABRIC_ID,
    FAKE_LABEL,
    HA_VENDOR,
    OTHER_VENDOR,
    UNIFI_VENDOR,
    FabricMatterClient,
    FakeMatterClient,
    FakeUnifiClient,
    fabric,
    fabric_data,
)

GLOBE = 6  # the missing fixture node
PLUGG = 4  # a fixture node UniFi lists (matched)
SLEEPY, UNAVAILABLE, NOT_THREAD, BRIDGE = 7, 8, 9, 10
# Nodes a plain report reads: available, mains powered, Thread, not a bridge.
REPORT_NODES = {1, 2, 3, 4, 5, 6}
FAKE_VENDOR_NAME = "Ubiquiti SyntheticVendorName"
SECRETS = (str(FAKE_FABRIC_ID), f"{FAKE_FABRIC_ID:X}", FAKE_LABEL, FAKE_VENDOR_NAME)
UNIFI_TABLE = [fabric_data(HA_VENDOR), fabric_data(UNIFI_VENDOR, index=2)]


def _leaks(text: str) -> list[str]:
    return [secret for secret in SECRETS if secret in text]


# ------------------------------------------------------------------- parser


def test_limits_match_the_issue() -> None:
    assert FABRIC_READ_TIMEOUT == 8.0
    assert FABRIC_READ_CONCURRENCY == 3
    assert timedelta(minutes=30) == FABRIC_CACHE_TTL


@pytest.mark.parametrize("shape", ["dataclass", "snake", "camel"])
def test_data_unifi_present_absent_several(shape: str) -> None:
    def entry(vendor: Any, index: int = 1, **kw: Any) -> Any:
        return fabric_data(vendor, index=index, shape=shape, **kw)

    assert parse_fabric_data([entry(HA_VENDOR), entry(UNIFI_VENDOR, 2)]) == (True, 2)
    assert parse_fabric_data([entry(HA_VENDOR), entry(OTHER_VENDOR, 2)]) == (
        False,
        2,
    )
    several = [entry(HA_VENDOR), entry(OTHER_VENDOR, 2), entry(UNIFI_VENDOR, 3)]
    assert parse_fabric_data(several) == (True, 3)


@pytest.mark.parametrize("vendor", ["5587", "0x15D3", 5587])
def test_data_vendor_id_int_or_string(vendor: Any) -> None:
    assert parse_fabric_data([fabric_data(vendor)]) == (True, 1)


@pytest.mark.parametrize("shape", ["dataclass", "snake", "camel"])
def test_data_vendor_name_or_label_only(shape: str) -> None:
    by_name = fabric_data(None, "Ubiquiti Inc.", shape=shape)
    by_label = fabric_data(None, None, FAKE_LABEL, shape=shape)
    neither = fabric_data(None, "Example Vendor", "Home", shape=shape)
    empty = fabric_data(None, None, None, shape=shape)
    assert parse_fabric_data([by_name]) == (True, 1)
    assert parse_fabric_data([by_label]) == (True, 1)
    assert parse_fabric_data([neither]) == (False, 1)
    assert parse_fabric_data([empty]) == (None, 1)


def test_data_vendor_id_wins_over_names() -> None:
    entry = fabric_data(OTHER_VENDOR, "Ubiquiti Inc.", "UniFi")
    assert parse_fabric_data([entry]) == (False, 1)


@pytest.mark.parametrize("value", [None, "x", 5587, {"vendor_id": 5587}, object()])
def test_data_garbage_result_is_unknown(value: Any) -> None:
    assert parse_fabric_data(value) == (None, None)


def test_data_garbage_entry() -> None:
    assert parse_fabric_data([fabric_data(), "garbage"]) == (None, 2)
    assert parse_fabric_data(["garbage", fabric_data(UNIFI_VENDOR)]) == (True, 2)


# -------------------------------------------------------------- integration


@pytest.fixture
def fake_matter_client() -> FabricMatterClient:
    """Override: a Matter client that has get_matter_fabrics."""
    return FabricMatterClient()


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


def _attr(client: FakeMatterClient, node_id: int, value: Any) -> None:
    raw = next(n for n in client.nodes if n.node_id == node_id)
    raw.node_data.attributes["0/62/1"] = value


async def _call(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "sync", data, blocking=True, return_response=True
    )
    assert response is not None
    return dict(response)


def _states(response: dict[str, Any]) -> dict[str, str]:
    return {d["name"]: d["state"] for d in response["devices"]}


# The fixture leaves two IKEA G95 clients unmatched next to the IKEA devices
# read here, so UniFi's fabric on a device is not proof that UniFi lost it
# (issue 52): the device is never added and the message sends the user to
# the UniFi UI first, never straight to removing the fabric.
FABRIC_HELD = ("missing", UNIFI_FABRIC_UNCONFIRMED_MESSAGE)


def _held(response: dict[str, Any], name: str) -> tuple[str, str]:
    device = next(d for d in response["devices"] if d["name"] == name)
    return device["state"], device["message"]


async def test_report_uses_the_call_not_the_filtered_cache(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    # The cached attribute shows Home Assistant's fabric only (filtered), on
    # every node, also the ones that are never read: those stay unknown.
    for raw in fake_matter_client.nodes:
        _attr(fake_matter_client, raw.node_id, [fabric(HA_VENDOR)])
    fake_matter_client.fabric_tables = {GLOBE: UNIFI_TABLE, PLUGG: UNIFI_TABLE}
    response = await _call(hass)
    assert _held(response, "Globe lamp") == FABRIC_HELD
    assert _states(response)["PLUGG smart plug"] == "matched"
    evidence = response["fabric_evidence"]
    assert evidence["readable"] == len(REPORT_NODES)
    assert evidence["unifi_fabric_present"] == 2
    assert evidence["stale_unifi_fabric"] == 0
    assert set(fake_matter_client.fabric_calls) == REPORT_NODES


async def test_call_missing_falls_back_to_the_attribute(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    plain = FakeMatterClient(nodes=fake_matter_client.nodes)
    matter_entry.runtime_data.adapter.matter_client = plain
    _attr(plain, GLOBE, [fabric(HA_VENDOR), fabric(UNIFI_VENDOR, index=2)])
    response = await _call(hass)
    assert _held(response, "Globe lamp") == FABRIC_HELD
    assert response["fabric_evidence"]["readable"] == 1


@pytest.mark.parametrize(
    "failure", [RuntimeError(f"secret {FAKE_LABEL} {FAKE_FABRIC_ID}"), KeyError("x")]
)
async def test_failed_call_is_unknown_without_fallback(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
) -> None:
    caplog.set_level(logging.DEBUG)
    # The cache would say UniFi present: it must not be used when the call
    # exists. Unknown means the row stays missing, exactly as before.
    _attr(fake_matter_client, GLOBE, [fabric(UNIFI_VENDOR)])
    fake_matter_client.fabric_tables = {GLOBE: failure}
    response = await _call(hass)
    assert _states(response)["Globe lamp"] == "missing"
    assert response["fabric_evidence"]["readable"] == len(REPORT_NODES) - 1
    assert response["fabric_evidence"]["unifi_fabric_present"] == 0
    assert "Fabric read failed: " in caplog.text
    assert _leaks(caplog.text) == []


async def test_timed_out_call_is_unknown_without_fallback(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    _attr(fake_matter_client, GLOBE, [fabric(UNIFI_VENDOR)])
    fake_matter_client.fabric_wait = asyncio.Event()  # every call hangs
    task = hass.async_create_task(_call(hass))
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(fake_matter_client.fabric_calls) == FABRIC_READ_CONCURRENCY
    for _ in range(3):  # three batches of at most three reads
        freezer.tick(timedelta(seconds=FABRIC_READ_TIMEOUT + 1))
        for _ in range(50):
            await asyncio.sleep(0)
    response = await asyncio.wait_for(task, 5)
    assert _states(response)["Globe lamp"] == "missing"
    assert response["fabric_evidence"]["readable"] == 0


async def test_synchronous_call_shape_is_accepted(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    def sync_call(node_id: int) -> Any:
        fake_matter_client.fabric_calls.append(node_id)
        return UNIFI_TABLE if node_id == GLOBE else [fabric_data()]

    fake_matter_client.get_matter_fabrics = sync_call  # type: ignore[method-assign,assignment]
    response = await _call(hass)
    assert _held(response, "Globe lamp") == FABRIC_HELD


async def test_garbage_result_is_unknown(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    fake_matter_client.fabric_tables = {GLOBE: {"not": "a list"}}
    response = await _call(hass)
    assert _states(response)["Globe lamp"] == "missing"
    assert response["fabric_evidence"]["readable"] == len(REPORT_NODES) - 1


async def test_concurrency_is_capped(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    await _call(hass)
    assert len(fake_matter_client.fabric_calls) == len(REPORT_NODES)
    assert fake_matter_client.max_in_flight == FABRIC_READ_CONCURRENCY


async def test_cache_second_report_and_expiry(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # PLUGG holds UniFi's fabric but is matched: its cached verdict is kept.
    # (A missing device with UniFi's fabric is read again by a manual report,
    # issue 75; see test_report_refresh.py.)
    fake_matter_client.fabric_tables = {PLUGG: UNIFI_TABLE}
    first = await _call(hass)
    calls = len(fake_matter_client.fabric_calls)
    freezer.tick(timedelta(minutes=29))
    second = await _call(hass)
    assert len(fake_matter_client.fabric_calls) == calls
    assert second["fabric_evidence"] == first["fabric_evidence"]
    freezer.tick(timedelta(minutes=2))
    await _call(hass)
    assert len(fake_matter_client.fabric_calls) == 2 * calls


async def test_failed_read_is_not_cached(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    fake_matter_client.fabric_tables = {GLOBE: RuntimeError("x")}
    await _call(hass)
    fake_matter_client.fabric_tables = {GLOBE: UNIFI_TABLE}
    response = await _call(hass)
    assert _held(response, "Globe lamp") == FABRIC_HELD
    assert fake_matter_client.fabric_calls.count(GLOBE) == 2


async def test_cache_cleared_on_unload_and_by_the_manager(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    manager = setup_integration.runtime_data.sync_manager
    await _call(hass)
    calls = len(fake_matter_client.fabric_calls)
    manager.clear_fabric_cache()
    await _call(hass)
    assert len(fake_matter_client.fabric_calls) == 2 * calls
    assert manager._fabrics._cache
    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    assert manager._fabrics._cache == {}


async def test_sleepy_unavailable_and_skipped_kinds_are_not_read(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    await _call(hass)
    for node_id in (SLEEPY, UNAVAILABLE, NOT_THREAD, BRIDGE):
        assert node_id not in fake_matter_client.fabric_calls


async def test_ignored_node_is_not_read(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_IGNORED_DEVICES: [str(GLOBE)]}
    )
    await hass.async_block_till_done()
    await _call(hass)
    assert GLOBE not in fake_matter_client.fabric_calls


async def test_targeted_sleepy_report_reads_on_demand(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
) -> None:
    fake_matter_client.fabric_tables = {SLEEPY: UNIFI_TABLE}
    response = await _call(hass, device_id=ha_nodes[SLEEPY])
    assert _held(response, "Remote") == FABRIC_HELD
    assert SLEEPY in fake_matter_client.fabric_calls
    assert UNAVAILABLE not in fake_matter_client.fabric_calls


async def test_stale_in_the_fresh_read_does_not_abort_the_run(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FabricMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": 11,
                "name": "Second plug",
                "vendor": "Example Plug Co",
                "model": "SECOND PLUG EXAMPLE",
            }
        ],
    )
    freezer.tick(timedelta(hours=1))
    reads = 0
    original = fake_matter_client.get_matter_fabrics

    async def changing(node_id: int) -> Any:
        nonlocal reads
        if node_id == GLOBE:
            reads += 1
            # Clean in the plan, UniFi's fabric in the fresh read.
            fake_matter_client.fabric_tables[GLOBE] = (
                [fabric_data()] if reads == 1 else UNIFI_TABLE
            )
        return await original(node_id)

    fake_matter_client.get_matter_fabrics = changing  # type: ignore[method-assign]
    response = await _call(hass, dry_run=False, confirm=True, max_devices=10)
    outcomes = {r["name"]: r["outcome"] for r in response["results"]}
    assert outcomes == {"Globe lamp": "missing_unconfirmed", "Second plug": "added"}
    assert response["aborted"] is False
    assert [node_id for node_id, _ in fake_matter_client.open_calls] == [11]


async def test_targeted_sleepy_is_read_on_demand_and_never_added(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FabricMatterClient,
) -> None:
    fake_matter_client.fabric_tables = {SLEEPY: UNIFI_TABLE}
    response = await _call(
        hass, dry_run=False, confirm=True, device_id=ha_nodes[SLEEPY]
    )
    assert [r["outcome"] for r in response["results"]] == ["missing_unconfirmed"]
    assert SLEEPY in fake_matter_client.fabric_calls
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_targeted_unavailable_is_never_read(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
) -> None:
    # The call would only return the filtered cache for an unavailable node.
    await _call(hass, dry_run=False, confirm=True, device_id=ha_nodes[UNAVAILABLE])
    assert UNAVAILABLE not in fake_matter_client.fabric_calls
    assert fake_matter_client.open_calls == []


async def test_fresh_read_right_before_the_window_stops_the_add(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FabricMatterClient,
) -> None:
    # The plan reads a clean table (and caches it); the device then turns
    # out to hold UniFi's fabric in the fresh read before the window.
    tables = iter([[fabric_data()], UNIFI_TABLE])
    original = fake_matter_client.get_matter_fabrics

    async def changing(node_id: int) -> Any:
        if node_id == GLOBE:
            fake_matter_client.fabric_tables[GLOBE] = next(tables)
        return await original(node_id)

    fake_matter_client.get_matter_fabrics = changing  # type: ignore[method-assign]
    response = await _call(hass, dry_run=False, confirm=True)
    assert [(r["name"], r["outcome"], r["message"]) for r in response["results"]] == [
        ("Globe lamp", "missing_unconfirmed", UNIFI_FABRIC_UNCONFIRMED_MESSAGE)
    ]
    assert fake_matter_client.fabric_calls.count(GLOBE) >= 2
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_fresh_read_happens_even_when_cached(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    await _call(hass)  # fills the cache
    before = fake_matter_client.fabric_calls.count(GLOBE)
    response = await _call(hass, dry_run=False, confirm=True)
    assert [(r["name"], r["outcome"]) for r in response["results"]] == [
        ("Globe lamp", "added")
    ]
    # Plan from the cache, then exactly one fresh read before the window.
    assert fake_matter_client.fabric_calls.count(GLOBE) == before + 1
    assert len(fake_matter_client.open_calls) == 1


async def test_failed_fresh_read_opens_no_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    # Issue 54/46: a cached clean verdict is not enough; the fresh read right
    # before the window failed, so the evidence is unknown and nothing opens.
    await _call(hass)  # cache says clean
    fake_matter_client.fabric_tables = {GLOBE: RuntimeError("x")}
    response = await _call(hass, dry_run=False, confirm=True)
    assert [r["outcome"] for r in response["results"]] == ["fabric_unknown"]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_no_leaks_anywhere(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    table = [
        fabric_data(HA_VENDOR, "Example HA", FAKE_LABEL),
        fabric_data(UNIFI_VENDOR, FAKE_VENDOR_NAME, FAKE_LABEL, index=2),
    ]
    fake_matter_client.fabric_tables = {GLOBE: table, PLUGG: table}
    response = await _call(hass)
    message = str(
        pn._async_get_or_create_notifications(hass)[NOTIFICATION_ID]["message"]
    )
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    nodes = await matter_source.async_get_nodes(hass)
    for text in (
        json.dumps(response),
        message,
        json.dumps(diag),
        caplog.text,
        repr(nodes),
        repr(setup_integration.runtime_data.sync_manager._fabrics._cache),
    ):
        assert _leaks(text) == []
