"""Weak link and parent flapping alerts (opt in, in memory). Synthetic only."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync.const import (
    DEVICE_ENTITY_KEYS,
    DOMAIN,
    LINK_ALERTS_DEFAULT,
    OPT_LINK_ALERTS,
    OPT_MANUAL_MAPPINGS,
    OPT_PARENT_FLAP_CHANGES,
    OPT_PARENT_FLAP_WINDOW_MINUTES,
    OPT_WEAK_SIGNAL_DBM,
    OPT_WEAK_SIGNAL_POLLS,
)
from custom_components.unifi_matter_sync.health import device_entity_node_key
from custom_components.unifi_matter_sync.health_sensor import ThreadParentSensor
from custom_components.unifi_matter_sync.link import (
    LinkSettings,
    LinkTracker,
    link_settings,
)

from .fakes import FakeUnifiClient, fixture_thread_clients, fixture_thread_networks

FIRST = timedelta(seconds=61)
INTERVAL = timedelta(minutes=5)
NOW = datetime(2026, 1, 1, tzinfo=UTC)
# Raw parent references used below: they must never reach a state or attribute.
PARENT_REFS = ("parent-ref-aaa", "parent-ref-bbb", "parent-ref-ccc")


@pytest.fixture
def fake_unifi() -> FakeUnifiClient:
    """UniFi fake with the synthetic clients and Thread networks."""
    client = FakeUnifiClient(fixture_thread_clients())
    client.thread_networks = fixture_thread_networks()
    return client


@pytest.fixture(autouse=True)
def _patch_client(fake_unifi: FakeUnifiClient) -> Any:
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        yield


def _set_lamp(
    client: FakeUnifiClient,
    signal: int | None,
    parent: int | None = None,
    parent_name: str = "Example Border Router",
) -> None:
    """Change the signal and parent of the client of node 1 (1000001)."""
    updated = []
    for c in client.clients:
        if c.thread_client_id == "1000001":
            c = replace(
                c,
                signal_dbm=signal,
                parent_id=PARENT_REFS[parent] if parent is not None else None,
                parent_chain=(parent_name,),
            )
        updated.append(c)
    client.clients = updated


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _uid(entry: MockConfigEntry, key: str) -> str:
    return f"{entry.entry_id}_1_{key}"


def _entity(hass: HomeAssistant, entry: MockConfigEntry, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, _uid(entry, key))
    assert entity_id is not None, key
    return entity_id


async def _setup(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entry: MockConfigEntry,
    options: dict[str, Any] | None,
    enable: bool = True,
) -> tuple[str, str, str]:
    """Set up, enable the link sensors and the parent sensor, return their ids.

    Two polls have run on return (one before and one after the reload that
    enabling the entities causes), both on the client list as it is now.
    """
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={OPT_MANUAL_MAPPINGS: {"1": "1000001"}, **(options or {})}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # The per device entities are created by the first poll.
    await _advance(hass, freezer, FIRST)
    ids = (
        _entity(hass, entry, "binary_sensor", "thread_weak_link"),
        _entity(hass, entry, "binary_sensor", "thread_parent_flapping"),
        _entity(hass, entry, "sensor", "thread_parent"),
    )
    if enable:
        registry = er.async_get(hass)
        for entity_id in ids:
            registry.async_update_entity(entity_id, disabled_by=None)
        await hass.async_block_till_done()
        # Enabling reloads the entry (new coordinator, empty tracker).
        await _advance(hass, freezer, timedelta(seconds=31))
        await _advance(hass, freezer, FIRST)
    return ids


def _on(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


# ------------------------------------------------------------ pure tracker


def _observe(
    tracker: LinkTracker,
    settings: LinkSettings,
    signal: int | None,
    parent: str | None,
    minute: int,
) -> Any:
    return tracker.observe(
        "1", signal, parent, NOW + timedelta(minutes=minute), settings
    )


def test_weak_needs_consecutive_polls() -> None:
    tracker, settings = LinkTracker(), LinkSettings(enabled=True)
    assert not _observe(tracker, settings, -95, "a", 0).weak
    assert not _observe(tracker, settings, -95, "a", 1).weak
    # One sample at the threshold breaks the run: the count starts over.
    assert not _observe(tracker, settings, -90, "a", 2).weak
    assert not _observe(tracker, settings, -95, "a", 3).weak
    assert not _observe(tracker, settings, -95, "a", 4).weak
    assert _observe(tracker, settings, -95, "a", 5).weak


def test_missing_signal_neither_counts_nor_resets() -> None:
    tracker, settings = LinkTracker(), LinkSettings(enabled=True)
    _observe(tracker, settings, -95, "a", 0)
    _observe(tracker, settings, None, "a", 1)
    _observe(tracker, settings, -95, "a", 2)
    assert _observe(tracker, settings, -95, "a", 3).weak


def test_weak_clears_only_above_the_hysteresis() -> None:
    tracker, settings = LinkTracker(), LinkSettings(enabled=True)
    for minute in range(3):
        state = _observe(tracker, settings, -95, "a", minute)
    assert state.weak
    # Back at and just above the threshold, inside the 3 dB band: still weak.
    assert _observe(tracker, settings, -90, "a", 3).weak
    assert _observe(tracker, settings, -88, "a", 4).weak
    # Threshold + 3 clears it.
    assert not _observe(tracker, settings, -87, "a", 5).weak
    # And it needs a full new run to come back.
    assert not _observe(tracker, settings, -95, "a", 6).weak


def test_parent_flapping_counts_changes_inside_the_window() -> None:
    tracker = LinkTracker()
    settings = LinkSettings(
        enabled=True, flap_changes=3, flap_window=timedelta(hours=1)
    )
    assert _observe(tracker, settings, -60, "a", 0).changes_in_window == 0
    assert _observe(tracker, settings, -60, "b", 10).changes_in_window == 1
    # Same parent again: no change. A missing parent is ignored.
    assert _observe(tracker, settings, -60, "b", 15).changes_in_window == 1
    assert _observe(tracker, settings, -60, None, 16).changes_in_window == 1
    assert _observe(tracker, settings, -60, "b", 17).changes_in_window == 1
    assert not _observe(tracker, settings, -60, "a", 20).flapping
    state = _observe(tracker, settings, -60, "b", 30)
    assert state.flapping and state.changes_in_window == 3
    assert state.last_parent_change == NOW + timedelta(minutes=30)
    # The first change leaves the window 60 minutes after it.
    state = _observe(tracker, settings, -60, "b", 71)
    assert state.changes_in_window == 2 and not state.flapping
    state = _observe(tracker, settings, -60, "b", 200)
    assert state.changes_in_window == 0 and not state.flapping
    # The time of the last change is kept after it left the window.
    assert state.last_parent_change == NOW + timedelta(minutes=30)


def test_clear_and_prune_forget_state() -> None:
    tracker, settings = LinkTracker(), LinkSettings(enabled=True)
    for minute in range(3):
        _observe(tracker, settings, -95, "a", minute)
    tracker.prune({"2"})
    assert not _observe(tracker, settings, -95, "a", 4).weak
    tracker.clear()
    assert _observe(tracker, settings, -95, "b", 5).changes_in_window == 0


def test_settings_defaults_clamp_and_ignore_garbage() -> None:
    default = link_settings({})
    assert default == LinkSettings()
    assert (
        default.enabled is LINK_ALERTS_DEFAULT is False
        and default.weak_dbm == -90
        and default.weak_polls == 3
        and default.flap_changes == 3
        and default.flap_window == timedelta(minutes=60)
    )
    clamped = link_settings(
        {
            OPT_LINK_ALERTS: True,
            OPT_WEAK_SIGNAL_DBM: -500,
            OPT_WEAK_SIGNAL_POLLS: 0,
            OPT_PARENT_FLAP_CHANGES: 99,
            OPT_PARENT_FLAP_WINDOW_MINUTES: 1,
        }
    )
    assert clamped.enabled
    assert clamped.weak_dbm == -120
    assert clamped.weak_polls == 1
    assert clamped.flap_changes == 20
    assert clamped.flap_window == timedelta(minutes=5)
    garbage = link_settings({OPT_WEAK_SIGNAL_DBM: "x", OPT_WEAK_SIGNAL_POLLS: None})
    assert garbage.weak_dbm == -90 and garbage.weak_polls == 3


def test_new_keys_are_per_device_entity_keys() -> None:
    assert {"thread_weak_link", "thread_parent_flapping"} <= DEVICE_ENTITY_KEYS
    # The stale entity cleanup recognises them: same unique id pattern.
    for key in ("thread_weak_link", "thread_parent_flapping"):
        assert device_entity_node_key("e1", f"e1_12_{key}") == "12"
    assert "last_parent_change" in ThreadParentSensor._unrecorded_attributes


# ------------------------------------------------------------- integration


async def test_off_by_default_changes_nothing(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    weak, flap, parent = await _setup(hass, freezer, config_entry, None)
    # Very weak and changing parents for many polls: nothing is evaluated.
    for index in range(6):
        _set_lamp(fake_unifi, -110, index % 3)
        await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_UNKNOWN
    assert _on(hass, flap) == STATE_UNKNOWN
    attributes = hass.states.get(parent).attributes  # type: ignore[union-attr]
    # Additive attributes appear only with the option on.
    assert dict(attributes) == {
        "parent_type": "border_router",
        "friendly_name": attributes["friendly_name"],
    }
    # The new entities are disabled by default when first registered.
    assert LINK_ALERTS_DEFAULT is False


async def test_new_entities_are_disabled_by_default(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    ids = await _setup(
        hass, freezer, config_entry, {OPT_LINK_ALERTS: True}, enable=False
    )
    registry = er.async_get(hass)
    for entity_id in ids[:2]:
        entry = registry.async_get(entity_id)
        assert entry is not None
        assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert entry.original_device_class == "problem"


async def test_weak_link_after_consecutive_polls_with_hysteresis(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    weak, _flap, _parent = await _setup(
        hass, freezer, config_entry, {OPT_LINK_ALERTS: True}
    )
    _set_lamp(fake_unifi, -95)
    await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_OFF
    await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_OFF
    await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_ON
    # Inside the 3 dB band it stays on; at threshold + 3 it clears.
    _set_lamp(fake_unifi, -89)
    await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_ON
    _set_lamp(fake_unifi, -87)
    await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_OFF


async def test_custom_threshold_and_polls_are_used(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    weak, _flap, _parent = await _setup(
        hass,
        freezer,
        config_entry,
        {OPT_LINK_ALERTS: True, OPT_WEAK_SIGNAL_DBM: -60, OPT_WEAK_SIGNAL_POLLS: 1},
    )
    _set_lamp(fake_unifi, -62)
    await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_ON


async def test_parent_flapping_and_attributes_without_identifiers(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set_lamp(fake_unifi, -60, 0)
    weak, flap, parent = await _setup(
        hass,
        freezer,
        config_entry,
        {OPT_LINK_ALERTS: True, OPT_PARENT_FLAP_CHANGES: 3},
    )
    assert _on(hass, flap) == STATE_OFF
    for index, ref in enumerate((1, 2, 0), start=1):
        _set_lamp(fake_unifi, -60, ref, parent_name=f"Router {ref}")
        await _advance(hass, freezer, INTERVAL)
        expected = STATE_ON if index >= 3 else STATE_OFF
        assert _on(hass, flap) == expected, index
    parent_state = hass.states.get(parent)
    flap_state = hass.states.get(flap)
    assert parent_state is not None and flap_state is not None
    assert parent_state.attributes["parent_changes_window"] == 3
    assert parent_state.attributes["last_parent_change"] is not None
    assert flap_state.attributes["parent_changes_window"] == 3
    # Only the kind and the name of the parent: no reference of any kind.
    assert parent_state.state == "Router 0"
    assert parent_state.attributes["parent_type"] == "border_router"
    for state in (hass.states.get(weak), parent_state, flap_state):
        assert state is not None
        text = json.dumps([state.state, dict(state.attributes)], default=str)
        for leak in PARENT_REFS:
            assert leak not in text
        assert "hash" not in text.casefold()
    # A change that stays out of the window stops counting.
    for _ in range(14):
        await _advance(hass, freezer, INTERVAL)
    assert _on(hass, flap) == STATE_OFF
    parent_state = hass.states.get(parent)
    assert parent_state is not None
    assert parent_state.attributes["parent_changes_window"] == 0


async def test_state_is_not_stored_and_resets_on_restart(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    weak, _flap, _parent = await _setup(
        hass, freezer, config_entry, {OPT_LINK_ALERTS: True}
    )
    _set_lamp(fake_unifi, -100)
    for _ in range(3):
        await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_ON
    stored = json.dumps(
        config_entry.runtime_data.store.__dict__, default=lambda o: repr(o)
    )
    assert "parent-ref" not in stored
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    await _advance(hass, freezer, FIRST)
    # One weak sample after a restart is not three in a row.
    assert _on(hass, weak) == STATE_OFF


async def test_switching_the_option_off_clears_the_memory(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    weak, _flap, _parent = await _setup(
        hass, freezer, config_entry, {OPT_LINK_ALERTS: True}
    )
    _set_lamp(fake_unifi, -100)
    for _ in range(3):
        await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_ON
    mapping = {OPT_MANUAL_MAPPINGS: {"1": "1000001"}}
    hass.config_entries.async_update_entry(config_entry, options=mapping)
    await _advance(hass, freezer, INTERVAL)
    assert _on(hass, weak) == STATE_UNKNOWN
    hass.config_entries.async_update_entry(
        config_entry, options={**mapping, OPT_LINK_ALERTS: True}
    )
    await _advance(hass, freezer, INTERVAL)
    # A fresh count: one sample, not weak yet.
    assert _on(hass, weak) == STATE_OFF
