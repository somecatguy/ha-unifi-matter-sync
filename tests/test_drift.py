"""Pure drift check (drift.py). Synthetic lists, counts only."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from custom_components.unifi_matter_sync import drift as drift_module
from custom_components.unifi_matter_sync.drift import (
    HaThreadReport,
    compute_drift,
    fabric_key,
    ha_network_counts,
    ha_reports,
    network_fabrics,
    unknown_fabrics,
)
from custom_components.unifi_matter_sync.models import HaMatterNode
from custom_components.unifi_matter_sync.scope import same_network
from custom_components.unifi_matter_sync.unifi.api import (
    MatterNode,
    ThreadFabric,
    ThreadNetwork,
    UnifiThreadClient,
)
from custom_components.unifi_matter_sync.unifi.client import parse_matter_node

from .fakes import fixture_thread_clients, load_fixture

DRIFT_SOURCE = (
    Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync" / "drift.py"
)
XPAN_A = "fd00db8000000001"
XPAN_B = "fd00db8000000002"


def _client(cid: str, network: str | None = "ExampleThread") -> UnifiThreadClient:
    return replace(
        fixture_thread_clients()[0], thread_client_id=cid, network_name=network
    )


def _node(
    node_id: int,
    client_id: str | None,
    status: str = "COMMISSIONED",
    **kw: object,
) -> MatterNode:
    return MatterNode(
        node_id=node_id,
        client_id=client_id,
        status=status,
        error_code=kw.pop("error_code", None),  # type: ignore[arg-type]
        created_at=None,
        finished_at=None,
        **kw,  # type: ignore[arg-type]
    )


def _network(device_count: int | None = None, **kw: object) -> ThreadNetwork:
    return ThreadNetwork(
        "ExampleThread",
        channel=kw.pop("channel", 15),  # type: ignore[arg-type]
        device_count=device_count,
        ext_pan_id=kw.pop("ext_pan_id", XPAN_A),  # type: ignore[arg-type]
        **kw,  # type: ignore[arg-type]
    )


def test_live_shape_nine_nodes_eight_clients() -> None:
    """The live console: 9 commissioned nodes, 8 Thread clients, device_count 9."""
    clients = [_client(str(1000 + i)) for i in range(8)]
    nodes = [_node(i, str(1000 + i), controller="HOME_ASSISTANT") for i in range(9)]
    result = compute_drift(nodes, clients, [_network(9)], None)
    assert result.commissioned == 9
    assert result.clients_total == 8
    assert result.commissioned_without_client == 1
    assert result.device_count_mismatch == 1
    assert result.channel_mismatch == 0
    assert result.total == 2
    assert result.controller_home_assistant == 9


def test_healthy_lists_have_no_drift() -> None:
    clients = [_client(str(1000 + i)) for i in range(3)]
    nodes = [_node(i, str(1000 + i), channel=15) for i in range(3)]
    result = compute_drift(nodes, clients, [_network(3)], None)
    assert result.total == 0
    assert result.as_dict()["drift"] == 0


def test_wifi_client_is_not_drift() -> None:
    nodes = [_node(1, "9000001")]
    result = compute_drift(nodes, [], None, None, frozenset({"9000001"}))
    assert result.commissioned_not_thread == 1
    assert result.commissioned_without_client == 0
    assert result.total == 0


def test_node_without_client_id_is_drift() -> None:
    result = compute_drift([_node(1, None)], [], None, None)
    assert result.commissioned_without_client == 1


def test_statuses_and_end_reasons_are_context_not_drift() -> None:
    nodes = [
        _node(1, None, "QUEUED"),
        _node(2, None, "FAILED", error_code="COMMISSIONING_REJECTED"),
        _node(3, None, "FAILED"),
        _node(4, None, "REMOVED", error_code="OTHER"),
    ]
    result = compute_drift(nodes, [], None, None)
    assert result.not_commissioned == {"QUEUED": 1, "FAILED": 2, "REMOVED": 1}
    assert result.ended_by_error == {
        "COMMISSIONING_REJECTED": 1,
        "none": 1,
        "OTHER": 1,
    }
    assert result.commissioned == 0
    assert result.total == 0


def test_channel_mismatch_needs_known_channels() -> None:
    clients = [_client("1"), _client("2")]
    nodes = [_node(1, "1", channel=20), _node(2, "2", channel=15), _node(3, "2")]
    assert compute_drift(nodes, clients, [_network()], None).channel_mismatch == 1
    # No channel listed by UniFi: nothing to compare.
    unknown = [_network(channel=None)]
    assert compute_drift(nodes, clients, unknown, None).channel_mismatch == 0
    # Networks not read.
    assert compute_drift(nodes, clients, None, None).channel_mismatch == 0


def test_controllers_are_counted_apart() -> None:
    nodes = [
        _node(1, None, controller="HOME_ASSISTANT"),
        _node(2, None, controller="EXAMPLE_CONTROLLER"),
        _node(3, None, controller="OTHER"),
        _node(4, None),
    ]
    result = compute_drift(nodes, [], None, None)
    assert (
        result.controller_home_assistant,
        result.controller_other,
        result.controller_unknown,
    ) == (1, 2, 1)
    # Controllers never decide the total.
    assert result.total == result.commissioned_without_client == 4


def test_device_count_per_network() -> None:
    clients = [_client("1"), _client("2", "ExampleGuest"), _client("3", None)]
    one = compute_drift([], clients, [_network(2)], None)
    # One network listed: a client without a network name counts for it.
    assert one.device_count_mismatch == 0
    two = [_network(1), replace(_network(1), name="ExampleGuest", ext_pan_id=XPAN_B)]
    # Two networks: the client without a name counts for neither.
    assert compute_drift([], clients, two, None).device_count_mismatch == 0
    assert compute_drift([], clients, [_network(None)], None).device_count_mismatch == 0
    assert compute_drift([], clients, [_network(5)], None).device_count_mismatch == 1


def test_ha_side_counts() -> None:
    networks = [_network()]
    reports = [
        HaThreadReport("ExampleThread", XPAN_A, 15),  # fine
        HaThreadReport("ExampleThread", None, 20),  # other channel
        HaThreadReport("Renamed", XPAN_A, None),  # same id, renamed: fine
        HaThreadReport("ExampleThread", XPAN_B, 15),  # same name, other id
        HaThreadReport("ElsewhereNet", None, 15),  # not listed
        HaThreadReport(None, None, 15),  # reports nothing
    ]
    assert ha_network_counts(reports, networks) == (1, 2, 1)
    result = compute_drift([], [], networks, reports)
    assert result.ha_thread_nodes == 6
    assert result.ha_network_unknown == 1
    assert result.ha_network_unlisted == 2
    assert result.ha_channel_mismatch == 1
    assert result.total == 3


def test_ha_side_needs_networks() -> None:
    result = compute_drift([], [], None, [HaThreadReport("Elsewhere", None, 11)])
    assert result.ha_thread_nodes is None
    assert result.networks_total is None
    assert result.total == 0


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (("n", None), ("n", None)),
        (("n", XPAN_A), ("m", XPAN_A)),
        (("n", XPAN_A), ("n", XPAN_B)),
        ((None, None), ("n", XPAN_A)),
        (("n", None), (None, XPAN_A)),
        (("n", None), ("m", None)),
    ],
)
def test_network_rule_matches_scope(
    a: tuple[str | None, str | None], b: tuple[str | None, str | None]
) -> None:
    """drift.py keeps its own copy of the rule; it must equal scope.py's."""
    assert drift_module._same_network(*a, *b) == same_network(*a, *b)


