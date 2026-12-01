"""Scope by extended PAN id next to the network name (#128), entity set (#138)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.config_flow import (
    UnifiMatterSyncConfigFlow,
    _network_ids,
)
from custom_components.unifi_matter_sync.const import (
    CONF_THREAD_EXT_PAN_ID,
    CONF_THREAD_NETWORK,
    DOMAIN,
)
from custom_components.unifi_matter_sync.scope import (
    Ownership,
    ScopeView,
    entry_scope_id,
    same_network,
    split_nodes,
)
from custom_components.unifi_matter_sync.unifi.api import (
    ThreadNetwork,
    clean_ext_pan_id,
)
from custom_components.unifi_matter_sync.unifi.client import parse_thread_network

from .conftest import ENTRY_DATA
from .fakes import FakeUnifiClient, fixture_thread_clients, fixture_thread_networks
from .test_scope import _node

X1 = "fd00db8000000001"
X2 = "fd00db8000000002"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (X1, X1),
        ("FD00DB8000000001", X1),
        ("0xfd00db8000000001", X1),
        ("fd:00:db:80:00:00:00:01", X1),
        (0xFD00DB8000000001, X1),
        (1, "0000000000000001"),
        (0, None),
        ("0000000000000000", None),
        ("abc", None),
        ("zz00db8000000001", None),
        (1 << 64, None),
        (-1, None),
        (True, None),
        (None, None),
        (b"fd00db8000000001", None),
    ],
)
def test_clean_ext_pan_id(value: object, expected: str | None) -> None:
    assert clean_ext_pan_id(value) == expected


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (("Home", X1), ("Home", X1), True),
        # Same name, different ids: two networks.
        (("Home", X1), ("Home", X2), False),
        # Renamed network: the id decides.
        (("Home", X1), ("Renamed", X1), True),
        # An id is unknown on one side: the name decides.
        (("Home", X1), ("Home", None), True),
        (("Home", None), ("Barn", X2), False),
        (("Home", None), (None, X2), None),
        ((None, None), ("Home", None), None),
    ],
)
def test_same_network(a: Any, b: Any, expected: bool | None) -> None:
    assert same_network(*a, *b) is expected


def test_legacy_name_only_view_behaves_as_before() -> None:
    view = ScopeView("Home", ("Barn",))
    assert view.classify("Home") is Ownership.IN
    # A node that reports an id as well still matches by name.
    assert view.classify("Home", X1) is Ownership.IN
    assert view.classify("Barn", X2) is Ownership.OUT
    assert view.classify(None) is Ownership.UNKNOWN


def test_same_name_other_id_fails_closed_in_a_single_entry() -> None:
    view = ScopeView("Home", (), X1)
    assert view.classify("Home", X1) is Ownership.IN
    assert view.classify("Home", X2) is Ownership.OUT
    # Node without an id: the name.
    assert view.classify("Home", None) is Ownership.IN
    assert view.classify("Other", None) is Ownership.OUT


def test_renamed_network_is_still_in_scope_by_id() -> None:
    view = ScopeView("Home", (), X1)
    assert view.classify("Renamed", X1) is Ownership.IN
    assert view.classify(None, X1) is Ownership.IN
    assert view.classify(None, X2) is Ownership.OUT


def test_two_entries_with_the_same_name_but_other_ids_are_not_shared() -> None:
    a = ScopeView("Home", ("Home",), X1, (X2,))
    b = ScopeView("Home", ("Home",), X2, (X1,))
    assert a.write_block() is None
    assert a.classify("Home", X1) is Ownership.IN
    assert a.classify("Home", X2) is Ownership.OUT
    assert b.classify("Home", X2) is Ownership.IN
    assert b.classify("Home", X1) is Ownership.OUT


def test_entry_without_stored_id_still_shares_by_name() -> None:
    view = ScopeView("Home", ("Home",), X1, (None,))
    assert view.write_block() == "thread_scope_shared"
    assert view.classify("Home", X1) is Ownership.SHARED
    view = ScopeView("Home", ("Home",), None, (X2,))
    assert view.write_block() == "thread_scope_shared"


def test_unscoped_entry_next_to_a_scoped_one_uses_the_id() -> None:
    view = ScopeView(None, ("Home",), None, (X1,))
    assert view.classify("Renamed", X1) is Ownership.OUT
    assert view.classify("Renamed", X2) is Ownership.UNKNOWN
    assert view.classify(None, None) is Ownership.UNKNOWN


def test_short_others_ids_are_tolerated() -> None:
    view = ScopeView("Home", ("Barn", "Home"), None, ())
    assert view.write_block() == "thread_scope_shared"


def test_split_nodes_use_the_node_id() -> None:
    nodes = [
        _node(1, "Home", thread_ext_pan_id=X1),
        _node(2, "Home", thread_ext_pan_id=X2),
        _node(3, "Renamed", thread_ext_pan_id=X1),
        _node(4, "Home"),
    ]
    view = ScopeView("Home", ("Barn",), X1, (None,))
    kept, out = split_nodes(nodes, view)
    assert [n.node_id for n in kept] == [1, 3, 4]
    assert [n.node_id for n in out] == [2]


def test_parse_thread_network_reads_the_id_and_keeps_it_out_of_repr() -> None:
    net = parse_thread_network({"name": "Home", "extended_pan_id": X1.upper()})
    assert net is not None
    assert net.ext_pan_id == X1
    assert X1 not in repr(net)
    for key in ("ext_pan_id", "extendedPanId"):
        other = parse_thread_network({"name": "Home", key: X2})
        assert other is not None
        assert other.ext_pan_id == X2
    for bad in (None, "", "nothex"):
        n = parse_thread_network({"name": "Home", "extended_pan_id": bad})
        assert n is not None
        assert n.ext_pan_id is None


def test_network_ids_only_for_unambiguous_names() -> None:
    nets = [
        ThreadNetwork("Home", ext_pan_id=X1),
        ThreadNetwork("Twin", ext_pan_id=X1),
        ThreadNetwork("Twin", ext_pan_id=X2),
        ThreadNetwork("NoId"),
    ]
    assert _network_ids(nets) == {"Home": X1}
    assert _network_ids(None) == {}


def test_entry_scope_id_needs_a_scope_and_a_valid_id() -> None:
    def entry(**data: Any) -> MockConfigEntry:
        return MockConfigEntry(domain=DOMAIN, data={**ENTRY_DATA, **data})

    assert entry_scope_id(entry()) is None
    assert entry_scope_id(entry(**{CONF_THREAD_EXT_PAN_ID: X1})) is None
    named = {CONF_THREAD_NETWORK: "Home"}
    assert entry_scope_id(entry(**named)) is None
    assert entry_scope_id(entry(**named, **{CONF_THREAD_EXT_PAN_ID: X1})) == X1
    assert entry_scope_id(entry(**named, **{CONF_THREAD_EXT_PAN_ID: "bad"})) is None


def _flow(hass: HomeAssistant) -> UnifiMatterSyncConfigFlow:
    flow = UnifiMatterSyncConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    flow._pending = dict(ENTRY_DATA)
    return flow


async def test_scope_step_stores_the_id_when_known(hass: HomeAssistant) -> None:
    flow = _flow(hass)
    flow._networks = ["Home", "NoId"]
    flow._network_ids = {"Home": X1}
    result = await flow.async_step_scope({CONF_THREAD_NETWORK: "Home"})
    assert result["data"][CONF_THREAD_EXT_PAN_ID] == X1
    result = await flow.async_step_scope({CONF_THREAD_NETWORK: "NoId"})
    assert CONF_THREAD_EXT_PAN_ID not in result["data"]
    assert result["data"][CONF_THREAD_NETWORK] == "NoId"


async def test_scope_step_same_name_other_id(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="other",
        data={**ENTRY_DATA, CONF_THREAD_NETWORK: "Home", CONF_THREAD_EXT_PAN_ID: X2},
    ).add_to_hass(hass)
    flow = _flow(hass)
    flow._networks = ["Home"]
    flow._network_ids = {"Home": X1}
    result = await flow.async_step_scope({CONF_THREAD_NETWORK: "Home"})
    assert result["type"] == "create_entry"
    # Without a known id the name is shared with the other entry: refused.
    flow._network_ids = {}
    result = await flow.async_step_scope({CONF_THREAD_NETWORK: "Home"})
    assert result["errors"] == {CONF_THREAD_NETWORK: "thread_network_in_use"}


async def test_renamed_sensors_keep_their_entity_ids(
    hass: HomeAssistant, matter_entry: MockConfigEntry
) -> None:
    client = FakeUnifiClient(fixture_thread_clients())
    client.thread_networks = fixture_thread_networks()
    entry = MockConfigEntry(domain=DOMAIN, unique_id="u", data=dict(ENTRY_DATA))
    entry.add_to_hass(hass)
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=client,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    registry = er.async_get(hass)
    for key, entity_id in (
        ("thread_channel", "sensor.thread_network_channel"),
        ("thread_device_count", "sensor.thread_network_devices"),
    ):
        uid = f"{entry.entry_id}_{key}"
        assert registry.async_get_entity_id("sensor", DOMAIN, uid) == entity_id
    reg = registry.async_get("button.unifi_matter_sync_run_report_dry_run")
    assert reg is not None
    assert reg.entity_category is EntityCategory.DIAGNOSTIC
