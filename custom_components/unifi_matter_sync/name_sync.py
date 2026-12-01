"""Name sync (issue 12): pure planning and verification. No I/O.

Home Assistant is the master of the names: a matched device gets its Home
Assistant name on its UniFi Matter node whenever the UniFi name differs, also
when the UniFi name was set by hand. Everything that decides whether a node
may be renamed is here, so it can be tested without a console. The write
itself is SyncManager.async_sync_names, the request is
UnifiClient.async_set_matter_node_name.

Rules, every one fails closed:
- only MATCHED devices; ambiguous, missing and other states are skipped;
- a match by name alone is skipped unless the names are already equal;
- the UniFi node must be COMMISSIONED and be the only node of that client;
- the Home Assistant name must be a name someone chose (not the model name or
  "Node N") and pass the same checks as the request (clean_node_name): never
  empty, no control characters, 64 characters at most;
- names are compared after trimming, ignoring case; the node name, the node
  display_name and the client name are all read, because it is not verified
  which of them shows a rename. An equal one means nothing is sent.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from homeassistant.exceptions import ServiceValidationError

from .const import DOMAIN
from .models import (
    HaMatterNode,
    MatchResult,
    MatchState,
    MatchStrength,
    NameAction,
    NameRow,
    NameSkip,
)
from .unifi.api import (
    MatterNode,
    UnifiInvalidName,
    UnifiThreadClient,
    clean_node_name,
)
from .unifi.endpoints import NODE_STATUS_COMMISSIONED

_STATE_TEXT = {
    MatchState.MISSING: "missing in UniFi, not renamed",
    MatchState.AMBIGUOUS: "ambiguous match, not renamed",
    MatchState.PRESENT_OFFLINE: "offline in UniFi, not matched to a client",
    MatchState.STALE_UNIFI_FABRIC: "missing in UniFi, not renamed",
}
_SKIP_TEXT = {
    NameSkip.MATCHED_BY_NAME: (
        "matched by name only; renamed only after a stronger match"
    ),
    NameSkip.NO_HA_NAME: "no name chosen in Home Assistant (it shows the model)",
    NameSkip.NO_UNIFI_NODE: "UniFi lists no Matter node for this client",
    NameSkip.SEVERAL_UNIFI_NODES: "UniFi lists several Matter nodes for this client",
    NameSkip.NODE_NOT_COMMISSIONED: "the UniFi node is not commissioned",
}
_INVALID_TEXT = {
    "empty": "the Home Assistant name is empty",
    "too_long": "the Home Assistant name is too long (64 characters at most)",
    "control_characters": "the Home Assistant name has control characters",
}


def refuse(key: str, **placeholders: str) -> ServiceValidationError:
    """Return a translated refusal. Nothing was sent when this is raised."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=f"name_sync_{key}",
        translation_placeholders=placeholders or None,
    )


