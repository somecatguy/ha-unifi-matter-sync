"""Tests for the pure Thread topology module."""

from __future__ import annotations

import json
import re

import pytest

from custom_components.unifi_matter_sync.topology import (
    MAX_LABEL_CHARS,
    BorderRouter,
    TopologyNode,
    TreeEntry,
    build_forest,
    render_markdown_tree,
    render_mermaid,
    render_nodes,
    sanitise_label,
)

BR = BorderRouter("br1", "Hub")


def node(key, name="Bulb", parent=None, status="online", signal=None):
    return TopologyNode(key, name, status, signal, parent)


def walk(forest):
    stack = list(forest)
    while stack:
        e = stack.pop()
        yield e
        stack.extend(e.children)


def find(forest, key):
    return next(e for e in walk(forest) if e.key == key)


def test_empty_without_routers_gives_synthetic_root():
    forest = build_forest([], [])
    assert [e.name for e in forest] == ["Thread network"]
    assert render_markdown_tree(forest) == "- Thread network"
    assert render_mermaid(forest).startswith("graph TD\nn0")


def test_single_border_router():
    forest = build_forest([], [BR])
    assert len(forest) == 1 and forest[0].children == ()
    assert render_markdown_tree(forest) == "- Hub"


def test_chain_follows_ids():
    forest = build_forest(
        [node("a", "Leaf", parent="b"), node("b", "Router", parent="br1")], [BR]
    )
    assert find(forest, "b").children[0].key == "a"
    assert forest[0].children[0].key == "b"
    assert render_markdown_tree(forest).splitlines() == [
        "- Hub",
        "  - Router",
        "    - Leaf",
    ]


def test_identical_names_do_not_merge():
    nodes = [node("1", "Bulb", "br1"), node("2", "Bulb", "br1"), node("3", "Bulb", "1")]
    forest = build_forest(nodes, [BR])
    assert [c.key for c in forest[0].children] == ["1", "2"]
    assert [c.key for c in find(forest, "1").children] == ["3"]
    assert find(forest, "2").children == ()


def test_unknown_parent_never_goes_to_a_router():
    routers = [BorderRouter("z", "Zed"), BorderRouter("a", "Alpha")]
    forest = build_forest([node("1", parent="ghost"), node("2", parent=None)], routers)
    assert [r.name for r in forest] == ["Alpha", "Zed", "Parent unknown"]
    assert forest[0].children == () and forest[1].children == ()
    assert [c.key for c in forest[2].children] == ["1", "2"]


def test_two_networks_give_separate_trees_and_unknown_roots():
    routers = [BorderRouter("a", "Hub A", "A"), BorderRouter("b", "Hub B", "B")]
    nodes = [
        TopologyNode("1", "One", parent_key="a", network="A"),
        TopologyNode("2", "Two", parent_key="b", network="B"),
        TopologyNode("3", "Lost A", parent_key="ghost", network="A"),
        TopologyNode("4", "Lost B", parent_key=None, network="B"),
        # a parent that is a router of another network is not trusted
        TopologyNode("5", "Cross router", parent_key="a", network="B"),
        # a parent that is a node of another network is not trusted
        TopologyNode("6", "Cross node", parent_key="1", network="B"),
    ]
    forest = build_forest(nodes, routers)
    assert [r.name for r in forest] == [
        "Hub A",
        "Hub B",
        "Parent unknown A",
        "Parent unknown B",
    ]
    assert [c.key for c in forest[0].children] == ["1"]
    assert [c.key for c in forest[1].children] == ["2"]
    assert [c.key for c in forest[2].children] == ["3"]
    assert [c.key for c in forest[3].children] == ["6", "5", "4"]
    tree = render_markdown_tree(forest).splitlines()
    assert tree[tree.index("- Parent unknown B") + 1] == "  - Cross node"


def test_unknown_network_is_compatible_with_any_router():
    forest = build_forest(
        [TopologyNode("1", "One", parent_key="a")], [BorderRouter("a", "Hub", "A")]
    )
    assert [c.key for c in forest[0].children] == ["1"]


def test_second_router_children_stay_put():
    forest = build_forest([node("1", parent="b2")], [BR, BorderRouter("b2", "Two")])
    assert find(forest, "1") in find(forest, "b2").children


def test_self_parent_is_unknown():
    forest = build_forest([node("1", parent="1")], [BR])
    assert forest[0].children == ()
    assert forest[1].name == "Parent unknown"
    assert forest[1].children[0].key == "1"


def test_cycle_is_broken_and_all_nodes_appear_once():
    nodes = [node("a", parent="b"), node("b", parent="c"), node("c", parent="a")]
    nodes.append(node("d", parent="a"))
    forest = build_forest(nodes, [BR])
    keys = [e.key for e in walk(forest)]
    assert sorted(keys) == ["a", "b", "br1", "c", "d", "unknown:"]
    assert find(forest, "a") in forest[1].children
    render_mermaid(forest)
    render_markdown_tree(forest)


