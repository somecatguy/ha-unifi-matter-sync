"""Issue 61: a safe release path for unresolved attempts with no candidate.

Fakes and synthetic data only.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import CONF_WRITE_MODE, WRITE_MODE_API
from custom_components.unifi_matter_sync.store import (
    STAGE_POST_STARTED,
    STAGE_WINDOW_REQUESTED,
    MappingStore,
    PendingAttempt,
)
from custom_components.unifi_matter_sync.sync import (
    ADD_GRACE,
    RECONCILE_SLACK_AFTER,
    RELEASE_MARGIN,
)
from custom_components.unifi_matter_sync.unifi.api import (
    AddResult,
    AddStatus,
    MatterNode,
    UnifiConnectionError,
)

from .fakes import (
    FabricMatterClient,
    FakeUnifiClient,
    code_leaks,
    masked_tag_foreign,
)

WINDOW = timedelta(seconds=300)
# When a sent attempt without a candidate may be released.
SENT_RELEASE = WINDOW + ADD_GRACE + RECONCILE_SLACK_AFTER + RELEASE_MARGIN


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


async def _apply(entry: MockConfigEntry) -> list[str]:
    result = await entry.runtime_data.sync_manager.async_apply(None, confirm=True)
    return [d.outcome.value for d in result.devices]


async def _pending(entry: MockConfigEntry, stage: str) -> PendingAttempt:
    """What a hard restart leaves: an unresolved attempt without a node id."""
    from homeassistant.util import dt as dt_util

    attempt = PendingAttempt(
        dt_util.utcnow(), None, unresolved=True, window_seconds=300, stage=stage
    )
    await entry.runtime_data.store.async_set_pending("6", attempt)
    return attempt


def _node(node_id: int, created_ms: int | None, tag: str | None = None) -> MatterNode:
    return MatterNode(
        node_id,
        str(node_id),
        "COMMISSIONED",
        None,
        created_ms,
        None,
        setup_code_tag=tag,
    )


# ------------------------------------------- the stage is written in order


async def test_stage_is_post_started_before_the_client_gets_the_code(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    hass_storage: dict[str, Any],
) -> None:
    seen: list[str] = []

    async def check() -> None:
        store = api_entry.runtime_data.store
        seen.append(store.pending["6"].stage)
        # Persisted, not only in memory.
        data = hass_storage[f"unifi_matter_sync.{api_entry.entry_id}"]["data"]
        seen.append(data["pending"]["6"]["stage"])

    fake_unifi.on_add = check
    fake_unifi.add_outcomes = [
        AddResult(success=False, node_id=None, status=AddStatus.TIMEOUT)
    ]
    await hass.async_block_till_done()
    assert await _apply(api_entry) == ["timeout"]
    assert seen == [STAGE_POST_STARTED, STAGE_POST_STARTED]
    assert api_entry.runtime_data.store.pending["6"].stage == STAGE_POST_STARTED


async def test_stage_is_window_requested_while_the_window_opens(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FabricMatterClient,
) -> None:
    seen: list[str] = []
    original = fake_matter_client.open_commissioning_window

    async def opening(*args: Any, **kwargs: Any) -> Any:
        seen.append(api_entry.runtime_data.store.pending["6"].stage)
        return await original(*args, **kwargs)

    fake_matter_client.open_commissioning_window = opening  # type: ignore[method-assign]
    assert await _apply(api_entry) == ["added"]
    assert seen == [STAGE_WINDOW_REQUESTED]


# ------------------------------------- restart before the code was handed on


async def test_restart_before_post_is_released_after_the_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    await _pending(api_entry, STAGE_WINDOW_REQUESTED)
    # Still inside the window: blocked.
    assert await _apply(api_entry) == ["pending_retry"]
    freezer.tick(WINDOW + ADD_GRACE)
    assert await _apply(api_entry) == ["added"]
    assert fake_unifi.calls.count("add") == 1
    assert "Pending add attempt released: no code was sent" in caplog.text
    assert code_leaks(caplog.text) == []


# ------------------------------------------------ sent, but nothing arrived


async def test_sent_attempt_without_candidate_is_released_after_margin(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    attempt = await _pending(api_entry, STAGE_POST_STARTED)
    since_ms = int(attempt.since.timestamp() * 1000)
    # An old node, created well before the attempt: not a candidate.
    fake_unifi.matter_nodes = [_node(1000700, since_ms - 3_600_000)]
    freezer.tick(SENT_RELEASE - timedelta(seconds=1))
    assert await _apply(api_entry) == ["pending_retry"]
    freezer.tick(timedelta(seconds=1))
    assert await _apply(api_entry) == ["added"]
    assert fake_unifi.calls.count("add") == 1
    assert "Pending add attempt released: nothing arrived in UniFi" in caplog.text


async def test_sent_attempt_with_empty_node_list_is_released(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _pending(api_entry, STAGE_POST_STARTED)
    freezer.tick(SENT_RELEASE)
    assert await _apply(api_entry) == ["added"]


@pytest.mark.parametrize("created", [None, 1700000000, 10**15])
async def test_implausible_created_at_keeps_it_blocked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
    created: int | None,
) -> None:
    await _pending(api_entry, STAGE_POST_STARTED)
    fake_unifi.matter_nodes = [_node(1000700, created)]
    freezer.tick(SENT_RELEASE + timedelta(days=30))
    assert await _apply(api_entry) == ["pending_retry"]
    assert "add" not in fake_unifi.calls


async def test_foreign_candidate_in_range_keeps_it_blocked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    attempt = await _pending(api_entry, STAGE_POST_STARTED)
    since_ms = int(attempt.since.timestamp() * 1000)
    # Something was created during the attempt; it cannot be told apart.
    fake_unifi.matter_nodes = [
        _node(1000701, since_ms + 5_000, masked_tag_foreign()),
    ]
    freezer.tick(SENT_RELEASE + timedelta(days=30))
    assert await _apply(api_entry) == ["pending_retry"]
    assert "add" not in fake_unifi.calls


async def test_unreadable_node_list_keeps_it_blocked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _pending(api_entry, STAGE_POST_STARTED)
    freezer.tick(SENT_RELEASE + timedelta(days=30))
    fake_unifi.nodes_exc = UnifiConnectionError("synthetic")
    await _apply(api_entry)
    fake_unifi.nodes_exc = None
    store = api_entry.runtime_data.store
    assert store.pending["6"].unresolved is True
    assert "add" not in fake_unifi.calls


@pytest.mark.parametrize("table", [RuntimeError("synthetic"), "UNIFI"])
async def test_unknown_or_unifi_fabric_keeps_it_blocked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FabricMatterClient,
    freezer: FrozenDateTimeFactory,
    table: Any,
) -> None:
    from .fakes import HA_VENDOR, UNIFI_VENDOR, fabric_data

    await _pending(api_entry, STAGE_POST_STARTED)
    if table == "UNIFI":
        table = [fabric_data(HA_VENDOR), fabric_data(UNIFI_VENDOR, index=2)]
    fake_matter_client.fabric_tables = {6: table}
    freezer.tick(SENT_RELEASE + timedelta(days=30))
    await _apply(api_entry)
    store = api_entry.runtime_data.store
    assert store.pending["6"].unresolved is True
    assert "add" not in fake_unifi.calls


async def test_attempt_with_node_id_is_never_released_by_time(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    from homeassistant.util import dt as dt_util

    await api_entry.runtime_data.store.async_set_pending(
        "6", PendingAttempt(dt_util.utcnow(), 1000800, True, 300)
    )
    freezer.tick(SENT_RELEASE + timedelta(days=30))
    assert await _apply(api_entry) == ["pending_retry"]


# ---------------------------------------------------------------- the store


async def test_stage_round_trips_and_unknown_reads_as_post_started(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    from homeassistant.util import dt as dt_util

    store = MappingStore(hass, "stage-test")
    await store.async_set_pending(
        "1", PendingAttempt(dt_util.utcnow(), stage=STAGE_WINDOW_REQUESTED)
    )
    await store.async_set_pending("2", PendingAttempt(dt_util.utcnow()))
    await hass.async_block_till_done()
    data = hass_storage["unifi_matter_sync.stage-test"]["data"]
    data["pending"]["3"] = {**data["pending"]["1"], "stage": "something else"}
    data["pending"]["4"] = {
        k: v for k, v in data["pending"]["1"].items() if k != "stage"
    }
    again = MappingStore(hass, "stage-test")
    await again.async_load()
    stages = {k: p.stage for k, p in again.pending.items()}
    assert stages == {
        "1": STAGE_WINDOW_REQUESTED,
        "2": STAGE_POST_STARTED,
        "3": STAGE_POST_STARTED,
        "4": STAGE_POST_STARTED,
    }
