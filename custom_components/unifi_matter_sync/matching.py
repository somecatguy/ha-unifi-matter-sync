"""Pure matching of HA Matter nodes against UniFi Thread clients.

No Home Assistant imports. Order of evaluation, strongest first:
1. manual mapping from options (HA node id to thread_client_id)
2. stored mapping
3. normalized name plus vendor alias plus same model, one to one
4. availability, only as a tie-breaker inside a vendor+model bucket
5. vendor+model bucket rule on whatever is left
A UniFi client is consumed at most once.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from .const import PENDING_WINDOW
from .models import (
    HaMatterNode,
    MatchOutcome,
    MatchResult,
    MatchState,
    MatchStrength,
    SkipReason,
)
from .unifi.api import UnifiThreadClient

VENDOR_ALIASES: Mapping[str, str] = {
    "ikea of sweden": "ikea",
}

_OFFLINE_STATUSES = frozenset({"offline", "disconnected"})

type BucketKey = tuple[str, str]
type NameKey = tuple[str, str, str]


def normalize(value: str | None) -> str:
    """Casefold and collapse whitespace."""
    return " ".join((value or "").casefold().split())


def canonical_vendor(vendor: str | None) -> str:
    """Return the canonical vendor name using the alias table."""
    norm = normalize(vendor)
    return VENDOR_ALIASES.get(norm, norm)


def bucket_key(vendor: str | None, model: str | None) -> BucketKey:
    """Return the vendor+model bucket key."""
    return canonical_vendor(vendor), normalize(model)


def _name_key(name: str, vendor: str, model: str) -> NameKey:
    return normalize(name), *bucket_key(vendor, model)


def _is_online(client: UnifiThreadClient) -> bool:
    return client.status is None or normalize(client.status) not in _OFFLINE_STATUSES


@dataclass(frozen=True, slots=True)
class MatchConfig:
    """Inputs that come from options, storage and the caller."""

    manual_mappings: Mapping[str, str] = field(default_factory=dict)
    stored_mappings: Mapping[str, str] = field(default_factory=dict)
    ignored: frozenset[str] = frozenset()
    targeted_node_id: int | None = None
    now: datetime | None = None
    targeted_node_ids: frozenset[int] = frozenset()

    def is_targeted(self, node_id: int) -> bool:
        """Return True when the caller explicitly targeted this node."""
        return node_id == self.targeted_node_id or node_id in self.targeted_node_ids


def _pre_skip(node: HaMatterNode, config: MatchConfig) -> SkipReason | None:
    if node.key in config.ignored:
        return SkipReason.IGNORED
    if node.is_test_node:
        return SkipReason.TEST_NODE
    if node.is_bridge:
        return SkipReason.BRIDGE
    if not node.is_thread:
        return SkipReason.NOT_THREAD
    if (
        config.now is not None
        and node.added_at is not None
        and config.now - node.added_at < PENDING_WINDOW
    ):
        return SkipReason.PENDING
    return None


def match_nodes(
    nodes: Iterable[HaMatterNode],
    clients: Iterable[UnifiThreadClient],
    config: MatchConfig,
) -> MatchOutcome:
    """Classify every HA node as MATCHED, MISSING, AMBIGUOUS or SKIPPED."""
    all_nodes = sorted(nodes, key=lambda n: n.node_id)
    all_clients = sorted(clients, key=lambda c: c.thread_client_id)
    by_id = {c.thread_client_id: c for c in all_clients}
    consumed: set[str] = set()
    results: dict[int, MatchResult] = {}

    def done(result: MatchResult) -> None:
        results[result.node.node_id] = result

    eligible: list[HaMatterNode] = []
    for node in all_nodes:
        if (reason := _pre_skip(node, config)) is not None:
            done(MatchResult(node, MatchState.SKIPPED, reason=reason))
        else:
            eligible.append(node)

    # 1. Manual mappings.
    for node in eligible:
        cid = config.manual_mappings.get(node.key)
        if not cid:
            continue
        if cid not in by_id:
            done(
                MatchResult(
                    node,
                    MatchState.MISSING,
                    strength=MatchStrength.MANUAL,
                    message="mapped client not present in UniFi",
                )
            )
        elif cid in consumed:
            done(
                MatchResult(
                    node,
                    MatchState.AMBIGUOUS,
                    strength=MatchStrength.MANUAL,
                    message="mapped client already used by another node",
                )
            )
        else:
            consumed.add(cid)
            done(
                MatchResult(
                    node,
                    MatchState.MATCHED,
                    strength=MatchStrength.MANUAL,
                    thread_client_id=cid,
                )
            )

    # 2. Stored mappings (silently ignored when stale or already consumed).
    for node in eligible:
        if node.node_id in results:
            continue
        cid = config.stored_mappings.get(node.key)
        if cid and cid in by_id and cid not in consumed:
            consumed.add(cid)
            done(
                MatchResult(
                    node,
                    MatchState.MATCHED,
                    strength=MatchStrength.STORED,
                    thread_client_id=cid,
                )
            )

    # 3. Name plus vendor alias plus model, strictly one to one.
    remaining = [n for n in eligible if n.node_id not in results]
    available_buckets = {
        bucket_key(n.vendor, n.model) for n in remaining if n.available
    }
    ha_by_name: dict[NameKey, list[HaMatterNode]] = defaultdict(list)
    for node in remaining:
        ha_by_name[_name_key(node.name, node.vendor, node.model)].append(node)
    unifi_by_name: dict[NameKey, list[UnifiThreadClient]] = defaultdict(list)
    for client in all_clients:
        if client.thread_client_id not in consumed:
            unifi_by_name[_name_key(client.name, client.vendor, client.model)].append(
                client
            )
    for key, ha_group in ha_by_name.items():
        unifi_group = unifi_by_name.get(key, [])
        if len(ha_group) != 1 or len(unifi_group) != 1:
            continue
        node, client = ha_group[0], unifi_group[0]
        if not node.available and _is_online(client) and key[1:] in available_buckets:
            # Availability tie-breaker: never pair an unavailable node with an
            # online client while an available node in the bucket exists.
            continue
        consumed.add(client.thread_client_id)
        done(
            MatchResult(
                node,
                MatchState.MATCHED,
                strength=MatchStrength.NAME,
                thread_client_id=client.thread_client_id,
            )
        )

    # Sleepy nodes leave bulk reporting here unless explicitly targeted.
    remaining = []
    for node in eligible:
        if node.node_id in results:
            continue
        if node.is_sleepy and not config.is_targeted(node.node_id):
            done(
                MatchResult(
                    node,
                    MatchState.SKIPPED,
                    reason=SkipReason.SLEEPY,
                    message="use manual share",
                )
            )
        else:
            remaining.append(node)

    # 4. Availability tie-breaker and 5. bucket rule.
    ha_buckets: dict[BucketKey, list[HaMatterNode]] = defaultdict(list)
    for node in remaining:
        ha_buckets[bucket_key(node.vendor, node.model)].append(node)
    unifi_buckets: dict[BucketKey, int] = defaultdict(int)
    for client in all_clients:
        if client.thread_client_id not in consumed:
            unifi_buckets[bucket_key(client.vendor, client.model)] += 1

    for bkey, group in ha_buckets.items():
        # An unavailable node cannot be commissioned, so it is never reported as
        # missing or ambiguous, even when it is the only node of its model.
        for node in [n for n in group if not n.available]:
            done(MatchResult(node, MatchState.SKIPPED, reason=SkipReason.UNAVAILABLE))
        group = [n for n in group if n.available]
        if not group:
            continue
        unifi_count = unifi_buckets.get(bkey, 0)
        ha_count = len(group)
        if unifi_count == 0:
            for node in group:
                done(MatchResult(node, MatchState.MISSING))
        elif unifi_count >= ha_count:
            for node in group:
                done(
                    MatchResult(
                        node,
                        MatchState.AMBIGUOUS,
                        message=(
                            f"{unifi_count} possible match(es) in UniFi; "
                            "map manually in options"
                        ),
                    )
                )
        else:
            for node in group:
                done(
                    MatchResult(
                        node,
                        MatchState.AMBIGUOUS,
                        message=(
                            f"{unifi_count} of {ha_count} present; "
                            "map manually in options"
                        ),
                    )
                )

    ha_bucket_keys = {bucket_key(n.vendor, n.model) for n in all_nodes}
    only_in_unifi = tuple(
        c
        for c in all_clients
        if c.thread_client_id not in consumed
        and bucket_key(c.vendor, c.model) not in ha_bucket_keys
    )
    ordered = tuple(results[n.node_id] for n in all_nodes)
    return MatchOutcome(results=ordered, only_in_unifi=only_in_unifi)
