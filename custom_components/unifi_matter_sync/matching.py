"""Pure matching of HA Matter nodes against UniFi Thread clients.

No Home Assistant imports. Order of evaluation, strongest first:
1. manual mapping from options (HA node id to thread_client_id)
2. stored mapping, unless address evidence contradicts it: then it is
   reported for removal and the node's own exclusive IPv6 pair is used, or the
   node is AMBIGUOUS for this run
3. stable IPv6 address overlap, exclusive over every node and every client,
   and only within a compatible vendor+model bucket
4. normalized name plus vendor alias plus same model, one to one, never
   against address evidence
5. availability, only as a tie-breaker inside a vendor+model bucket
6. a node that still shares a stable IPv6 address with any UniFi client
   (other bucket, or not exclusive) is AMBIGUOUS: an evidence conflict, never
   MISSING and never added
7. vendor+model bucket rule on whatever is left, then the orphan node rule:
   commissioned UniFi nodes without a live Thread client whose device name
   equals the model, less the live clients of that model that no node record
   references, make the bucket's nodes PRESENT_OFFLINE (enough of them) or
   missing_unconfirmed (fewer), never plainly MISSING. A node whose own fabric
   table is readable without UniFi's fabric is never PRESENT_OFFLINE, and a
   node record whose client_id is a known non Thread client is no orphan.
A UniFi client is consumed at most once. A manual mapping is never demoted,
only noted. A MISSING node in a bucket where IPv6 pairing, a stored mapping
or a name match consumed clients is marked unconfirmed unless its own
evidence rules those clients out. IPv6 matches are derived again every run.
Addresses are evidence only and never appear in a result.

Last, a MISSING node whose own fabric table still holds UniFi's fabric is
never added. It becomes STALE_UNIFI_FABRIC only when the absence from UniFi is
reliable: the node list was read in this run, every node record that is not
FAILED or REMOVED belongs to a matched client, the run has no unresolved
conflict, the node is confirmed missing and no unmatched client could be it.
Otherwise it is missing_unconfirmed with a message that never tells the user to
remove a fabric before checking UniFi. An unreadable fabric table changes
nothing.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime

from . import ipv6
from .const import FABRIC_CACHE_TTL, PENDING_WINDOW
from .models import (
    FabricEvidence,
    HaMatterNode,
    Ipv6Evidence,
    MatchOutcome,
    MatchResult,
    MatchState,
    MatchStrength,
    NodeClientIds,
    SkipReason,
)
from .unifi.api import MatterNode, UnifiThreadClient
from .unifi.endpoints import NODE_STATUS_COMMISSIONED, NODE_STATUSES_ENDED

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
STORED_CONTRADICTED = (
    "stored mapping contradicts address evidence; it was removed, run the report again"
)
MANUAL_CONTRADICTED = "manual mapping contradicts address evidence"
# Same text as the evidence_conflict exception string in strings.json.
EVIDENCE_CONFLICT_MESSAGE = (
    "This device shares an IPv6 address with a UniFi client that cannot be "
    "paired with it (other vendor or model text, or more than one match), so "
    "UniFi probably has it. It is never added automatically. Check the UniFi "
    "UI, then map it manually in the options."
)
# Same text as the missing_unconfirmed_name exception string in strings.json.
NAME_UNCONFIRMED_MESSAGE = (
    "Missing in UniFi is not confirmed: another device of this model was "
    "matched by name or by a learned mapping, and names can be swapped. It is "
    "never added automatically. Check the UniFi UI, then map it manually or "
    "share it by hand."
)
# Same text as the unifi_fabric_unconfirmed exception string in strings.json.
UNIFI_FABRIC_UNCONFIRMED_MESSAGE = (
    "This device holds UniFi's fabric, and UniFi's lists do not prove that "
    "UniFi lost it. It is never added automatically. Check the UniFi Matter "
    "device list first; remove the Ubiquiti fabric only if UniFi does not "
    "list this device."
)
# A sleepy device left unmatched is skipped from bulk reports; the guide
# (issue 9) checks it and explains the manual add.
SLEEPY_MESSAGE = (
    "use manual share, guide available: unifi_matter_sync.guide_sleepy_device"
)
# Same text as the missing_unconfirmed exception string in strings.json.
MISSING_UNCONFIRMED_MESSAGE = (
    "Missing in UniFi is not confirmed: other devices of this model were "
    "matched by IPv6 address, and this device has no own address evidence "
    "that rules UniFi out. It is never added automatically. Check the UniFi "
    "UI, then map it manually or share it by hand."
)
# Same text as the stale_unifi_fabric exception string in strings.json.
STALE_UNIFI_FABRIC_MESSAGE = (
    "This device still holds UniFi's fabric although UniFi lists neither a "
    "Thread client nor a Matter node for it. First check the UniFi Matter "
    "device list. Only if the device is not there, remove the stale Ubiquiti "
    "fabric in Home Assistant (device menu, Manage fabrics), then run the "
    "report again."
)
# Appended to the two messages above when the fabric verdict came from the
# in memory cache (issue 75). A manual report reads such devices again.
FABRIC_CACHED_NOTE = (
    "This fabric reading came from the cache and can be up to "
    f"{int(FABRIC_CACHE_TTL.total_seconds() // 60)} minutes old; run the report "
    "by hand (button or sync service) to read it again."
)


def _fabric_message(message: str, node: HaMatterNode) -> str:
    """Return message, with the cache note when the verdict was cached."""
    return f"{message} {FABRIC_CACHED_NOTE}" if node.fabric_cached else message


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

    def separates(self, node_id: int, cid: str) -> bool:
        """Return True when both have evidence and it does not overlap."""
        return (
            node_id in self.node_addrs
            and cid in self.client_addrs
            and cid not in self.node_clients.get(node_id, frozenset())
        )


def orphan_models(
    unifi_nodes: Iterable[MatterNode],
    clients: Iterable[UnifiThreadClient],
    client_models: Mapping[str, str] | None = None,
    non_thread_ids: frozenset[str] = frozenset(),
) -> dict[str, int]:
    """Count commissioned UniFi nodes without a live client, per model name.

    A node is an orphan when it is COMMISSIONED and its client_id is not in
    the active Thread client list (compared as strings). A client_id that is a
    known non Thread client (Matter over Wi-Fi or Ethernet) is no orphan. A
    node without a client_id may belong to any live client, so those are
    counted only beyond the live clients of the same model that no node
    record references (the model of a client is its own model text or the
    model of the HA node it matched, from `client_models`). Nodes without a
    device name are ignored. Ended (FAILED, REMOVED) and in progress nodes are
    not presence.
    """
    clients = list(clients)
    live = {str(c.thread_client_id) for c in clients}
    commissioned = [
        n
        for n in unifi_nodes
        if n.status == NODE_STATUS_COMMISSIONED and normalize(n.device_name)
    ]
    referenced = {str(n.client_id) for n in commissioned if n.client_id is not None}
    models = client_models or {}
    unreferenced: dict[str, int] = defaultdict(int)
    for c in clients:
        cid = str(c.thread_client_id)
        if cid in referenced:
            continue
        for model in {normalize(c.model), models.get(cid, "")} - {""}:
            unreferenced[model] += 1
    definite: dict[str, int] = defaultdict(int)
    unknown: dict[str, int] = defaultdict(int)
    for unifi_node in commissioned:
        model = normalize(unifi_node.device_name)
        if unifi_node.client_id is None:
            unknown[model] += 1
            continue
        cid = str(unifi_node.client_id)
        if cid in live or cid in non_thread_ids:
            continue
        definite[model] += 1
    counts = {
        model: definite.get(model, 0)
        + max(0, unknown.get(model, 0) - unreferenced.get(model, 0))
        for model in definite.keys() | unknown.keys()
    }
    return {model: count for model, count in counts.items() if count}


def _related(
    vendor_a: str | None, model_a: str | None, vendor_b: str | None, model_b: str | None
) -> bool:
    """Return True when two vendor and model texts could name one device.

    Deliberately loose (an empty model, or one text containing the other,
    for the model or the vendor): used only to refuse destructive advice.
    """
    va, ma = bucket_key(vendor_a, model_a)
    vb, mb = bucket_key(vendor_b, model_b)
    if not ma or not mb or ma in mb or mb in ma:
        return True
    return bool(va and vb and (va in vb or vb in va))


def _could_be(node: HaMatterNode, client: UnifiThreadClient) -> bool:
    """Return True when a client's vendor or model text could be this node."""
    return _related(node.vendor, node.model, client.vendor, client.model)


