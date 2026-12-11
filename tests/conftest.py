"""Shared fixtures. Everything is synthetic and runs against fakes."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
)

from custom_components.unifi_matter_sync.const import (
    CONF_FINGERPRINT,
    CONF_SITE,
    CONF_WRITE_MODE,
    DOMAIN,
    WRITE_MODE_REPORT_ONLY,
)

from .fakes import (
    FAKE_FABRIC,
    FAKE_FINGERPRINT,
    FAKE_PASSWORD,
    FabricMatterClient,
    FakeMatterClient,
    FakeUnifiClient,
    commissioned_nodes,
    fixture_thread_clients,
    load_fixture,
    make_matter_node,
)

ENTRY_DATA = {
    CONF_HOST: "192.0.2.1",
    CONF_PORT: 443,
    CONF_USERNAME: "ha-matter-sync",
    CONF_PASSWORD: FAKE_PASSWORD,
    CONF_SITE: "default",
    CONF_FINGERPRINT: FAKE_FINGERPRINT,
    CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY,
}
CONTROLLER_ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable loading custom integrations in every test."""


@pytest.fixture
def fake_matter_client() -> FakeMatterClient:
    """Return a fake Matter client with get_matter_fabrics, like live HA.

    Its fabric tables hold Home Assistant's fabric only unless a test sets
    another one. Tests of the cached attribute fallback override this with
    a plain FakeMatterClient.
    """
    return FabricMatterClient(yields=0)


@pytest.fixture
async def matter_entry(
    hass: HomeAssistant, fake_matter_client: FakeMatterClient
) -> MockConfigEntry:
    """Set up a mocked Matter integration whose runtime data holds the fake."""

    mock_integration(hass, MockModule("matter"))
    entry = MockConfigEntry(domain="matter", data={})
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = SimpleNamespace(
        adapter=SimpleNamespace(matter_client=fake_matter_client)
    )
    hass.config.components.add("matter")
    assert await async_setup_component(hass, "matter", {})
    await hass.async_block_till_done()
    return entry


def add_ha_nodes(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    client: FakeMatterClient,
    specs: Iterable[dict[str, Any]],
) -> dict[int, str]:
    """Register fake Matter nodes and their HA devices. Returns node->device id."""
    registry = dr.async_get(hass)
    result: dict[int, str] = {}
    for spec in specs:
        node_id = spec["node_id"]
        client.nodes.append(
            make_matter_node(
                node_id,
                available=spec.get("available", True),
                feature_map=spec.get("feature_map", 2),
                battery=spec.get("battery", False),
                bridge=spec.get("bridge", False),
                vendor=spec.get("vendor", ""),
                model=spec.get("model", ""),
                fabrics=spec.get("fabrics"),
                fabric_table=spec.get("fabric_table"),
                thread_network=spec.get("thread_network"),
            )
        )
        device = registry.async_get_or_create(
            config_entry_id=matter_entry.entry_id,
            identifiers={
                ("matter", f"deviceid_{FAKE_FABRIC}-{node_id:016X}-MatterNodeDevice")
            },
            name=spec.get("name"),
            manufacturer=spec.get("vendor"),
            model=spec.get("model"),
        )
        result[node_id] = device.id
    return result


@dataclass(frozen=True)
class FakeChildDevice:
    """The fields of a 2026.12 ChildDeviceEntry that matter_source may read.

    The test harness runs an older Home Assistant without child devices, so
    they are served by the fake_children fixture instead of the registry.
    Like the real ones they are not in DeviceRegistry.devices.
    """

    id: str
    identifiers: frozenset[tuple[str, str]]
    parent_device_id: str | None
    name: str | None = None
    name_by_user: str | None = None


def child_identifier(
    node_id: int, endpoint: int = 1, fabric: str = FAKE_FABRIC
) -> tuple[str, str]:
    """Return the identifier HA 2026.12 gives a child device of a node."""
    return ("matter", f"deviceid_{fabric}-{node_id:016X}-MatterNodeDevice-{endpoint}")


@pytest.fixture
def fake_children(hass: HomeAssistant) -> Iterator[dict[str, FakeChildDevice]]:
    """Let DeviceRegistry.async_get return the fake child devices added here."""
    registry = dr.async_get(hass)
    children: dict[str, FakeChildDevice] = {}
    original = registry.async_get

    def _get(device_id: str, *args: Any, **kwargs: Any) -> Any:
        if device_id in children:
            return children[device_id]
        return original(device_id, *args, **kwargs)

    with patch.object(registry, "async_get", side_effect=_get):
        yield children


