"""Thread health polling and entities, against the repo fakes. Synthetic only."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
import logging
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync.const import (
    DOMAIN,
    ISSUE_CERTIFICATE_CHANGED,
    OPT_HEALTH_INTERVAL,
    OPT_HEALTH_POLLING,
    OPT_MANUAL_MAPPINGS,
)
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.health import (
    HealthData,
    ThreadHealthCoordinator,
    build_topology,
    health_backoff,
    health_settings,
)
from custom_components.unifi_matter_sync.health_sensor import ThreadChannelSensor
from custom_components.unifi_matter_sync.topology import (
    build_forest,
    render_markdown_tree,
)
from custom_components.unifi_matter_sync.unifi.api import (
    ParentKind,
    ThreadBorderRouter,
    ThreadNetwork,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
    UnifiError,
    UnifiRateLimited,
)

from .fakes import (
    FakeMatterClient,
    FakeResponse,
    FakeSession,
    FakeUnifiClient,
    fixture_thread_clients,
    fixture_thread_networks,
)

FIRST = timedelta(seconds=61)
INTERVAL = timedelta(minutes=5)
MAPPED = {"1": "1000001", "2": "1000002"}
# Raw values from the fixtures that must never reach a state, attribute or log.
LEAKS = (
    "fd00:db8",
    "fd00db8",
    "02:00:5e",
    "02005e",
    "192.0.2",
    "1000001",
    "1000002",
    "1000003",
    "1000004",
    "1000005",
    "example-tbr",
    "FAKE-NETWORK-KEY",
    "FAKE-SETUP-CODE",
)
DEVICE_KEYS = ("thread_signal", "thread_parent", "thread_last_seen")
BINARY_KEYS = (
    "thread_connectivity",
    "thread_weak_link",
    "thread_parent_flapping",
)


@pytest.fixture
def fake_unifi() -> FakeUnifiClient:
    """UniFi fake with the synthetic clients and Thread networks."""
    client = FakeUnifiClient(fixture_thread_clients())
    client.thread_networks = fixture_thread_networks()
    return client


@pytest.fixture(autouse=True)
def _patch_client(fake_unifi: FakeUnifiClient) -> Any:
    """Every setup and reload in this module uses the fake, never a socket."""
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        yield


async def _setup(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: FakeUnifiClient,
    options: dict[str, Any] | None = None,
) -> MockConfigEntry:
    if options is not None:
        entry.add_to_hass(hass)
        hass.config_entries.async_update_entry(entry, options=options)
    else:
        entry.add_to_hass(hass)
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _polls(client: FakeUnifiClient) -> int:
    return client.calls.count("list")


def _entity_id(
    hass: HomeAssistant, entry: MockConfigEntry, domain: str, suffix: str
) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{entry.entry_id}_{suffix}"
    )


def _device_entity(
    hass: HomeAssistant, entry: MockConfigEntry, node: int, key: str
) -> str | None:
    domain = "binary_sensor" if key in BINARY_KEYS else "sensor"
    return _entity_id(hass, entry, domain, f"{node}_{key}")


def _state(hass: HomeAssistant, entity_id: str | None) -> str:
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


def _health(entry: MockConfigEntry) -> ThreadHealthCoordinator:
    return entry.runtime_data.health  # type: ignore[no-any-return]


async def _enable_and_reload(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, entity_ids: list[str | None]
) -> None:
    """Enable disabled by default entities; HA reloads the entry 30 s later."""
    registry = er.async_get(hass)
    for entity_id in entity_ids:
        assert entity_id is not None
        registry.async_update_entity(entity_id, disabled_by=None)
    await hass.async_block_till_done()
    await _advance(hass, freezer, timedelta(seconds=31))
    await _advance(hass, freezer, FIRST)


# ------------------------------------------------------------------ polling


async def test_no_request_at_setup_first_poll_is_one_pair(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    assert fake_unifi.calls == ["login"]
    await _advance(hass, freezer, FIRST)
    # One request pair per poll; no sysinfo, no matter/nodes, never a write.
    assert fake_unifi.calls == ["login", "list", "networks"]
    await _advance(hass, freezer, INTERVAL)
    assert fake_unifi.calls == ["login", "list", "networks", "list", "networks"]


async def test_never_faster_than_the_interval(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    await _advance(hass, freezer, FIRST)
    for _ in range(9):
        await _advance(hass, freezer, timedelta(seconds=30))
    assert _polls(fake_unifi) == 1
    await _advance(hass, freezer, timedelta(seconds=31))
    assert _polls(fake_unifi) == 2


async def test_polling_disabled_means_no_requests(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi, {OPT_HEALTH_POLLING: False})
    for _ in range(4):
        await _advance(hass, freezer, timedelta(minutes=30))
    assert fake_unifi.calls == ["login"]
    await _health(config_entry).async_refresh()
    assert fake_unifi.calls == ["login"]
    channel = _entity_id(hass, config_entry, "sensor", "thread_channel")
    assert _state(hass, channel) == STATE_UNAVAILABLE


async def test_no_poll_during_a_write_run(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi, {OPT_MANUAL_MAPPINGS: MAPPED})
    await _advance(hass, freezer, FIRST)
    assert _polls(fake_unifi) == 1
    before = _health(config_entry).data
    sync_manager = config_entry.runtime_data.sync_manager
    async with sync_manager.async_exclusive():
        assert sync_manager.write_running
        await _advance(hass, freezer, INTERVAL)
        await _advance(hass, freezer, INTERVAL)
    assert not sync_manager.write_running
    assert _polls(fake_unifi) == 1
    assert "networks" not in fake_unifi.calls[3:]
    # The last good data is kept, so entities do not flap during the run.
    assert _health(config_entry).data == before
    signal = _device_entity(hass, config_entry, 1, "thread_signal")
    assert _state(hass, signal) == "-62"
    await _advance(hass, freezer, INTERVAL)
    assert _polls(fake_unifi) == 2


async def test_report_lock_does_not_block_polling(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    sync_manager = config_entry.runtime_data.sync_manager
    # A plain report holds the lock but is not a write run.
    async with sync_manager._lock:
        assert sync_manager.busy and not sync_manager.write_running
        await _health(config_entry).async_refresh()
    assert _polls(fake_unifi) == 1


async def test_backoff_doubles_caps_at_four_and_resets(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    health = _health(config_entry)
    fake_unifi.list_exc = UnifiConnectionError("HTTP 502")
    await _advance(hass, freezer, FIRST)
    assert _polls(fake_unifi) == 1
    # About one minute after the first failure, then doubling: 60, 120, 240,
    # 480, 960 s, capped at four times the 5 minute interval (1200 s).
    expected = [60, 120, 240, 480, 960, 1200, 1200]
    for polls, seconds in enumerate(expected, start=1):
        assert health.update_interval == timedelta(seconds=seconds)
        assert health.failures == polls
        # Never polled before the backoff has passed.
        await _advance(hass, freezer, timedelta(seconds=seconds - 2))
        assert _polls(fake_unifi) == polls
        await _advance(hass, freezer, timedelta(seconds=3))
        assert _polls(fake_unifi) == polls + 1
    assert health.update_interval == INTERVAL * 4  # capped
    fake_unifi.list_exc = None
    await _advance(hass, freezer, INTERVAL * 4)
    polls = _polls(fake_unifi)
    assert health.update_interval == INTERVAL
    assert health.failures == 0
    assert health.last_update_success
    # Back on the normal interval: not sooner, not later.
    await _advance(hass, freezer, INTERVAL - timedelta(seconds=2))
    assert _polls(fake_unifi) == polls
    await _advance(hass, freezer, timedelta(seconds=3))
    assert _polls(fake_unifi) == polls + 1


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [
        (1, [60, 120, 240, 240]),
        (5, [60, 120, 240, 480, 960, 1200, 1200]),
        (60, [60, 120, 240, 480, 960, 1920, 3840, 7680, 14400, 14400]),
    ],
)
def test_health_backoff_schedule(minutes: int, expected: list[int]) -> None:
    interval = timedelta(minutes=minutes)
    assert health_backoff(interval, 0) == interval
    got = [health_backoff(interval, n).total_seconds() for n in range(1, 11)]
    assert got[: len(expected)] == expected
    assert max(got) == (interval * 4).total_seconds()
    # A very long outage stays capped and never overflows.
    assert health_backoff(interval, 10_000) == interval * 4


async def test_first_failure_after_restart_recovers_within_two_minutes(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi, {OPT_MANUAL_MAPPINGS: MAPPED})
    health = _health(config_entry)
    fake_unifi.list_exc = UnifiConnectionError("ClientConnectorError")
    await _advance(hass, freezer, FIRST)
    assert _polls(fake_unifi) == 1
    assert not health.last_update_success
    channel = _entity_id(hass, config_entry, "sensor", "thread_channel")
    assert _state(hass, channel) == STATE_UNAVAILABLE
    fake_unifi.list_exc = None
    await _advance(hass, freezer, timedelta(seconds=61))
    # Recovered about two minutes after setup, not after ten.
    assert _polls(fake_unifi) == 2
    assert health.last_update_success
    assert health.failures == 0
    assert health.update_interval == INTERVAL
    assert _state(hass, channel) != STATE_UNAVAILABLE
    signal = _device_entity(hass, config_entry, 1, "thread_signal")
    assert _state(hass, signal) == "-62"


async def test_backoff_never_polls_during_a_write_run(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    health = _health(config_entry)
    fake_unifi.list_exc = UnifiConnectionError("HTTP 502")
    await _advance(hass, freezer, FIRST)
    assert _polls(fake_unifi) == 1
    sync_manager = config_entry.runtime_data.sync_manager
    async with sync_manager.async_exclusive():
        await _advance(hass, freezer, timedelta(seconds=61))
        await _advance(hass, freezer, timedelta(seconds=61))
    # Skipped polls send nothing and do not change the backoff.
    assert _polls(fake_unifi) == 1
    assert health.failures == 1
    assert health.update_interval == timedelta(seconds=60)


async def test_throttled_login_backs_off(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    health = _health(config_entry)
    fake_unifi.list_exc = UnifiRateLimited("login circuit open")
    await health.async_refresh()
    assert not health.last_update_success
    assert health.update_interval == timedelta(seconds=60)


async def test_option_changes_reschedule(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    await _advance(hass, freezer, FIRST)
    assert _polls(fake_unifi) == 1
    health = _health(config_entry)

    hass.config_entries.async_update_entry(
        config_entry, options={OPT_HEALTH_INTERVAL: 1}
    )
    await hass.async_block_till_done()
    assert health.update_interval == timedelta(minutes=1)
    await _advance(hass, freezer, timedelta(seconds=61))
    assert _polls(fake_unifi) == 2

    # Off: no requests at all, entities unavailable instead of stale.
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_HEALTH_POLLING: False, OPT_HEALTH_INTERVAL: 1}
    )
    await hass.async_block_till_done()
    assert health.update_interval is None
    assert health.data is None
    for _ in range(3):
        await _advance(hass, freezer, timedelta(minutes=20))
    assert _polls(fake_unifi) == 2
    channel = _entity_id(hass, config_entry, "sensor", "thread_channel")
    assert _state(hass, channel) == STATE_UNAVAILABLE

    # On again: first poll after the short start delay, then every interval.
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_HEALTH_POLLING: True, OPT_HEALTH_INTERVAL: 10}
    )
    await hass.async_block_till_done()
    await _advance(hass, freezer, FIRST)
    assert _polls(fake_unifi) == 3
    assert _state(hass, channel) == STATE_UNKNOWN
    await _advance(hass, freezer, timedelta(minutes=9))
    assert _polls(fake_unifi) == 3
    await _advance(hass, freezer, timedelta(minutes=1, seconds=1))
    assert _polls(fake_unifi) == 4


async def test_unrelated_option_change_keeps_schedule(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    await _advance(hass, freezer, FIRST)
    await _advance(hass, freezer, timedelta(minutes=4))
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_MANUAL_MAPPINGS: MAPPED}
    )
    await hass.async_block_till_done()
    await _advance(hass, freezer, timedelta(minutes=1, seconds=1))
    assert _polls(fake_unifi) == 2


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, (True, 5)),
        ({OPT_HEALTH_INTERVAL: 0}, (True, 1)),
        ({OPT_HEALTH_INTERVAL: 600}, (True, 60)),
        ({OPT_HEALTH_INTERVAL: 7.0}, (True, 7)),
        ({OPT_HEALTH_INTERVAL: "12"}, (True, 12)),
        ({OPT_HEALTH_INTERVAL: "x"}, (True, 5)),
        ({OPT_HEALTH_INTERVAL: None}, (True, 5)),
        ({OPT_HEALTH_POLLING: False}, (False, 5)),
    ],
)
def test_health_settings_clamped(
    options: dict[str, Any], expected: tuple[bool, int]
) -> None:
    assert health_settings(options) == expected


async def test_unload_cancels_the_first_poll(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await _advance(hass, freezer, timedelta(hours=1))
    assert _polls(fake_unifi) == 0


# ------------------------------------------------------------------ errors


async def test_auth_error_starts_reauth_and_stops_polling(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    fake_unifi.list_exc = UnifiAuthError("session rejected after re-login")
    await _advance(hass, freezer, FIRST)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
    for _ in range(3):
        await _advance(hass, freezer, timedelta(minutes=30))
    assert _polls(fake_unifi) == 1


async def test_certificate_change_raises_issue_and_reauth(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    fake_unifi.list_exc = UnifiCertificateChanged()
    await _advance(hass, freezer, FIRST)
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_CERTIFICATE_CHANGED)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]


async def test_certificate_change_on_networks_request(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    fake_unifi.networks_exc = UnifiCertificateChanged()
    await _health(config_entry).async_refresh()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_CERTIFICATE_CHANGED)


@pytest.mark.parametrize(
    "exc", [UnifiConnectionError("HTTP 404"), UnifiAuthError("access denied")]
)
async def test_networks_failure_only_affects_network_sensors(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    exc: Exception,
) -> None:
    await _setup(hass, config_entry, fake_unifi, {OPT_MANUAL_MAPPINGS: MAPPED})
    fake_unifi.networks_exc = exc
    health = _health(config_entry)
    await health.async_refresh()
    await hass.async_block_till_done()
    assert health.last_update_success
    # A 403 on this list is a permission gap, never a reauth.
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []
    channel = _entity_id(hass, config_entry, "sensor", "thread_channel")
    assert _state(hass, channel) == STATE_UNAVAILABLE
    signal = _device_entity(hass, config_entry, 1, "thread_signal")
    assert _state(hass, signal) == "-62"


async def test_matter_unavailable_fails_the_poll(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    ha_nodes: dict[int, str],
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    fake_matter_client.get_nodes_exc = RuntimeError("synthetic")
    health = _health(config_entry)
    await health.async_refresh()
    assert not health.last_update_success
    assert health.failures == 1


# ------------------------------------------------------------------ entities


async def test_entities_only_for_matched_devices_on_their_device_page(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    devices_before = {d.id for d in dr.async_get(hass).devices}
    await _setup(hass, config_entry, fake_unifi, {OPT_MANUAL_MAPPINGS: MAPPED})
    registry = er.async_get(hass)
    await _advance(hass, freezer, FIRST)

    ours = er.async_entries_for_config_entry(registry, config_entry.entry_id)
    per_device = {e.device_id for e in ours if "thread_" in e.unique_id} - {
        d.id
        for d in dr.async_entries_for_config_entry(
            dr.async_get(hass), config_entry.entry_id
        )
    }
    # Manual 1 and 2, name matched 4. Not 3, 5, 6 (ambiguous or missing), not
    # skipped nodes, and nothing for the clients that match no HA device.
    assert per_device == {ha_nodes[1], ha_nodes[2], ha_nodes[4]}
    for node in (1, 2, 4):
        for key in (*DEVICE_KEYS, "thread_connectivity"):
            entity_id = _device_entity(hass, config_entry, node, key)
            assert entity_id is not None, (node, key)
            entry = registry.async_get(entity_id)
            assert entry is not None
            # Attached to the EXISTING Matter device, not a copy of it.
            assert entry.device_id == ha_nodes[node]
    for node in (3, 5, 6, 7, 8, 9, 10):
        assert _device_entity(hass, config_entry, node, "thread_signal") is None
    # No new device per Thread device: only the service device and the
    # Thread network device, both owned by this entry.
    new_devices = [d for d in dr.async_get(hass).devices if d.id not in devices_before]
    assert sorted(str(d.name) for d in new_devices) == [
        "Thread network",
        "UniFi Matter Sync",
    ]
    assert {d.config_entry_id for d in new_devices} == {config_entry.entry_id}
    # The Matter device stays owned by the Matter entry.
    matter_device = dr.async_get(hass).async_get(ha_nodes[1])
    assert matter_device is not None
    assert matter_device.config_entry_id != config_entry.entry_id
    state = hass.states.get(_device_entity(hass, config_entry, 1, "thread_signal"))
    assert state is not None
    assert state.name == "Hall lamp Thread signal"


async def test_entity_flags_and_values(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi, {OPT_MANUAL_MAPPINGS: MAPPED})
    await _advance(hass, freezer, FIRST)
    registry = er.async_get(hass)

    def reg(node: int, key: str) -> er.RegistryEntry:
        entity_id = _device_entity(hass, config_entry, node, key)
        assert entity_id is not None
        entry = registry.async_get(entity_id)
        assert entry is not None
        return entry

    signal = reg(1, "thread_signal")
    assert signal.disabled_by is None
    assert signal.entity_category is EntityCategory.DIAGNOSTIC
    assert reg(1, "thread_connectivity").disabled_by is None
    assert reg(1, "thread_parent").disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert (
        reg(1, "thread_last_seen").disabled_by is er.RegistryEntryDisabler.INTEGRATION
    )

    state = hass.states.get(signal.entity_id)
    assert state is not None
    assert state.state == "-62"
    assert state.attributes["unit_of_measurement"] == "dBm"
    assert state.attributes["device_class"] == "signal_strength"
    assert _state(hass, _device_entity(hass, config_entry, 2, "thread_signal")) == "-70"
    # The name matched plug has no signal in UniFi: unknown, not unavailable.
    assert _state(hass, _device_entity(hass, config_entry, 4, "thread_signal")) == (
        "unknown"
    )
    connectivity = hass.states.get(
        _device_entity(hass, config_entry, 1, "thread_connectivity")
    )
    assert connectivity is not None
    assert connectivity.state == STATE_ON
    assert connectivity.attributes["device_class"] == "connectivity"
    assert connectivity.attributes["thread_network"] == "ExampleThread"

    # Disabled by default entities, once enabled, carry the parent and time.
    await _enable_and_reload(
        hass,
        freezer,
        [
            _device_entity(hass, config_entry, 1, "thread_parent"),
            _device_entity(hass, config_entry, 1, "thread_last_seen"),
            _device_entity(hass, config_entry, 2, "thread_parent"),
        ],
    )
    parent = hass.states.get(_device_entity(hass, config_entry, 1, "thread_parent"))
    assert parent is not None
    assert parent.state == "Example Border Router"
    assert parent.attributes["parent_type"] == "border_router"
    parent2 = hass.states.get(_device_entity(hass, config_entry, 2, "thread_parent"))
    assert parent2 is not None
    assert parent2.state == "PLUGG smart plug"
    assert parent2.attributes["parent_type"] == "thread_device"
    last_seen = hass.states.get(
        _device_entity(hass, config_entry, 1, "thread_last_seen")
    )
    assert last_seen is not None
    assert last_seen.state == "2026-01-02T00:00:00+00:00"
    assert last_seen.attributes["device_class"] == "timestamp"


async def test_thread_network_sensors(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    channel = _entity_id(hass, config_entry, "sensor", "thread_channel")
    count = _entity_id(hass, config_entry, "sensor", "thread_device_count")
    routers = _entity_id(hass, config_entry, "sensor", "thread_border_routers_online")
    assert _state(hass, channel) == STATE_UNAVAILABLE  # before the first poll
    await _advance(hass, freezer, FIRST)
    state = hass.states.get(channel)
    assert state is not None
    # Three networks with different channels: no single channel is right.
    assert state.state == STATE_UNKNOWN
    assert state.attributes["network_name"] is None
    assert state.attributes["network_count"] == 3
    assert state.attributes["networks"][:2] == [
        {"name": "ExampleThread", "channel": 15, "device_count": 5},
        {"name": "ExampleGuest", "channel": 20, "device_count": 2},
    ]
    assert _state(hass, count) == "7"  # 5 + 2, the broken network has none
    router_state = hass.states.get(routers)
    assert router_state is not None
    assert router_state.state == "2"
    assert router_state.attributes["border_routers_total"] == 3
    assert router_state.attributes["border_routers"] == [
        {
            "name": "Example Border Router",
            "model": "Example TBR One",
            "online": True,
            "thread_version": None,
        },
        {
            "name": "Example Hub Router",
            "model": "Example TBR Two",
            "online": False,
            "thread_version": None,
        },
        {
            "name": "Example Attic Router",
            "model": "Example TBR Three",
            "online": True,
            "thread_version": None,
        },
    ]
    # No network listed: unavailable, not zero.
    fake_unifi.thread_networks = []
    await _health(config_entry).async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, channel) == STATE_UNAVAILABLE
    assert _state(hass, routers) == STATE_UNAVAILABLE


async def test_availability_transitions(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi, {OPT_MANUAL_MAPPINGS: MAPPED})
    health = _health(config_entry)
    signal1 = _device_entity(hass, config_entry, 1, "thread_signal")
    assert signal1 is None  # nothing before the first poll
    await _advance(hass, freezer, FIRST)
    signal1 = _device_entity(hass, config_entry, 1, "thread_signal")
    conn1 = _device_entity(hass, config_entry, 1, "thread_connectivity")
    signal2 = _device_entity(hass, config_entry, 2, "thread_signal")
    channel = _entity_id(hass, config_entry, "sensor", "thread_channel")
    assert _state(hass, conn1) == STATE_ON

    # UniFi unreachable: every health entity is unavailable.
    fake_unifi.list_exc = UnifiConnectionError("ClientConnectorError")
    await health.async_refresh()
    await hass.async_block_till_done()
    for entity_id in (signal1, conn1, signal2, channel):
        assert _state(hass, entity_id) == STATE_UNAVAILABLE

    # Back: available again.
    fake_unifi.list_exc = None
    await health.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, signal1) == "-62"
    assert _state(hass, channel) == STATE_UNKNOWN

    # Listed but offline: connectivity off, still available.
    fake_unifi.clients = [
        replace(c, status="offline") if c.thread_client_id == "1000001" else c
        for c in fake_unifi.clients
    ]
    await health.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, conn1) == STATE_OFF

    # The client vanished from UniFi: that device's entities are unavailable,
    # the others keep their values.
    fake_unifi.clients = [
        c for c in fake_unifi.clients if c.thread_client_id != "1000001"
    ]
    await health.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, signal1) == STATE_UNAVAILABLE
    assert _state(hass, conn1) == STATE_UNAVAILABLE
    assert _state(hass, signal2) == "-70"


async def test_new_matches_create_entities_dynamically(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    await _advance(hass, freezer, FIRST)
    assert _device_entity(hass, config_entry, 4, "thread_signal") is not None
    assert _device_entity(hass, config_entry, 1, "thread_signal") is None
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_MANUAL_MAPPINGS: {"1": "1000001"}}
    )
    await hass.async_block_till_done()
    await _advance(hass, freezer, INTERVAL)
    entity_id = _device_entity(hass, config_entry, 1, "thread_signal")
    conn = _device_entity(hass, config_entry, 1, "thread_connectivity")
    assert entity_id is not None and conn is not None
    assert _state(hass, entity_id) == "-62"
    assert _state(hass, conn) == STATE_ON
    # A further poll does not add duplicates.
    count = len(
        er.async_entries_for_config_entry(er.async_get(hass), config_entry.entry_id)
    )
    await _advance(hass, freezer, INTERVAL)
    assert count == len(
        er.async_entries_for_config_entry(er.async_get(hass), config_entry.entry_id)
    )


async def test_stored_mapping_and_device_without_page(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    await config_entry.runtime_data.store.async_update({"5": "1000004"})
    health = _health(config_entry)
    await health.async_refresh()
    await hass.async_block_till_done()
    # The stored mapping is used, and polling learned nothing new.
    assert _state(hass, _device_entity(hass, config_entry, 5, "thread_signal")) == (
        "-58"
    )
    assert config_entry.runtime_data.store.mappings == {"5": "1000004"}
    # A matched node whose HA device is gone gets no entity and no error.
    dr.async_get(hass).async_remove_device(ha_nodes[2])
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_MANUAL_MAPPINGS: MAPPED}
    )
    await hass.async_block_till_done()
    await health.async_refresh()
    await hass.async_block_till_done()
    assert health.last_update_success
    assert _device_entity(hass, config_entry, 2, "thread_signal") is None


async def test_unmatched_clients_are_counted_in_diagnostics_only(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> None:
    await _setup(hass, config_entry, fake_unifi, {OPT_MANUAL_MAPPINGS: MAPPED})
    await _health(config_entry).async_refresh()
    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    assert diag["thread_health"] == {
        "polling": True,
        "interval_minutes": 5,
        "last_poll_success": True,
        "failures_in_a_row": 0,
        "has_data": True,
        "matched_devices": 3,
        "clients_total": 5,
        "unmatched_clients": 2,
        "networks": 3,
        "border_routers": 3,
        "border_routers_online": 2,
        # health_read_nodes is off and the fixture lists no fabrics.
        "drift": None,
        "fabrics": None,
        "unknown_fabrics": None,
    }
    text = json.dumps(diag["thread_health"])
    for leak in (*LEAKS, "Example", "Hall lamp"):
        assert leak not in text


async def test_diagnostics_before_first_poll(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    assert diag["thread_health"]["has_data"] is False
    assert diag["thread_health"]["networks"] is None
    assert diag["thread_health"]["matched_devices"] == 0


async def test_nothing_leaks_into_states_repr_or_logs(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await _setup(hass, config_entry, fake_unifi, {OPT_MANUAL_MAPPINGS: MAPPED})
    registry = er.async_get(hass)
    await _advance(hass, freezer, FIRST)
    await _enable_and_reload(
        hass,
        freezer,
        [
            entry.entity_id
            for entry in er.async_entries_for_config_entry(
                registry, config_entry.entry_id
            )
            if entry.disabled_by is not None
        ],
    )
    fake_unifi.list_exc = UnifiConnectionError("HTTP 502")
    await _health(config_entry).async_refresh()

    states = [
        s
        for s in hass.states.async_all()
        if (e := registry.async_get(s.entity_id)) is not None
        and e.config_entry_id == config_entry.entry_id
        and "thread" in e.unique_id
    ]
    # Every device entity is enabled now, plus the six network entities with
    # "thread" in their unique id (unifi_drift has none).
    assert len(states) == 3 * 6 + 6
    text = json.dumps(
        [{"state": s.state, "attributes": dict(s.attributes)} for s in states],
        default=str,
    )
    data = _health(config_entry).data
    assert isinstance(data, HealthData)
    for leak in LEAKS:
        assert leak not in text, leak
        assert leak not in repr(data), leak
        assert leak not in caplog.text, leak
    for device_id in ha_nodes.values():
        assert device_id not in text
        assert device_id not in repr(data)


async def test_topology_attributes_on_the_network_sensor(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi)
    channel = _entity_id(hass, config_entry, "sensor", "thread_channel")
    assert _state(hass, channel) == STATE_UNAVAILABLE
    await _advance(hass, freezer, FIRST)
    state = hass.states.get(channel)
    assert state is not None
    assert state.attributes["topology_tree"].splitlines() == [
        "- Example Attic Router",
        "- Example Border Router",
        "  - LAMPA G60 470lm (-58 dBm)",
        "  - LAMPA G95 806lm (-62 dBm)",
        "  - PLUGG smart plug",
        "    - LAMPA G95 806lm (-70 dBm)",
        "- Example Hub Router",
        "- Parent unknown",
        "  - Example Sensor",
    ]
    mermaid = state.attributes["topology_mermaid"]
    assert mermaid.startswith("graph TD\n")
    assert "n1 --> n6" in mermaid and "n6 --> n8" in mermaid
    # Large derived text stays out of the recorder and no id or address shows.
    assert {"topology_mermaid", "topology_tree"} <= state.attributes.keys()
    blob = mermaid + state.attributes["topology_tree"]
    assert not [leak for leak in LEAKS if leak in blob]
    assert "<" not in blob
    # The structured list for the topology card mirrors the same forest.
    nodes = state.attributes["topology_nodes"]
    assert state.attributes["topology_nodes_hidden"] == 0
    assert [(n["label"], n["kind"]) for n in nodes[:4]] == [
        ("Example Attic Router", "router"),
        ("Example Border Router", "router"),
        ("Example Hub Router", "router"),
        ("Parent unknown", "unknown"),
    ]
    by_label = {n["label"]: n for n in nodes if n["label"] != "LAMPA G95 806lm"}
    plug = by_label["PLUGG smart plug"]
    assert plug["parent"] == "n1" and plug["kind"] == "device"
    assert by_label["Example Sensor"]["parent"] == "n3"
    deep = [n for n in nodes if n["parent"] == plug["id"]]
    assert [(n["label"], n["signal_dbm"]) for n in deep] == [("LAMPA G95 806lm", -70)]
    node_blob = json.dumps(nodes)
    assert not [leak for leak in LEAKS if leak in node_blob]
    assert "<" not in node_blob
    assert {
        "topology_mermaid",
        "topology_tree",
        "topology_nodes",
        "topology_nodes_hidden",
    } <= ThreadChannelSensor._unrecorded_attributes


async def test_channel_sensor_single_and_agreeing_networks(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    nets = fake_unifi.thread_networks
    fake_unifi.thread_networks = nets[:1]
    await _setup(hass, config_entry, fake_unifi)
    await _advance(hass, freezer, FIRST)
    channel = _entity_id(hass, config_entry, "sensor", "thread_channel")
    state = hass.states.get(channel or "")
    assert state is not None and state.state == "15"
    assert state.attributes["network_name"] == "ExampleThread"
    fake_unifi.thread_networks = [nets[0], replace(nets[1], channel=15)]
    await _advance(hass, freezer, timedelta(minutes=5))
    state = hass.states.get(channel or "")
    assert state is not None and state.state == "15"
    assert state.attributes["network_name"] is None
    assert state.attributes["network_count"] == 2


async def test_topology_attributes_are_capped(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    template = fake_unifi.clients[3]
    fake_unifi.clients += [
        replace(template, thread_client_id=str(2000000 + i), name=f"Bulb {i}")
        for i in range(1500)
    ]
    await _setup(hass, config_entry, fake_unifi)
    await _advance(hass, freezer, FIRST)
    state = hass.states.get(_entity_id(hass, config_entry, "sensor", "thread_channel"))
    assert state is not None
    for key in ("topology_mermaid", "topology_tree"):
        assert len(state.attributes[key]) <= 6000
        assert " more" in state.attributes[key]
    nodes = state.attributes["topology_nodes"]
    assert len(nodes) == 150 and len(json.dumps(nodes)) <= 24000
    assert state.attributes["topology_nodes_hidden"] > 1300


def _client(cid: str, name: str, **kw: Any) -> Any:
    return replace(fixture_thread_clients()[0], thread_client_id=cid, name=name, **kw)


def test_build_topology_identical_names_and_unknown_parent() -> None:
    routers = fixture_thread_networks()
    clients = [
        _client("a1", "Bulb", parent_id="b1", parent_kind=ParentKind.THREAD_DEVICE),
        _client("a2", "Bulb", parent_id="gone", parent_kind=ParentKind.THREAD_DEVICE),
        _client("b1", "Router", parent_kind=None, parent_chain=("Example Hub Router",)),
        _client("a3", "Bulb", parent_kind=None, parent_chain=()),
    ]
    nodes, brs = build_topology({"a1": "Kitchen lamp"}, clients, tuple(routers))
    assert [r.name for r in brs] == [
        "Example Border Router",
        "Example Hub Router",
        "Example Attic Router",
    ]
    by_key = {n.key: n for n in nodes}
    assert by_key["a1"].parent_key == "b1"
    assert by_key["a1"].name == "Kitchen lamp"  # HA name wins
    assert by_key["a2"].name == "Bulb"  # UniFi name otherwise
    assert by_key["a2"].parent_key is None  # unknown thread parent
    assert by_key["b1"].parent_key == "br:1"  # by unique router name
    assert by_key["a3"].parent_key is None
    forest = build_forest(nodes, brs)
    rendered = render_markdown_tree(forest)
    assert rendered.count("Bulb") == 2 and "Kitchen lamp" in rendered


def test_build_topology_ambiguous_router_name_and_no_networks() -> None:
    nets = fixture_thread_networks()
    dup = ThreadNetwork(name="Other", border_routers=nets[0].border_routers[:1])
    client = _client(
        "c",
        "X",
        parent_kind=None,
        parent_chain=("Example Border Router",),
        network_name=None,
    )
    nodes, _ = build_topology({}, [client], (nets[0], dup))
    assert nodes[0].parent_key is None  # two routers share the name
    own = replace(client, network_name="ExampleThread")
    nodes, _ = build_topology({}, [own], (nets[0], dup))
    assert nodes[0].parent_key == "br:0"  # unique within its own network
    nodes, brs = build_topology({}, [client], None)
    assert brs == () and nodes[0].parent_key is None
    assert (
        render_markdown_tree(build_forest(nodes, brs))
        == "- Parent unknown\n  - X (-62 dBm)"
    )


def _net(name: str, *routers: str) -> ThreadNetwork:
    return ThreadNetwork(
        name=name,
        channel=15,
        border_routers=tuple(ThreadBorderRouter(name=r) for r in routers),
    )


def test_build_topology_two_networks_never_cross() -> None:
    nets = (_net("Net A", "Hub A"), _net("Net B", "Hub B", "Hub B2"))
    clients = [
        _client("a1", "A one", network_name="Net A", parent_chain=("Hub A",)),
        _client("b1", "B one", network_name="Net B", parent_chain=("Hub B",)),
        # name of a router in the other network only: not linked
        _client("b2", "B two", network_name="Net B", parent_chain=("Hub A",)),
        # router parent that is not a client id: not linked
        _client(
            "b3",
            "B three",
            network_name="Net B",
            parent_kind=ParentKind.THREAD_DEVICE,
            parent_id="0x1234",
            parent_chain=("Some router",),
        ),
        # thread parent that lives in the other network: not linked
        _client(
            "b4",
            "B four",
            network_name="Net B",
            parent_kind=ParentKind.THREAD_DEVICE,
            parent_id="a1",
        ),
        # no network name with two networks: only a unique router name links
        _client("n1", "No net", network_name=None, parent_chain=("Hub A",)),
        _client("n2", "No net two", network_name=None, parent_chain=()),
    ]
    nodes, brs = build_topology({}, clients, nets)
    parents = {n.key: n.parent_key for n in nodes}
    assert parents == {
        "a1": "br:0",
        "b1": "br:1",
        "b2": None,
        "b3": None,
        "b4": None,
        "n1": "br:0",
        "n2": None,
    }
    assert {n.key: n.network for n in nodes}["n2"] is None
    forest = build_forest(nodes, brs)
    names = [e.name for e in forest]
    assert names == [
        "Hub A",
        "Hub B",
        "Hub B2",
        "Parent unknown",
        "Parent unknown Net B",
    ]
    unknown_b = next(e for e in forest if e.name == "Parent unknown Net B")
    assert sorted(c.key for c in unknown_b.children) == ["b2", "b3", "b4"]
    assert [c.key for c in forest[3].children] == ["n2"]


def test_build_topology_single_network_infers_membership() -> None:
    nets = (_net("Only", "Hub", "Other hub"),)
    clients = [
        _client("c1", "Known", network_name=None, parent_chain=("Hub",)),
        # border router by MAC but two routers and no name match: unknown
        _client(
            "c2",
            "Unsure",
            network_name=None,
            parent_kind=ParentKind.BORDER_ROUTER,
            parent_chain=("Gone",),
        ),
    ]
    nodes, _ = build_topology({}, clients, nets)
    assert [(n.parent_key, n.network) for n in nodes] == [
        ("br:0", "Only"),
        (None, "Only"),
    ]
    one = (_net("Only", "Hub"),)
    nodes, _ = build_topology({}, clients[1:], one)
    assert nodes[0].parent_key == "br:0"  # a known border router, the only one


def test_build_topology_status() -> None:
    clients = [
        _client("on", "A", status="online"),
        _client("off", "B", status="offline"),
        _client("unk", "C", status=None),
    ]
    nodes, brs = build_topology({}, clients, None)
    assert [n.status for n in nodes] == ["online", "offline", None]
    tree = render_markdown_tree(build_forest(nodes, brs))
    assert tree.count("offline)") == 1


@pytest.mark.parametrize("kind", ["deep", "oversize", "channel_records"])
async def test_hostile_console_body_backs_off_the_health_poll(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
    kind: str,
) -> None:
    """The error the real client raises for a hostile body is a UnifiError."""
    from custom_components.unifi_matter_sync.unifi.client import MAX_LIST_RECORDS

    from .test_hostile_responses import BIG, DEEP, login_ok, make

    bodies = {
        "deep": FakeResponse(200, raw=DEEP),
        "oversize": FakeResponse(200, raw=BIG),
        "channel_records": FakeResponse(200, [{}] * (MAX_LIST_RECORDS + 1)),
    }
    real = make(FakeSession([login_ok(), bodies[kind]]))
    with pytest.raises(UnifiError) as caught:
        await real.async_list_thread_clients()
    await _setup(hass, config_entry, fake_unifi)
    health = _health(config_entry)
    fake_unifi.list_exc = caught.value
    await _advance(hass, freezer, FIRST)
    assert _polls(fake_unifi) == 1
    assert health.failures == 1
    assert health.update_interval == timedelta(seconds=60)