@dataclass(frozen=True, slots=True)
class MatchConfig:
    """Inputs that come from options, storage and the caller."""

    manual_mappings: Mapping[str, str] = field(default_factory=dict)
    stored_mappings: Mapping[str, str] = field(default_factory=dict)
    ignored: frozenset[str] = frozenset()
    targeted_node_id: int | None = None
    now: datetime | None = None
    targeted_node_ids: frozenset[int] = frozenset()
    # HA node keys with a permanent add record: their stored mapping came
    # from UniFi's own answer to an add, not from a name match.
    added_keys: frozenset[str] = frozenset()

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
    unifi_nodes: Iterable[MatterNode] | None = None,
    non_thread_client_ids: Iterable[str] = (),
) -> MatchOutcome:
    """Classify every HA node.

    `unifi_nodes` is the UniFi Matter node list read in this run, or None when
    it could not be read: then the orphan rule has no effect and no node is
    ever STALE_UNIFI_FABRIC. `non_thread_client_ids` are the ids of active
    clients that are not Thread clients (Matter over Wi-Fi or Ethernet).
    """
    all_nodes = sorted(nodes, key=lambda n: n.node_id)
    all_clients = sorted(clients, key=lambda c: c.thread_client_id)
    node_list = list(unifi_nodes) if unifi_nodes is not None else None
    non_thread = frozenset(str(cid) for cid in non_thread_client_ids)
    by_id = {c.thread_client_id: c for c in all_clients}
    consumed: set[str] = set()
    ipv6_paired: set[str] = set()
    # Clients consumed by a match that may be the wrong device: a name match
    # or a stored mapping that no add record backs.
    weakly_consumed: set[str] = set()
    contradicted: set[str] = set()
    results: dict[int, MatchResult] = {}
    evidence = _Evidence.build(all_nodes, all_clients)

    def done(result: MatchResult) -> None:
        if result.state is MatchState.MISSING and result.node.node_id in (
            evidence.node_addrs
        ):
            result = replace(result, own_evidence=True)
        results[result.node.node_id] = result
        if result.state is MatchState.MATCHED and result.thread_client_id:
            consumed.add(result.thread_client_id)
            if result.strength is MatchStrength.NAME or (
                result.strength is MatchStrength.STORED
                and result.node.key not in config.added_keys
            ):
                weakly_consumed.add(result.thread_client_id)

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
    # One that address evidence contradicts is never trusted and is reported
    # for removal. The node's own exclusive IPv6 pair (step 3) replaces it;
    # without one the node is AMBIGUOUS for this run.
    for node in eligible:
        if node.node_id in results:
            continue
        cid = config.stored_mappings.get(node.key)
        if cid and cid in by_id and cid not in consumed:
            if evidence.contradicts(node.node_id, cid):
                contradicted.add(node.key)
                own = evidence.pair_of_node.get(node.node_id)
                if own is not None and own not in consumed:
                    continue
                done(
                    MatchResult(
                        node,
                        MatchState.AMBIGUOUS,
                        strength=MatchStrength.STORED,
                        message=STORED_CONTRADICTED,
                    )
                )
                continue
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
                    message=SLEEPY_MESSAGE,
                )
            )
        else:
            remaining.append(node)

    # Orphans, now that it is known which client matched which model.
    client_models = {
        r.thread_client_id: normalize(r.node.model)
        for r in results.values()
        if r.state is MatchState.MATCHED and r.thread_client_id
    }
    orphans_left = (
        orphan_models(node_list, all_clients, client_models, non_thread)
        if node_list is not None
        else {}
    )
    orphan_total = sum(orphans_left.values())

    # 5. Availability tie-breaker, 6. evidence conflicts and 7. bucket rule.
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
        # 6. Address evidence says UniFi lists this device, but it could not
        # be paired (other bucket, or not exclusive): never MISSING.
        for node in [n for n in group if evidence.node_clients.get(n.node_id)]:
            done(
                MatchResult(
                    node, MatchState.AMBIGUOUS, message=EVIDENCE_CONFLICT_MESSAGE
                )
            )
        group = [n for n in group if not evidence.node_clients.get(n.node_id)]
        if not group:
            continue
        # Orphan rule: UniFi nodes of this model without a live client. The
        # model is compared, never the user given name. A node whose fabric
        # table is readable without UniFi's fabric cannot be one of them.
        orphan_count = orphans_left.get(bkey[1], 0)
        pool = [n for n in group if n.unifi_fabric is not False]
        if orphan_count:
            orphans_left[bkey[1]] = max(0, orphan_count - len(pool))
        if pool and orphan_count >= len(pool):
            for node in pool:
                done(
                    MatchResult(
                        node,
                        MatchState.PRESENT_OFFLINE,
                        message=PRESENT_OFFLINE_MESSAGE,
                    )
                )
            # Only orphans the fabric holders do not explain stay in play.
            orphan_count -= len(pool)
            group = [n for n in group if n.unifi_fabric is False]
            if not group:
                continue
        unifi_count = unifi_buckets.get(bkey, 0)
        ha_count = len(group)
        if unifi_count == 0:
            cids = bucket_clients.get(bkey, [])
            ipv6_used = any(cid in ipv6_paired for cid in cids)
            all_by_evidence = all(cid in ipv6_paired for cid in cids)
            # Clients paired by a stored mapping or a name may be the wrong
            # device; only own non overlapping evidence rules them out.
            weak = [cid for cid in cids if cid in weakly_consumed]
            for node in group:
                confirmed_ipv6 = not ipv6_used or (
                    all_by_evidence and evidence.rules_out_unifi(node.node_id)
                )
                confirmed_weak = all(
                    evidence.separates(node.node_id, cid) for cid in weak
                )
                if orphan_count:
                    # Orphans of this model: some device here may be known to
                    # UniFi, but which one cannot be told.
                    done(
                        MatchResult(
                            node,
                            MatchState.MISSING,
                            message=ORPHAN_SURPLUS_MESSAGE.format(count=orphan_count),
                            unconfirmed=True,
                        )
                    )
                elif not confirmed_ipv6:
                    done(
                        MatchResult(
                            node,
                            MatchState.MISSING,
                            message=MISSING_UNCONFIRMED_MESSAGE,
                            unconfirmed=True,
                        )
                    )
                elif not confirmed_weak:
                    done(
                        MatchResult(
                            node,
                            MatchState.MISSING,
                            message=NAME_UNCONFIRMED_MESSAGE,
                            unconfirmed=True,
                        )
                    )
                else:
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
    absence = _AbsenceEvidence.build(
        node_list,
        results.values(),
        consumed,
        non_thread,
        [c for c in all_clients if c.thread_client_id not in consumed],
        evidence,
    )
    ordered = tuple(_stale_fabric_rule(results[n.node_id], absence) for n in all_nodes)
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
        contradicted_mappings=frozenset(contradicted),
        node_client_ids=_node_client_id_counts(node_list, all_clients, non_thread),
    )


