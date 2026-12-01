"""Second review pass (N1 to N4): real client semantics and per device clears."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    OPT_CLEAR_ADD_RECORDS,
    OPT_CLEAR_PENDING,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.store import PendingAttempt
from custom_components.unifi_matter_sync.sync import SyncManager
from custom_components.unifi_matter_sync.unifi.api import (
    AddResult,
    AddStatus,
    MatterNode,
    UnifiCommissioningFailed,
)
from custom_components.unifi_matter_sync.unifi.client import UnifiClient

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_PASSWORD,
    OUR_CODE_TAG,
    FakeMatterClient,
    FakeResponse,
    FakeSession,
    FakeUnifiClient,
    Hang,
    flat_schema,
    load_fixture,
)

NODES = "/proxy/network/v2/api/site/default/matter/nodes"


def _manager(entry: MockConfigEntry) -> SyncManager:
    manager: SyncManager = entry.runtime_data.sync_manager
    return manager


def _outcomes(result: Any) -> list[tuple[int, str]]:
    return [(d.node.node_id, d.outcome.value) for d in result.devices]


# ----------------------------------------------------------------- N1


async def test_n1_cancel_during_real_post_keeps_device_blocked(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    clients = load_fixture("unifi_active_clients.json")
    sysinfo = load_fixture("unifi_sysinfo.json")
    history = load_fixture("unifi_matter_nodes.json")
    session = FakeSession(
        [
            FakeResponse(200, headers={"x-csrf-token": "csrf-1"}),  # setup login
            FakeResponse(200, sysinfo),  # plan
            FakeResponse(200, clients),
            FakeResponse(200, history),  # plan: node list (presence evidence)
            FakeResponse(200, clients),  # fresh re-match
            # Fresh re-match: the strict node list, also the in progress check.
            FakeResponse(200, history),
            FakeResponse(200, history),  # client snapshot
            Hang(),  # the add POST never answers
        ]
    )
    client = UnifiClient(
        session,  # type: ignore[arg-type]
        host="192.0.2.1",
        port=443,
        username="ha-matter-sync",
        password=FAKE_PASSWORD,
        site="default",
        fingerprint=FAKE_FINGERPRINT,
    )
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    manager = _manager(config_entry)

    def post_count() -> int:
        return sum(
            1
            for r in session.requests
            if r["method"] == "POST" and urlsplit(r["url"]).path == NODES
        )

    task = hass.async_create_task(manager.async_apply(None, confirm=True))
    while post_count() == 0:
        await asyncio.sleep(0)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    store = config_entry.runtime_data.store
    assert store.pending["6"].unresolved is True
    assert manager.busy is False

    freezer.tick(timedelta(minutes=31))
    session.queue(
        FakeResponse(200, sysinfo),
        FakeResponse(200, clients),
        FakeResponse(200, history),  # plan: node list
        FakeResponse(200, history),  # reconcile: nothing new, stays blocked
    )
    result = await manager.async_apply(None, confirm=True)
    assert _outcomes(result) == [(6, "pending_retry")]
    assert post_count() == 1
    assert len(fake_matter_client.open_calls) == 1
    assert session.responses == []


# ----------------------------------------------------------------- N2


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


async def _with_spare(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    add_ha_nodes(
        hass,
        matter_entry,
        client,
        [{"node_id": 11, "name": "Spare A", "vendor": "V1", "model": "Model A"}],
    )
    freezer.tick(timedelta(hours=1))


async def _open_settings(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )


def _choices(form: Any, key: str) -> list[tuple[str, str]]:
    field = next(k for k in flat_schema(form["data_schema"]) if k == key)
    options = flat_schema(form["data_schema"])[field].config["options"]
    return [(o["value"], o["label"]) for o in options]


async def test_n2_clear_pending_only_for_chosen_device(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _with_spare(hass, matter_entry, fake_matter_client, freezer)
    store = api_entry.runtime_data.store
    for key in ("6", "11"):
        await store.async_set_pending(
            key, PendingAttempt(dt_now(hass), None, unresolved=True)
        )
    form = await _open_settings(hass, api_entry)
    labels = dict(_choices(form, OPT_CLEAR_PENDING))
    assert set(labels) == {"6", "11"}
    assert labels["6"].startswith("Globe lamp")
    await hass.config_entries.options.async_configure(
        form["flow_id"], {CONF_WRITE_MODE: WRITE_MODE_API, OPT_CLEAR_PENDING: ["6"]}
    )
    await hass.async_block_till_done()
    assert set(store.pending) == {"11"}
    result = await _manager(api_entry).async_apply(None, max_devices=5, confirm=True)
    assert sorted(_outcomes(result)) == [(6, "added"), (11, "pending_retry")]


async def test_n2_clear_add_records_only_for_chosen_device(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _with_spare(hass, matter_entry, fake_matter_client, freezer)
    # Commissioned, but UniFi lists them under other ids: both stay missing.
    fake_unifi.active_id_offset = 500000
    manager = _manager(api_entry)
    first = await manager.async_apply(None, max_devices=5, confirm=True)
    assert sorted(_outcomes(first)) == [(6, "added"), (11, "added")]
    store = api_entry.runtime_data.store
    # A third device's mapping points at a client UniFi still lists.
    await store.async_update({"4": "1000003"})

    form = await _open_settings(hass, api_entry)
    assert {k for k, _ in _choices(form, OPT_CLEAR_ADD_RECORDS)} == {"4", "6", "11"}
    await hass.config_entries.options.async_configure(
        form["flow_id"],
        {CONF_WRITE_MODE: WRITE_MODE_API, OPT_CLEAR_ADD_RECORDS: ["6", "4"]},
    )
    await hass.async_block_till_done()
    assert set(store.added) == {"11"}
    assert "6" not in store.mappings  # its client is not listed
    assert store.mappings["4"] == "1000003"  # still listed: kept
    second = await manager.async_apply(None, max_devices=5, confirm=True)
    assert sorted(_outcomes(second)) == [(6, "added"), (11, "already_added")]
    assert [c[0] for c in fake_matter_client.open_calls] == [6, 11, 6]


async def test_n2_unifi_error_keeps_mappings(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    from custom_components.unifi_matter_sync.unifi.api import UnifiConnectionError

    store = api_entry.runtime_data.store
    await store.async_update({"6": "9999"})
    form = await _open_settings(hass, api_entry)
    fake_unifi.list_exc = UnifiConnectionError()
    await hass.config_entries.options.async_configure(
        form["flow_id"],
        {CONF_WRITE_MODE: WRITE_MODE_API, OPT_CLEAR_ADD_RECORDS: ["6"]},
    )
    await hass.async_block_till_done()
    assert store.mappings["6"] == "9999"


def dt_now(hass: HomeAssistant) -> Any:
    from homeassistant.util import dt as dt_util

    return dt_util.utcnow()


# ----------------------------------------------------------------- N3


async def _timeout_without_id(entry: MockConfigEntry, fake: FakeUnifiClient) -> Any:
    fake.add_outcomes = [
        AddResult(success=False, node_id=None, status=AddStatus.TIMEOUT)
    ]
    await _manager(entry).async_apply(None, confirm=True)
    return entry.runtime_data.store.pending["6"]


def _node(node_id: int, created: int | None) -> MatterNode:
    # Our add: UniFi shows the suffix of the code that was sent (issue 57).
    return MatterNode(
        node_id,
        str(node_id),
        "COMMISSIONED",
        None,
        created,
        None,
        setup_code_tag=OUR_CODE_TAG,
    )


@pytest.mark.parametrize(
    ("offset_s", "adopted"),
    [
        (-100, True),  # inside the 120 s clock skew tolerance
        (-130, False),  # before it
        (300 + 30 + 60, True),  # last second of window + grace + slack
        (300 + 30 + 61, False),  # later: probably added by hand
    ],
)
async def test_n3_reconcile_time_bounds(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    offset_s: int,
    adopted: bool,
) -> None:
    pending = await _timeout_without_id(api_entry, fake_unifi)
    since_ms = int(pending.since.timestamp() * 1000)
    fake_unifi.matter_nodes = [_node(1000150, since_ms + offset_s * 1000)]
    await _manager(api_entry).async_apply(None, confirm=True)
    store = api_entry.runtime_data.store
    assert ("6" in store.added) is adopted
    assert ("6" in store.pending) is not adopted


@pytest.mark.parametrize(
    "created", [None, 1700000000, 10**15], ids=["none", "seconds", "huge"]
)
async def test_n3_implausible_created_at_stays_blocked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    created: int | None,
) -> None:
    pending = await _timeout_without_id(api_entry, fake_unifi)
    since_ms = int(pending.since.timestamp() * 1000)
    fake_unifi.matter_nodes = [
        _node(1000150, since_ms + 1000),  # would be a clean single candidate
        _node(1000151, created),
    ]
    await _manager(api_entry).async_apply(None, confirm=True)
    store = api_entry.runtime_data.store
    assert "6" not in store.added
    assert store.pending["6"].unresolved is True


async def test_n3_failed_terminal_keeps_window_for_later(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.add_outcomes = [UnifiCommissioningFailed("COMMISSIONING_REJECTED")]
    await _manager(api_entry).async_apply(None, confirm=True)
    # The window is fixed at the Matter server default of 300 s.
    assert api_entry.runtime_data.store.pending["6"].window_seconds == 300