def test_two_cycles_and_tail_terminate():
    nodes = [
        node("a", parent="b"),
        node("b", parent="a"),
        node("x", parent="y"),
        node("y", parent="x"),
        node("t", parent="x"),
    ]
    forest = build_forest(nodes, [BR])
    assert len(list(walk(forest))) == 7


def test_duplicate_keys_and_router_key_collision():
    nodes = [node("1", "First", "br1"), node("1", "Second", "br1"), node("br1", "X")]
    forest = build_forest(nodes, [BR])
    assert sorted(e.name for e in walk(forest)) == ["First", "Hub"]


def test_offline_marking():
    forest = build_forest(
        [node("1", "Dead", "br1", status="OFFLINE"), node("2", "Alive", "br1")], [BR]
    )
    md = render_markdown_tree(forest)
    assert "- Dead (offline)" in md and "Alive (offline)" not in md
    mm = render_mermaid(forest)
    assert 'n2["Dead (offline)"]:::offline' in mm
    assert 'n1["Alive"]' in mm and 'n1["Alive"]:::offline' not in mm
    assert "classDef offline" in mm


def test_unknown_status_is_not_offline():
    forest = build_forest([node("1", status=None, parent="br1")], [BR])
    assert not find(forest, "1").offline


def test_signal_text():
    forest = build_forest([node("1", "A", "br1", signal=-72)], [BR])
    assert "A (-72 dBm)" in render_markdown_tree(forest)
    assert 'n1["A (-72 dBm)"]' in render_mermaid(forest)
    forest = build_forest([node("1", "A", "br1", "offline", -80)], [BR])
    assert "A (-80 dBm, offline)" in render_markdown_tree(forest)


def test_mermaid_structure():
    forest = build_forest([node("1", "A", "br1"), node("2", "B", "1")], [BR])
    assert render_mermaid(forest).splitlines() == [
        "graph TD",
        'n0(["Hub"])',
        'n1["A"]',
        'n2["B"]',
        "n0 --> n1",
        "n1 --> n2",
        "classDef offline stroke:#d33,stroke-dasharray:4 3,color:#d33",
    ]


HOSTILE = [
    "<script>alert(1)</script>",
    'a"]; click n0 call evil() ["b',
    "x`y|z\nline2\r\t",
    "{{ states('x') }} {% if 1 %}",
    "n1 --> n0",
    "a[b](c) *bold* _it_ # head",
    "end‮evil​",
    "A & B; C",
    "   ",
    "",
]


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_names_are_neutralised(name):
    label = sanitise_label(name)
    assert not set("<>\"'`|[]{}()\\*_#&;\n\r\t") & set(label)
    assert "‮" not in label and "​" not in label
    forest = build_forest([node("1", name, "br1")], [BR])
    md = render_markdown_tree(forest)
    mm = render_mermaid(forest)
    for out in (md, mm):
        assert "<" not in out and "`" not in out and "|" not in out
        assert "{" not in out and "\r" not in out
    assert ">" not in md
    # header, root, one node, one edge, classDef: a name never adds lines
    assert len(mm.splitlines()) == 5
    assert len(md.splitlines()) == 2
    assert 'n1["' in mm and mm.splitlines()[2].endswith('"]')


def test_blank_name_becomes_placeholder():
    assert sanitise_label("  ") == "unnamed"
    assert sanitise_label("<>") == "unnamed"


def test_label_length_is_limited():
    label = sanitise_label("x" * 500)
    assert len(label) == MAX_LABEL_CHARS and label.endswith("...")


def test_unicode_letters_survive():
    assert sanitise_label("Lampa åäö") == "Lampa åäö"


def _big(n):
    return [node(str(i), f"Bulb {i}", "br1", signal=-60) for i in range(n)]


def test_size_cap_with_visible_more_line():
    forest = build_forest(_big(2000), [BR])
    md = render_markdown_tree(forest)
    mm = render_mermaid(forest)
    for out in (md, mm):
        assert len(out) <= 6000
        assert re.search(r"\.\.\. and \d+ more", out)
    shown = md.count("\n  - Bulb ")
    assert md.splitlines()[-1] == f"- ... and {2000 - shown} more"
    assert md.splitlines()[0] == "- Hub"


def test_small_forest_has_no_more_line():
    forest = build_forest(_big(5), [BR])
    assert "more" not in render_markdown_tree(forest)
    assert "more" not in render_mermaid(forest)


def test_tiny_cap_does_not_crash():
    forest = build_forest(_big(3), [BR])
    assert "more" in render_mermaid(forest, max_chars=10)
    assert "more" in render_markdown_tree(forest, max_chars=10)