def add_child(
    children: dict[str, FakeChildDevice],
    parent_device_id: str | None,
    node_id: int,
    endpoint: int = 1,
    *,
    identifier: tuple[str, str] | None = None,
    name: str = "Socket 1",
) -> str:
    """Add a fake child device and return its device id."""
    device_id = f"child{len(children)}"
    children[device_id] = FakeChildDevice(
        id=device_id,
        identifiers=frozenset(
            {identifier or child_identifier(node_id, endpoint)},
        ),
        parent_device_id=parent_device_id,
        name=name,
    )
    return device_id


@pytest.fixture
async def ha_nodes(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> dict[int, str]:
    """Register the synthetic HA nodes, then move time past the pending window."""
    ids = add_ha_nodes(
        hass, matter_entry, fake_matter_client, load_fixture("ha_nodes.json")
    )
    freezer.tick(timedelta(hours=1))
    return ids


@pytest.fixture
def fake_unifi() -> FakeUnifiClient:
    """Return a fake UniFi client loaded with the synthetic Thread clients."""
    return FakeUnifiClient(fixture_thread_clients())


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """Return a config entry for this integration."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="UniFi Matter Sync",
        unique_id=CONTROLLER_ID,
        data=dict(ENTRY_DATA),
        options={},
    )


@pytest.fixture
async def setup_integration(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> MockConfigEntry:
    """Set up the integration with fakes."""
    config_entry.add_to_hass(hass)
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    return config_entry


@pytest.fixture
def single_auto_observation(fake_unifi: FakeUnifiClient) -> Iterator[None]:
    """Let one automatic run settle an absence (#62 debounce off).

    For tests of what an automatic add does once it happens (pause,
    notifications, events, unload). The debounce itself is tested with the
    real values in tests/test_autosync_debounce.py. The fake console also
    lists a commissioned node per Thread client, as a healthy console does
    (an empty node list next to Thread clients holds automatic adds).
    """
    fake_unifi.matter_nodes = commissioned_nodes(fake_unifi.clients)
    with (
        patch("custom_components.unifi_matter_sync.sync.AUTO_ADD_MIN_RUNS", 1),
        patch(
            "custom_components.unifi_matter_sync.sync.AUTO_ADD_MIN_SPAN",
            timedelta(0),
        ),
    ):
        yield


_SETTINGS_SECTIONS = {
    "write_mode": "sync",
    "auto_sync": "sync",
    "auto_sync_interval": "sync",
    "notify_service": "sync",
    "health_polling": "health",
    "health_interval_minutes": "health",
    "health_read_nodes": "health",
    "fabric_alerts": "health",
    "link_alerts": "health",
    "weak_signal_dbm": "health",
    "weak_signal_polls": "health",
    "parent_flap_changes": "health",
    "parent_flap_window_minutes": "health",
    "ignored_devices": "devices",
    "sleepy_models": "devices",
    "clear_pending": "devices",
    "clear_add_records": "devices",
    "allow_untested_version": "advanced",
    "allow_untested_version_write": "advanced",
    "allow_fabric_removal": "advanced",
    "fabric_removal_only_console": "advanced",
    "name_sync": "advanced",
    "readd_disappeared": "advanced",
}


@pytest.fixture(autouse=True)
def nest_settings_input() -> Iterator[None]:
    """Let tests submit the Settings form as flat keys (it has sections, #130)."""
    from homeassistant.config_entries import OptionsFlowManager

    original = OptionsFlowManager.async_configure

    async def configure(self: Any, flow_id: str, user_input: Any = None) -> Any:
        if (
            isinstance(user_input, dict)
            and user_input.keys() & _SETTINGS_SECTIONS.keys()
        ):
            nested: dict[str, Any] = {}
            for key, value in user_input.items():
                if key in _SETTINGS_SECTIONS:
                    nested.setdefault(_SETTINGS_SECTIONS[key], {})[key] = value
                else:
                    nested[key] = value
            user_input = nested
        return await original(self, flow_id, user_input)

    with patch.object(OptionsFlowManager, "async_configure", configure):
        yield
