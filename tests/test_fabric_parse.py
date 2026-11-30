"""OperationalCredentials Fabrics (0/62/1) parsing. Synthetic tables only."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.matter_source import (
    UNIFI_VENDOR_ID,
    parse_fabrics,
)

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_FABRIC_ID,
    FAKE_FABRIC_NODE_ID,
    FAKE_LABEL,
    FAKE_ROOT_KEY,
    HA_VENDOR,
    OTHER_VENDOR,
    UNIFI_VENDOR,
    FakeMatterClient,
    fabric,
)


@pytest.fixture
def fake_matter_client() -> FakeMatterClient:
    """Override: a Matter client without get_matter_fabrics (cache fallback)."""
    return FakeMatterClient()


def test_unifi_vendor_id_is_ubiquiti() -> None:
    assert UNIFI_VENDOR_ID == UNIFI_VENDOR == 5587


@pytest.mark.parametrize("keys", ["numeric", "int", "pascal", "camel"])
def test_unifi_fabric_present_in_every_key_style(keys: str) -> None:
    table = [fabric(HA_VENDOR, keys=keys), fabric(UNIFI_VENDOR, keys=keys, index=2)]
    assert parse_fabrics(table) == (True, 2)


@pytest.mark.parametrize("keys", ["numeric", "int", "pascal", "camel"])
def test_unifi_fabric_absent_in_every_key_style(keys: str) -> None:
    table = [fabric(HA_VENDOR, keys=keys), fabric(OTHER_VENDOR, keys=keys, index=2)]
    assert parse_fabrics(table) == (False, 2)


@pytest.mark.parametrize(
    "vendor", [5587, "5587", " 5587 ", "0x15D3", "0x15d3", "0X15D3"]
)
def test_vendor_id_as_int_or_string(vendor: Any) -> None:
    assert parse_fabrics([fabric(vendor)]) == (True, 1)


@pytest.mark.parametrize("vendor", [65521, "65521", "0xFFF1"])
def test_other_vendor_as_int_or_string(vendor: Any) -> None:
    assert parse_fabrics([fabric(vendor)]) == (False, 1)


def test_several_fabrics_unifi_last() -> None:
    table = [
        fabric(HA_VENDOR, index=1),
        fabric(OTHER_VENDOR, "Example ecosystem", index=2),
        fabric(OTHER_VENDOR + 1, index=3),
        fabric(UNIFI_VENDOR, index=4),
    ]
    assert parse_fabrics(table) == (True, 4)


@pytest.mark.parametrize(
    "label", [FAKE_LABEL, "unifi", "UNIFI Network", "Ubiquiti Inc.", "x ubiquiti"]
)
def test_label_fallback_when_vendor_missing(label: str) -> None:
    assert parse_fabrics([fabric(HA_VENDOR), fabric(None, label)]) == (True, 2)


def test_label_fallback_negative_when_vendor_missing() -> None:
    assert parse_fabrics([fabric(None, "Example home")]) == (False, 1)


def test_label_is_ignored_when_vendor_id_is_readable() -> None:
    # The vendor id wins: a UniFi-like label on another vendor is not UniFi.
    assert parse_fabrics([fabric(OTHER_VENDOR, "UniFi")]) == (False, 1)
    # And an empty label never hides UniFi's vendor id.
    assert parse_fabrics([fabric(UNIFI_VENDOR, "")]) == (True, 1)


def test_unparsable_vendor_falls_back_to_label() -> None:
    assert parse_fabrics([fabric("not a number", "UniFi")]) == (True, 1)
    assert parse_fabrics([fabric(True, "Ubiquiti")]) == (True, 1)
    assert parse_fabrics([fabric("0x", "home")]) == (False, 1)
    assert parse_fabrics([fabric("0xZZ", "home")]) == (False, 1)


def test_object_shaped_entries() -> None:
    entry = SimpleNamespace(
        rootPublicKey=FAKE_ROOT_KEY,
        vendorID=UNIFI_VENDOR,
        fabricID=FAKE_FABRIC_ID,
        nodeID=FAKE_FABRIC_NODE_ID,
        label="",
        fabricIndex=1,
    )
    assert parse_fabrics([entry]) == (True, 1)
    assert parse_fabrics([SimpleNamespace(label="Ubiquiti")]) == (True, 1)
    assert parse_fabrics([SimpleNamespace(vendorID=HA_VENDOR)]) == (False, 1)


def test_empty_table_is_readable_without_unifi() -> None:
    assert parse_fabrics([]) == (False, 0)


@pytest.mark.parametrize(
    "value",
    [None, 0, 3, "5587", b"\x15\xd3", {"2": 5587}, True, object()],
)
def test_unreadable_attribute_is_unknown(value: Any) -> None:
    assert parse_fabrics(value) == (None, None)


@pytest.mark.parametrize(
    "entry", [None, 5587, "5587", "UniFi", b"\x15\xd3", [5587], (), {}, {"9": 1}]
)
def test_garbage_entry_makes_the_table_unknown(entry: Any) -> None:
    assert parse_fabrics([fabric(HA_VENDOR), entry]) == (None, 2)


def test_garbage_entry_does_not_hide_a_unifi_fabric() -> None:
    assert parse_fabrics(["garbage", fabric(UNIFI_VENDOR)]) == (True, 2)


def test_label_that_is_not_text_is_unknown() -> None:
    assert parse_fabrics([fabric(None, 42)]) == (None, 1)
    assert parse_fabrics([fabric(None, None)]) == (None, 1)


def test_hostile_mapping_never_raises() -> None:
    class Hostile(dict):  # type: ignore[type-arg]
        def items(self):  # type: ignore[no-untyped-def]
            raise RuntimeError("boom")

    assert parse_fabrics([Hostile()]) == (None, None)


async def test_async_get_nodes_reads_the_fabric_table(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": 21,
                "name": "Stale plug",
                "fabric_table": [fabric(HA_VENDOR), fabric(UNIFI_VENDOR, index=2)],
            },
            {"node_id": 22, "name": "Clean plug", "fabric_table": [fabric()]},
            {"node_id": 23, "name": "Unknown plug"},
            {"node_id": 24, "name": "Garbage plug", "fabric_table": "garbage"},
        ],
    )
    nodes = {n.node_id: n for n in await matter_source.async_get_nodes(hass)}
    assert (nodes[21].unifi_fabric, nodes[21].fabric_count) == (True, 2)
    # Issue 54/46: the cached table is fabric filtered, so a table without
    # UniFi's fabric proves nothing and stays unknown.
    assert (nodes[22].unifi_fabric, nodes[22].fabric_count) == (None, 1)
    assert (nodes[23].unifi_fabric, nodes[23].fabric_count) == (None, None)
    assert (nodes[24].unifi_fabric, nodes[24].fabric_count) == (None, None)
    text = repr(nodes[21])
    for secret in (
        FAKE_ROOT_KEY,
        str(FAKE_FABRIC_ID),
        f"{FAKE_FABRIC_ID:X}",
        str(FAKE_FABRIC_NODE_ID),
        "node_id",
        "ha_device_id",
        "ipv6",
    ):
        assert secret not in text