def test_truncation_keeps_graph_valid():
    forest = build_forest(_big(300), [BR])
    mm = render_mermaid(forest, max_chars=1500)
    defined = set(re.findall(r"^(n\w+)[\[(]", mm, re.M))
    edges = re.findall(r"^(n\w+) -[-.]+> (n\w+)$", mm, re.M)
    assert edges
    for a, b in edges:
        assert a in defined and b in defined


def test_deep_chain_does_not_recurse():
    nodes = [node(str(i), "N", str(i - 1) if i else "br1") for i in range(1200)]
    forest = build_forest(nodes, [BR])
    assert len(render_markdown_tree(forest, max_chars=5_000_000).splitlines()) == 1201


def test_deterministic_regardless_of_input_order():
    nodes = [
        node("3", "B", "br1"),
        node("1", "B", "br1"),
        node("2", "A", "1", signal=-70),
        node("9", "Z", "ghost", "offline"),
    ]
    one = build_forest(nodes, [BR])
    two = build_forest(list(reversed(nodes)), [BR])
    assert one == two
    assert render_mermaid(one) == render_mermaid(two)
    assert render_markdown_tree(one) == render_markdown_tree(two)


def test_tree_entry_is_frozen():
    entry = TreeEntry("k", "n", False, None)
    with pytest.raises(AttributeError):
        entry.name = "x"  # type: ignore[misc]


def _node_dict(idx, label, parent, signal, offline, network, kind):
    return {
        "id": f"n{idx}",
        "label": label,
        "parent": parent,
        "signal_dbm": signal,
        "offline": offline,
        "network": network,
        "kind": kind,
    }


def test_render_nodes_flat_structure_with_synthetic_ids():
    routers = [BorderRouter("br1", "Hub", "NetA")]
    nodes = [
        TopologyNode("r", "Router", "online", -60, "br1", "NetA"),
        TopologyNode("a", "Leaf", "offline", -85, "r", "NetA"),
        TopologyNode("o", "Orphan", "online", None, "ghost", "NetA"),
    ]
    out, hidden = render_nodes(build_forest(nodes, routers))
    assert hidden == 0
    assert out == [
        _node_dict(0, "Hub", None, None, False, "NetA", "router"),
        _node_dict(1, "Parent unknown NetA", None, None, False, "NetA", "unknown"),
        _node_dict(2, "Router", "n0", -60, False, "NetA", "device"),
        _node_dict(3, "Orphan", "n1", None, False, "NetA", "device"),
        _node_dict(4, "Leaf", "n2", -85, True, "NetA", "device"),
    ]


def test_render_nodes_sanitises_and_hides_internal_keys():
    evil = 'IMG src=x onerror="alert(1)" [link](javascript:x)' + "x" * 80
    nodes = [
        TopologyNode("secret-key-1", evil, None, None, "br1", "net `name`"),
        TopologyNode("orphan-key-2", "0211.2233.4455", None, None, None),
    ]
    out, _ = render_nodes(build_forest(nodes, [BR]))
    text = json.dumps(out)
    assert "secret-key-1" not in text and "orphan-key-2" not in text
    assert "0211" not in text
    labels = "".join(o["label"] for o in out)
    for bad in ('"', "(", "[", "`"):
        assert bad not in labels
    assert "`" not in "".join(o["network"] or "" for o in out)
    assert all(len(o["label"]) <= MAX_LABEL_CHARS for o in out)
    assert {o["kind"] for o in out} == {"router", "device", "unknown"}
    # The unknown group of a device without a network has no network.
    unknown = next(o for o in out if o["kind"] == "unknown")
    assert unknown["network"] is None and unknown["label"] == "Parent unknown"


def test_render_nodes_cap_keeps_parents_before_children():
    nodes = [
        node(str(i), f"Bulb {i}", "br1" if i < 5 else str(i % 5)) for i in range(400)
    ]
    forest = build_forest(nodes, [BR])
    out, hidden = render_nodes(forest)
    assert len(out) <= 150 and hidden == 401 - len(out)
    seen = set()
    for item in out:
        assert item["parent"] is None or item["parent"] in seen
        seen.add(item["id"])
    small, hidden_small = render_nodes(forest, max_chars=500)
    assert len(json.dumps(small)) <= 500 and hidden_small == 401 - len(small)
    few, hidden_few = render_nodes(forest, max_entries=3)
    assert [o["id"] for o in few] == ["n0", "n1", "n2"] and hidden_few == 398


def test_render_nodes_empty_forest_has_synthetic_root():
    out, hidden = render_nodes(build_forest([], []))
    assert hidden == 0
    assert [(o["label"], o["kind"]) for o in out] == [("Thread network", "router")]
