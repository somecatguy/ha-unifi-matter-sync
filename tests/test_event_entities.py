"""Event entities mirror the bus events of their own entry, with safe data."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import event as event_platform
from custom_components.unifi_matter_sync.const import (
    DOMAIN,
    EVENT_CHANGED,
    EVENT_FABRIC_REMOVED,
    EVENT_NAME_SYNCED,
)

from .fakes import FakeUnifiClient

COMPONENT = Path(__file__).parents[1] / "custom_components" / DOMAIN
BLUEPRINTS = Path(__file__).parents[1] / "blueprints"
KEYS = ("missing_devices", "maintenance")
NODE_ID = 4711
OTHER_ENTRY = "other-entry-id"


def _entity_id(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "event", DOMAIN, f"{entry.entry_id}_{key}"
    )
    assert entity_id is not None
    return entity_id


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    entry.add_to_hass(hass)
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def _setup_enabled(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    """Enable the entities first, like a user who turned them on."""
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for key in KEYS:
        registry.async_get_or_create(
            "event",
            DOMAIN,
            f"{entry.entry_id}_{key}",
            config_entry=entry,
            disabled_by=None,
        )
    await _setup(hass, entry, fake_unifi)


@pytest.fixture
def entry(config_entry: MockConfigEntry) -> MockConfigEntry:
    return config_entry


async def test_disabled_by_default(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await _setup(hass, entry, fake_unifi)
    registry = er.async_get(hass)
    for key in KEYS:
        reg = registry.async_get(_entity_id(hass, entry, key))
        assert reg is not None
        assert reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(reg.entity_id) is None


async def test_mirrors_missing_changed(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await _setup_enabled(hass, entry, fake_unifi)
    entity_id = _entity_id(hass, entry, "missing_devices")
    assert hass.states.get(entity_id).state == STATE_UNKNOWN  # type: ignore[union-attr]
    hass.bus.async_fire(
        EVENT_CHANGED,
        {
            "entry_id": entry.entry_id,
            "reason": "missing_changed",
            "missing": [
                {"name": "Globe lamp", "model": "LAMPA", "state": "missing"},
                {"name": "Bulb", "model": "X", "state": "missing"},
            ],
            "new_missing": ["Globe lamp"],
        },
    )
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["event_type"] == "missing_changed"
    assert state.attributes["missing_count"] == 2
    assert state.attributes["missing_devices"] == ["Globe lamp", "Bulb"]
    assert state.attributes["new_missing"] == ["Globe lamp"]


@pytest.mark.parametrize(
    ("outcome", "event_type"),
    [
        ("added", "add_succeeded"),
        ("already_present", "add_succeeded"),
        ("failed", "add_failed"),
        ("timeout", "add_failed"),
        ("outcome_unknown", "add_failed"),
        ("Not A Token!", "add_failed"),
    ],
)
async def test_mirrors_add_outcomes(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    outcome: str,
    event_type: str,
) -> None:
    await _setup_enabled(hass, entry, fake_unifi)
    entity_id = _entity_id(hass, entry, "missing_devices")
    hass.bus.async_fire(
        EVENT_CHANGED,
        {
            "entry_id": entry.entry_id,
            "reason": "add",
            "missing": [],
            "device": "Globe lamp",
            "model": "LAMPA",
            "outcome": outcome,
            "error_code": "COMMISSIONING_FAILED",
        },
    )
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["event_type"] == event_type
    assert state.attributes["device"] == "Globe lamp"
    assert state.attributes["error_code"] == "COMMISSIONING_FAILED"
    if outcome == "Not A Token!":
        assert state.attributes["outcome"] == "other"
    else:
        assert state.attributes["outcome"] == outcome


async def test_mirrors_maintenance_events(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await _setup_enabled(hass, entry, fake_unifi)
    entity_id = _entity_id(hass, entry, "maintenance")
    hass.bus.async_fire(
        EVENT_FABRIC_REMOVED,
        {
            "entry_id": entry.entry_id,
            "device": "Globe lamp",
            "result": "removed",
            "error": "free text with spaces",
        },
    )
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["event_type"] == "fabric_removed"
    assert state.attributes["result"] == "removed"
    assert state.attributes["error_code"] == "OTHER"
    hass.bus.async_fire(
        EVENT_NAME_SYNCED,
        {
            "entry_id": entry.entry_id,
            "node_id": NODE_ID,
            "old": "Old private name",
            "new": "New private name",
            "result": "renamed",
        },
    )
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["event_type"] == "name_synced"
    assert state.attributes["result"] == "renamed"


async def test_ignores_another_entry(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await _setup_enabled(hass, entry, fake_unifi)
    missing = _entity_id(hass, entry, "missing_devices")
    maintenance = _entity_id(hass, entry, "maintenance")
    hass.bus.async_fire(
        EVENT_CHANGED,
        {"entry_id": OTHER_ENTRY, "reason": "missing_changed", "missing": []},
    )
    hass.bus.async_fire(
        EVENT_NAME_SYNCED, {"entry_id": OTHER_ENTRY, "result": "renamed"}
    )
    hass.bus.async_fire(EVENT_FABRIC_REMOVED, {"result": "removed"})
    await hass.async_block_till_done()
    assert hass.states.get(missing).state == STATE_UNKNOWN  # type: ignore[union-attr]
    assert hass.states.get(maintenance).state == STATE_UNKNOWN  # type: ignore[union-attr]


async def test_unknown_reason_is_ignored(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await _setup_enabled(hass, entry, fake_unifi)
    entity_id = _entity_id(hass, entry, "missing_devices")
    hass.bus.async_fire(
        EVENT_CHANGED, {"entry_id": entry.entry_id, "reason": "something_new"}
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_UNKNOWN  # type: ignore[union-attr]


async def test_no_ids_and_capped_lists_in_attributes(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await _setup_enabled(hass, entry, fake_unifi)
    missing = _entity_id(hass, entry, "missing_devices")
    maintenance = _entity_id(hass, entry, "maintenance")
    many = [{"name": f"Lamp {i}", "model": "M", "state": "missing"} for i in range(25)]
    hass.bus.async_fire(
        EVENT_CHANGED,
        {
            "entry_id": entry.entry_id,
            "reason": "missing_changed",
            "missing": many,
            "new_missing": [m["name"] for m in many],
            "node_id": NODE_ID,
        },
    )
    hass.bus.async_fire(
        EVENT_NAME_SYNCED,
        {
            "entry_id": entry.entry_id,
            "node_id": NODE_ID,
            "old": "Old private name",
            "new": "New private name",
            "result": "renamed",
        },
    )
    await hass.async_block_till_done()
    first = hass.states.get(missing)
    second = hass.states.get(maintenance)
    assert first is not None
    assert second is not None
    assert first.attributes["missing_count"] == 25
    assert len(first.attributes["missing_devices"]) == 10
    assert len(first.attributes["new_missing"]) == 10
    for state in (first, second):
        dumped = json.dumps(dict(state.attributes))
        assert entry.entry_id not in dumped
        assert str(NODE_ID) not in dumped
        assert "private name" not in dumped
        for forbidden in ("entry_id", "node_id", "old", "new"):
            assert forbidden not in state.attributes


async def test_unload_removes_the_listeners(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await _setup_enabled(hass, entry, fake_unifi)
    before = {
        name: hass.bus.async_listeners().get(name, 0)
        for name in (EVENT_CHANGED, EVENT_FABRIC_REMOVED, EVENT_NAME_SYNCED)
    }
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    for name, count in before.items():
        assert hass.bus.async_listeners().get(name, 0) < count


def test_blueprints_and_bus_events_unchanged() -> None:
    assert EVENT_CHANGED == "unifi_matter_sync_changed"
    assert EVENT_FABRIC_REMOVED == "unifi_matter_sync_fabric_removed"
    assert EVENT_NAME_SYNCED == "unifi_matter_sync_name_synced"
    for path in sorted(BLUEPRINTS.rglob("*.yaml")):
        text = path.read_text()
        assert "event.unifi_matter_sync" not in text, path.name
        assert "domain: event" not in text, path.name
    # The platform listens only: the bus events are still fired by events.py
    # and sync.py, never by the entities.
    source = (COMPONENT / "event.py").read_text()
    assert "async_fire" not in source
    assert "async_fire" in (COMPONENT / "events.py").read_text()


def test_event_types_are_translated() -> None:
    expected = {
        key: types for key, (types, _mappers) in event_platform._ENTITIES.items()
    }
    assert set(expected) == set(KEYS)
    for name in ("strings.json", "translations/en.json", "translations/sv.json"):
        data: dict[str, Any] = json.loads((COMPONENT / name).read_text("utf-8"))
        entities = data["entity"]["event"]
        for key, types in expected.items():
            translated = entities[key]["state_attributes"]["event_type"]["state"]
            assert sorted(translated) == sorted(types), (name, key)
            assert all(isinstance(text, str) and text for text in translated.values())
            assert entities[key]["name"]