def _node_client_id_counts(
    node_list: list[MatterNode] | None,
    clients: list[UnifiThreadClient],
    non_thread: frozenset[str],
) -> NodeClientIds | None:
    """Count node records whose client_id is found in the active client list."""
    if node_list is None:
        return None
    active = {str(c.thread_client_id) for c in clients} | non_thread
    with_id = [n for n in node_list if n.client_id is not None]
    return NodeClientIds(
        found=sum(1 for n in with_id if str(n.client_id) in active),
        with_client_id=len(with_id),
        total=len(node_list),
    )


@dataclass(frozen=True, slots=True)
class _AbsenceEvidence:
    """Whether the run as a whole can prove that UniFi lost a device."""

    node_list_read: bool
    # Nodes with an unresolved conflict: AMBIGUOUS, or a manual mapping that
    # address evidence contradicts.
    conflicts: tuple[HaMatterNode, ...]
    unaccounted_thread: bool
    unaccounted_other: bool
    unmatched: tuple[UnifiThreadClient, ...]
    evidence: _Evidence

    @classmethod
    def build(
        cls,
        node_list: list[MatterNode] | None,
        results: Iterable[MatchResult],
        consumed: set[str],
        non_thread: frozenset[str],
        unmatched: list[UnifiThreadClient],
        evidence: _Evidence,
    ) -> _AbsenceEvidence:
        conflicts = tuple(
            r.node
            for r in results
            if r.state is MatchState.AMBIGUOUS or r.message == MANUAL_CONTRADICTED
        )
        thread = other = False
        matched = {str(cid) for cid in consumed}
        for unifi_node in node_list or ():
            if unifi_node.status in NODE_STATUSES_ENDED:
                continue
            cid = unifi_node.client_id
            if cid is not None and str(cid) in matched:
                continue
            if cid is not None and str(cid) in non_thread:
                other = True
            else:
                thread = True
        return cls(
            node_list is not None,
            conflicts,
            thread,
            other,
            tuple(unmatched),
            evidence,
        )

    def reliable(self, result: MatchResult) -> bool:
        """Return True when UniFi provably does not have this node."""
        node = result.node
        return (
            self.node_list_read
            and not any(
                _related(node.vendor, node.model, other.vendor, other.model)
                for other in self.conflicts
            )
            and not result.unconfirmed
            and not self.unaccounted_thread
            and not (self.unaccounted_other and not node.thread_confirmed)
            and not self.evidence.node_clients.get(node.node_id)
            and not any(_could_be(node, c) for c in self.unmatched)
        )


def _stale_fabric_rule(result: MatchResult, absence: _AbsenceEvidence) -> MatchResult:
    """Handle a MISSING result whose device still holds UniFi's fabric.

    STALE_UNIFI_FABRIC only when the absence from UniFi is reliable, else
    missing_unconfirmed with a message that sends the user to UniFi first.
    Both are never added. An unreadable fabric table (None) keeps the result
    exactly as it is; every other state is never touched.
    """
    if result.state is not MatchState.MISSING or result.node.unifi_fabric is not True:
        return result
    if not absence.reliable(result):
        return MatchResult(
            result.node,
            MatchState.MISSING,
            strength=result.strength,
            message=_fabric_message(UNIFI_FABRIC_UNCONFIRMED_MESSAGE, result.node),
            unconfirmed=True,
        )
    return MatchResult(
        result.node,
        MatchState.STALE_UNIFI_FABRIC,
        strength=result.strength,
        message=_fabric_message(STALE_UNIFI_FABRIC_MESSAGE, result.node),
    )
