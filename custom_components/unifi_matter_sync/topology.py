"""Thread topology: build a parent forest and render it for a dashboard card.

Pure Python with no Home Assistant imports. Edges are built from keys (ids),
never from names, because names are not unique. Names only appear as display
labels and are sanitised before they reach Mermaid or Markdown output.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
import json
from typing import Any

# The label helpers moved to display.py; they are re-exported here on purpose
# so existing imports from topology keep working.
from .display import (  # noqa: F401
    EMPTY_LABEL,
    MAX_LABEL_CHARS,
    sanitise_label,
)

# Home Assistant warns above 16 kB of state attributes; stay well below.
MAX_OUTPUT_CHARS = 6000
DEFAULT_ROOT_NAME = "Thread network"
UNKNOWN_PARENT_NAME = "Parent unknown"
UNKNOWN_KEY_PREFIX = "unknown:"
OFFLINE = "offline"

# Kinds in the structured node list (topology_nodes).
KIND_ROUTER = "router"
KIND_DEVICE = "device"
KIND_UNKNOWN = "unknown"
# The structured node list is capped by count and by its JSON size.
MAX_NODE_ENTRIES = 150
MAX_NODES_CHARS = 24000


@dataclass(frozen=True, slots=True)
class TopologyNode:
    """One Thread device. `parent_key` refers to another node or a router key.

    A `parent_key` that is None or does not resolve means the parent is
    unknown. `network` is the Thread network name when known.
    """

    key: str
    name: str
    status: str | None = None
    signal_dbm: int | None = None
    parent_key: str | None = None
    network: str | None = None

    @property
    def offline(self) -> bool:
        """Return True when the device is reported offline."""
        return (self.status or "").strip().lower() == OFFLINE


@dataclass(frozen=True, slots=True)
class BorderRouter:
    """A Thread border router (a root of the forest)."""

    key: str
    name: str
    network: str | None = None


@dataclass(frozen=True, slots=True)
class TreeEntry:
    """One entry of the built forest."""

    key: str
    name: str
    offline: bool
    signal_dbm: int | None
    children: tuple[TreeEntry, ...] = ()
    network: str | None = None
    kind: str = KIND_DEVICE


def _sort_key(name: str, key: str) -> tuple[str, str]:
    return (name.casefold(), key)


def _unknown_key(network: str | None) -> str:
    return f"{UNKNOWN_KEY_PREFIX}{network or ''}"


def _same_network(a: str | None, b: str | None) -> bool:
    """Return False only when both networks are known and differ."""
    return a is None or b is None or a == b


def _resolve_parents(
    nodes: dict[str, TopologyNode], routers: dict[str, BorderRouter]
) -> dict[str, str]:
    """Return a parent key for every node, guaranteed acyclic.

    A node whose parent is missing, self referencing, not in the data or in
    another Thread network gets the placeholder root `unknown:<network>` of
    its own network. It is never attached to a border router by guess.
    """
    parent: dict[str, str] = {}
    for key, node in nodes.items():
        wanted = node.parent_key
        target_network: str | None = None
        if wanted is not None and wanted != key:
            if wanted in nodes:
                target_network = nodes[wanted].network
            elif wanted in routers:
                target_network = routers[wanted].network
            if (wanted in nodes or wanted in routers) and _same_network(
                node.network, target_network
            ):
                parent[key] = wanted
                continue
        parent[key] = _unknown_key(node.network)
    safe: set[str] = set()
    for start in sorted(nodes):
        path: list[str] = []
        on_path: set[str] = set()
        cur = start
        while cur in nodes and cur not in safe:
            if cur in on_path:
                cycle = path[path.index(cur) :]
                broken = min(cycle)
                parent[broken] = _unknown_key(nodes[broken].network)
                break
            path.append(cur)
            on_path.add(cur)
            cur = parent[cur]
        safe.update(path)
    return parent


def build_forest(
    nodes: Iterable[TopologyNode], routers: Iterable[BorderRouter]
) -> tuple[TreeEntry, ...]:
    """Build the forest: one root per border router, children ordered.

    A node whose parent is unknown is a child of a placeholder root named
    `Parent unknown`, one per Thread network, so it is never drawn under a
    border router it may not belong to. Cycles are broken at their smallest
    key (the node becomes unknown). Duplicate keys keep the first entry. With
    no border router and no node a single synthetic root is used.
    """
    router_map: dict[str, BorderRouter] = {}
    for router in routers:
        router_map.setdefault(router.key, router)
    node_map: dict[str, TopologyNode] = {}
    for node in nodes:
        if node.key not in router_map:
            node_map.setdefault(node.key, node)
    if not router_map and not node_map:
        router_map[""] = BorderRouter("", DEFAULT_ROOT_NAME)
    parent = _resolve_parents(node_map, router_map)
    for par in parent.values():
        if par.startswith(UNKNOWN_KEY_PREFIX) and par not in router_map:
            network = par[len(UNKNOWN_KEY_PREFIX) :]
            label = (
                f"{UNKNOWN_PARENT_NAME} {network}" if network else UNKNOWN_PARENT_NAME
            )
            router_map[par] = BorderRouter(par, label.strip())
    kids: dict[str, list[str]] = {}
    for key, par in parent.items():
        kids.setdefault(par, []).append(key)

    def order(keys: list[str]) -> list[str]:
        return sorted(keys, key=lambda k: _sort_key(node_map[k].name, k))

    # Build bottom-up without recursion (chains can be long).
    built: dict[str, TreeEntry] = {}
    stack: list[tuple[str, bool]] = [(k, False) for k in node_map]
    while stack:
        key, ready = stack.pop()
        if key in built:
            continue
        child_keys = order(kids.get(key, []))
        if not ready:
            stack.append((key, True))
            stack.extend((c, False) for c in child_keys if c not in built)
            continue
        node = node_map[key]
        built[key] = TreeEntry(
            key,
            node.name,
            node.offline,
            node.signal_dbm,
            tuple(built[c] for c in child_keys),
            node.network,
            KIND_DEVICE,
        )
    roots: list[TreeEntry] = []
    ordered = sorted(
        router_map.values(),
        key=lambda r: (r.key.startswith(UNKNOWN_KEY_PREFIX), *_sort_key(r.name, r.key)),
    )
    for router in ordered:
        unknown = router.key.startswith(UNKNOWN_KEY_PREFIX)
        root_network = (
            router.key[len(UNKNOWN_KEY_PREFIX) :] or None if unknown else router.network
        )
        roots.append(
            TreeEntry(
                router.key,
                router.name,
                False,
                None,
                tuple(built[c] for c in order(kids.get(router.key, []))),
                root_network,
                KIND_UNKNOWN if unknown else KIND_ROUTER,
            )
        )
    return tuple(roots)


def _label(entry: TreeEntry) -> str:
    """Return the label text with signal and offline marker."""
    parts = [sanitise_label(entry.name)]
    extra: list[str] = []
    if entry.signal_dbm is not None:
        extra.append(f"{int(entry.signal_dbm)} dBm")
    if entry.offline:
        extra.append(OFFLINE)
    if extra:
        parts.append("(" + ", ".join(extra) + ")")
    return " ".join(parts)


def _bfs(forest: tuple[TreeEntry, ...]) -> list[tuple[TreeEntry, int, int | None]]:
    """Return (entry, depth, parent index) in breadth first order."""
    out: list[tuple[TreeEntry, int, int | None]] = []
    queue: deque[tuple[TreeEntry, int, int | None]] = deque(
        (root, 0, None) for root in forest
    )
    while queue:
        entry, depth, par = queue.popleft()
        idx = len(out)
        out.append((entry, depth, par))
        queue.extend((c, depth + 1, idx) for c in entry.children)
    return out


def _more(count: int) -> str:
    return f"... and {count} more"


def render_mermaid(
    forest: tuple[TreeEntry, ...], max_chars: int = MAX_OUTPUT_CHARS
) -> str:
    """Return a Mermaid `graph TD` string, capped at max_chars."""
    flat = _bfs(forest)
    header = "graph TD"
    footer = "classDef offline stroke:#d33,stroke-dasharray:4 3,color:#d33"
    used = len(header) + len(footer) + 2
    reserve = len(_more(len(flat))) + 40
    nodes: list[str] = []
    edges: list[str] = []
    for idx, (entry, depth, par) in enumerate(flat):
        text = _label(entry)
        line = f'n{idx}(["{text}"])' if depth == 0 else f'n{idx}["{text}"]'
        if entry.offline:
            line += ":::offline"
        edge = f"n{par} --> n{idx}" if par is not None else ""
        cost = len(line) + len(edge) + 2
        if used + cost + reserve > max_chars:
            break
        used += cost
        nodes.append(line)
        if edge:
            edges.append(edge)
    out = [header, *nodes, *edges]
    if len(nodes) < len(flat):
        out.append(f'nmore["{_more(len(flat) - len(nodes))}"]')
        if nodes:
            out.append("n0 -.-> nmore")
    out.append(footer)
    return "\n".join(out)


def render_markdown_tree(
    forest: tuple[TreeEntry, ...], max_chars: int = MAX_OUTPUT_CHARS
) -> str:
    """Return a Markdown nested list, capped at max_chars."""
    flat = _bfs(forest)
    reserve = len(_more(len(flat))) + 4
    used = 0
    shown: set[int] = set()
    for idx, (entry, depth, _) in enumerate(flat):
        cost = 2 * depth + len(_label(entry)) + 3
        if used + cost + reserve > max_chars:
            break
        used += cost
        shown.add(idx)
    # Depth first walk over the same breadth first indices.
    kids: dict[int, list[int]] = {}
    roots: list[int] = []
    for idx, (_, _, par) in enumerate(flat):
        if par is None:
            roots.append(idx)
        else:
            kids.setdefault(par, []).append(idx)
    lines: list[str] = []
    stack = [(i, 0) for i in reversed(roots)]
    while stack:
        idx, depth = stack.pop()
        if idx not in shown:
            continue
        lines.append(f"{'  ' * depth}- {_label(flat[idx][0])}")
        stack.extend((c, depth + 1) for c in reversed(kids.get(idx, [])))
    if len(shown) < len(flat):
        lines.append(f"- {_more(len(flat) - len(shown))}")
    return "\n".join(lines)


def render_nodes(
    forest: tuple[TreeEntry, ...],
    max_entries: int = MAX_NODE_ENTRIES,
    max_chars: int = MAX_NODES_CHARS,
) -> tuple[list[dict[str, Any]], int]:
    """Return the forest as a flat list for a custom card, and the hidden count.

    Entries are in breadth first order, so a parent always comes before its
    children and a capped list never refers to a missing parent. Ids are
    synthetic (`n0`, `n1`, ...): no UniFi id, MAC or address is exposed.
    Labels and network names are sanitised like the other topology outputs.
    The list stops at max_entries or when its JSON would exceed max_chars.
    """
    flat = _bfs(forest)
    out: list[dict[str, Any]] = []
    used = 2
    for idx, (entry, _, par) in enumerate(flat):
        if len(out) >= max_entries:
            break
        item: dict[str, Any] = {
            "id": f"n{idx}",
            "label": sanitise_label(entry.name),
            "parent": None if par is None else f"n{par}",
            "signal_dbm": (None if entry.signal_dbm is None else int(entry.signal_dbm)),
            "offline": entry.offline,
            "network": (
                None if entry.network is None else sanitise_label(entry.network)
            ),
            "kind": entry.kind,
        }
        cost = len(json.dumps(item)) + 2
        if used + cost > max_chars:
            break
        used += cost
        out.append(item)
    return out, len(flat) - len(out)
