"""Write path fails closed: issues 54, 46, 36, 59, 57 and 61. Fakes only.

Every value here is synthetic: fake node ids, fake codes, fake fabrics.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    OPT_AUTO_SYNC,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.matter_source import (
    FABRIC_READ_TIMEOUT,
    cached_fabric_verdict,
)
from custom_components.unifi_matter_sync.models import MatchState
from custom_components.unifi_matter_sync.sync import (
    FABRIC_UNKNOWN_MESSAGE,
    NODE_LIST_UNAVAILABLE_MESSAGE,
)
from custom_components.unifi_matter_sync.unifi.api import (
    MatterNode,
    UnifiConnectionError,
)

from .fakes import (
    HA_VENDOR,
    OTHER_VENDOR,
    UNIFI_VENDOR,
    FabricMatterClient,
    FakeMatterClient,
    FakeUnifiClient,
    fabric,
    fabric_data,
)

GLOBE = 6  # the fixture node that is missing in UniFi
GLOBE_MODEL = "LAMPA Globe 1521lm"


async def _call(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "sync", data, blocking=True, return_response=True
    )
    assert response is not None
    return dict(response)


async def _write(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    return await _call(hass, dry_run=False, confirm=True, **data)


def _outcomes(response: dict[str, Any]) -> list[tuple[str, str]]:
    return [(r["name"], r["outcome"]) for r in response["results"]]


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    """The integration in write mode api."""
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


def _orphan(node_id: int = 1000300) -> MatterNode:
    """A commissioned UniFi node of the globe's model without a live client."""
    return MatterNode(
        node_id,
        str(node_id),
        "COMMISSIONED",
        None,
        1700000000000,
        1700000008000,
        device_name=GLOBE_MODEL,
    )


# ------------------------------------------- 54/46: filtered cache fallback


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ([fabric(HA_VENDOR)], (None, 1)),
        ([fabric(HA_VENDOR), fabric(OTHER_VENDOR, index=2)], (None, 2)),
        ([fabric(HA_VENDOR), fabric(UNIFI_VENDOR, index=2)], (True, 2)),
        ("garbage", (None, None)),
        (None, (None, None)),
    ],
)
def test_cached_table_never_proves_absence(table: Any, expected: Any) -> None:
    assert cached_fabric_verdict(table) == expected


@pytest.mark.parametrize("fake_matter_client", [FakeMatterClient()])
async def test_client_without_fabric_call_is_unknown_and_never_adds(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    fake_unifi: FakeUnifiClient,
    api_entry: MockConfigEntry,
) -> None:
    # A client without get_matter_fabrics: the cached attribute is used.
    assert not hasattr(fake_matter_client, "get_matter_fabrics")
    raw = next(n for n in fake_matter_client.nodes if n.node_id == GLOBE)
    raw.node_data.attributes["0/62/1"] = [fabric(HA_VENDOR)]
    nodes = {n.node_id: n for n in await matter_source.async_get_nodes(hass)}
    assert nodes[GLOBE].unifi_fabric is None
    report = await _call(hass)
    assert report["fabric_evidence"]["readable"] == 0
    assert report["fabric_evidence"]["unifi_fabric_present"] == 0
    response = await _write(hass)
    assert _outcomes(response) == [("Globe lamp", "fabric_unknown")]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


# --------------------------------------- 54/46: fresh read before a window


async def test_fresh_read_timeout_opens_no_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _call(hass)  # the cached plan verdict says clean
    before = len(fake_matter_client.fabric_calls)
    fake_matter_client.fabric_wait = asyncio.Event()  # every read hangs
    task = hass.async_create_task(_write(hass))
    for _ in range(200):
        await asyncio.sleep(0)
        if len(fake_matter_client.fabric_calls) > before:
            break
    # Only the fresh read before the window is sent (the plan used the cache).
    assert fake_matter_client.fabric_calls[before:] == [GLOBE]
    freezer.tick(timedelta(seconds=FABRIC_READ_TIMEOUT + 1))
    response = await asyncio.wait_for(task, 5)
    result = response["results"][0]
    assert (result["name"], result["outcome"]) == ("Globe lamp", "fabric_unknown")
    assert result["message"] == FABRIC_UNKNOWN_MESSAGE
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls
    store = api_entry.runtime_data.store
    assert store.pending == {}
    assert store.write_latch is None


