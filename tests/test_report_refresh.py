"""Issue 75: a manual report reads cached UniFi fabric verdicts again.

After the user removes UniFi's fabric from a device, the next manual report
(button or sync service) must show it missing without a reload. Automatic
runs keep the cache and say the reading can be up to 30 minutes old. The
fresh read right before a window is unchanged. Fakes and synthetic data only.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.matching import (
    FABRIC_CACHED_NOTE,
    STALE_UNIFI_FABRIC_MESSAGE,
)
from custom_components.unifi_matter_sync.matter_source import (
    FABRIC_READ_CONCURRENCY,
    FABRIC_REFRESH_BUDGET,
)
from custom_components.unifi_matter_sync.models import ApplyOutcome, MatchState

from .conftest import add_ha_nodes
from .fakes import (
    HA_VENDOR,
    UNIFI_VENDOR,
    FabricMatterClient,
    FakeUnifiClient,
    fabric_data,
)

STALE_A = 0x7E5A0001
STALE_B = 0x7E5A0002
STALE_C = 0x7E5A0003
STALE_D = 0x7E5A0004
STALE_IDS = (STALE_A, STALE_B, STALE_C, STALE_D)
UNIFI_TABLE = [fabric_data(HA_VENDOR), fabric_data(UNIFI_VENDOR, index=2)]
CLEAN_TABLE = [fabric_data(HA_VENDOR)]
STALE_CACHED = f"{STALE_UNIFI_FABRIC_MESSAGE} {FABRIC_CACHED_NOTE}"


@pytest.fixture
def fake_matter_client() -> FabricMatterClient:
    """Override: a Matter client that has get_matter_fabrics."""
    return FabricMatterClient()


@pytest.fixture
def stale_nodes(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> dict[int, str]:
    """Four devices of their own models that still hold UniFi's fabric."""
    ids = add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": node_id,
                "name": f"Stale plug {n}",
                "vendor": "Example Plug Co",
                "model": f"STALE PLUG MODEL {n}",
            }
            for n, node_id in enumerate(STALE_IDS)
        ],
    )
    for node_id in STALE_IDS:
        fake_matter_client.fabric_tables[node_id] = UNIFI_TABLE
    freezer.tick(timedelta(hours=1))
    return {**ha_nodes, **ids}


async def _call(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "sync", data, blocking=True, return_response=True
    )
    assert response is not None
    return dict(response)


def _device(response: dict[str, Any], name: str) -> tuple[str, str]:
    device = next(d for d in response["devices"] if d["name"] == name)
    return device["state"], device["message"]


def _reads(client: FabricMatterClient, node_id: int) -> int:
    return client.fabric_calls.count(node_id)


def test_budget_is_bounded() -> None:
    assert FABRIC_REFRESH_BUDGET == 30.0
    assert "up to 30 minutes old" in FABRIC_CACHED_NOTE
    assert "<" not in FABRIC_CACHED_NOTE
    assert ">" not in FABRIC_CACHED_NOTE