def test_ha_reports_skip_bridges_test_nodes_and_wifi() -> None:
    base = HaMatterNode(
        node_id=1,
        name="n",
        vendor="v",
        model="m",
        available=True,
        is_sleepy=False,
        is_bridge=False,
        is_thread=True,
        is_test_node=False,
        ha_device_id=None,
        thread_network="ExampleThread",
        thread_channel=15,
    )
    nodes = [
        base,
        replace(base, is_bridge=True),
        replace(base, is_test_node=True),
        replace(base, is_thread=False),
    ]
    assert ha_reports(nodes) == (HaThreadReport("ExampleThread", None, 15),)


def test_fixture_nodes_never_raise_and_give_keywords_only() -> None:
    nodes = [
        parse_matter_node(r) for r in load_fixture("unifi_matter_nodes_drift.json")
    ]
    clients = [_client("1000001"), _client("1000002")]
    result = compute_drift(nodes, clients, [_network(2)], None)
    assert result.commissioned == 3
    assert result.commissioned_without_client == 1
    assert result.channel_mismatch == 1
    assert result.not_commissioned == {"FAILED": 1, "QUEUED": 1}
    text = json.dumps(result.as_dict())
    for leak in ("1000001", "1000002", "1000301", "fd00db8", "02:00:5e", "192.0.2"):
        assert leak not in text, leak
    assert "ExampleThread" not in repr(HaThreadReport("ExampleThread", XPAN_A, 15))


def test_drift_module_is_pure() -> None:
    text = DRIFT_SOURCE.read_text()
    assert "homeassistant" not in text
    assert "import asyncio" not in text


# ------------------------------------------------------------ fabric inventory


def test_fabric_key_holds_no_label() -> None:
    fabric = ThreadFabric(label="Example Home", vendor_id=65521)
    key = fabric_key(fabric)
    assert key.startswith("65521:")
    assert "Example" not in key and "Home" not in key
    assert key == fabric_key(ThreadFabric(label="Example Home", vendor_id=65521))
    assert key != fabric_key(ThreadFabric(label="Example Hub", vendor_id=65521))
    assert fabric_key(ThreadFabric(label="x")).startswith("none:")


def test_network_fabrics_none_versus_empty() -> None:
    assert network_fabrics(None) is None
    assert network_fabrics([_network()]) is None
    assert network_fabrics([_network(fabrics=())]) == ()
    one = ThreadFabric(label="Example Home", vendor_id=65521)
    two = ThreadFabric(label="Example Hub", vendor_id=65522)
    nets = [_network(fabrics=(one,)), _network(), _network(fabrics=(two,))]
    assert network_fabrics(nets) == (one, two)


def test_unknown_fabrics_against_baseline() -> None:
    one = ThreadFabric(label="Example Home", vendor_id=65521)
    two = ThreadFabric(label="Example Hub", vendor_id=65522)
    known = frozenset({fabric_key(one)})
    assert unknown_fabrics([one, two], known) == (two,)
    assert unknown_fabrics([one], known) == ()
