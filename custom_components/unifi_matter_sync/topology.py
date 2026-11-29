"""Thread topology: build a parent forest and render it for a dashboard card.

Pure Python with no Home Assistant imports. Edges are built from keys (ids),
never from names, because names are not unique. Names only appear as display
labels and are sanitised before they reach Mermaid or Markdown output.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
import unicodedata

# Home Assistant warns above 16 kB of state attributes; stay well below.
MAX_OUTPUT_CHARS = 6000
MAX_LABEL_CHARS = 32
EMPTY_LABEL = "unnamed"
DEFAULT_ROOT_NAME = "Thread network"
OFFLINE = "offline"

# Characters that can break out of a Mermaid label, a Markdown line or a
# Home Assistant template. Each is replaced by a space.
_UNSAFE = frozenset("<>\"'`|[]{}()\\*_#&;~$%!^=+/@:")


@dataclass(frozen=True, slots=True)
class TopologyNode:
    """One Thread device. `parent_key` refers to another node or a router key."""

    key: str
    name: str
    status: str | None = None
    signal_dbm: int | None = None
    parent_key: str | None = None

    @property
    def offline(self) -> bool:
        """Return True when the device is reported offline."""
        return (self.status or "").strip().lower() == OFFLINE


@dataclass(frozen=True, slots=True)
class BorderRouter:
    """A Thread border router (a root of the forest)."""

    key: str
    name: str


@dataclass(frozen=True, slots=True)
class TreeEntry:
    """One entry of the built forest."""

    key: str
    name: str
    offline: bool
    signal_dbm: int | None
    children: tuple[TreeEntry, ...] = ()


def _sort_key(name: str, key: str) -> tuple[str, str]:
    return (name.casefold(), key)


def _resolve_parents(
    nodes: dict[str, TopologyNode], routers: dict[str, BorderRouter]
) -> dict[str, str]:
    """Return a parent key for every node, guaranteed acyclic."""
    default_root = min(routers.values(), key=lambda r: _sort_key(r.name, r.key)).key
    parent: dict[str, str] = {}
    for key, node in nodes.items():
        wanted = node.parent_key
        if (
            wanted is not None
            and wanted != key
            and (wanted in nodes or wanted in routers)
        ):
            parent[key] = wanted
        else:
            parent[key] = default_root
    safe: set[str] = set()
    for start in sorted(nodes):
        path: list[str] = []
        on_path: set[str] = set()
        cur = start
        while cur in nodes and cur not in safe:
            if cur in on_path:
                cycle = path[path.index(cur) :]
                parent[min(cycle)] = default_root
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

    An unknown parent reference makes the node a direct child of the first
    border router (sorted by name, then key). Cycles are broken at their
    smallest key. Duplicate keys keep the first entry. With no border router a
    single synthetic root is used.
    """
    router_map: dict[str, BorderRouter] = {}
    for router in routers:
        router_map.setdefault(router.key, router)
    if not router_map:
        router_map[""] = BorderRouter("", DEFAULT_ROOT_NAME)
    node_map: dict[str, TopologyNode] = {}
    for node in nodes:
        if node.key not in router_map:
            node_map.setdefault(node.key, node)
    parent = _resolve_parents(node_map, router_map)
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
        )
    roots: list[TreeEntry] = []
    for router in sorted(router_map.values(), key=lambda r: _sort_key(r.name, r.key)):
        roots.append(
            TreeEntry(
                router.key,
                router.name,
                False,
                None,
                tuple(built[c] for c in order(kids.get(router.key, []))),
            )
        )
    return tuple(roots)


def sanitise_label(name: str, limit: int = MAX_LABEL_CHARS) -> str:
    """Return a display-safe label: no markup, quotes, pipes or control chars."""
    out: list[str] = []
    for ch in str(name):
        if ch in _UNSAFE or unicodedata.category(ch)[0] in ("C", "Z"):
            out.append(" ")
        else:
            out.append(ch)
    text = " ".join("".join(out).split())
    if not text:
        return EMPTY_LABEL
    if len(text) > limit:
        text = text[: max(limit - 3, 1)].rstrip() + "..."
    return text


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