@pytest.mark.parametrize(
    "table",
    [
        RuntimeError("synthetic"),
        "garbage",
        [fabric_data(HA_VENDOR), "garbage"],
        [fabric_data(None, None, None)],
    ],
)
async def test_unknown_fresh_verdict_opens_no_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
    table: Any,
) -> None:
    fake_matter_client.fabric_tables = {GLOBE: table}
    response = await _write(hass)
    assert _outcomes(response) == [("Globe lamp", "fabric_unknown")]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_known_clean_fresh_read_still_adds(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    # What the maintainer proved live: a clean unfiltered read, then the add.
    fake_matter_client.fabric_tables = {
        GLOBE: [fabric_data(HA_VENDOR), fabric_data(OTHER_VENDOR, index=2)]
    }
    response = await _write(hass)
    assert _outcomes(response) == [("Globe lamp", "added")]
    assert fake_matter_client.fabric_calls.count(GLOBE) >= 2  # plan and fresh
    assert len(fake_matter_client.open_calls) == 1
    assert fake_unifi.calls.count("add") == 1


async def test_fabric_unknown_does_not_pause_automatic_adds(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration,
        options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True},
    )
    await hass.async_block_till_done()
    fake_matter_client.fabric_tables = {GLOBE: RuntimeError("synthetic")}
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    data = setup_integration.runtime_data
    assert data.auto_sync.state.result == "nothing_added"
    assert data.store.auto_pause is None
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


# ----------------------------------------- 54: strict node list before a window


async def test_fresh_match_uses_the_strict_node_list(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    # Scenario C: the plan's node list read fails, the fresh strict read
    # succeeds and shows an orphan of the globe's model. The orphan rule runs
    # on the fresh list: the absence is not confirmed, so no window.
    fake_unifi.matter_nodes = [_orphan()]
    reads = 0
    original = fake_unifi.async_list_matter_nodes

    async def flaky() -> list[MatterNode]:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise UnifiConnectionError("synthetic")
        return await original()

    fake_unifi.async_list_matter_nodes = flaky  # type: ignore[method-assign]
    response = await _write(hass, device_id=ha_nodes[GLOBE])
    assert _outcomes(response) == [("Globe lamp", "missing_unconfirmed")]
    assert reads >= 2  # the fresh re-match read the list itself
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_fresh_node_list_failure_opens_no_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    reads = 0
    original = fake_unifi.async_list_matter_nodes

    async def fail_second() -> list[MatterNode]:
        nonlocal reads
        reads += 1
        if reads == 2:
            raise UnifiConnectionError("synthetic")
        return await original()

    fake_unifi.async_list_matter_nodes = fail_second  # type: ignore[method-assign]
    response = await _write(hass)
    assert _outcomes(response) == [("Globe lamp", "error")]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_report_without_node_list_has_no_confirmed_missing(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.nodes_exc = UnifiConnectionError("synthetic")
    response = await _call(hass)
    assert response["node_list_available"] is False
    missing = [d for d in response["devices"] if d["state"] == MatchState.MISSING]
    assert missing
    assert all(d["unconfirmed"] for d in missing)
    assert all(d["message"] == NODE_LIST_UNAVAILABLE_MESSAGE for d in missing)
    assert response["missing_unconfirmed"] == len(missing)


async def test_report_with_node_list_keeps_confirmed_missing(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
) -> None:
    response = await _call(hass)
    assert response["node_list_available"] is True
    globe = next(d for d in response["devices"] if d["name"] == "Globe lamp")
    assert (globe["state"], globe["unconfirmed"]) == ("missing", False)
