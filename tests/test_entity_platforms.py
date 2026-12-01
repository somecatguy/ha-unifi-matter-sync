"""#39: PARALLEL_UPDATES, button failures, stale per device entities, icons."""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import binary_sensor, button, sensor
from custom_components.unifi_matter_sync.const import (
    DEVICE_ENTITY_KEYS,
    DOMAIN,
    HEALTH_STALE_AFTER,
    OPT_HEALTH_INTERVAL,
    OPT_MANUAL_MAPPINGS,
    PENDING_WINDOW,
)
from custom_components.unifi_matter_sync.health import device_entity_node_key
from custom_components.unifi_matter_sync.unifi.api import UnifiConnectionError

from .conftest import add_ha_nodes
from .fakes import (
    FakeMatterClient,
    FakeUnifiClient,
    fixture_thread_clients,
    fixture_thread_networks,
)
from .test_thread_health import (
    FIRST,
    INTERVAL,
    MAPPED,
    _advance,
    _device_entity,
    _setup,
    _state,
)

COMPONENT = Path(__file__).parents[1] / "custom_components" / DOMAIN
ALL_KEYS = sorted(DEVICE_ENTITY_KEYS)
HOUR = timedelta(hours=1)
# Hourly polls: the first one without a match starts the clock, the one
# HEALTH_STALE_AFTER later removes the entities.
POLLS = HEALTH_STALE_AFTER // HOUR + 1
HOURLY = {OPT_MANUAL_MAPPINGS: MAPPED, OPT_HEALTH_INTERVAL: 60}


@pytest.fixture
def fake_unifi() -> FakeUnifiClient:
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


def _entities(hass: HomeAssistant, entry: MockConfigEntry, node: int) -> list[str]:
    return [
        key for key in ALL_KEYS if _device_entity(hass, entry, node, key) is not None
    ]


async def _unmap_node_1(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_MANUAL_MAPPINGS: {"2": MAPPED["2"]}}
    )
    await hass.async_block_till_done()


# --------------------------------------------------------- PARALLEL_UPDATES


def test_parallel_updates() -> None:
    assert sensor.PARALLEL_UPDATES == 0
    assert binary_sensor.PARALLEL_UPDATES == 0
    assert button.PARALLEL_UPDATES == 1


# ------------------------------------------------------------------ button


async def test_button_press_raises_when_unifi_is_unreachable(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.list_exc = UnifiConnectionError("synthetic")
    entity_id = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{setup_integration.entry_id}_dry_run"
    )
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id}, blocking=True
        )
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "report_failed"
    # The button stays pressable and a later press succeeds.
    fake_unifi.list_exc = None
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    assert setup_integration.runtime_data.coordinator.last_update_success


# ------------------------------------------------------- stale entities


async def test_unmatched_device_entities_are_removed_then_recreated(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi, HOURLY)
    await _advance(hass, freezer, FIRST)
    assert _entities(hass, config_entry, 1) == ALL_KEYS
    renamed = _device_entity(hass, config_entry, 1, "thread_signal")

    await _unmap_node_1(hass, config_entry)
    # Unavailable (not removed) while it is missing for fewer polls.
    for _ in range(POLLS - 1):
        await _advance(hass, freezer, HOUR)
        assert _entities(hass, config_entry, 1) == ALL_KEYS
        assert _state(hass, renamed) == STATE_UNAVAILABLE
    await _advance(hass, freezer, HOUR)
    # Gone from the entity registry and the state machine, others untouched.
    assert _entities(hass, config_entry, 1) == []
    assert hass.states.get(renamed or "") is None
    assert _entities(hass, config_entry, 2) == ALL_KEYS
    assert _entities(hass, config_entry, 4) == ALL_KEYS
    # Further polls change nothing.
    await _advance(hass, freezer, HOUR)
    assert _entities(hass, config_entry, 1) == []

    # Matches again: new entities without a reload.
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, OPT_MANUAL_MAPPINGS: MAPPED}
    )
    await hass.async_block_till_done()
    await _advance(hass, freezer, HOUR)
    assert _entities(hass, config_entry, 1) == ALL_KEYS
    assert _state(hass, _device_entity(hass, config_entry, 1, "thread_signal")) == (
        "-62"
    )


async def test_a_short_drop_does_not_remove_entities(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi, HOURLY)
    await _advance(hass, freezer, FIRST)
    signal = _device_entity(hass, config_entry, 1, "thread_signal")
    registry = er.async_get(hass)
    assert signal is not None
    registry.async_update_entity(signal, name="My renamed signal")
    removed: list[str] = []
    hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED,
        lambda event: (
            removed.append(event.data["entity_id"])
            if event.data["action"] == "remove"
            else None
        ),
    )
    await _unmap_node_1(hass, config_entry)
    for _ in range(POLLS - 1):
        await _advance(hass, freezer, HOUR)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, OPT_MANUAL_MAPPINGS: MAPPED}
    )
    await hass.async_block_till_done()
    await _advance(hass, freezer, HOUR)
    # The miss counter resets: more polls later still no removal.
    for _ in range(POLLS + 1):
        await _advance(hass, freezer, HOUR)
    # A second short drop counts from zero again.
    await _unmap_node_1(hass, config_entry)
    for _ in range(POLLS - 1):
        await _advance(hass, freezer, HOUR)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, OPT_MANUAL_MAPPINGS: MAPPED}
    )
    await hass.async_block_till_done()
    await _advance(hass, freezer, HOUR)
    # Never removed (Home Assistant would restore the name of a removed and
    # recreated entity, so the name alone proves nothing).
    assert removed == []
    reg_entry = registry.async_get(signal)
    assert reg_entry is not None
    assert reg_entry.name == "My renamed signal"
    assert _state(hass, signal) == "-62"


