"""Parsing of the drift and fabric fields. Synthetic, never raises."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from custom_components.unifi_matter_sync.unifi.api import UnifiWriteUnsupported
from custom_components.unifi_matter_sync.unifi.client import (
    MAX_FABRICS,
    parse_border_router,
    parse_matter_node,
    parse_thread_fabric,
    parse_thread_network,
)

from .fakes import load_fixture

# Raw values in the fixtures that must never reach a parsed model or repr.
RAW_ONLY = (
    "fd00db8",
    "02:00:5e",
    "192.0.2",
    "FAKE-FABRIC-ID",
    "FAKE-FABRIC-NODE",
    "FAKE-ROOT-KEY",
    "FAKE-NETWORK-KEY",
)
# Keys the parsers must never read.
NEVER_READ = frozenset(
    {"extended_address", "reporter_mac", "mac", "ip", "fabric_id", "root_public_key"}
)
HOSTILE: tuple[Any, ...] = (
    None,
    True,
    False,
    -1,
    0,
    10**30,
    1.5,
    float("nan"),
    "",
    " ",
    "9" * 6000,
    "0x0F",
    "<b>x</b>",
    "‮",
    [],
    [1, 2],
    {},
    {"a": 1},
    object(),
)


class Recording(Mapping[str, Any]):
    """A record that remembers every key a parser asked for."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self.asked: set[str] = set()

    def __getitem__(self, key: str) -> Any:
        self.asked.add(key)
        return self._data[key]

    def get(self, key: str, default: Any = None) -> Any:
        self.asked.add(key)
        return self._data.get(key, default)

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str):
            self.asked.add(key)
        return key in self._data

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("parsers must not iterate a record")

    def __len__(self) -> int:
        return len(self._data)


def _drift_nodes() -> list[dict[str, Any]]:
    return list(load_fixture("unifi_matter_nodes_drift.json"))


def _network() -> dict[str, Any]:
    return dict(load_fixture("unifi_thread_networks_fabrics.json")["data"][0])


# ------------------------------------------------------------ matter nodes


def test_matter_node_drift_fields() -> None:
    nodes = [parse_matter_node(r) for r in _drift_nodes()]
    assert [n.channel for n in nodes] == [15, 15, 20, None, None]
    assert [n.controller for n in nodes] == [
        "HOME_ASSISTANT",
        None,
        "EXAMPLE_CONTROLLER",
        None,
        "OTHER",
    ]
    assert [n.has_identify for n in nodes] == [True, False, None, False, None]
    for node in nodes:
        for raw in RAW_ONLY:
            assert raw not in repr(node), raw


def test_client_id_first_then_thread_client_id() -> None:
    base = {"node_id": 1, "status": "COMMISSIONED"}
    assert parse_matter_node({**base, "client_id": "11"}).client_id == "11"
    assert parse_matter_node({**base, "thread_client_id": "22"}).client_id == "22"
    # Both present: client_id wins.
    both = {**base, "client_id": "11", "thread_client_id": "22"}
    assert parse_matter_node(both).client_id == "11"
    # client_id null: the other name is used.
    fallback = {**base, "client_id": None, "thread_client_id": 33}
    assert parse_matter_node(fallback).client_id == "33"
    assert parse_matter_node(base).client_id is None
    # The fixture's second node only has thread_client_id.
    assert parse_matter_node(_drift_nodes()[1]).client_id == "1000002"


def test_mutation_client_id_order_is_tested() -> None:
    """A parser that read thread_client_id first would fail the test above."""
    both = {"node_id": 1, "status": "COMMISSIONED"}
    both |= {"client_id": "11", "thread_client_id": "22"}
    assert parse_matter_node(both).client_id != "22"


@pytest.mark.parametrize("value", HOSTILE)
@pytest.mark.parametrize(
    "key", ["channel", "controller", "has_identify", "client_id", "thread_client_id"]
)
def test_hostile_drift_fields_never_raise(key: str, value: Any) -> None:
    """A raise here would latch write mode: the new fields must never raise."""
    node = parse_matter_node({"node_id": 1, "status": "COMMISSIONED", key: value})
    assert node.node_id == 1
    assert node.channel is None or 11 <= node.channel <= 26
    assert node.controller is None or node.controller.isupper()
    assert node.has_identify in (True, False, None)


def test_identity_rules_still_raise() -> None:
    """The existing shape rules are unchanged: they still latch."""
    with pytest.raises(UnifiWriteUnsupported):
        parse_matter_node({"status": "COMMISSIONED", "channel": 15})
    with pytest.raises(UnifiWriteUnsupported):
        parse_matter_node({"node_id": 1, "status": "NEW_STATUS", "channel": 15})


def test_matter_node_never_reads_addresses() -> None:
    record = Recording(_drift_nodes()[0])
    parse_matter_node(record)
    assert record.asked & NEVER_READ == set()


# ---------------------------------------------------------- thread networks


def test_border_router_thread_version() -> None:
    routers = parse_thread_network(_network())
    assert routers is not None
    assert [r.thread_version for r in routers.border_routers] == ["1.3.0", "4", None]


@pytest.mark.parametrize("value", HOSTILE)
def test_hostile_thread_version_never_raises(value: Any) -> None:
    router = parse_border_router({"name": "Example Router", "thread_version": value})
    assert router is not None
    version = router.thread_version
    assert version is None or version.replace(".", "").isdigit()


def test_border_router_never_reads_addresses() -> None:
    record = Recording(_network()["border_routers"][0])
    parse_border_router(record)
    assert record.asked & NEVER_READ == set()


def test_network_fabrics() -> None:
    network = parse_thread_network(_network())
    assert network is not None
    assert network.fabrics is not None
    assert [(f.label, f.vendor_id, f.vendor_name) for f in network.fabrics] == [
        ("Example Home", 65521, "Example Vendor"),
        ("Example Hub", 65522, None),
    ]
    for fabric in network.fabrics:
        assert "Example Home" not in repr(fabric)
        for raw in RAW_ONLY:
            assert raw not in repr(fabric), raw


def test_fabric_never_reads_ids_or_keys() -> None:
    record = Recording(_network()["fabrics"][0])
    parse_thread_fabric(record)
    assert record.asked & NEVER_READ == set()
    assert "node_id" not in record.asked


def test_network_without_fabric_list_is_none_not_empty() -> None:
    record = _network()
    del record["fabrics"]
    network = parse_thread_network(record)
    assert network is not None and network.fabrics is None
    network = parse_thread_network({**_network(), "fabrics": []})
    assert network is not None and network.fabrics == ()


@pytest.mark.parametrize(
    "value", ["text", 5, {"label": "x"}, None, [{"label": "x"}] * (MAX_FABRICS + 1)]
)
def test_unusable_fabric_list_is_none(value: Any) -> None:
    network = parse_thread_network({**_network(), "fabrics": value})
    assert network is not None
    assert network.fabrics is None
    # The rest of the network is still parsed.
    assert network.channel == 15


@pytest.mark.parametrize("value", HOSTILE)
@pytest.mark.parametrize("key", ["label", "vendor_id", "vendor_name"])
def test_hostile_fabric_fields_never_raise(key: str, value: Any) -> None:
    base = {"label": "Example Home", "vendor_name": "Example Vendor"}
    fabric = parse_thread_fabric({**base, key: value})
    assert fabric is not None
    assert fabric.vendor_id is None or 0 <= fabric.vendor_id <= 0xFFFF
    assert fabric.label is None or isinstance(fabric.label, str)
