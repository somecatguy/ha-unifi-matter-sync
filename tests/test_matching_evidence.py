"""Issues 52, 53, 55 and 60: unknown or conflicting evidence never means
"UniFi does not have it".

Every probe of the reviewer is here, as a pure matching test and, where the
write path or the store is involved, through the SyncManager with fakes.
Synthetic data only: documentation style ULAs, fake names and fake ids.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import ipaddress
import json
from pathlib import Path
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import CONF_WRITE_MODE, WRITE_MODE_API
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.matching import (
    EVIDENCE_CONFLICT_MESSAGE,
    MISSING_UNCONFIRMED_MESSAGE,
    NAME_UNCONFIRMED_MESSAGE,
    PRESENT_OFFLINE_MESSAGE,
    STALE_UNIFI_FABRIC_MESSAGE,
    STORED_CONTRADICTED,
    UNIFI_FABRIC_UNCONFIRMED_MESSAGE,
    orphan_models,
)
from custom_components.unifi_matter_sync.models import (
    ApplyOutcome,
    MatchState,
    MatchStrength,
    NodeClientIds,
)
from custom_components.unifi_matter_sync.sync import SyncManager
from custom_components.unifi_matter_sync.unifi.api import UnifiWriteUnsupported
from custom_components.unifi_matter_sync.unifi.client import UnifiClient

from .fakes import (
    FabricMatterClient,
    FakeMatterClient,
    FakeUnifiClient,
    fabric_data,
    load_fixture,
)
from .test_matching import client, node, run
from .test_present_offline import un

MISSING = MatchState.MISSING
AMBIGUOUS = MatchState.AMBIGUOUS
MATCHED = MatchState.MATCHED
STALE = MatchState.STALE_UNIFI_FABRIC
EVE_MODEL = "Energy Synthetic"
PLUG = "PLUG MODEL X"


@pytest.fixture
def fake_matter_client() -> FabricMatterClient:
    """Override: fabric tables read as unknown unless a test sets one.

    These scenarios are about UniFi's node list, written for an unknown
    fabric table. A known clean table changes the orphan rule (a device
    without UniFi's fabric cannot be one of UniFi's orphans).
    """
    return FabricMatterClient(yields=0, default_table=None)


def a(n: int) -> str:
    """A stable synthetic address of device n (ML-EID style)."""
    return f"fd00:db8:e:1:{n:x}:1111:2222:3333"


def eve(node_id: int, n: int | None = None, **kw: Any):  # type: ignore[no-untyped-def]
    kw.setdefault("ipv6_addresses", (a(n),) if n is not None else ())
    return node(
        node_id, f"Socket {node_id}", vendor="Eve Systems", model=EVE_MODEL, **kw
    )


def uc(cid: str, n: int | None = None, **kw: Any):  # type: ignore[no-untyped-def]
    """A UniFi client; vendor and model default to a different text."""
    kw = {"vendor": "Eve", "model": f"{EVE_MODEL} 20EBO8301", **kw}
    base = client(cid, name=kw.pop("name", "Socket"), **kw)
    return replace(base, ipv6_addresses=(a(n),) if n is not None else ())


def plug(node_id: int, n: int | None = None, **kw: Any):  # type: ignore[no-untyped-def]
    kw.setdefault("ipv6_addresses", (a(n),) if n is not None else ())
    return node(node_id, f"Plug {node_id}", vendor="Example Plug Co", model=PLUG, **kw)


def pc(cid: str, n: int | None = None, **kw: Any):  # type: ignore[no-untyped-def]
    base = client(cid, name=kw.pop("name", PLUG), vendor="Example Plug Co", model=PLUG)
    return replace(base, ipv6_addresses=(a(n),) if n is not None else (), **kw)


# ======================================================================= #53


def test_p1a_cross_bucket_exclusive_overlap_is_never_missing() -> None:
    # The reviewer's P1a: vendor and model text differ, the address is shared
    # exclusively, the fabric table is unknown.
    outcome, res = run([eve(1, 1)], [uc("c1", 1)])
    assert res[1].state is AMBIGUOUS
    assert res[1].message == EVIDENCE_CONFLICT_MESSAGE
    assert res[1].thread_client_id is None
    # The cross model pair is not made (bucket rule kept) and the client is
    # not consumed by anybody.
    assert not [r for r in outcome.results if r.state is MATCHED]


def test_p1a_with_unifi_fabric_is_never_stale() -> None:
    _, res = run([eve(1, 1, unifi_fabric=True)], [uc("c1", 1)])
    assert res[1].state is AMBIGUOUS
    assert res[1].message == EVIDENCE_CONFLICT_MESSAGE


def test_non_exclusive_overlap_is_never_missing() -> None:
    # Node overlaps two clients of another bucket.
    node_1 = eve(1, ipv6_addresses=(a(1), a(2)))
    _, res = run([node_1], [uc("c1", 1), uc("c2", 2)])
    assert res[1].state is AMBIGUOUS
    assert res[1].message == EVIDENCE_CONFLICT_MESSAGE


def test_overlap_with_a_consumed_client_is_never_missing() -> None:
    # The client is manually mapped to node 2; node 1 still overlaps it.
    nodes = [eve(1, 1), eve(2)]
    _, res = run(nodes, [uc("c1", 1)], manual_mappings={"2": "c1"})
    assert res[2].state is MATCHED
    assert res[1].state is AMBIGUOUS
    assert res[1].message == EVIDENCE_CONFLICT_MESSAGE


def test_rules_out_unifi_is_only_used_for_nodes_without_any_overlap() -> None:
    # Bucket of two plugs; one is paired by IPv6. Node 2 has own evidence,
    # but it overlaps a client of another bucket: conflict, not confirmed.
    nodes = [plug(1, 1), plug(2, ipv6_addresses=(a(2),))]
    clients = [pc("c1", 1), uc("c9", 2)]
    _, res = run(nodes, clients)
    assert res[1].strength is MatchStrength.IPV6
    assert res[2].state is AMBIGUOUS
    # Without the overlap the same node is confirmed missing (rule out).
    _, res = run(nodes, [pc("c1", 1), uc("c9", 9)])
    assert (res[2].state, res[2].unconfirmed) == (MISSING, False)


def test_identical_bulbs_are_still_resolved_by_exclusive_overlap() -> None:
    # Live proven case: identical bulbs, names useless, addresses decide.
    nodes = [plug(1, 1), plug(2, 2)]
    clients = [pc("c2", 2, name="x"), pc("c1", 1, name="x")]
    _, res = run(nodes, clients)
    assert (res[1].strength, res[1].thread_client_id) == (MatchStrength.IPV6, "c1")
    assert (res[2].strength, res[2].thread_client_id) == (MatchStrength.IPV6, "c2")


def test_a_device_missing_from_unifi_is_still_addable() -> None:
    # Live proven case: nothing in UniFi could be this device.
    _, res = run([plug(1, 1, unifi_fabric=False)], [uc("c9", 9)])
    assert (res[1].state, res[1].unconfirmed, res[1].message) == (MISSING, False, "")


# ======================================================================= #52


def test_p1b_node_list_has_the_node_and_the_client_shares_the_address() -> None:
    nodes = [eve(1, 1, unifi_fabric=True)]
    unifi_nodes = [un(5001, device_name=EVE_MODEL, client_id="c1")]
    _, res = run(nodes, [uc("c1", 1)], unifi_nodes=unifi_nodes)
    assert res[1].state is not STALE
    assert res[1].state is AMBIGUOUS


def test_p1c_vendor_text_differs_only_is_never_stale() -> None:
    # UniFi says "Eve", HA "Eve Systems", same model; no address evidence.
    nodes = [eve(1, unifi_fabric=True)]
    _, res = run(nodes, [uc("c1", model=EVE_MODEL)])
    assert res[1].state is MISSING
    assert res[1].unconfirmed is True
    assert res[1].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE


def test_p4_unreadable_node_list_is_never_stale() -> None:
    # View Only or an unknown status: node list None; client absent this poll.
    outcome, res = run([plug(1, unifi_fabric=True)], [], unifi_nodes=None)
    assert (res[1].state, res[1].unconfirmed) == (MISSING, True)
    assert res[1].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE
    assert outcome.fabric_evidence.stale == 0
    assert outcome.node_client_ids is None


def test_stale_needs_the_node_list_of_this_run() -> None:
    _, res = run([plug(1, unifi_fabric=True)], [], unifi_nodes=[])
    assert res[1].state is STALE
    assert res[1].message == STALE_UNIFI_FABRIC_MESSAGE


@pytest.mark.parametrize("status", ["COMMISSIONED", "QUEUED", "COMMISSIONING"])
def test_an_unaccounted_node_record_blocks_stale(status: str) -> None:
    # A record of another model name ("Node 7"): could still be this device.
    record = un(7, device_name="Node 7", status=status)
    _, res = run([plug(1, unifi_fabric=True)], [], unifi_nodes=[record])
    assert res[1].state is MISSING
    assert res[1].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE


def test_a_record_of_a_live_unmatched_client_blocks_stale() -> None:
    # The client is live but this matcher could not pair it.
    record = un(7, device_name="Other", client_id="c9")
    clients = [client("c9", "Other", vendor="Other Co", model="Other")]
    _, res = run([plug(1, unifi_fabric=True)], clients, unifi_nodes=[record])
    assert res[1].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE


def test_failed_records_and_matched_records_do_not_block_stale() -> None:
    nodes = [plug(1, unifi_fabric=True), node(2, "Hall")]
    records = [un(7, status="FAILED"), un(8, device_name="Hall", client_id="c2")]
    _, res = run(nodes, [client("c2", "Hall")], unifi_nodes=records)
    assert res[2].state is MATCHED
    assert res[1].state is STALE


def test_a_non_thread_record_blocks_stale_only_without_confirmed_thread() -> None:
    record = un(7, device_name="Wifi plug", client_id="w1")
    kwargs: dict[str, Any] = {"unifi_nodes": [record]}
    _, res = run([plug(1, unifi_fabric=True)], [], **kwargs)
    assert res[1].state is MISSING  # w1 unknown: could be this device
    outcome = _run_nt([plug(1, unifi_fabric=True)], [], [record], {"w1"})
    assert outcome[1].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE
    confirmed = plug(1, unifi_fabric=True, thread_confirmed=True)
    assert _run_nt([confirmed], [], [record], {"w1"})[1].state is STALE


def _run_nt(nodes, clients, records, non_thread):  # type: ignore[no-untyped-def]
    from custom_components.unifi_matter_sync.matching import MatchConfig, match_nodes

    from .test_matching import NOW

    outcome = match_nodes(nodes, clients, MatchConfig(now=NOW), records, non_thread)
    return {r.node.node_id: r for r in outcome.results}


def test_an_unmatched_client_that_could_be_it_blocks_stale() -> None:
    # Same vendor text, other model text: UniFi may list it under a wrong
    # model name.
    clients = [client("c9", "x", vendor="Example Plug Co", model="Other model")]
    _, res = run([plug(1, unifi_fabric=True)], clients)
    assert res[1].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE
    # A client without any model text could be anything.
    clients = [client("c9", "x", vendor="", model="")]
    _, res = run([plug(1, unifi_fabric=True)], clients)
    assert res[1].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE
    # An unrelated client does not block it.
    clients = [client("c9", "x", vendor="Unrelated Co", model="Air Sensor")]
    _, res = run([plug(1, unifi_fabric=True)], clients)
    assert res[1].state is STALE


def test_a_related_unresolved_conflict_blocks_stale() -> None:
    # Node 3, same vendor as node 1, has an evidence conflict this run
    # (it shares an address with a client of another vendor and model).
    third = node(
        3,
        "Third",
        vendor="Example Plug Co",
        model="Other plug",
        ipv6_addresses=(a(3),),
    )
    sensor = client("c3", "z", vendor="Unrelated Co", model="Air Sensor")
    clients = [replace(sensor, ipv6_addresses=(a(3),))]
    _, res = run([plug(1, unifi_fabric=True), third], clients)
    assert res[3].state is AMBIGUOUS
    assert res[1].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE


def test_an_unrelated_ambiguity_does_not_block_stale() -> None:
    nodes = [plug(1, unifi_fabric=True), node(2, "A"), node(3, "B")]
    clients = [client("c1", "X"), client("c2", "Y")]
    _, res = run(nodes, clients)
    assert {res[2].state, res[3].state} == {AMBIGUOUS}
    assert res[1].state is STALE


def test_a_manual_contradiction_of_a_related_node_blocks_stale() -> None:
    nodes = [
        plug(1, unifi_fabric=True),
        plug(2, 2),
        plug(3),
    ]
    # Node 3 is manually mapped to c2, which node 2 exclusively overlaps.
    clients = [pc("c2", 2)]
    _, res = run(nodes, clients, manual_mappings={"3": "c2"})
    assert res[3].strength is MatchStrength.MANUAL
    assert res[1].state is not STALE


def test_stale_message_puts_the_unifi_check_first() -> None:
    text = STALE_UNIFI_FABRIC_MESSAGE
    assert text.index("First check the UniFi Matter device list") < text.index(
        "remove the stale Ubiquiti fabric"
    )
    assert "Only if the device is not there" in text
    unconfirmed = UNIFI_FABRIC_UNCONFIRMED_MESSAGE
    assert unconfirmed.index("Check the UniFi Matter") < unconfirmed.index("remove")
    assert "only if UniFi does not list this device" in unconfirmed


def test_new_messages_match_their_translation_strings() -> None:
    root = Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync"
    expected = {
        "evidence_conflict": EVIDENCE_CONFLICT_MESSAGE,
        "missing_unconfirmed_name": NAME_UNCONFIRMED_MESSAGE,
        "unifi_fabric_unconfirmed": UNIFI_FABRIC_UNCONFIRMED_MESSAGE,
        "stale_unifi_fabric": STALE_UNIFI_FABRIC_MESSAGE,
    }
    for name in ("strings.json", "translations/en.json"):
        exceptions = json.loads((root / name).read_text())["exceptions"]
        for key, text in expected.items():
            assert exceptions[key]["message"] == text
            assert "<" not in text
            assert ">" not in text


# ======================================================================= #55


def test_p11_crossed_learned_names_are_replaced_by_ipv6() -> None:
    nodes = [plug(1, 1), plug(2, 2)]
    clients = [pc("c1", 1), pc("c2", 2)]
    outcome, res = run(nodes, clients, stored_mappings={"1": "c2", "2": "c1"})
    assert (res[1].state, res[1].strength, res[1].thread_client_id) == (
        MATCHED,
        MatchStrength.IPV6,
        "c1",
    )
    assert (res[2].state, res[2].strength, res[2].thread_client_id) == (
        MATCHED,
        MatchStrength.IPV6,
        "c2",
    )
    assert outcome.contradicted_mappings == frozenset({"1", "2"})


def test_consistent_stored_mapping_is_not_reported() -> None:
    outcome, res = run([plug(1, 1)], [pc("c1", 1)], stored_mappings={"1": "c1"})
    assert res[1].strength is MatchStrength.STORED
    assert outcome.contradicted_mappings == frozenset()


def test_p11b_wrong_learned_mapping_never_makes_a_present_device_addable() -> None:
    # Physical node 2 left UniFi (c2 gone); the wrong mapping 2 to c1 holds
    # c1, which is physically node 1. Node 1's own mapping is cleared.
    nodes = [plug(1), plug(2)]
    _, res = run(nodes, [pc("c1")], stored_mappings={"2": "c1"})
    assert res[2].strength is MatchStrength.STORED
    assert (res[1].state, res[1].unconfirmed) == (MISSING, True)
    assert res[1].message == NAME_UNCONFIRMED_MESSAGE


def test_a_name_match_in_the_bucket_makes_a_missing_sibling_unconfirmed() -> None:
    nodes = [plug(1), node(2, "Desk", vendor="Example Plug Co", model=PLUG)]
    _, res = run(nodes, [pc("c2", name="Desk")])
    assert res[2].strength is MatchStrength.NAME
    assert res[1].message == NAME_UNCONFIRMED_MESSAGE
    # Own evidence that overlaps nothing, against a client with its own
    # different evidence, separates them: confirmed missing again.
    # Node 2 has no evidence, so the name pair with c2 is still allowed.
    nodes = [plug(1, 1), node(2, "Desk", vendor="Example Plug Co", model=PLUG)]
    _, res = run(nodes, [pc("c2", 9, name="Desk")])
    assert res[2].strength is MatchStrength.NAME
    assert (res[1].state, res[1].unconfirmed) == (MISSING, False)


def test_a_mapping_backed_by_an_add_record_is_trusted() -> None:
    nodes = [plug(1), plug(2)]
    _, res = run(
        nodes,
        [pc("c1")],
        stored_mappings={"2": "c1"},
        added_keys=frozenset({"2"}),
    )
    assert (res[1].state, res[1].unconfirmed) == (MISSING, False)


# ======================================================================= #60


def test_p12_unset_client_ids_are_covered_by_the_matched_clients() -> None:
    nodes = [plug(1, 1), plug(2, 2), plug(3, 3), plug(4, 4)]
    clients = [pc("c1", 1), pc("c2", 2), pc("c3", 3)]
    records = [un(9000 + n, device_name=PLUG, client_id="") for n in (1, 2, 3)]
    _, res = run(nodes, clients, unifi_nodes=records)
    assert [res[n].strength for n in (1, 2, 3)] == [MatchStrength.IPV6] * 3
    assert (res[4].state, res[4].unconfirmed) == (MISSING, False)


def test_p12_a_fourth_record_without_client_id_is_an_orphan() -> None:
    nodes = [plug(1, 1), plug(2, 2), plug(3, 3), plug(4, 4)]
    clients = [pc("c1", 1), pc("c2", 2), pc("c3", 3)]
    records = [un(9000 + n, device_name=PLUG, client_id="") for n in (1, 2, 3, 4)]
    _, res = run(nodes, clients, unifi_nodes=records)
    assert res[4].state is MatchState.PRESENT_OFFLINE
    assert res[4].message == PRESENT_OFFLINE_MESSAGE


def test_p13_record_of_a_wifi_client_is_no_orphan() -> None:
    record = un(9001, device_name=PLUG, client_id="w1")
    assert _run_nt([plug(1, 1)], [], [record], {"w1"})[1].state is MISSING
    # Unknown client id (not Wi-Fi, not live): an offline Thread device.
    assert _run_nt([plug(1, 1)], [], [record], set())[1].state is (
        MatchState.PRESENT_OFFLINE
    )


def test_a_device_without_unifis_fabric_is_never_present_offline() -> None:
    record = un(9001, device_name=PLUG)
    _, res = run([plug(1, unifi_fabric=False)], [], unifi_nodes=[record])
    assert res[1].state is MISSING
    assert res[1].unconfirmed is True  # the orphan stays unexplained
    _, res = run([plug(1, unifi_fabric=None)], [], unifi_nodes=[record])
    assert res[1].state is MatchState.PRESENT_OFFLINE
    _, res = run([plug(1, unifi_fabric=True)], [], unifi_nodes=[record])
    assert res[1].state is MatchState.PRESENT_OFFLINE


def test_present_offline_still_works_for_an_offline_device() -> None:
    # Live proven case: UniFi has a node record, the live client is gone.
    _, res = run([plug(1)], [], unifi_nodes=[un(9001, device_name=PLUG)])
    assert res[1].state is MatchState.PRESENT_OFFLINE


def test_orphan_model_accounting() -> None:
    live = [pc("c1"), pc("c2")]
    records = [
        un(1, client_id=""),
        un(2, client_id=""),
        un(3, client_id=""),
        un(4, client_id="c1"),  # references c1: c1 does not cover a None
    ]
    # Three unknown records, one unreferenced live client of the model.
    assert orphan_models(records, live) == {"plug model x": 2}
    # The model of a client can also come from the HA node it matched.
    other = [client("c5", "x", vendor="Other", model="Other text")]
    assert orphan_models(records[:1], other) == {"plug model x": 1}
    assert orphan_models(records[:1], other, {"c5": "plug model x"}) == {}


def test_node_client_id_counts() -> None:
    records = [
        un(1, client_id="c1"),
        un(2, client_id="w1"),
        un(3, client_id="gone"),
        un(4, client_id=""),
    ]
    outcome = _outcome_nt([plug(1, 1)], [pc("c1", 1)], records, {"w1"})
    assert outcome.node_client_ids == NodeClientIds(found=2, with_client_id=3, total=4)
    assert outcome.node_client_ids.summary() == (
        "node client ids found in active client list: 2 of 3 (4 node records)"
    )


def _outcome_nt(nodes, clients, records, non_thread):  # type: ignore[no-untyped-def]
    from custom_components.unifi_matter_sync.matching import MatchConfig, match_nodes

    from .test_matching import NOW

    return match_nodes(nodes, clients, MatchConfig(now=NOW), records, non_thread)


async def test_client_keeps_non_thread_ids_in_memory_only() -> None:
    client_ = UnifiClient.__new__(UnifiClient)
    client_._non_thread_ids = frozenset()

    async def fake_get(_path: str) -> Any:
        return load_fixture("unifi_active_clients.json")

    client_._get = fake_get  # type: ignore[method-assign]
    threads = await client_.async_list_thread_clients()
    assert "9000001" not in {c.thread_client_id for c in threads}
    assert client_.non_thread_client_ids() == frozenset({"9000001"})


# ============================================================ integration


def _packed(text: str) -> str:
    return ipaddress.IPv6Address(text).packed.hex()


def _set_addr(fake: FakeMatterClient, node_id: int, text: str) -> None:
    raw = next(n for n in fake.nodes if n.node_id == node_id)
    raw.node_data.attributes["0/51/0"] = [{"0": "s0", "6": [_packed(text)], "7": 4}]


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


def _manager(entry: MockConfigEntry) -> SyncManager:
    manager: SyncManager = entry.runtime_data.sync_manager
    return manager


async def test_p1a_write_run_opens_no_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    # Globe lamp (node 6) shares an address with the sensor client of
    # another vendor and model. Its fabric table is unknown.
    shared = "fd00:db8::5:1"
    fake_unifi.clients = [
        replace(c, ipv6_addresses=(shared,)) if c.thread_client_id == "1000005" else c
        for c in fake_unifi.clients
    ]
    _set_addr(fake_matter_client, 6, shared)
    freezer.tick(timedelta(hours=1))
    result = await _manager(api_entry).async_apply(
        [ha_nodes[6]], max_devices=1, confirm=True
    )
    assert [(d.node.node_id, d.outcome) for d in result.devices] == [
        (6, ApplyOutcome.NOT_MISSING)
    ]
    by_id = {r.node.node_id: r for r in result.report.results}
    assert by_id[6].state is AMBIGUOUS
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_p4_write_run_with_unreadable_node_list_is_never_stale(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    ha_nodes: dict[int, str],
) -> None:
    # The device's unfiltered table holds UniFi's fabric.
    assert isinstance(fake_matter_client, FabricMatterClient)
    fake_matter_client.fabric_tables = {
        6: [fabric_data(0xFFF1), fabric_data(5587, index=2)]
    }
    fake_unifi.nodes_exc = UnifiWriteUnsupported("http_403")
    report = await _manager(api_entry).async_plan()
    by_id = {r.node.node_id: r for r in report.results}
    assert report.node_list_available is False
    assert by_id[6].state is MISSING
    assert by_id[6].unconfirmed is True
    assert by_id[6].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE
    assert report.count(STALE) == 0


async def test_p11_plan_removes_contradicted_mappings_from_the_store(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    # Nodes 1 and 2 report the addresses of 1000001 and 1000002, but the
    # learned mappings are crossed.
    _set_addr(fake_matter_client, 1, "fd00:db8::1:3")
    _set_addr(fake_matter_client, 2, "fd00:db8::2:4")
    store = setup_integration.runtime_data.store
    await store.async_update({"1": "1000002", "2": "1000001"})
    report = await _manager(setup_integration).async_plan()
    by_id = {r.node.node_id: r for r in report.results}
    assert (by_id[1].strength, by_id[1].thread_client_id) == (
        MatchStrength.IPV6,
        "1000001",
    )
    assert (by_id[2].strength, by_id[2].thread_client_id) == (
        MatchStrength.IPV6,
        "1000002",
    )
    assert "1" not in store.mappings
    assert "2" not in store.mappings
    # A second run is stable and stores nothing contradicting.
    again = await _manager(setup_integration).async_plan()
    assert [r.state for r in again.results] == [r.state for r in report.results]
    assert "1" not in store.mappings


async def test_contradicted_mapping_without_own_pair_is_removed_and_ambiguous(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    # Node 2 exclusively overlaps 1000001; node 1 (no evidence) has a stored
    # mapping to 1000001.
    _set_addr(fake_matter_client, 2, "fd00:db8::1:3")
    store = setup_integration.runtime_data.store
    await store.async_update({"1": "1000001"})
    report = await _manager(setup_integration).async_plan()
    by_id = {r.node.node_id: r for r in report.results}
    assert by_id[1].state is AMBIGUOUS
    assert by_id[1].message == STORED_CONTRADICTED
    assert "1" not in store.mappings


async def test_p11b_clearing_add_records_never_makes_a_listed_device_addable(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    # Two identical plugs of their own model. UniFi lists one client; a
    # wrong learned mapping gives it to node 12, node 11 maps to a client
    # that is gone.
    from .conftest import add_ha_nodes

    twin = {"vendor": "Example Twin Co", "model": "Twin Plug Example"}
    matter_entry = hass.config_entries.async_entries("matter")[0]
    ids = add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {"node_id": 11, "name": "Twin A", **twin},
            {"node_id": 12, "name": "Twin B", **twin},
        ],
    )
    fake_unifi.clients.append(
        client("1000011", "Twin B", vendor=twin["vendor"], model=twin["model"])
    )
    store = api_entry.runtime_data.store
    await store.async_update({"11": "1000099", "12": "1000011"})
    freezer.tick(timedelta(hours=1))
    # The documented recovery: clear the add records of node 11.
    active = [c.thread_client_id for c in fake_unifi.clients]
    await store.async_clear_add_records(["11"], active)
    assert "11" not in store.mappings
    result = await _manager(api_entry).async_apply(
        [ids[11]], max_devices=1, confirm=True
    )
    assert [(d.node.node_id, d.outcome) for d in result.devices] == [
        (11, ApplyOutcome.MISSING_UNCONFIRMED)
    ]
    assert result.devices[0].message == NAME_UNCONFIRMED_MESSAGE
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_p12_genuinely_new_plug_is_added_not_stuck(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    # PLUGG (node 4) is matched by IPv6; UniFi's node record for it has no
    # client id. A second PLUGG (node 11) is genuinely new.
    from .conftest import add_ha_nodes

    plugg = {"vendor": "IKEA of Sweden", "model": "PLUGG smart plug"}
    ids = add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [{"node_id": 11, "name": "Second PLUGG", **plugg}],
    )
    _set_addr(fake_matter_client, 4, "fd00:db8::3:1")
    _set_addr(fake_matter_client, 11, "fd00:db8:b:b:1:2:3:4")
    fake_unifi.matter_nodes = [un(9001, device_name=plugg["model"], client_id="")]
    # An add needs a known clean table (issue 54/46).
    assert isinstance(fake_matter_client, FabricMatterClient)
    fake_matter_client.fabric_tables = {11: [fabric_data()]}
    freezer.tick(timedelta(hours=1))
    report = await _manager(api_entry).async_plan()
    by_id = {r.node.node_id: r for r in report.results}
    assert by_id[4].strength is MatchStrength.IPV6
    assert (by_id[11].state, by_id[11].unconfirmed) == (MISSING, False)
    assert report.node_client_ids == NodeClientIds(found=0, with_client_id=0, total=1)
    result = await _manager(api_entry).async_apply(
        [ids[11]], max_devices=1, confirm=True
    )
    assert [(d.node.node_id, d.outcome) for d in result.devices] == [
        (11, ApplyOutcome.ADDED)
    ]


async def test_p13_wifi_variant_through_the_manager(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.matter_nodes = [
        un(9001, device_name="LAMPA Globe 1521lm", client_id="9000001")
    ]
    report = await _manager(api_entry).async_plan()
    assert {r.node.node_id: r for r in report.results}[6].state is (
        MatchState.PRESENT_OFFLINE
    )
    fake_unifi.non_thread_ids = {"9000001"}
    report = await _manager(api_entry).async_plan()
    assert {r.node.node_id: r for r in report.results}[6].state is MISSING
    assert report.node_client_ids == NodeClientIds(found=1, with_client_id=1, total=1)


async def test_diagnostics_show_node_client_id_counts(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.matter_nodes = [un(9001, client_id="1000001"), un(9002, client_id="")]
    coordinator = setup_integration.runtime_data.coordinator
    await coordinator.async_refresh()
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert diagnostics["report"]["node_client_ids"] == {
        "found": 1,
        "with_client_id": 1,
        "total": 2,
        "summary": "node client ids found in active client list: 1 of 1 "
        "(2 node records)",
    }


def test_missing_unconfirmed_message_is_unchanged() -> None:
    assert "matched by IPv6 address" in MISSING_UNCONFIRMED_MESSAGE
