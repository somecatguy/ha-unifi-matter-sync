"""Parsing of Thread health fields and the thread-networks list. Synthetic."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
import json
from typing import Any

import pytest

from custom_components.unifi_matter_sync.unifi import endpoints
from custom_components.unifi_matter_sync.unifi.api import (
    ParentKind,
    UnifiAuthError,
    UnifiConnectionError,
)
from custom_components.unifi_matter_sync.unifi.client import (
    parse_border_router,
    parse_thread_client,
    parse_thread_network,
)

from .fakes import FakeResponse, FakeSession, load_fixture
from .test_unifi_client import login_ok, make, pairs

# Values in the fixtures that must never reach a parsed model.
RAW_ONLY = (
    "fd00db8000000001",
    "fd00db80000010aa",
    "fd00:db8",
    "02:00:5e",
    "192.0.2.10",
    "0xface",
    "FAKE-NETWORK-KEY",
)


def _clients() -> dict[str, Any]:
    result = {}
    for record in load_fixture("unifi_active_clients.json"):
        if (client := parse_thread_client(record)) is not None:
            result[client.thread_client_id] = client
    return result


def test_client_health_fields_good_record() -> None:
    client = _clients()["1000001"]
    assert client.signal_dbm == -62
    assert client.status == "online"
    assert client.online is True
    assert client.last_seen == datetime.fromtimestamp(1767312000, UTC)
    assert client.parent_name == "Example Border Router"
    # uplink_id equals the border router MAC: a border router parent.
    assert client.parent_kind is ParentKind.BORDER_ROUTER
    assert client.network_name == "ExampleThread"
    # The raw parent reference is kept for evidence only, never in repr.
    assert client.parent_id == "02:00:5e:00:10:01"
    assert "02:00:5e" not in repr(client)
    assert "fd00:db8" not in repr(client)


def test_client_parent_is_another_thread_device() -> None:
    client = _clients()["1000002"]
    assert client.signal_dbm == -70  # from last_rssi
    assert client.parent_name == "PLUGG smart plug"
    assert client.parent_kind is ParentKind.THREAD_DEVICE
    assert client.last_seen is None


def test_client_partial_record_alternate_keys() -> None:
    client = _clients()["1000004"]
    assert client.signal_dbm == -58  # from signal_dbm
    assert client.network_name == "ExampleThread"  # from thread_network_name
    assert client.parent_name == "Example Border Router"
    assert client.parent_kind is None  # no parent reference at all
    plug = _clients()["1000003"]
    assert plug.signal_dbm is None
    assert plug.last_seen is None
    assert plug.network_name is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (-80, -80),
        (-80.6, -81),
        (0, 0),
        (True, None),
        ("-60", None),
        (-500, None),
        (90, None),
        (float("nan"), None),
        ([], None),
    ],
)
def test_signal_garbage_is_dropped(value: object, expected: int | None) -> None:
    record = {"type": "MATTER_THREAD", "id": "1", "signal": value}
    client = parse_thread_client(record)
    assert client is not None
    assert client.signal_dbm == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1767312000, datetime.fromtimestamp(1767312000, UTC)),
        (1767312000000, datetime.fromtimestamp(1767312000, UTC)),
        ("2026-01-02T00:00:00+00:00", datetime(2026, 1, 2, tzinfo=UTC)),
        ("2026-01-02T00:00:00", datetime(2026, 1, 2, tzinfo=UTC)),
        ("yesterday", None),
        ("", None),
        (0, None),
        (-5, None),
        (True, None),
        (10**20, None),
        (float("inf"), None),
        ({"t": 1}, None),
    ],
)
def test_last_seen_shapes(value: object, expected: datetime | None) -> None:
    client = parse_thread_client(
        {"type": "MATTER_THREAD", "id": "1", "last_seen": value}
    )
    assert client is not None
    assert client.last_seen == expected


@pytest.mark.parametrize(
    ("status", "online"),
    [
        ("online", True),
        ("CONNECTED", True),
        ("offline", False),
        ("disconnected", False),
        ("weird", None),
        (None, None),
    ],
)
def test_online_from_status(status: str | None, online: bool | None) -> None:
    record: dict[str, Any] = {"type": "MATTER_THREAD", "id": "1"}
    if status is not None:
        record["status"] = status
    client = parse_thread_client(record)
    assert client is not None
    assert client.online is online


@pytest.mark.parametrize(
    ("record", "kind"),
    [
        ({"uplink_id": "02:00:5e:00:10:09"}, ParentKind.BORDER_ROUTER),
        ({"uplink_id": "02005e001009"}, ParentKind.BORDER_ROUTER),
        ({"parent_id": 1000007}, ParentKind.THREAD_DEVICE),
        (
            {"uplink_id": "tbr-x", "uplink_tbr_mac": "TBR-X"},
            ParentKind.BORDER_ROUTER,
        ),
        ({"uplink_id": ""}, None),
        ({"uplink_id": ["x"]}, None),
    ],
)
def test_parent_kind(record: dict[str, Any], kind: ParentKind | None) -> None:
    client = parse_thread_client({"type": "MATTER_THREAD", "id": "1", **record})
    assert client is not None
    assert client.parent_kind is kind


def test_thread_networks_fixture_good_partial_and_garbage() -> None:
    records = load_fixture("unifi_thread_networks.json")["data"]
    networks = [n for r in records if (n := parse_thread_network(r)) is not None]
    assert [n.name for n in networks] == [
        "ExampleThread",
        "ExampleGuest",
        "ExampleBroken",
    ]
    main, guest, broken = networks
    assert main.channel == 15
    assert main.device_count == 5
    assert [r.name for r in main.border_routers] == [
        "Example Border Router",
        "Example Hub Router",
    ]
    assert main.border_routers[0].model_name == "Example TBR One"
    assert main.border_routers[0].host_name == "example-tbr-one"
    assert main.border_routers[0].online is True
    assert main.border_routers[1].online is False
    assert main.border_routers[1].last_seen == datetime.fromtimestamp(1767225600, UTC)
    assert main.border_routers_online == 1
    # Alternate keys: network_name, channel as text, devices as a list.
    assert guest.channel == 20
    assert guest.device_count == 2
    assert [r.name for r in guest.border_routers] == ["Example Attic Router"]
    assert guest.border_routers[0].model_name == "Example TBR Three"
    # Wrong shapes degrade to unknown, never raise.
    assert broken.channel is None
    assert broken.device_count is None
    assert broken.border_routers == ()


def test_thread_network_models_keep_no_raw_identifiers() -> None:
    records = load_fixture("unifi_thread_networks.json")["data"]
    networks = [n for r in records if (n := parse_thread_network(r)) is not None]
    # The extended PAN id is kept for the scope only: never in a repr.
    kept = {n.ext_pan_id for n in networks} - {None}
    assert kept == {"fd00db8000000001", "fd00db8000000002"}
    text = json.dumps(
        [{k: v for k, v in asdict(n).items() if k != "ext_pan_id"} for n in networks],
        default=str,
    ) + repr(networks)
    for raw in RAW_ONLY:
        assert raw not in text, raw
    # The host name is kept for completeness but stays out of repr.
    assert "example-tbr-one" not in repr(networks)


@pytest.mark.parametrize(
    "record",
    [None, 7, "x", [], {}, {"name": 5}, {"border_routers": []}],
)
def test_bad_network_elements_are_skipped(record: object) -> None:
    assert parse_thread_network(record) is None


@pytest.mark.parametrize(
    "record", [None, "x", {}, {"model_name": None}, {"fresh": True}]
)
def test_bad_border_router_elements_are_skipped(record: object) -> None:
    assert parse_border_router(record) is None


def test_border_router_fresh_must_be_bool() -> None:
    router = parse_border_router({"name": "Example", "fresh": "yes"})
    assert router is not None
    assert router.online is None


async def test_list_thread_networks_is_one_get() -> None:
    session = FakeSession(
        [login_ok(), FakeResponse(200, load_fixture("unifi_thread_networks.json"))]
    )
    client = make(session)
    networks = await client.async_list_thread_networks()
    assert [n.name for n in networks] == [
        "ExampleThread",
        "ExampleGuest",
        "ExampleBroken",
    ]
    assert pairs(session) == [
        ("POST", endpoints.LOGIN),
        ("GET", "/proxy/network/v2/api/site/default/thread-networks"),
    ]


async def test_list_thread_networks_accepts_a_bare_list() -> None:
    body = load_fixture("unifi_thread_networks.json")["data"]
    session = FakeSession([login_ok(), FakeResponse(200, body)])
    assert len(await make(session).async_list_thread_networks()) == 3


@pytest.mark.parametrize("body", [None, "text", 5, {"data": "x"}, {"other": []}])
async def test_list_thread_networks_rejects_payload_shape(body: object) -> None:
    session = FakeSession([login_ok(), FakeResponse(200, body)])
    with pytest.raises(UnifiConnectionError):
        await make(session).async_list_thread_networks()


async def test_list_thread_networks_http_errors() -> None:
    session = FakeSession([login_ok(), FakeResponse(403)])
    with pytest.raises(UnifiAuthError):
        await make(session).async_list_thread_networks()
    session = FakeSession([login_ok(), FakeResponse(404)])
    with pytest.raises(UnifiConnectionError):
        await make(session).async_list_thread_networks()