def _norm(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def _skip(
    result: MatchResult,
    reason: NameSkip,
    message: str,
    *,
    ha_name: str = "",
    unifi_name: str | None = None,
    unifi_node_id: int | None = None,
) -> NameRow:
    return NameRow(
        node=result.node,
        action=NameAction.SKIPPED,
        ha_name=ha_name or result.node.name,
        unifi_name=unifi_name,
        unifi_node_id=unifi_node_id,
        reason=reason,
        message=message,
    )


def _row(
    result: MatchResult,
    nodes_by_client: dict[str, list[MatterNode]],
    clients: dict[str, UnifiThreadClient],
) -> NameRow:
    ha: HaMatterNode = result.node
    if result.state is not MatchState.MATCHED or result.thread_client_id is None:
        return _skip(
            result,
            NameSkip.NOT_MATCHED,
            _STATE_TEXT.get(result.state, "not matched to a UniFi client"),
        )
    try:
        ha_name = clean_node_name(ha.name)
    except UnifiInvalidName as err:
        return _skip(
            result,
            NameSkip.HA_NAME_INVALID,
            _INVALID_TEXT.get(err.reason, "the Home Assistant name cannot be used"),
        )
    if _norm(ha_name) in {_norm(ha.model), _norm(f"Node {ha.node_id}")}:
        # The matter_source fallbacks (product name, "Node N"): nobody chose it.
        return _skip(
            result,
            NameSkip.NO_HA_NAME,
            _SKIP_TEXT[NameSkip.NO_HA_NAME],
            ha_name=ha_name,
        )
    found = nodes_by_client.get(result.thread_client_id, [])
    if not found:
        return _skip(
            result,
            NameSkip.NO_UNIFI_NODE,
            _SKIP_TEXT[NameSkip.NO_UNIFI_NODE],
            ha_name=ha_name,
        )
    if len(found) > 1:
        return _skip(
            result,
            NameSkip.SEVERAL_UNIFI_NODES,
            _SKIP_TEXT[NameSkip.SEVERAL_UNIFI_NODES],
            ha_name=ha_name,
        )
    unifi = found[0]
    client = clients.get(result.thread_client_id)
    seen = [unifi.name, unifi.display_name, client.name if client else None]
    current = next((n for n in seen if n), None)
    if unifi.status != NODE_STATUS_COMMISSIONED:
        return _skip(
            result,
            NameSkip.NODE_NOT_COMMISSIONED,
            _SKIP_TEXT[NameSkip.NODE_NOT_COMMISSIONED],
            ha_name=ha_name,
            unifi_name=current,
            unifi_node_id=unifi.node_id,
        )
    if any(_norm(n) == _norm(ha_name) for n in seen if n):
        return NameRow(
            node=ha,
            action=NameAction.ALREADY_EQUAL,
            ha_name=ha_name,
            unifi_name=current,
            unifi_node_id=unifi.node_id,
        )
    if result.strength is MatchStrength.NAME:
        return _skip(
            result,
            NameSkip.MATCHED_BY_NAME,
            _SKIP_TEXT[NameSkip.MATCHED_BY_NAME],
            ha_name=ha_name,
            unifi_name=current,
            unifi_node_id=unifi.node_id,
        )
    return NameRow(
        node=ha,
        action=NameAction.WOULD_RENAME,
        ha_name=ha_name,
        unifi_name=current,
        unifi_node_id=unifi.node_id,
    )


def plan_names(
    results: Iterable[MatchResult],
    unifi_nodes: Sequence[MatterNode],
    clients: Iterable[UnifiThreadClient],
) -> tuple[NameRow, ...]:
    """Return one row per compared device (not the ones the report skipped)."""
    by_client: dict[str, list[MatterNode]] = {}
    for node in unifi_nodes:
        if node.client_id:
            by_client.setdefault(node.client_id, []).append(node)
    by_id = {c.thread_client_id: c for c in clients}
    return tuple(
        _row(r, by_client, by_id)
        for r in sorted(results, key=lambda r: r.node.node_id)
        if r.state is not MatchState.SKIPPED
    )


def pending_renames(
    rows: Iterable[NameRow], node_id: int | None = None
) -> list[NameRow]:
    """Return the rows a run renames: the named device, else every differing one."""
    return [
        r
        for r in rows
        if r.action is NameAction.WOULD_RENAME
        and (node_id is None or r.node.node_id == node_id)
    ]


class NameResult(StrEnum):
    """Outcome of one node, and of one name sync call as a whole."""

    # Dry run: these devices would be renamed. Nothing was sent.
    WOULD_RENAME = "would_rename"
    # Nothing to rename (every row is equal or skipped). Nothing was sent.
    NOTHING_TO_DO = "nothing_to_do"
    # The node list read after the run shows the new name.
    RENAMED = "renamed"
    # The node list read after the run does not show the new name.
    NOT_CHANGED = "not_changed"
    # The node list could not be read after the run, or no longer has the node.
    UNKNOWN = "unknown"
    # The fresh read right before the PUT no longer allowed the rename.
    CHANGED_SINCE_PREVIEW = "changed_since_preview"
    # UniFi refused the PUT (403, 404 or 405). Not retried.
    REFUSED = "refused"
    # The run stopped before this node, after an unexpected answer.
    NOT_ATTEMPTED = "not_attempted"


RESULT_MESSAGES: dict[NameResult, str] = {
    NameResult.WOULD_RENAME: (
        "Dry run: these devices would be renamed in UniFi, replacing the UniFi "
        "name. Nothing was sent. Call again with dry_run false and confirm "
        "true to rename them."
    ),
    NameResult.NOTHING_TO_DO: (
        "No device needs a new name in UniFi. Nothing was sent."
    ),
    NameResult.RENAMED: (
        "UniFi's Matter node list now shows the new names. The old names are "
        "in the log and the events, to put back by hand if needed."
    ),
    NameResult.NOT_CHANGED: (
        "UniFi's Matter node list still shows an old name after the change "
        "was sent, so it is not known that UniFi took it. The run stopped "
        "there and nothing was retried. Check the names in the UniFi Network "
        "app."
    ),
    NameResult.UNKNOWN: (
        "UniFi's Matter node list could not be read after the change was "
        "sent, so the result is unknown. Nothing was retried. Check the "
        "names in the UniFi Network app."
    ),
    NameResult.CHANGED_SINCE_PREVIEW: (
        "A UniFi node changed since the preview and was not renamed. Run the "
        "preview again."
    ),
    NameResult.REFUSED: (
        "UniFi refused the name change. Nothing was changed after that and "
        "nothing was retried."
    ),
    NameResult.NOT_ATTEMPTED: "The run stopped before this node.",
}


def verify_name(
    after: Sequence[MatterNode] | None, node_id: int, new: str
) -> NameResult:
    """Judge the node list read after the PUT. Never assumes success."""
    if after is None:
        return NameResult.UNKNOWN
    matches = [n for n in after if n.node_id == node_id]
    if len(matches) != 1:
        return NameResult.UNKNOWN
    node = matches[0]
    wanted = _norm(new)
    if wanted in {_norm(node.name), _norm(node.display_name)}:
        return NameResult.RENAMED
    return NameResult.NOT_CHANGED


@dataclass(frozen=True, slots=True)
class NameChange:
    """What happened to one node in a real run. Node id is out of repr."""

    row: NameRow
    result: NameResult
    error: str | None = None


def overall(changes: Sequence[NameChange]) -> NameResult:
    """Return RENAMED when every attempted node was, else the first problem."""
    attempted = [c for c in changes if c.result is not NameResult.NOT_ATTEMPTED]
    if not attempted:
        return NameResult.NOTHING_TO_DO
    return next(
        (c.result for c in attempted if c.result is not NameResult.RENAMED),
        NameResult.RENAMED,
    )


@dataclass(frozen=True, slots=True)
class NameSyncReport:
    """What one sync_names call returns. No node ids."""

    result: NameResult
    dry_run: bool
    rows: tuple[NameRow, ...] = ()
    changes: tuple[NameChange, ...] = ()

    def as_dict(self, names: Callable[[Any], str]) -> dict[str, Any]:
        """Return the service response. names turns untrusted text into safe text."""
        return {
            "result": self.result.value,
            "dry_run": self.dry_run,
            "message": RESULT_MESSAGES[self.result],
            "changes": [
                {
                    "device": names(c.row.node.name),
                    "old": names(c.row.unifi_name) if c.row.unifi_name else None,
                    "new": names(c.row.ha_name),
                    "result": c.result.value,
                    "error": c.error,
                }
                for c in self.changes
            ],
            "devices": [
                {
                    "name": names(r.node.name),
                    "unifi_name": names(r.unifi_name) if r.unifi_name else None,
                    "ha_name": names(r.ha_name),
                    "action": r.action.value,
                    "reason": r.reason.value if r.reason else None,
                    "message": r.message,
                }
                for r in self.rows
            ],
        }