async def test_manual_report_after_removal_shows_missing_without_reload(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    first = await _call(hass)
    # A fresh first read: stale, without the cache note.
    assert _device(first, "Stale plug 0") == (
        "stale_unifi_fabric",
        STALE_UNIFI_FABRIC_MESSAGE,
    )
    reads = len(fake_matter_client.fabric_calls)
    # The user removes UniFi's fabric from one device, 5 minutes later.
    fake_matter_client.fabric_tables[STALE_A] = CLEAN_TABLE
    freezer.tick(timedelta(minutes=5))
    second = await _call(hass)
    assert _device(second, "Stale plug 0") == ("missing", "")
    # Only the four cached UniFi verdicts were read again, nothing else.
    added = fake_matter_client.fabric_calls[reads:]
    assert sorted(added) == sorted(STALE_IDS)
    # The others are still stale and the reading is fresh: no cache note.
    assert _device(second, "Stale plug 1") == (
        "stale_unifi_fabric",
        STALE_UNIFI_FABRIC_MESSAGE,
    )
    assert second["fabric_evidence"]["stale_unifi_fabric"] == 3


async def test_button_press_reads_again(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    coordinator = setup_integration.runtime_data.coordinator
    await coordinator.async_refresh()
    fake_matter_client.fabric_tables[STALE_A] = CLEAN_TABLE
    before = _reads(fake_matter_client, STALE_A)
    entity_id = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{setup_integration.entry_id}_dry_run"
    )
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    assert _reads(fake_matter_client, STALE_A) == before + 1
    result = next(r for r in coordinator.data.results if r.node.node_id == STALE_A)
    assert result.state is MatchState.MISSING


async def test_automatic_report_keeps_the_cache_and_says_so(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    manager = setup_integration.runtime_data.sync_manager
    await _call(hass)
    fake_matter_client.fabric_tables[STALE_A] = CLEAN_TABLE
    reads = len(fake_matter_client.fabric_calls)
    report = await manager.async_plan(automatic=True)
    assert len(fake_matter_client.fabric_calls) == reads
    result = next(r for r in report.results if r.node.node_id == STALE_A)
    assert result.state is MatchState.STALE_UNIFI_FABRIC
    assert result.message == STALE_CACHED


async def test_failed_refresh_keeps_the_cached_verdict(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    await _call(hass)
    # Unknown never counts as absent: a failed read keeps the cached stale.
    fake_matter_client.fabric_tables[STALE_A] = RuntimeError("synthetic")
    response = await _call(hass)
    assert _device(response, "Stale plug 0") == ("stale_unifi_fabric", STALE_CACHED)
    assert response["fabric_evidence"]["stale_unifi_fabric"] == 4


async def test_refresh_is_concurrency_and_time_limited(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _call(hass)
    fake_matter_client.max_in_flight = 0
    fake_matter_client.fabric_wait = asyncio.Event()  # every read hangs
    task = hass.async_create_task(_call(hass))
    for _ in range(50):
        await asyncio.sleep(0)
    assert fake_matter_client.max_in_flight == FABRIC_READ_CONCURRENCY
    for _ in range(6):
        freezer.tick(timedelta(seconds=9))
        for _ in range(50):
            await asyncio.sleep(0)
    response = await asyncio.wait_for(task, 5)
    # Nothing finished: every device keeps its cached verdict.
    assert _device(response, "Stale plug 3") == ("stale_unifi_fabric", STALE_CACHED)
    assert fake_matter_client.max_in_flight == FABRIC_READ_CONCURRENCY


async def test_refresh_budget_ends_the_refresh(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _call(hass)
    reader = setup_integration.runtime_data.sync_manager._fabrics
    nodes = await matter_source.async_get_nodes(hass)
    nodes = await reader.async_update_nodes(
        hass, nodes, lambda n: n.node_id in STALE_IDS
    )
    assert all(n.fabric_cached for n in nodes if n.node_id in STALE_IDS)
    fake_matter_client.fabric_tables[STALE_A] = CLEAN_TABLE
    fake_matter_client.fabric_wait = asyncio.Event()
    task = hass.async_create_task(
        reader.async_refresh_nodes(
            hass, nodes, lambda n: n.node_id in STALE_IDS, budget=1.0
        )
    )
    for _ in range(50):
        await asyncio.sleep(0)
    freezer.tick(timedelta(seconds=2))
    for _ in range(50):
        await asyncio.sleep(0)
    refreshed = await asyncio.wait_for(task, 5)
    assert refreshed == nodes


async def test_matched_and_unavailable_are_not_read_again(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    reader = setup_integration.runtime_data.sync_manager._fabrics
    raw = next(n for n in fake_matter_client.nodes if n.node_id == STALE_A)
    raw.available = False
    nodes = await matter_source.async_get_nodes(hass)
    before = len(fake_matter_client.fabric_calls)
    refreshed = await reader.async_refresh_nodes(hass, nodes, lambda n: True)
    called = fake_matter_client.fabric_calls[before:]
    assert STALE_A not in called
    unchanged = next(n for n in refreshed if n.node_id == STALE_A)
    assert unchanged.unifi_fabric is None


async def test_write_path_still_reads_fresh_before_the_window(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FabricMatterClient,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    await _call(hass)  # caches every table
    # Globe reads clean in the cache, then UniFi's fabric right before the
    # window: the fresh read stops it, as before.
    fake_matter_client.fabric_tables[6] = UNIFI_TABLE
    response = await _call(hass, dry_run=False, confirm=True, device_id=stale_nodes[6])
    outcomes = [r["outcome"] for r in response["results"]]
    assert outcomes != [ApplyOutcome.ADDED.value]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_write_run_reports_a_cached_stale_with_the_note(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FabricMatterClient,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    await _call(hass)  # caches every table
    response = await _call(
        hass, dry_run=False, confirm=True, device_id=stale_nodes[STALE_A]
    )
    assert [(r["outcome"], r["message"]) for r in response["results"]] == [
        ("stale_unifi_fabric", STALE_CACHED)
    ]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_nothing_wanted_reads_nothing(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    reader = setup_integration.runtime_data.sync_manager._fabrics
    nodes = await matter_source.async_get_nodes(hass)
    before = len(fake_matter_client.fabric_calls)
    assert await reader.async_refresh_nodes(hass, nodes, lambda n: False) == nodes
    assert len(fake_matter_client.fabric_calls) == before
