"""Pure matching of HA Matter nodes against UniFi Thread clients.

No Home Assistant imports. Order of evaluation, strongest first:
1. manual mapping from options (HA node id to thread_client_id)
2. stored mapping
3. stable IPv6 address overlap, exclusive over every node and every client,
   and only within a compatible vendor+model bucket
4. normalized name plus vendor alias plus same model, one to one, never
   against address evidence
5. availability, only as a tie-breaker inside a vendor+model bucket
6. vendor+model bucket rule on whatever is left, then the orphan node rule:
   commissioned UniFi nodes without a live Thread client whose device name
   equals the model make the bucket's nodes PRESENT_OFFLINE (enough of them)
   or missing_unconfirmed (fewer), never plainly MISSING
A UniFi client is consumed at most once. A stored mapping that address
evidence contradicts is demoted to AMBIGUOUS; a manual mapping is kept and
only noted. A MISSING node in a bucket where IPv6 pairing consumed clients is
marked unconfirmed unless its own evidence rules UniFi out. IPv6 matches are
derived again every run. Addresses are evidence only and never appear in a
result. Last, a MISSING node (confirmed or not) whose own fabric table still
holds UniFi's fabric becomes STALE_UNIFI_FABRIC: never added, the user
removes the stale fabric by hand. An unreadable fabric table changes nothing.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from . import ipv6
from .const import PENDING_WINDOW
from .models import (
    FabricEvidence,
    HaMatterNode,
    Ipv6Evidence,
    MatchOutcome,
    MatchResult,
    MatchState,
    MatchStrength,
    SkipReason,
)
from .unifi.api import MatterNode, UnifiThreadClient
from .unifi.endpoints import NODE_STATUS_COMMISSIONED

VENDOR_ALIASES: Mapping[str, str] = {
    "ikea of sweden": "ikea",
}

_OFFLINE_STATUSES = frozenset({"offline", "disconnected"})

# Same texts as the present_offline and orphan_surplus exception strings.
PRESENT_OFFLINE_MESSAGE = (
    "UniFi lists a commissioned node for this model that has no live Thread "
    "client; not added"
)
ORPHAN_SURPLUS_MESSAGE = (
    "UniFi already lists {count} commissioned node(s) of this model without "
    "a live Thread client. Check which device is the missing one; not added "
    "automatically"
)
STORED_CONTRADICTED = "stored mapping contradicts address evidence"
MANUAL_CONTRADICTED = "manual mapping contradicts address evidence"
# Same text as the missing_unconfirmed exception string in strings.json.
MISSING_UNCONFIRMED_MESSAGE = (
    "Missing in UniFi is not confirmed: other devices of this model were "
    "matched by IPv6 address, and this device has no own address evidence "
    "that rules UniFi out. It is never added automatically. Check the UniFi "
    "UI, then map it manually or share it by hand."
)
# Same text as the stale_unifi_fabric exception string in strings.json.
STALE_UNIFI_FABRIC_MESSAGE = (
    "This device still holds UniFi's fabric although UniFi does not list it. "
    "Remove the stale Ubiquiti fabric in Home Assistant (device menu, Manage "
    "fabrics), then run the report again."
)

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


def _bucket_compatible(node: HaMatterNode, client: UnifiThreadClient) -> bool:
    """Return True for the same bucket, or a client without a model."""
    if not normalize(client.model):
        return True
    return bucket_key(node.vendor, node.model) == bucket_key(
        client.vendor, client.model
    )


@dataclass(frozen=True, slots=True)
class _Evidence:
    """IPv6 overlap over every node and every client, skipped or consumed."""

    node_addrs: Mapping[int, frozenset[str]]
    client_addrs: Mapping[str, frozenset[str]]
    node_clients: Mapping[int, frozenset[str]]
    client_nodes: Mapping[str, frozenset[int]]
    pair_of_node: Mapping[int, str]
    pair_of_client: Mapping[str, int]

    @classmethod
    def build(
        cls, nodes: list[HaMatterNode], clients: list[UnifiThreadClient]
    ) -> _Evidence:
        node_addrs = {
            n.node_id: addrs
            for n in nodes
            if (addrs := ipv6.stable_set(n.ipv6_addresses))
        }
        client_addrs = {
            c.thread_client_id: addrs
            for c in clients
            if (addrs := ipv6.stable_set(c.ipv6_addresses))
        }
        node_clients: dict[int, set[str]] = defaultdict(set)
        client_nodes: dict[str, set[int]] = defaultdict(set)
        for node_id, naddrs in node_addrs.items():
            for cid, caddrs in client_addrs.items():
                if naddrs & caddrs:
                    node_clients[node_id].add(cid)
                    client_nodes[cid].add(node_id)
        nodes_by_id = {n.node_id: n for n in nodes}
        clients_by_id = {c.thread_client_id: c for c in clients}
        pair_of_node: dict[int, str] = {}
        pair_of_client: dict[str, int] = {}
        for node_id, cids in node_clients.items():
            # Exactly one client in total, and that client exactly one node.
            if len(cids) != 1:
                continue
            (cid,) = cids
            if client_nodes[cid] != {node_id}:
                continue
            if not _bucket_compatible(nodes_by_id[node_id], clients_by_id[cid]):
                continue
            pair_of_node[node_id] = cid
            pair_of_client[cid] = node_id
        return cls(
            node_addrs,
            client_addrs,
            {k: frozenset(v) for k, v in node_clients.items()},
            {k: frozenset(v) for k, v in client_nodes.items()},
            pair_of_node,
            pair_of_client,
        )

    def contradicts(self, node_id: int, cid: str) -> bool:
        """Return True when evidence pairs the node or the client elsewhere."""
        other_node = self.pair_of_client.get(cid)
        other_client = self.pair_of_node.get(node_id)
        return (other_node is not None and other_node != node_id) or (
            other_client is not None and other_client != cid
        )

    def blocks_name_pair(self, node_id: int, cid: str) -> bool:
        """Return True when evidence speaks against pairing these two by name."""
        node_over = self.node_clients.get(node_id, frozenset())
        client_over = self.client_nodes.get(cid, frozenset())
        if (
            node_id in self.node_addrs
            and cid in self.client_addrs
            and cid not in node_over
        ):
            # Both have evidence and it does not overlap.
            return True
        return bool(node_over - {cid}) or bool(client_over - {node_id})

    def rules_out_unifi(self, node_id: int) -> bool:
        """Return True when the node has own evidence that overlaps no client."""
        return node_id in self.node_addrs and not self.node_clients.get(node_id)


def orphan_models(
    unifi_nodes: Iterable[MatterNode], clients: Iterable[UnifiThreadClient]
) -> dict[str, int]:
    """Count commissioned UniFi nodes without a live client, per model name.

    A node is an orphan when it is COMMISSIONED and its client_id is missing
    or not in the active Thread client list (compared as strings). Nodes
    without a device name are ignored. FAILED and in progress nodes are not
    presence.
    """
    live = {str(c.thread_client_id) for c in clients}
    counts: dict[str, int] = defaultdict(int)
    for unifi_node in unifi_nodes:
        if unifi_node.status != NODE_STATUS_COMMISSIONED:
            continue
        model = normalize(unifi_node.device_name)
        if not model:
            continue
        if unifi_node.client_id is not None and str(unifi_node.client_id) in live:
            continue
        counts[model] += 1
    return dict(counts)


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
    unifi_nodes: Iterable[MatterNode] = (),
) -> MatchOutcome:
    """Classify every HA node.

    `unifi_nodes` is the UniFi Matter node list, or empty when it could not
    be read (then the orphan rule has no effect).
    """
    all_nodes = sorted(nodes, key=lambda n: n.node_id)
    all_clients = sorted(clients, key=lambda c: c.thread_client_id)
    orphans_left = orphan_models(unifi_nodes, all_clients)
    orphan_total = sum(orphans_left.values())
    by_id = {c.thread_client_id: c for c in all_clients}
    consumed: set[str] = set()
    ipv6_paired: set[str] = set()
    results: dict[int, MatchResult] = {}
    evidence = _Evidence.build(all_nodes, all_clients)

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
            # An explicit user decision: never demoted, only noted.
            consumed.add(cid)
            done(
                MatchResult(
                    node,
                    MatchState.MATCHED,
                    strength=MatchStrength.MANUAL,
                    thread_client_id=cid,
                    message=MANUAL_CONTRADICTED
                    if evidence.contradicts(node.node_id, cid)
                    else "",
                )
            )

    # 2. Stored mappings (silently ignored when stale or already consumed).
    # One that address evidence contradicts is demoted, never trusted.
    for node in eligible:
        if node.node_id in results:
            continue
        cid = config.stored_mappings.get(node.key)
        if cid and cid in by_id and cid not in consumed:
            if evidence.contradicts(node.node_id, cid):
                done(
                    MatchResult(
                        node,
                        MatchState.AMBIGUOUS,
                        strength=MatchStrength.STORED,
                        message=STORED_CONTRADICTED,
                    )
                )
                continue
            consumed.add(cid)
            done(
                MatchResult(
                    node,
                    MatchState.MATCHED,
                    strength=MatchStrength.STORED,
                    thread_client_id=cid,
                )
            )

    # 3. Stable IPv6 overlap: the exclusive, bucket compatible pairs.
    for node in eligible:
        if node.node_id in results:
            continue
        cid = evidence.pair_of_node.get(node.node_id)
        if cid is None or cid in consumed:
            continue
        consumed.add(cid)
        ipv6_paired.add(cid)
        done(
            MatchResult(
                node,
                MatchState.MATCHED,
                strength=MatchStrength.IPV6,
                thread_client_id=cid,
            )
        )

    # 4. Name plus vendor alias plus model, strictly one to one.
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
        if evidence.blocks_name_pair(node.node_id, client.thread_client_id):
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

    # 5. Availability tie-breaker and 6. bucket rule.
    ha_buckets: dict[BucketKey, list[HaMatterNode]] = defaultdict(list)
    for node in remaining:
        ha_buckets[bucket_key(node.vendor, node.model)].append(node)
    unifi_buckets: dict[BucketKey, int] = defaultdict(int)
    bucket_clients: dict[BucketKey, list[str]] = defaultdict(list)
    for client in all_clients:
        ckey = bucket_key(client.vendor, client.model)
        bucket_clients[ckey].append(client.thread_client_id)
        if client.thread_client_id not in consumed:
            unifi_buckets[ckey] += 1

    for bkey, group in sorted(ha_buckets.items()):
        # An unavailable node cannot be commissioned, so it is never reported as
        # missing or ambiguous, even when it is the only node of its model.
        for node in [n for n in group if not n.available]:
            done(MatchResult(node, MatchState.SKIPPED, reason=SkipReason.UNAVAILABLE))
        group = [n for n in group if n.available]
        if not group:
            continue
        # Orphan rule: UniFi nodes of this model without a live client. The
        # model is compared, never the user given name.
        orphan_count = orphans_left.get(bkey[1], 0)
        if orphan_count:
            orphans_left[bkey[1]] = max(0, orphan_count - len(group))
        if orphan_count >= len(group):
            for node in group:
                done(
                    MatchResult(
                        node,
                        MatchState.PRESENT_OFFLINE,
                        message=PRESENT_OFFLINE_MESSAGE,
                    )
                )
            continue
        unifi_count = unifi_buckets.get(bkey, 0)
        ha_count = len(group)
        if unifi_count == 0:
            cids = bucket_clients.get(bkey, [])
            ipv6_used = any(cid in ipv6_paired for cid in cids)
            all_by_evidence = all(cid in ipv6_paired for cid in cids)
            for node in group:
                confirmed = not ipv6_used or (
                    all_by_evidence and evidence.rules_out_unifi(node.node_id)
                )
                if orphan_count:
                    # Fewer orphans than nodes: some device here is known to
                    # UniFi, but which one cannot be told.
                    done(
                        MatchResult(
                            node,
                            MatchState.MISSING,
                            message=ORPHAN_SURPLUS_MESSAGE.format(count=orphan_count),
                            unconfirmed=True,
                        )
                    )
                elif confirmed:
                    done(MatchResult(node, MatchState.MISSING))
                else:
                    done(
                        MatchResult(
                            node,
                            MatchState.MISSING,
                            message=MISSING_UNCONFIRMED_MESSAGE,
                            unconfirmed=True,
                        )
                    )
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
    ordered = tuple(_stale_fabric_rule(results[n.node_id]) for n in all_nodes)
    counts = Ipv6Evidence(
        nodes=len(evidence.node_addrs),
        nodes_total=len(all_nodes),
        clients=len(evidence.client_addrs),
        clients_total=len(all_clients),
    )
    return MatchOutcome(
        results=ordered,
        only_in_unifi=only_in_unifi,
        ipv6_evidence=counts,
        orphan_nodes=orphan_total,
        fabric_evidence=FabricEvidence(
            readable=sum(1 for n in all_nodes if n.unifi_fabric is not None),
            nodes_total=len(all_nodes),
            unifi_present=sum(1 for n in all_nodes if n.unifi_fabric is True),
            stale=sum(1 for r in ordered if r.state is MatchState.STALE_UNIFI_FABRIC),
        ),
    )


def _stale_fabric_rule(result: MatchResult) -> MatchResult:
    """Turn a MISSING result into STALE_UNIFI_FABRIC when UniFi's fabric is there.

    Covers missing_unconfirmed too. An unreadable fabric table (None) keeps
    the result exactly as it is; every other state is never touched.
    """
    if result.state is not MatchState.MISSING or result.node.unifi_fabric is not True:
        return result
    return MatchResult(
        result.node,
        MatchState.STALE_UNIFI_FABRIC,
        strength=result.strength,
        message=STALE_UNIFI_FABRIC_MESSAGE,
    )
