"""IPv6 overlap matching. Synthetic ULA and documentation addresses only."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from custom_components.unifi_matter_sync.models import (
    Ipv6Evidence,
    MatchState,
    MatchStrength,
    SkipReason,
)
from custom_components.unifi_matter_sync.notify import _reason
from custom_components.unifi_matter_sync.unifi.api import UnifiThreadClient

from .test_matching import NOW, client, node, run

G95 = "KAJPLATS G95 synthetic"
G60 = "KAJPLATS G60 synthetic"


def addrs(n: int) -> tuple[str, str]:
    """Stable ML-EID and OMR style addresses of synthetic device n."""
    return (f"fd00:db8:a:1:{n:x}:1111:2222:3333", f"fd00:db8:b:2:{n:x}:4444:5555:6666")


def rloc(n: int) -> str:
    return f"fd00:db8:a:1:0:ff:fe00:{0x1000 + n:x}"


def link_local(n: int) -> str:
    return f"fe80::{n:x}:7777:8888:9999"


def unifi_addrs(n: int) -> tuple[str, ...]:
    """What UniFi lists for device n: link-local, RLOC, ML-EID, OMR."""
    mleid, omr = addrs(n)
    # Written in a non canonical form to prove normalization.
    return (link_local(n), rloc(n), mleid.upper(), omr.replace(":b:", ":000b:"))


def tc(cid: str, n: int | None, model: str = G95, **kw: object) -> UnifiThreadClient:
    base = client(cid, name=model, model=model, **kw)  # type: ignore[arg-type]
    return replace(base, ipv6_addresses=unifi_addrs(n) if n is not None else ())


def hn(node_id: int, n: int | None, name: str = "Lamp", model: str = G95, **kw: object):  # type: ignore[no-untyped-def]
    found = (*addrs(n), rloc(n), link_local(n)) if n is not None else ()
    # The node side is pre-filtered by matter_source; RLOC and link-local are
    # added here anyway to prove matching filters them again.
    return node(node_id, name, model=model, ipv6_addresses=found, **kw)


def test_identical_trio_two_clients_one_missing_two_ipv6() -> None:
    nodes = [hn(1, 11, "Lamp"), hn(2, 12, "Lamp"), hn(3, 13, "Lamp")]
    clients = [tc("1000001", 11), tc("1000002", 12)]
    outcome, res = run(nodes, clients)
    assert (res[1].state, res[1].strength, res[1].thread_client_id) == (
        MatchState.MATCHED,
        MatchStrength.IPV6,
        "1000001",
    )
    assert (res[2].state, res[2].strength, res[2].thread_client_id) == (
        MatchState.MATCHED,
        MatchStrength.IPV6,
        "1000002",
    )
    assert res[3].state is MatchState.MISSING
    assert [r.state for r in outcome.results].count(MatchState.MISSING) == 1
    assert _reason(res[1]) == "via ipv6"
    assert outcome.ipv6_evidence == Ipv6Evidence(3, 3, 2, 2)


def test_identical_g60_pair() -> None:
    nodes = [hn(4, 21, "Spot", G60), hn(5, 22, "Spot", G60)]
    clients = [tc("1000022", 22, G60), tc("1000021", 21, G60)]
    _, res = run(nodes, clients)
    assert res[4].thread_client_id == "1000021"
    assert res[5].thread_client_id == "1000022"
    assert {r.strength for r in res.values()} == {MatchStrength.IPV6}


def test_ipv6_runs_before_name_matching() -> None:
    # The client named like node 1 is device 12; IPv6 says node 1 is 11.
    nodes = [hn(1, 11, "Desk"), hn(2, 12, "Hall")]
    clients = [
        replace(tc("1000001", 11), name="Hall"),
        replace(tc("1000002", 12), name="Desk"),
    ]
    _, res = run(nodes, clients)
    assert res[1].thread_client_id == "1000001"
    assert res[2].thread_client_id == "1000002"
    assert {r.strength for r in res.values()} == {MatchStrength.IPV6}


def _ambiguous_trio(clients: list[UnifiThreadClient]) -> dict[int, object]:
    nodes = [hn(1, 11), hn(2, 12), hn(3, 13)]
    _, res = run(nodes, clients)
    return res


def test_rloc_only_overlap_is_ignored() -> None:
    clients = [
        replace(tc("1000001", None), ipv6_addresses=(rloc(11),)),
        replace(tc("1000002", None), ipv6_addresses=(rloc(12),)),
    ]
    res = _ambiguous_trio(clients)
    assert {r.state for r in res.values()} == {MatchState.AMBIGUOUS}  # type: ignore[attr-defined]


def test_link_local_only_overlap_is_ignored() -> None:
    clients = [
        replace(tc("1000001", None), ipv6_addresses=(link_local(11),)),
        replace(tc("1000002", None), ipv6_addresses=(link_local(12),)),
    ]
    res = _ambiguous_trio(clients)
    assert {r.state for r in res.values()} == {MatchState.AMBIGUOUS}  # type: ignore[attr-defined]


def test_one_client_overlapping_two_nodes_is_ignored() -> None:
    shared = addrs(11)[0]
    nodes = [
        replace(hn(1, 11), ipv6_addresses=(shared,)),
        replace(hn(2, 12), ipv6_addresses=(shared,)),
        hn(3, 13),
    ]
    clients = [tc("1000001", 11), tc("1000002", None)]
    _, res = run(nodes, clients)
    assert {r.state for r in res.values()} == {MatchState.AMBIGUOUS}


def test_one_node_overlapping_two_clients_is_ignored() -> None:
    nodes = [hn(1, 11), hn(2, None), hn(3, None)]
    clients = [
        tc("1000001", 11),
        replace(tc("1000002", None), ipv6_addresses=(addrs(11)[1],)),
    ]
    _, res = run(nodes, clients)
    assert {r.state for r in res.values()} == {MatchState.AMBIGUOUS}


def test_conflict_with_an_already_resolved_node_is_ignored() -> None:
    # Client 1000002 overlaps node 1 (stored to 1000001) and node 2: conflicting
    # evidence, so node 2 is not paired by IPv6.
    nodes = [hn(1, 11), replace(hn(2, 12), ipv6_addresses=(addrs(12)[0], addrs(11)[0]))]
    clients = [
        tc("1000001", None),
        replace(tc("1000002", None), ipv6_addresses=(addrs(11)[0], addrs(12)[0])),
    ]
    _, res = run(nodes, clients, stored_mappings={"1": "1000001"})
    assert res[1].strength is MatchStrength.STORED
    assert res[2].state is MatchState.AMBIGUOUS


def test_unreadable_nodes_fall_back_and_are_not_missing() -> None:
    nodes = [hn(1, 11), hn(2, None), hn(3, None)]
    clients = [tc("1000001", 11), tc("1000002", 12)]
    outcome, res = run(nodes, clients)
    assert res[1].strength is MatchStrength.IPV6
    # One unconsumed same bucket client remains: ambiguous, never missing.
    assert res[2].state is MatchState.AMBIGUOUS
    assert res[3].state is MatchState.AMBIGUOUS
    assert "1 of 2 present" in res[2].message
    assert outcome.ipv6_evidence == Ipv6Evidence(1, 3, 2, 2)


def test_unreadable_node_is_never_matched_by_ipv6() -> None:
    # Only RLOC and link-local are known for the node: no stable evidence.
    lone = replace(hn(1, 11), ipv6_addresses=(rloc(11), link_local(11)))
    _, res = run([lone, hn(2, 12)], [tc("1000001", 11)])
    assert res[1].strength is not MatchStrength.IPV6
    assert res[1].state is MatchState.AMBIGUOUS


def test_stored_mapping_wins_over_ipv6() -> None:
    nodes = [hn(1, 11), hn(2, 12)]
    clients = [tc("1000001", 11), tc("1000002", 12)]
    _, res = run(nodes, clients, stored_mappings={"1": "1000002"})
    assert (res[1].strength, res[1].thread_client_id) == (
        MatchStrength.STORED,
        "1000002",
    )
    # Node 2's only overlap is consumed and 1000001 overlaps resolved node 1.
    assert res[2].state is MatchState.AMBIGUOUS


def test_manual_mapping_wins_over_ipv6() -> None:
    nodes = [hn(1, 11), hn(2, 12)]
    clients = [tc("1000001", 11), tc("1000002", 12)]
    _, res = run(nodes, clients, manual_mappings={"2": "1000001"})
    assert (res[2].strength, res[2].thread_client_id) == (
        MatchStrength.MANUAL,
        "1000001",
    )
    assert res[1].state is MatchState.AMBIGUOUS


def test_skip_rules_keep_precedence() -> None:
    nodes = [
        hn(1, 11),
        hn(2, 12, is_thread=False),
        hn(3, 13, added_at=NOW - timedelta(minutes=5)),
        hn(4, 14, is_bridge=True),
    ]
    clients = [
        tc("1000001", 11),
        tc("1000002", 12),
        tc("1000003", 13),
        tc("1000004", 14),
    ]
    _, res = run(nodes, clients, ignored=frozenset({"1"}))
    assert [res[i].reason for i in (1, 2, 3, 4)] == [
        SkipReason.IGNORED,
        SkipReason.NOT_THREAD,
        SkipReason.PENDING,
        SkipReason.BRIDGE,
    ]


def test_sleepy_and_unavailable_match_like_name_matches_do() -> None:
    nodes = [hn(1, 11, is_sleepy=True), hn(2, 12, available=False), hn(3, 13)]
    clients = [tc("1000001", 11), tc("1000002", 12)]
    _, res = run(nodes, clients)
    assert res[1].strength is MatchStrength.IPV6
    assert res[2].strength is MatchStrength.IPV6
    assert res[3].state is MatchState.MISSING


def test_second_run_with_learned_mappings_is_stable() -> None:
    nodes = [hn(1, 11), hn(2, 12), hn(3, 13)]
    clients = [tc("1000001", 11), tc("1000002", 12)]
    first, _ = run(nodes, clients)
    learned = {
        r.node.key: r.thread_client_id
        for r in first.results
        if r.strength is MatchStrength.IPV6 and r.thread_client_id
    }
    assert learned == {"1": "1000001", "2": "1000002"}
    second, res = run(nodes, clients, stored_mappings=learned)
    assert [(r.node.node_id, r.state, r.thread_client_id) for r in second.results] == [
        (r.node.node_id, r.state, r.thread_client_id) for r in first.results
    ]
    assert res[1].strength is MatchStrength.STORED
    assert run(nodes, clients)[0] == first


def test_evidence_counts_without_any_addresses() -> None:
    outcome, _ = run([node(1)], [client("1000001")])
    assert outcome.ipv6_evidence == Ipv6Evidence(0, 1, 0, 1)
    assert outcome.ipv6_evidence.summary() == (
        "IPv6 evidence for 0 of 1 Matter nodes and 0 of 1 UniFi clients"
    )