async def test_failed_polls_never_remove_entities(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi, HOURLY)
    await _advance(hass, freezer, FIRST)
    fake_unifi.list_exc = UnifiConnectionError("synthetic")
    for _ in range(POLLS + 2):
        await _advance(hass, freezer, HOUR)
    for node in (1, 2, 4):
        assert _entities(hass, config_entry, node) == ALL_KEYS


@pytest.mark.parametrize(
    ("poll_between", "new_id"), [(False, False), (True, False), (True, True)]
)
async def test_recommissioned_device_gets_entities_on_the_new_device(
    hass: HomeAssistant,
    poll_between: bool,
    new_id: bool,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # An hourly poll sees the new device id while it still matches (one
    # missed poll only), so its entities move instead of going stale.
    interval = timedelta(hours=1) if new_id else INTERVAL
    options = {OPT_MANUAL_MAPPINGS: MAPPED, OPT_HEALTH_INTERVAL: interval.seconds // 60}
    await _setup(hass, config_entry, fake_unifi, options)
    await _advance(hass, freezer, FIRST)
    devices = dr.async_get(hass)
    old_device = ha_nodes[1]
    # The Matter device is removed and the node is recommissioned with the
    # same node id, which gives a new HA device. Home Assistant keeps our
    # entities (they belong to another config entry) but detaches them.
    devices.async_remove_device(old_device)
    fake_matter_client.nodes = [n for n in fake_matter_client.nodes if n.node_id != 1]
    await hass.async_block_till_done()
    orphan = er.async_get(hass).async_get(
        _device_entity(hass, config_entry, 1, "thread_signal") or ""
    )
    assert orphan is not None
    assert orphan.device_id is None
    if poll_between:
        await _advance(hass, freezer, interval)
        assert _entities(hass, config_entry, 1) == ALL_KEYS
    spec = {"node_id": 1, "name": "Hall lamp", "vendor": "IKEA of Sweden"}
    spec["model"] = "LAMPA G95 806lm"
    if new_id:
        # Forget the deleted device record (Home Assistant purges it after a
        # while), so the recommissioned node gets a new device id.
        del devices._deleted_devices[old_device]
    # Otherwise the device registry restores the deleted device id.
    new_ids = add_ha_nodes(hass, matter_entry, fake_matter_client, [spec])
    assert (new_ids[1] != old_device) is new_id
    # A device created within the pending window is not matched yet, so
    # wait past it (the old entities may go stale and come back meanwhile).
    for _ in range(PENDING_WINDOW // interval + 1):
        await _advance(hass, freezer, interval)
    assert _entities(hass, config_entry, 1) == ALL_KEYS
    reg_entry = er.async_get(hass).async_get(
        _device_entity(hass, config_entry, 1, "thread_signal") or ""
    )
    assert reg_entry is not None
    assert reg_entry.device_id == new_ids[1]


async def test_leftover_entities_from_an_earlier_run_are_removed(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry, fake_unifi, HOURLY)
    await _advance(hass, freezer, FIRST)
    assert _entities(hass, config_entry, 1) == ALL_KEYS
    # Restart without the mapping: node 1's entities exist only in the
    # registry and are never created again.
    await _unmap_node_1(hass, config_entry)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    await _advance(hass, freezer, FIRST)
    for _ in range(POLLS - 1):
        assert _entities(hass, config_entry, 1) == ALL_KEYS
        await _advance(hass, freezer, HOUR)
    assert _entities(hass, config_entry, 1) == []
    assert _entities(hass, config_entry, 2) == ALL_KEYS


def test_device_entity_node_key() -> None:
    assert device_entity_node_key("e1", "e1_12_thread_signal") == "12"
    assert device_entity_node_key("e1", "e1_12_thread_connectivity") == "12"
    assert device_entity_node_key("e1", "e1_thread_channel") is None
    assert device_entity_node_key("e1", "e1_dry_run") is None
    assert device_entity_node_key("e1", "e2_12_thread_signal") is None
    assert device_entity_node_key("e1", "e1_12_other") is None


# ------------------------------------------------------------------ icons


def test_icons_cover_translated_entities_and_services() -> None:
    icons = json.loads((COMPONENT / "icons.json").read_text())
    strings = json.loads((COMPONENT / "strings.json").read_text())
    for platform, keys in icons["entity"].items():
        for key, spec in keys.items():
            assert key in strings["entity"][platform], (platform, key)
            assert spec["default"].startswith("mdi:")
    assert set(icons["services"]) == set(strings["services"])
    for spec in icons["services"].values():
        assert spec["service"].startswith("mdi:")
    # Entities without a device class icon all have one.
    for key in (
        "thread_parent",
        "thread_channel",
        "thread_device_count",
        "thread_border_routers_online",
        "missing_in_unifi",
    ):
        assert key in icons["entity"]["sensor"]
    assert "dry_run" in icons["entity"]["button"]


async def test_connectivity_is_diagnostic_and_enabled(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    """#138: connectivity stays off the main device page, still enabled."""
    await _setup(hass, config_entry, fake_unifi, HOURLY)
    await _advance(hass, freezer, FIRST)
    entity_id = _device_entity(hass, config_entry, 1, "thread_connectivity")
    assert entity_id is not None
    reg = er.async_get(hass).async_get(entity_id)
    assert reg is not None
    assert reg.entity_category is EntityCategory.DIAGNOSTIC
    assert reg.disabled_by is None
