"""IPv6 overlap matching. Synthetic ULA and documentation addresses only."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from custom_components.unifi_matter_sync.matching import (
    EVIDENCE_CONFLICT_MESSAGE,
    MANUAL_CONTRADICTED,
    MISSING_UNCONFIRMED_MESSAGE,
    STORED_CONTRADICTED,
)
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
    assert _reason(res[1]) == "matched by IPv6 address"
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


def test_consistent_stored_mapping_is_kept() -> None:
    nodes = [hn(1, 11), hn(2, 12)]
    clients = [tc("1000001", 11), tc("1000002", 12)]
    _, res = run(nodes, clients, stored_mappings={"1": "1000001"})
    assert (res[1].strength, res[1].thread_client_id) == (
        MatchStrength.STORED,
        "1000001",
    )
    assert res[1].message == ""
    assert res[2].strength is MatchStrength.IPV6


def test_stored_mapping_without_evidence_still_wins() -> None:
    nodes = [hn(1, None), hn(2, None)]
    clients = [tc("1000001", None), tc("1000002", None)]
    _, res = run(nodes, clients, stored_mappings={"1": "1000002"})
    assert (res[1].strength, res[1].thread_client_id) == (
        MatchStrength.STORED,
        "1000002",
    )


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


# ------------------------------------------------- review findings V1 to V3

PLUG = "PLUGG synthetic plug"


def test_v1_cross_bucket_overlap_is_not_a_pair() -> None:
    # Reviewer probe: a G95 node shares one address with the plug client.
    shared = addrs(31)[0]
    nodes = [
        # Node 1's only evidence is the address shared with the plug.
        replace(hn(1, 11), ipv6_addresses=(shared,)),
        hn(2, 12),
        hn(3, 13),
        hn(4, None, "Kitchen plug", model=PLUG),
    ]
    clients = [
        tc("1000001", 11),
        tc("1000002", 12),
        replace(tc("1000003", None, PLUG), ipv6_addresses=(shared,)),
    ]
    _, res = run(nodes, clients)
    assert res[1].thread_client_id != "1000003"
    # The plug client is not consumed, so the plug node is never missing.
    assert res[4].state is MatchState.AMBIGUOUS


def test_v1_client_without_model_is_bucket_compatible() -> None:
    unknown = replace(tc("1000009", 11), name="Node 1000009", vendor="", model="")
    _, res = run([hn(1, 11)], [unknown])
    assert (res[1].strength, res[1].thread_client_id) == (
        MatchStrength.IPV6,
        "1000009",
    )


def test_v1_remaining_node_with_own_evidence_is_confirmed_missing() -> None:
    nodes = [hn(1, 11), hn(2, 12), hn(3, 13)]
    _, res = run(nodes, [tc("1000001", 11), tc("1000002", 12)])
    assert res[3].state is MatchState.MISSING
    assert res[3].unconfirmed is False


def test_v1_remaining_node_without_evidence_is_unconfirmed() -> None:
    nodes = [hn(1, 11), hn(2, 12), hn(3, None)]
    _, res = run(nodes, [tc("1000001", 11), tc("1000002", 12)])
    assert res[3].state is MatchState.MISSING
    assert res[3].unconfirmed is True
    assert res[3].message == MISSING_UNCONFIRMED_MESSAGE


def test_v1_own_evidence_overlapping_a_client_is_an_evidence_conflict() -> None:
    # Node 3 overlaps a plug client (another bucket): not a rule out, and
    # since issue 53 never MISSING at all, but an evidence conflict.
    stray = addrs(41)[0]
    nodes = [hn(1, 11), hn(2, 12), replace(hn(3, 13), ipv6_addresses=(stray,))]
    clients = [
        tc("1000001", 11),
        tc("1000002", 12),
        replace(tc("1000004", None, PLUG), ipv6_addresses=(stray,)),
    ]
    _, res = run(nodes, clients)
    assert res[3].state is MatchState.AMBIGUOUS
    assert res[3].message == EVIDENCE_CONFLICT_MESSAGE


def test_v1_bucket_client_without_evidence_makes_it_unconfirmed() -> None:
    # 1000002 is consumed by a name match, not by evidence.
    nodes = [hn(1, 11), hn(2, None, "Desk"), hn(3, 13)]
    clients = [tc("1000001", 11), replace(tc("1000002", None), name="Desk")]
    _, res = run(nodes, clients)
    assert res[2].strength is MatchStrength.NAME
    assert res[3].state is MatchState.MISSING
    assert res[3].unconfirmed is True


def test_v1_bucket_without_ipv6_pairing_is_confirmed_as_before() -> None:
    _, res = run([hn(1, None), hn(2, 12)], [tc("1000009", None, model="Other")])
    assert {r.state for r in res.values()} == {MatchState.MISSING}
    assert not any(r.unconfirmed for r in res.values())


def test_v2_overlap_with_a_consumed_client_blocks_the_pair() -> None:
    # Node 2 overlaps 1000001 (manually mapped to node 1) and 1000002.
    nodes = [hn(1, None), replace(hn(2, 12), ipv6_addresses=(*addrs(12), addrs(11)[0]))]
    clients = [tc("1000001", 11), tc("1000002", 12)]
    _, res = run(nodes, clients, manual_mappings={"1": "1000001"})
    assert res[1].strength is MatchStrength.MANUAL
    assert res[2].strength is not MatchStrength.IPV6
    assert res[2].state is MatchState.AMBIGUOUS


def test_v2_overlap_with_a_skipped_node_blocks_the_pair() -> None:
    nodes = [hn(1, 11), hn(2, 12), replace(hn(9, 11), name="Old", is_bridge=True)]
    clients = [tc("1000001", 11), tc("1000002", 12)]
    _, res = run(nodes, clients)
    assert res[9].reason is SkipReason.BRIDGE
    assert res[1].strength is not MatchStrength.IPV6
    assert res[2].strength is MatchStrength.IPV6


def test_v2_overlap_with_an_ignored_node_blocks_the_pair() -> None:
    nodes = [hn(1, 11), replace(hn(9, 11), name="Old")]
    _, res = run(nodes, [tc("1000001", 11)], ignored=frozenset({"9"}))
    assert res[1].strength is not MatchStrength.IPV6


def test_v3_reviewer_stale_mapping_probe() -> None:
    # Stored 1 to C2 contradicts evidence 1 to C1 and 3 to C2.
    nodes = [hn(1, 11, "Hall"), hn(2, None, "Desk"), hn(3, 13, "Spare")]
    clients = [
        replace(tc("1000001", 11), name="Spare"),
        replace(tc("1000002", None), ipv6_addresses=unifi_addrs(13)),
    ]
    outcome, res = run(nodes, clients, stored_mappings={"1": "1000002"})
    # Issue 55: the contradicted mapping is reported for removal and node 1
    # gets its own exclusive IPv6 pair instead of AMBIGUOUS forever.
    assert outcome.contradicted_mappings == frozenset({"1"})
    assert (res[1].state, res[1].strength, res[1].thread_client_id) == (
        MatchState.MATCHED,
        MatchStrength.IPV6,
        "1000001",
    )
    assert (res[3].strength, res[3].thread_client_id) == (
        MatchStrength.IPV6,
        "1000002",
    )
    # 1000001 belongs to node 1 by evidence: nobody takes it by name, and
    # node 2 without own evidence is never confirmed missing.
    assert not [r for r in outcome.results if r.strength is MatchStrength.NAME]
    assert (res[2].state, res[2].unconfirmed) == (MatchState.MISSING, True)


def test_v3_contradiction_from_the_client_side() -> None:
    # Node 1 has no evidence; its stored client exclusively overlaps node 2.
    nodes = [hn(1, None), hn(2, 12)]
    clients = [tc("1000002", 12), tc("1000009", None)]
    outcome, res = run(nodes, clients, stored_mappings={"1": "1000002"})
    # No own pair: AMBIGUOUS for this run, and the mapping is removed.
    assert res[1].state is MatchState.AMBIGUOUS
    assert res[1].message == STORED_CONTRADICTED
    assert _reason(res[1]) == STORED_CONTRADICTED
    assert outcome.contradicted_mappings == frozenset({"1"})
    assert (res[2].strength, res[2].thread_client_id) == (
        MatchStrength.IPV6,
        "1000002",
    )


def test_v3_contradiction_from_the_node_side() -> None:
    # The stored client has no evidence; node 1 exclusively overlaps 1000001.
    nodes = [hn(1, 11), hn(2, None)]
    clients = [tc("1000001", 11), tc("1000009", None)]
    outcome, res = run(nodes, clients, stored_mappings={"1": "1000009"})
    # Issue 55: the node's own exclusive pair replaces the stored mapping.
    assert (res[1].state, res[1].strength, res[1].thread_client_id) == (
        MatchState.MATCHED,
        MatchStrength.IPV6,
        "1000001",
    )
    assert outcome.contradicted_mappings == frozenset({"1"})


def test_v3_manual_mapping_is_never_demoted() -> None:
    nodes = [hn(1, 11), hn(2, None)]
    clients = [tc("1000001", 11), tc("1000009", None)]
    _, res = run(nodes, clients, manual_mappings={"1": "1000009"})
    assert (res[1].state, res[1].strength, res[1].thread_client_id) == (
        MatchState.MATCHED,
        MatchStrength.MANUAL,
        "1000009",
    )
    assert res[1].message == MANUAL_CONTRADICTED
    assert _reason(res[1]) == f"matched by your mapping; {MANUAL_CONTRADICTED}"


def test_v3_name_step_refuses_non_overlapping_evidence() -> None:
    node_a = hn(1, 11, "Desk")
    client_b = replace(tc("1000002", 12), name="Desk")
    _, res = run([node_a], [client_b])
    assert res[1].strength is not MatchStrength.NAME
    assert res[1].state is MatchState.AMBIGUOUS


def test_v3_name_step_refuses_a_client_that_overlaps_another_node() -> None:
    nodes = [hn(1, None, "Desk"), replace(hn(2, 12), is_thread=False)]
    _, res = run(nodes, [replace(tc("1000002", 12), name="Desk")])
    assert res[1].strength is not MatchStrength.NAME


def test_v3_name_step_still_pairs_without_evidence() -> None:
    _, res = run([hn(1, None, "Desk")], [replace(tc("1000002", None), name="Desk")])
    assert res[1].strength is MatchStrength.NAME


def test_v3_runs_are_stable() -> None:
    nodes = [hn(1, 11, "Hall"), hn(2, None, "Desk"), hn(3, 13, "Spare")]
    clients = [tc("1000001", 11), replace(tc("1000002", None), name="Desk")]
    first, _ = run(nodes, clients, stored_mappings={"1": "1000002"})
    second, _ = run(nodes, clients, stored_mappings={"1": "1000002"})
    assert first == second
