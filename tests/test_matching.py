"""Table-driven tests for the pure matcher."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.unifi_matter_sync.matching import (
    MatchConfig,
    bucket_key,
    canonical_vendor,
    match_nodes,
    normalize,
)
from custom_components.unifi_matter_sync.models import (
    HaMatterNode,
    MatchState,
    MatchStrength,
    SkipReason,
)
from custom_components.unifi_matter_sync.notify import _reason
from custom_components.unifi_matter_sync.unifi.api import UnifiThreadClient

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
G95 = "LAMPA G95 806lm"


def node(
    node_id: int,
    name: str = "Lamp",
    vendor: str = "IKEA of Sweden",
    model: str = G95,
    **kwargs: object,
) -> HaMatterNode:
    base = HaMatterNode(
        node_id=node_id,
        name=name,
        vendor=vendor,
        model=model,
        available=True,
        is_sleepy=False,
        is_bridge=False,
        is_thread=True,
        is_test_node=False,
        ha_device_id=f"dev{node_id}",
        added_at=NOW - timedelta(days=1),
    )
    return replace(base, **kwargs)  # type: ignore[arg-type]


def client(
    cid: str,
    name: str = G95,
    vendor: str = "IKEA of Sweden",
    model: str = G95,
    status: str | None = "online",
) -> UnifiThreadClient:
    return UnifiThreadClient(
        thread_client_id=cid,
        name=name,
        vendor=vendor,
        model=model,
        matter_status="COMMISSIONED",
        status=status,
        first_seen=None,
    )


def run(nodes, clients, **cfg):  # type: ignore[no-untyped-def]
    cfg.setdefault("now", NOW)
    unifi_nodes = cfg.pop("unifi_nodes", ())
    outcome = match_nodes(nodes, clients, MatchConfig(**cfg), unifi_nodes)
    return outcome, {r.node.node_id: r for r in outcome.results}


def test_normalize_and_alias() -> None:
    assert normalize("  KAJ   Lamp\tX ") == "kaj lamp x"
    assert canonical_vendor("IKEA of Sweden") == "ikea"
    assert canonical_vendor("ikea") == "ikea"
    assert bucket_key("IKEA of  Sweden", "A  B") == ("ikea", "a b")


def test_identical_g95_three_ha_two_unifi_is_ambiguous_not_missing() -> None:
    nodes = [node(1, "Hall"), node(2, "Desk"), node(3, "Reading")]
    clients = [client("1000001"), client("1000002")]
    _, res = run(nodes, clients)
    assert {r.state for r in res.values()} == {MatchState.AMBIGUOUS}
    assert all(
        "2 of 3 present; map manually in options" in r.message for r in res.values()
    )


def test_identical_g95_resolved_by_manual_mapping_and_stable() -> None:
    nodes = [node(1, "Hall"), node(2, "Desk"), node(3, "Reading")]
    clients = [client("1000001"), client("1000002")]
    manual = {"1": "1000001", "2": "1000002"}
    first, res = run(nodes, clients, manual_mappings=manual)
    assert res[1].state is MatchState.MATCHED
    assert res[1].strength is MatchStrength.MANUAL
    assert res[2].thread_client_id == "1000002"
    assert res[3].state is MatchState.MISSING
    second, _ = run(nodes, clients, manual_mappings=manual)
    assert first == second


def test_manual_beats_stored_and_name() -> None:
    nodes = [node(1, G95)]
    clients = [client("1000001"), client("1000002")]
    _, res = run(
        nodes,
        clients,
        manual_mappings={"1": "1000002"},
        stored_mappings={"1": "1000001"},
    )
    assert res[1].thread_client_id == "1000002"
    assert res[1].strength is MatchStrength.MANUAL


def test_stored_beats_name() -> None:
    nodes = [node(1, G95)]
    clients = [client("1000001", name="other"), client("1000002")]
    _, res = run(nodes, clients, stored_mappings={"1": "1000001"})
    assert res[1].strength is MatchStrength.STORED
    assert res[1].thread_client_id == "1000001"


def test_stale_stored_mapping_falls_through_to_name() -> None:
    nodes = [node(1, G95)]
    clients = [client("1000002")]
    _, res = run(nodes, clients, stored_mappings={"1": "gone"})
    assert res[1].strength is MatchStrength.NAME


def test_manual_mapping_to_absent_client_is_missing() -> None:
    _, res = run([node(1)], [], manual_mappings={"1": "gone"})
    assert res[1].state is MatchState.MISSING
    assert res[1].strength is MatchStrength.MANUAL


def test_manual_mapping_conflict_is_ambiguous() -> None:
    _, res = run(
        [node(1), node(2)],
        [client("1000001")],
        manual_mappings={"1": "1000001", "2": "1000001"},
    )
    assert res[1].state is MatchState.MATCHED
    assert res[2].state is MatchState.AMBIGUOUS


def test_name_match_uses_vendor_alias() -> None:
    nodes = [node(1, "Porch lamp", vendor="IKEA of Sweden", model="G60")]
    clients = [client("1000004", name="porch   LAMP", vendor="IKEA", model="g60")]
    _, res = run(nodes, clients)
    assert res[1].state is MatchState.MATCHED
    assert res[1].strength is MatchStrength.NAME


def test_name_match_requires_same_model() -> None:
    nodes = [node(1, "Lamp", model="G60")]
    clients = [client("1000004", name="Lamp", model="G95")]
    _, res = run(nodes, clients)
    assert res[1].state is MatchState.MISSING


def test_unifi_client_consumed_once() -> None:
    nodes = [node(1, G95), node(2, "Other")]
    clients = [client("1000001")]
    _, res = run(nodes, clients, manual_mappings={"2": "1000001"})
    assert res[2].state is MatchState.MATCHED
    # Node 1 cannot take the consumed client by name and its bucket is empty.
    assert res[1].state is MatchState.MISSING


def test_bucket_unifi_count_greater_or_equal_is_ambiguous() -> None:
    nodes = [node(1, "A")]
    clients = [client("1000001"), client("1000002")]
    _, res = run(nodes, clients)
    assert res[1].state is MatchState.AMBIGUOUS
    assert "map manually in options" in res[1].message


def test_bucket_zero_unifi_is_missing() -> None:
    nodes = [node(1, "A"), node(2, "B")]
    _, res = run(nodes, [client("1000009", model="Other")])
    assert {r.state for r in res.values()} == {MatchState.MISSING}


def test_unavailable_tiebreaker_inside_bucket() -> None:
    nodes = [node(1, "A"), node(2, "B", available=False)]
    clients = [client("1000001")]
    _, res = run(nodes, clients)
    assert res[2].state is MatchState.SKIPPED
    assert res[2].reason is SkipReason.UNAVAILABLE
    assert res[1].state is MatchState.AMBIGUOUS


def test_unavailable_never_name_matched_when_available_competitor_exists() -> None:
    nodes = [node(1, "A", available=False), node(2, "B")]
    clients = [client("1000001", name="A")]
    _, res = run(nodes, clients)
    assert res[1].state is MatchState.SKIPPED
    assert res[1].reason is SkipReason.UNAVAILABLE
    assert res[2].state is MatchState.AMBIGUOUS


def test_unavailable_alone_in_bucket_can_name_match() -> None:
    nodes = [node(1, "A", available=False)]
    clients = [client("1000001", name="A")]
    _, res = run(nodes, clients)
    assert res[1].state is MatchState.MATCHED


def test_unavailable_alone_without_unifi_counterpart_is_skipped_not_missing() -> None:
    # Regression: a lone unavailable node cannot be commissioned, so it must
    # not be reported as missing.
    _, res = run([node(1, "Globe", model="GLOBE 1521lm", available=False)], [])
    assert res[1].state is MatchState.SKIPPED
    assert res[1].reason is SkipReason.UNAVAILABLE


def test_unavailable_alone_with_unrelated_unifi_clients_is_skipped() -> None:
    nodes = [node(1, "Lamp", available=False)]
    clients = [client("1000001", name="Other name")]
    _, res = run(nodes, clients)
    assert res[1].state is MatchState.SKIPPED
    assert res[1].reason is SkipReason.UNAVAILABLE


def test_sleepy_report_reason_has_no_repeated_word() -> None:
    _, res = run([node(1, is_sleepy=True)], [])
    assert _reason(res[1]) == (
        "sleepy; use manual share, guide available: "
        "unifi_matter_sync.guide_sleepy_device"
    )


@pytest.mark.parametrize(
    ("overrides", "cfg", "reason"),
    [
        ({"is_test_node": True}, {}, SkipReason.TEST_NODE),
        ({"is_bridge": True}, {}, SkipReason.BRIDGE),
        ({"is_thread": False}, {}, SkipReason.NOT_THREAD),
        ({}, {"ignored": frozenset({"1"})}, SkipReason.IGNORED),
        ({"is_sleepy": True}, {}, SkipReason.SLEEPY),
        ({"added_at": NOW - timedelta(minutes=5)}, {}, SkipReason.PENDING),
    ],
)
def test_skip_reasons(
    overrides: dict[str, object], cfg: dict[str, object], reason: SkipReason
) -> None:
    _, res = run([node(1, **overrides)], [], **cfg)
    assert res[1].state is MatchState.SKIPPED
    assert res[1].reason is reason


def test_unavailable_skip_reason_from_bucket() -> None:
    _, res = run([node(1, available=False), node(2)], [])
    assert res[1].reason is SkipReason.UNAVAILABLE
    assert res[2].state is MatchState.MISSING


def test_pending_boundary_not_pending_after_30_min() -> None:
    _, res = run([node(1, added_at=NOW - timedelta(minutes=31))], [])
    assert res[1].state is MatchState.MISSING


def test_sleepy_targeted_is_evaluated() -> None:
    _, res = run([node(1, is_sleepy=True)], [], targeted_node_id=1)
    assert res[1].state is MatchState.MISSING


def test_sleepy_can_still_match_by_name() -> None:
    _, res = run([node(1, G95, is_sleepy=True)], [client("1000001")])
    assert res[1].state is MatchState.MATCHED


def test_only_in_unifi() -> None:
    outcome, _ = run(
        [node(1, G95)],
        [client("1000001"), client("1000005", name="Sensor", vendor="X", model="Y")],
    )
    assert [c.thread_client_id for c in outcome.only_in_unifi] == ["1000005"]
    assert outcome.by_state(MatchState.MATCHED)[0].node.node_id == 1


def test_offline_client_does_not_block_unavailable_name_match() -> None:
    nodes = [node(1, "A", available=False), node(2, "B")]
    clients = [client("1000001", name="A", status="offline")]
    _, res = run(nodes, clients)
    assert res[1].state is MatchState.MATCHED
    assert res[2].state is MatchState.MISSING


def test_results_are_deterministic_and_ordered() -> None:
    nodes = [node(3), node(1), node(2)]
    outcome, _ = run(nodes, [])
    assert [r.node.node_id for r in outcome.results] == [1, 2, 3]
