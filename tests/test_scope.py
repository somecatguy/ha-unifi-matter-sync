"""Thread network scope and per entry ids (issue 16), pure functions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.models import (
    HaMatterNode,
    MatchResult,
    MatchState,
    MatchStrength,
    SkipReason,
)
from custom_components.unifi_matter_sync.scope import (
    LEGACY_IDS,
    SCOPE_REQUIRED,
    SCOPE_SHARED,
    EntryIds,
    Ownership,
    ScopeView,
    apply_scope,
    clean_network,
    console_site,
    entry_ids,
    new_entry_label,
    new_entry_title,
    split_nodes,
    unique_id_for,
)

IN, OUT, UNKNOWN, SHARED = (
    Ownership.IN,
    Ownership.OUT,
    Ownership.UNKNOWN,
    Ownership.SHARED,
)


def _node(node_id: int, network: str | None, **kwargs: Any) -> HaMatterNode:
    return HaMatterNode(
        node_id=node_id,
        name=f"Node {node_id}",
        vendor="Example",
        model="Lamp",
        available=True,
        is_sleepy=False,
        is_bridge=False,
        is_thread=kwargs.pop("is_thread", True),
        is_test_node=False,
        ha_device_id=f"dev{node_id}",
        thread_network=network,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("own", "others", "network", "expected"),
    [
        # One entry: as before issue 16, plus an optional scope.
        (None, (), None, IN),
        (None, (), "Home", IN),
        ("Home", (), "Home", IN),
        ("Home", (), None, IN),
        ("Home", (), "Barn", OUT),
        # Several entries, this one scoped.
        ("Home", ("Barn",), "Home", IN),
        ("Home", ("Barn",), "Barn", OUT),
        ("Home", ("Barn",), "Shed", OUT),
        ("Home", ("Barn",), None, UNKNOWN),
        ("Home", (None,), None, UNKNOWN),
        # Two entries with the same scope: nobody owns it.
        ("Home", ("Home",), "Home", SHARED),
        ("Home", ("Home",), "Barn", OUT),
        # This entry has no scope.
        (None, ("Barn",), "Barn", OUT),
        (None, ("Barn",), "Home", UNKNOWN),
        (None, ("Barn",), None, UNKNOWN),
        (None, (None,), "Home", UNKNOWN),
    ],
)
def test_classify(
    own: str | None,
    others: tuple[str | None, ...],
    network: str | None,
    expected: Ownership,
) -> None:
    assert ScopeView(own, others).classify(network) is expected


@pytest.mark.parametrize(
    ("own", "others", "expected"),
    [
        (None, (), None),
        ("Home", (), None),
        ("Home", ("Barn",), None),
        ("Home", (None,), None),
        (None, ("Barn",), SCOPE_REQUIRED),
        (None, (None,), SCOPE_REQUIRED),
        ("Home", ("Barn", "Home"), SCOPE_SHARED),
    ],
)
def test_write_block(
    own: str | None, others: tuple[str | None, ...], expected: str | None
) -> None:
    view = ScopeView(own, others)
    assert view.write_block() == expected
    assert view.multi is bool(others)


def test_split_nodes_keeps_unknown_and_drops_other_networks() -> None:
    nodes = [_node(1, "Home"), _node(2, "Barn"), _node(3, None)]
    kept, out = split_nodes(nodes, ScopeView("Home", ("Barn",)))
    assert [n.node_id for n in kept] == [1, 3]
    assert [n.node_id for n in out] == [2]
    # A single unscoped entry keeps everything.
    kept, out = split_nodes(nodes, ScopeView())
    assert len(kept) == 3 and out == []


def _result(node: HaMatterNode, state: MatchState) -> MatchResult:
    return MatchResult(
        node,
        state,
        strength=MatchStrength.NAME if state is MatchState.MATCHED else None,
        unconfirmed=state is MatchState.MISSING,
        message="before",
    )


def test_apply_scope_turns_unowned_verdicts_into_skipped() -> None:
    results = [
        _result(_node(1, "Home"), MatchState.MISSING),
        _result(_node(2, None), MatchState.MISSING),
        _result(_node(3, None), MatchState.STALE_UNIFI_FABRIC),
        _result(_node(4, None), MatchState.MATCHED),
        _result(_node(5, None), MatchState.AMBIGUOUS),
    ]
    out = apply_scope(results, ScopeView("Home", ("Barn",)))
    assert out[0] == results[0]
    for index in (1, 2):
        assert out[index].state is MatchState.SKIPPED
        assert out[index].reason is SkipReason.SCOPE_UNKNOWN
        assert out[index].unconfirmed is False
        assert out[index].strength is None
        assert "not evidence" in out[index].message
    # A match is evidence in any case; ambiguous already adds nothing.
    assert out[3] == results[3]
    assert out[4] == results[4]
    shared = apply_scope(results[:1], ScopeView("Home", ("Home",)))
    assert shared[0].reason is SkipReason.SCOPE_SHARED
    # A single entry never changes a verdict.
    assert apply_scope(results, ScopeView("Home")) == tuple(results)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Home", "Home"),
        ("  Home ", "Home"),
        ("", None),
        ("   ", None),
        (None, None),
        (42, None),
        ("x" * 65, None),
        ("x" * 17, None),
        ("x" * 16, "x" * 16),
        ("é" * 9, None),
    ],
)
def test_clean_network(value: object, expected: str | None) -> None:
    assert clean_network(value) == expected


def test_thread_network_name_from_the_matter_cache() -> None:
    assert matter_source.thread_network_name({"0/53/2": "Home"}) == "Home"
    assert matter_source.thread_network_name({"0/53/2": b"Home"}) is None
    assert matter_source.thread_network_name({}) is None


def _entry(unique_id: str | None, site: str = "default", **data: Any) -> Any:
    return SimpleNamespace(
        unique_id=unique_id,
        entry_id="E1",
        title="UniFi Matter Sync Barn",
        data={"site": site, **data},
    )


def test_console_site_and_unique_ids() -> None:
    assert console_site(_entry("C1")) == ("C1", "default")
    # An entry from before issue 16 on another site: console id alone.
    assert console_site(_entry("C1", "lab")) == ("C1", "lab")
    assert console_site(_entry("C1|lab", "lab")) == ("C1", "lab")
    # The site changed with reconfigure: the unique id stays, the data wins.
    assert console_site(_entry("C1|lab", "home")) == ("C1", "home")
    assert unique_id_for("C1", "default", []) == "C1"
    assert unique_id_for("C1", "lab", ["C1"]) == "C1|lab"
    # An older entry of another site holds the bare console id.
    assert unique_id_for("C1", "default", ["C1"]) == "C1|default"
    assert unique_id_for("C1", "lab", ["C1|lab"]) == "C1|lab|2"
    assert unique_id_for("C1", "lab", ["C1|lab", "C1|lab|2"]) == "C1|lab|3"


def test_legacy_ids_are_the_original_global_ids() -> None:
    ids = LEGACY_IDS
    assert ids.legacy
    assert ids.issue("auto_sync_paused") == "auto_sync_paused"
    assert ids.notification("unifi_matter_sync_report") == "unifi_matter_sync_report"
    assert ids.notification_title("Report") == "Report"
    issue = ids.missing_issue("6")
    assert issue.startswith("missing_device_") and len(issue) == 27
    assert ids.owns_missing_issue(issue)
    assert ids.owns_issue("write_unsupported")
    assert not ids.owns_issue("write_unsupported_E2")
    assert not ids.owns_issue(f"missing_device_E2_{issue[-12:]}")
    assert not ids.owns_issue("matter_unavailable")
    assert ids.owns_issue("unknown_fabric")
    assert ids.placeholders(reason="x") == {
        "reason": "x",
        "entry": "UniFi Matter Sync",
    }


def test_entry_ids_carry_the_entry() -> None:
    ids = EntryIds("E2", "Barn", lambda: "UniFi Matter Sync Barn")
    assert not ids.legacy
    assert ids.issue("auto_sync_paused") == "auto_sync_paused_E2"
    assert ids.notification("unifi_matter_sync_report") == (
        "unifi_matter_sync_report_E2"
    )
    assert ids.notification_title("Report") == "Report (UniFi Matter Sync Barn)"
    issue = ids.missing_issue("6")
    assert issue.startswith("missing_device_E2_")
    assert ids.owns_issue(issue)
    assert ids.owns_issue("certificate_changed_E2")
    assert not ids.owns_issue("certificate_changed")
    assert not ids.owns_issue("certificate_changed_E3")
    assert not ids.owns_issue("matter_unavailable")
    assert ids.owns_issue("unknown_fabric_E2")
    assert not ids.owns_issue("unknown_fabric")
    # A legacy entry never owns the other entry's ids and the other way round.
    assert not LEGACY_IDS.owns_issue(issue)
    assert not ids.owns_issue(LEGACY_IDS.missing_issue("6"))


def test_entry_ids_from_the_entry_data() -> None:
    assert entry_ids(_entry("C1")).legacy
    ids = entry_ids(_entry("C2", entry_label="Barn"))
    assert ids.label == "Barn" and ids.entry_id == "E1"
    assert ids.title == "UniFi Matter Sync Barn"
    assert entry_ids(_entry("C2", entry_label="")).legacy
    assert new_entry_label("Barn", "lab") == "Barn"
    assert new_entry_label(None, "lab") == "lab"
    assert new_entry_label(None, "default") == "UniFi"
    assert new_entry_title(None) == "UniFi Matter Sync"
    assert new_entry_title("Barn") == "UniFi Matter Sync Barn"
