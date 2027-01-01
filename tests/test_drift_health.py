"""Drift sensor, border router staleness and the fabric baseline. Synthetic only."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
import logging
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync.binary_sensor import (
    ThreadBorderRouterStaleSensor,
    ThreadUnknownFabricSensor,
)
from custom_components.unifi_matter_sync.const import (
    CONF_SITE,
    CONF_THREAD_EXT_PAN_ID,
    CONF_THREAD_NETWORK,
    DOMAIN,
    FABRIC_ALERTS_DEFAULT,
    HEALTH_READ_NODES_DEFAULT,
    ISSUE_UNKNOWN_FABRIC,
    ISSUE_WRITE_UNSUPPORTED,
    OPT_FABRIC_ALERTS,
    OPT_HEALTH_READ_NODES,
)
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.doctor import _drift_detail, async_run_doctor
from custom_components.unifi_matter_sync.drift import fabric_key
from custom_components.unifi_matter_sync.health import (
    ThreadHealthCoordinator,
    fabric_label,
    fabric_labels,
    router_stale,
)
from custom_components.unifi_matter_sync.health_sensor import ThreadFabricsSensor
from custom_components.unifi_matter_sync.store import MappingStore
from custom_components.unifi_matter_sync.unifi.api import (
    MatterNode,
    ThreadBorderRouter,
    ThreadFabric,
    ThreadNetwork,
    UnifiConnectionError,
    UnifiWriteUnsupported,
)
from custom_components.unifi_matter_sync.unifi.client import parse_thread_network

from .fakes import (
    FakeUnifiClient,
    commissioned_nodes,
    fixture_thread_clients,
    load_fixture,
)

FIRST = timedelta(seconds=61)
INTERVAL = timedelta(minutes=5)
# Raw values that must never reach a state, attribute, repair or diagnostics.
LEAKS = (
    "fd00db8",
    "02:00:5e",
    "192.0.2",
    "FAKE-FABRIC-ID",
    "FAKE-FABRIC-NODE",
    "FAKE-ROOT-KEY",
    "FAKE-NETWORK-KEY",
    "1000001",
)
NEW_FABRIC = ThreadFabric(label="Example Guest Fabric", vendor_id=65523)
GUEST = ThreadNetwork("ExampleGuest", 20, None, ext_pan_id="fd00db8000000002")
HOME_ID = "fd00db8000000001"


def _fabric_networks() -> list[ThreadNetwork]:
    records = load_fixture("unifi_thread_networks_fabrics.json")["data"]
    return [n for r in records if (n := parse_thread_network(r)) is not None]


@pytest.fixture
def fake_unifi() -> FakeUnifiClient:
    """UniFi fake with the synthetic clients and a network that lists fabrics."""
    client = FakeUnifiClient(fixture_thread_clients())
    client.thread_networks = _fabric_networks()
    client.matter_nodes = commissioned_nodes(client.clients)
    return client


@pytest.fixture(autouse=True)
def _patch_client(fake_unifi: FakeUnifiClient) -> Any:
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        yield


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    entry.add_to_hass(hass)
    if options is not None:
        hass.config_entries.async_update_entry(entry, options=options)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _entity_id(
    hass: HomeAssistant, entry: MockConfigEntry, domain: str, key: str
) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{entry.entry_id}_{key}"
    )
    assert entity_id is not None, key
    return entity_id


async def _enable(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entry: MockConfigEntry,
    *pairs: tuple[str, str],
) -> list[str]:
    """Enable disabled by default entities; HA reloads the entry 30 s later."""
    registry = er.async_get(hass)
    ids = [_entity_id(hass, entry, domain, key) for domain, key in pairs]
    for entity_id in ids:
        registry.async_update_entity(entity_id, disabled_by=None)
    await hass.async_block_till_done()
    await _advance(hass, freezer, timedelta(seconds=31))
    await _advance(hass, freezer, FIRST)
    return ids


def _health(entry: MockConfigEntry) -> ThreadHealthCoordinator:
    return entry.runtime_data.health  # type: ignore[no-any-return]


def _issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNKNOWN_FABRIC)


def _scoped(
    entry: MockConfigEntry, ext_pan_id: str | None = HOME_ID
) -> MockConfigEntry:
    """The same entry, scoped to the home Thread network."""
    data = {**entry.data, CONF_THREAD_NETWORK: "ExampleThread"}
    if ext_pan_id is not None:
        data[CONF_THREAD_EXT_PAN_ID] = ext_pan_id
    return MockConfigEntry(
        domain=DOMAIN,
        title=entry.title,
        unique_id=entry.unique_id,
        data=data,
        options={},
    )


def _guest_node(fake_unifi: FakeUnifiClient) -> None:
    """A second Thread network and a commissioned node on its channel."""
    home = replace(_fabric_networks()[0], device_count=None)
    fake_unifi.thread_networks = [home, GUEST]
    nodes = commissioned_nodes(fake_unifi.clients)
    nodes[0] = replace(nodes[0], channel=20)
    fake_unifi.matter_nodes = nodes


async def _refresh(entry: MockConfigEntry) -> None:
    await _health(entry).async_refresh()
    await _health(entry).hass.async_block_till_done()


def _fabric_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and "fabric" in r.getMessage()
    ]


def _with_fabric(network: ThreadNetwork, fabric: ThreadFabric) -> ThreadNetwork:
    return replace(network, fabrics=(*(network.fabrics or ()), fabric))


# ----------------------------------------------------------------- defaults


async def test_defaults_read_no_node_list_and_disable_new_entities(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    assert HEALTH_READ_NODES_DEFAULT is False
    assert FABRIC_ALERTS_DEFAULT is False
    await _setup(hass, config_entry)
    await _advance(hass, freezer, FIRST)
    # Still one request pair per poll: no matter/nodes without the option.
    assert fake_unifi.calls == ["login", "list", "networks"]
    assert OPT_HEALTH_READ_NODES not in config_entry.options
    assert _health(config_entry).data.drift is None  # type: ignore[union-attr]
    registry = er.async_get(hass)
    for domain, key in (
        ("sensor", "unifi_drift"),
        ("binary_sensor", "thread_border_router_stale"),
        ("binary_sensor", "thread_unknown_fabric"),
    ):
        entry = registry.async_get(_entity_id(hass, config_entry, domain, key))
        assert (
            entry is not None
            and entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        )
    fabrics = registry.async_get(
        _entity_id(hass, config_entry, "sensor", "thread_fabrics")
    )
    assert fabrics is not None and fabrics.disabled_by is None
    assert _issue(hass) is None


# -------------------------------------------------------------------- drift


async def test_read_nodes_option_computes_drift(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    # One commissioned node more than there are Thread clients.
    fake_unifi.matter_nodes.append(
        MatterNode(
            node_id=3000001,
            client_id=None,
            status="COMMISSIONED",
            error_code=None,
            created_at=None,
            finished_at=None,
            controller="HOME_ASSISTANT",
        )
    )
    await _setup(hass, config_entry, {OPT_HEALTH_READ_NODES: True})
    [drift_id] = await _enable(hass, freezer, config_entry, ("sensor", "unifi_drift"))
    assert "nodes" in fake_unifi.calls
    state = hass.states.get(drift_id)
    assert state is not None
    assert state.state == "1"
    assert state.attributes["commissioned_without_client"] == 1
    assert state.attributes["device_count_mismatch"] == 0
    assert state.attributes["controller_home_assistant"] == 1
    assert state.attributes["controller_unknown"] == 5
    text = json.dumps(dict(state.attributes), default=str)
    for leak in (*LEAKS, "3000001", "2000000"):
        assert leak not in text, leak


@pytest.mark.parametrize(
    "error",
    [
        UnifiWriteUnsupported("unknown_status:NEW_STATUS"),
        UnifiWriteUnsupported("http_403"),
        UnifiConnectionError("HTTP 502"),
    ],
)
async def test_node_list_failure_never_latches_or_fails_the_poll(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
    error: Exception,
) -> None:
    fake_unifi.nodes_exc = error
    await _setup(hass, config_entry, {OPT_HEALTH_READ_NODES: True})
    [drift_id] = await _enable(hass, freezer, config_entry, ("sensor", "unifi_drift"))
    health = _health(config_entry)
    assert health.last_update_success is True
    assert health.data is not None and health.data.drift is None
    assert _health(config_entry).failures == 0
    assert config_entry.runtime_data.store.write_latch is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED) is None
    assert not hass.config_entries.flow.async_progress()
    state = hass.states.get(drift_id)
    assert state is not None and state.state == STATE_UNAVAILABLE
    # The other network sensors keep working.
    routers = _entity_id(hass, config_entry, "sensor", "thread_border_routers_online")
    assert hass.states.get(routers).state == "2"  # type: ignore[union-attr]


async def test_scoped_drift_compares_every_network(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    _guest_node(fake_unifi)
    entry = await _setup(hass, _scoped(config_entry), {OPT_HEALTH_READ_NODES: True})
    await _advance(hass, freezer, FIRST)
    data = _health(entry).data
    assert data is not None and data.drift is not None
    # The node on the other network's channel is not drift.
    assert data.drift.channel_mismatch == 0
    assert data.drift.networks_total == 2
    # The network sensors still show the entry's own network only.
    assert [n.name for n in data.networks or ()] == ["ExampleThread"]


async def test_doctor_and_drift_sensor_agree_with_a_scope(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    _guest_node(fake_unifi)
    entry = await _setup(hass, _scoped(config_entry), {OPT_HEALTH_READ_NODES: True})
    await _advance(hass, freezer, FIRST)
    data = _health(entry).data
    assert data is not None and data.drift is not None
    checks = {c.key: c for c in await async_run_doctor(hass, entry)}
    assert checks["unifi_drift"].detail == _drift_detail(data.drift)


# ----------------------------------------------------------- border routers


async def test_border_router_goes_stale_after_30_minutes(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    seen = dt_util.utcnow() + FIRST
    fake_unifi.thread_networks = [
        ThreadNetwork(
            "ExampleThread",
            15,
            5,
            (ThreadBorderRouter("Example Border Router", fresh=True, last_seen=seen),),
        )
    ]
    await _setup(hass, config_entry)
    [stale_id] = await _enable(
        hass, freezer, config_entry, ("binary_sensor", "thread_border_router_stale")
    )
    state = hass.states.get(stale_id)
    assert state is not None and state.state == STATE_OFF
    assert state.attributes["stale_count"] == 0
    # The same last seen time for more than 30 minutes: stale, even though
    # UniFi still says fresh and nothing else in the poll changed.
    for _ in range(7):
        await _advance(hass, freezer, INTERVAL)
    state = hass.states.get(stale_id)
    assert state is not None and state.state == STATE_ON
    assert state.attributes["stale_count"] == 1
    assert state.attributes["border_routers"][0]["stale"] is True
    assert state.attributes["border_routers"][0]["last_seen"] == seen.isoformat()
    # UniFi says not fresh: stale right away.
    fake_unifi.thread_networks = [
        ThreadNetwork(
            "ExampleThread",
            15,
            5,
            (ThreadBorderRouter("Example Border Router", fresh=False),),
        )
    ]
    await _health(config_entry).async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(stale_id).state == STATE_ON  # type: ignore[union-attr]


async def test_no_per_poll_timestamps_on_enabled_entities(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry)
    await _advance(hass, freezer, FIRST)
    registry = er.async_get(hass)
    for reg in er.async_entries_for_config_entry(registry, config_entry.entry_id):
        if reg.disabled_by is not None or "_thread_" not in f"_{reg.unique_id}":
            continue
        state = hass.states.get(reg.entity_id)
        if state is None:
            continue
        text = json.dumps(dict(state.attributes), default=str)
        assert "last_seen" not in text, reg.entity_id
    routers = hass.states.get(
        _entity_id(hass, config_entry, "sensor", "thread_border_routers_online")
    )
    assert routers is not None
    assert [r["thread_version"] for r in routers.attributes["border_routers"]] == [
        "1.3.0",
        "4",
        None,
    ]
    # The one entity that has it keeps it out of the recorder.
    assert "border_routers" in ThreadBorderRouterStaleSensor._unrecorded_attributes
    # Fabric labels are kept out of the recorder too.
    assert "fabrics" in ThreadFabricsSensor._unrecorded_attributes
    assert "unknown_fabrics" in ThreadUnknownFabricSensor._unrecorded_attributes


# ------------------------------------------------------------------ fabrics


async def test_fabric_baseline_is_silent_then_alerts(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, {OPT_FABRIC_ALERTS: True})
    [unknown_id] = await _enable(
        hass, freezer, config_entry, ("binary_sensor", "thread_unknown_fabric")
    )
    store = config_entry.runtime_data.store
    # First poll that sees fabrics: the baseline, without an alert.
    assert store.known_fabrics is not None and len(store.known_fabrics) == 2
    for key in store.known_fabrics:
        assert "Example" not in key
    assert _issue(hass) is None
    assert hass.states.get(unknown_id).state == STATE_OFF  # type: ignore[union-attr]
    fabrics_state = hass.states.get(
        _entity_id(hass, config_entry, "sensor", "thread_fabrics")
    )
    assert fabrics_state is not None and fabrics_state.state == "2"
    assert fabrics_state.attributes["fabrics"] == [
        {"label": "Example Home", "vendor_id": 65521, "vendor_name": "Example Vendor"},
        {"label": "Example Hub", "vendor_id": 65522, "vendor_name": None},
    ]

    # A fabric outside the baseline.
    network = fake_unifi.thread_networks[0]
    fake_unifi.thread_networks = [
        replace(network, fabrics=(*(network.fabrics or ()), NEW_FABRIC))
    ]
    await _health(config_entry).async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(unknown_id)
    assert state is not None and state.state == STATE_ON
    assert state.attributes["unknown_fabrics"] == ["Example Guest Fabric"]
    issue = _issue(hass)
    assert issue is not None
    # Fixable since the repair fix flows: acknowledging adds it to the
    # baseline (tests/test_repairs.py).
    assert issue.is_fixable is True
    assert issue.data == {"entry_id": config_entry.entry_id}
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["fabrics"] == "Example Guest Fabric"
    # The repair also lists what the baseline accepted without asking.
    assert issue.translation_placeholders["known"] == "Example Home, Example Hub"
    # The new fabric is not learned by being seen.
    assert len(store.known_fabrics) == 2

    # Alerts off: the issue goes, the binary sensor stays on.
    hass.config_entries.async_update_entry(config_entry, options={})
    await hass.async_block_till_done()
    await _health(config_entry).async_refresh()
    await hass.async_block_till_done()
    assert _issue(hass) is None
    assert hass.states.get(unknown_id).state == STATE_ON  # type: ignore[union-attr]

    # Alerts on again, then the fabric leaves: the issue goes.
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_FABRIC_ALERTS: True}
    )
    await hass.async_block_till_done()
    await _health(config_entry).async_refresh()
    await hass.async_block_till_done()
    assert _issue(hass) is not None
    fake_unifi.thread_networks = [network]
    await _health(config_entry).async_refresh()
    await hass.async_block_till_done()
    assert _issue(hass) is None
    assert hass.states.get(unknown_id).state == STATE_OFF  # type: ignore[union-attr]


async def test_without_alerts_no_repair_is_created(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry)
    await _advance(hass, freezer, FIRST)
    network = fake_unifi.thread_networks[0]
    fake_unifi.thread_networks = [replace(network, fabrics=(NEW_FABRIC,))]
    await _health(config_entry).async_refresh()
    await hass.async_block_till_done()
    assert _issue(hass) is None
    data = _health(config_entry).data
    assert data is not None and data.unknown_fabrics == (NEW_FABRIC,)


@pytest.mark.parametrize("listed", [None, ()])
async def test_no_fabric_list_takes_no_baseline(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
    listed: tuple[ThreadFabric, ...] | None,
) -> None:
    fake_unifi.thread_networks = [
        replace(n, fabrics=listed) for n in fake_unifi.thread_networks
    ]
    await _setup(hass, config_entry, {OPT_FABRIC_ALERTS: True})
    await _advance(hass, freezer, FIRST)
    assert config_entry.runtime_data.store.known_fabrics is None
    fabrics = hass.states.get(
        _entity_id(hass, config_entry, "sensor", "thread_fabrics")
    )
    assert fabrics is not None
    assert fabrics.state == (STATE_UNAVAILABLE if listed is None else "0")
    data = _health(config_entry).data
    assert data is not None and data.unknown_fabrics == listed
    assert _issue(hass) is None
    # The first list with fabrics is the baseline, silently.
    fake_unifi.thread_networks = _fabric_networks()
    await _refresh(config_entry)
    known = config_entry.runtime_data.store.known_fabrics
    assert known is not None and len(known) == 2
    assert _issue(hass) is None


async def test_fabric_alert_survives_gaining_an_ext_pan_id(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = await _setup(hass, _scoped(config_entry, None), {OPT_FABRIC_ALERTS: True})
    await _advance(hass, freezer, FIRST)
    store = entry.runtime_data.store
    assert store.known_fabrics is not None and len(store.known_fabrics) == 2
    fake_unifi.thread_networks = [
        _with_fabric(fake_unifi.thread_networks[0], NEW_FABRIC)
    ]
    await _refresh(entry)
    assert _issue(hass) is not None
    # Reconfigure stores the id of the same network: the same scope.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_THREAD_EXT_PAN_ID: HOME_ID}
    )
    await hass.async_block_till_done()
    await _refresh(entry)
    assert len(store.known_fabrics) == 2
    data = _health(entry).data
    assert data is not None and data.unknown_fabrics == (NEW_FABRIC,)
    assert _issue(hass) is not None


async def test_fabric_alert_survives_a_network_rename(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = await _setup(hass, _scoped(config_entry), {OPT_FABRIC_ALERTS: True})
    await _advance(hass, freezer, FIRST)
    store = entry.runtime_data.store
    assert store.known_fabrics is not None and len(store.known_fabrics) == 2
    home = _with_fabric(fake_unifi.thread_networks[0], NEW_FABRIC)
    fake_unifi.thread_networks = [home]
    await _refresh(entry)
    assert _issue(hass) is not None
    # The network is renamed in UniFi (same extended PAN id) and the entry
    # is reconfigured to the new name: the same scope.
    fake_unifi.thread_networks = [replace(home, name="ExampleRenamed")]
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_THREAD_NETWORK: "ExampleRenamed"}
    )
    await hass.async_block_till_done()
    await _refresh(entry)
    assert len(store.known_fabrics) == 2
    data = _health(entry).data
    assert data is not None and data.unknown_fabrics == (NEW_FABRIC,)
    assert _issue(hass) is not None


@pytest.mark.parametrize("change", ["network", "site"])
async def test_fabric_baseline_resets_when_the_scope_changes(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    change: str,
) -> None:
    entry = await _setup(hass, _scoped(config_entry), {OPT_FABRIC_ALERTS: True})
    await _advance(hass, freezer, FIRST)
    store = entry.runtime_data.store
    assert store.known_fabrics is not None and len(store.known_fabrics) == 2
    home = fake_unifi.thread_networks[0]
    # An open alert on the old scope.
    other = ThreadFabric(label="Example Other Fabric", vendor_id=65524)
    fake_unifi.thread_networks = [_with_fabric(home, other)]
    await _refresh(entry)
    assert _issue(hass) is not None
    if change == "network":
        fake_unifi.thread_networks = [home, replace(GUEST, fabrics=(NEW_FABRIC,))]
        data = {
            **entry.data,
            CONF_THREAD_NETWORK: "ExampleGuest",
            CONF_THREAD_EXT_PAN_ID: "fd00db8000000002",
        }
        expected = {fabric_key(NEW_FABRIC)}
    else:
        # Still listed: taken into the new baseline without an alert.
        data = {**entry.data, CONF_SITE: "examplesite"}
        expected = {fabric_key(f) for f in (*(home.fabrics or ()), other)}
    caplog.clear()
    hass.config_entries.async_update_entry(entry, data=data)
    await hass.async_block_till_done()
    await _refresh(entry)
    # The baseline of the other scope says nothing here: a new one, silently.
    assert store.known_fabrics == expected
    assert _issue(hass) is None
    warnings = _fabric_warnings(caplog)
    assert len(warnings) == 1
    for leak in ("Example", "fd00db8", "examplesite"):
        assert leak not in warnings[0], leak
    await _refresh(entry)
    assert len(_fabric_warnings(caplog)) == 1
    await hass.async_block_till_done()
    stored = json.dumps(hass_storage[f"{DOMAIN}.{entry.entry_id}"])
    for leak in ("ExampleGuest", "ExampleThread", "fd00db8", "examplesite"):
        assert leak not in stored, leak


async def test_tagless_fabric_baseline_is_adopted(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    home = fake_unifi.thread_networks[0]
    keys = sorted(fabric_key(f) for f in home.fabrics or ())
    hass_storage[f"{DOMAIN}.{config_entry.entry_id}"] = {
        "version": 1,
        "key": f"{DOMAIN}.{config_entry.entry_id}",
        "data": {"mappings": {}, "known_fabrics": keys},
    }
    fake_unifi.thread_networks = [_with_fabric(home, NEW_FABRIC)]
    await _setup(hass, config_entry, {OPT_FABRIC_ALERTS: True})
    await _advance(hass, freezer, FIRST)
    store = config_entry.runtime_data.store
    # Kept, not taken again: the new fabric still raises the alert.
    assert store.known_fabrics == frozenset(keys)
    assert store.known_fabrics_scope is not None
    assert _issue(hass) is not None


async def test_known_fabrics_survive_a_restart(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    store = MappingStore(hass, "entry-1")
    await store.async_load()
    assert store.known_fabrics is None
    await store.async_set_known_fabrics(["65521:abc", "none:def"])
    await hass.async_block_till_done()
    loaded = MappingStore(hass, "entry-1")
    await loaded.async_load()
    assert loaded.known_fabrics == frozenset({"65521:abc", "none:def"})
    assert loaded.known_fabrics_scope is None
    await loaded.async_set_known_fabrics(["65521:abc"], scope=("t1", "i1"))
    await hass.async_block_till_done()
    again = MappingStore(hass, "entry-1")
    await again.async_load()
    assert again.known_fabrics == frozenset({"65521:abc"})
    assert again.known_fabrics_scope == ("t1", "i1")
    # Without a scope the stored one is kept (the repair fix flow).
    await again.async_set_known_fabrics(["65521:abc", "none:def"])
    assert again.known_fabrics_scope == ("t1", "i1")
    await again.async_clear_known_fabrics()
    assert again.known_fabrics is None and again.known_fabrics_scope is None
    # A store from before this key (or a malformed one) has no baseline.
    hass_storage[f"{DOMAIN}.entry-2"] = {
        "version": 1,
        "key": f"{DOMAIN}.entry-2",
        "data": {"mappings": {}, "known_fabrics": "not a list"},
    }
    old = MappingStore(hass, "entry-2")
    await old.async_load()
    assert old.known_fabrics is None


async def test_diagnostics_redact_fabric_labels(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, {OPT_HEALTH_READ_NODES: True})
    await _advance(hass, freezer, FIRST)
    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    health = diag["thread_health"]
    assert health["fabrics"] == [
        {"label": "**REDACTED**", "vendor_id": 65521},
        {"label": "**REDACTED**", "vendor_id": 65522},
    ]
    assert health["unknown_fabrics"] == 0
    assert health["drift"]["drift"] == 0
    assert health["drift"]["commissioned"] == 5
    assert diag["settings"]["health_read_nodes"] is True
    assert diag["settings"]["fabric_alerts"] is False
    assert diag["store_sizes"]["known_fabrics"] == 2
    text = json.dumps(diag, default=str)
    for leak in (*LEAKS, "Example Home", "Example Hub"):
        assert leak not in text, leak


def test_router_stale_rules() -> None:
    now = dt_util.utcnow()
    recent = now - timedelta(minutes=29)
    old = now - timedelta(minutes=31)
    assert router_stale(ThreadBorderRouter("r", fresh=False), now) is True
    assert router_stale(ThreadBorderRouter("r", fresh=True), now) is False
    assert router_stale(ThreadBorderRouter("r"), now) is None
    assert router_stale(ThreadBorderRouter("r", fresh=True, last_seen=old), now) is True
    assert router_stale(ThreadBorderRouter("r", last_seen=recent), now) is False
    assert router_stale(ThreadBorderRouter("r", fresh=False, last_seen=recent), now)


def test_fabric_labels_are_display_safe_and_capped() -> None:
    assert fabric_label(ThreadFabric(label="[x](http://example.invalid)")) == (
        "x http example.invalid"
    )
    assert fabric_label(ThreadFabric(vendor_name="Example Vendor")) == "Example Vendor"
    assert fabric_label(ThreadFabric(vendor_id=65521)) == "unnamed fabric"
    many = [ThreadFabric(label=f"Example {i:02}") for i in range(15)]
    labels = fabric_labels([*many, *many])
    assert labels == [f"Example {i:02}" for i in range(10)]
