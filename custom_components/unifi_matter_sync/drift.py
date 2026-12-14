"""Drift check: where UniFi's own lists, and Home Assistant, disagree.

Pure Python, no Home Assistant import, nothing is requested or stored here.
The inputs are lists the caller already read: the UniFi Matter node list,
the active Thread client list, the Thread networks and, from Home
Assistant, the Thread network each Matter node reports in its Thread
Network Diagnostics (name 0/53/2, extended PAN id 0/53/4, channel 0/53/0).
Home Assistant's own Thread integration and its datasets are not used.

The result holds counts and sanitised keywords only: never a node id,
client id, address, network name, extended PAN id or label.

Drift (the total) is the sum of the disagreements:

- commissioned_without_client: a COMMISSIONED UniFi node whose client id is
  not in the active Thread client list (and not a Wi-Fi or Ethernet client).
- channel_mismatch: a COMMISSIONED node whose channel is set and is none of
  the channels UniFi lists for its Thread networks.
- device_count_mismatch: a Thread network whose device count differs from
  the number of active Thread clients on it.
- ha_network_unlisted: a Home Assistant Thread node that reports a Thread
  network UniFi does not list.
- ha_channel_mismatch: a Home Assistant Thread node on a listed network
  that reports another channel than UniFi lists for it.

The node statuses, the end reasons and the controllers are context, not
drift: a FAILED record or a node commissioned by another controller is a
fact about the console, not a disagreement between two lists.

The fabric inventory helpers at the end key a fabric by its vendor id and a
hash of its label, so the stored baseline never holds a label. The scope a
baseline belongs to (site and Thread network) is stored as salted hashes
too, never as a name or extended PAN id.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
from typing import Any, Final

from .models import HaMatterNode
from .unifi.api import MatterNode, ThreadFabric, ThreadNetwork, UnifiThreadClient

STATUS_COMMISSIONED: Final = "COMMISSIONED"
STATUSES_ENDED: Final = frozenset({"FAILED", "REMOVED"})
CONTROLLER_HOME_ASSISTANT: Final = "HOME_ASSISTANT"
# Keyword for an ended node without an error code.
NO_ERROR_CODE: Final = "none"


@dataclass(frozen=True, slots=True)
class HaThreadReport:
    """The Thread network one Home Assistant Matter node reports. No ids shown.

    Name and extended PAN id are out of repr; only counts leave this module.
    """

    network_name: str | None = field(default=None, repr=False)
    ext_pan_id: str | None = field(default=None, repr=False)
    channel: int | None = None

    @property
    def known(self) -> bool:
        """Return True when the node reports a network name or id."""
        return self.network_name is not None or self.ext_pan_id is not None


def ha_reports(nodes: Iterable[HaMatterNode]) -> tuple[HaThreadReport, ...]:
    """Return the reports of the Thread nodes (no bridge, no test node)."""
    return tuple(
        HaThreadReport(n.thread_network, n.thread_ext_pan_id, n.thread_channel)
        for n in nodes
        if n.is_thread and not n.is_bridge and not n.is_test_node
    )


def _same_network(
    name_a: str | None, id_a: str | None, name_b: str | None, id_b: str | None
) -> bool | None:
    """Return whether two network descriptions are one network.

    The same rule as scope.same_network (kept here so this module stays
    free of Home Assistant imports): both ids known decide, else the names.
    """
    if id_a is not None and id_b is not None:
        return id_a == id_b
    if name_a is not None and name_b is not None:
        return name_a == name_b
    return None


@dataclass(frozen=True, slots=True)
class DriftSummary:
    """Counts and keywords of one drift check."""

    nodes_total: int = 0
    commissioned: int = 0
    clients_total: int = 0
    commissioned_without_client: int = 0
    # COMMISSIONED nodes whose client is a Wi-Fi or Ethernet client.
    commissioned_not_thread: int = 0
    # Every status but COMMISSIONED, by sanitised status keyword.
    not_commissioned: Mapping[str, int] = field(default_factory=dict)
    # FAILED and REMOVED nodes by sanitised error code ("none" without one).
    ended_by_error: Mapping[str, int] = field(default_factory=dict)
    channel_mismatch: int = 0
    # None when the Thread networks were not read.
    networks_total: int | None = None
    device_count_mismatch: int = 0
    controller_home_assistant: int = 0
    controller_other: int = 0
    controller_unknown: int = 0
    # None when Home Assistant's nodes were not compared.
    ha_thread_nodes: int | None = None
    ha_network_unknown: int = 0
    ha_network_unlisted: int = 0
    ha_channel_mismatch: int = 0

    @property
    def total(self) -> int:
        """Return the number of disagreements (see the module docstring)."""
        return (
            self.commissioned_without_client
            + self.channel_mismatch
            + self.device_count_mismatch
            + self.ha_network_unlisted
            + self.ha_channel_mismatch
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the counts for attributes, the doctor and diagnostics."""
        return {
            "drift": self.total,
            "nodes_total": self.nodes_total,
            "commissioned": self.commissioned,
            "clients_total": self.clients_total,
            "commissioned_without_client": self.commissioned_without_client,
            "commissioned_not_thread": self.commissioned_not_thread,
            "not_commissioned": dict(sorted(self.not_commissioned.items())),
            "ended_by_error": dict(sorted(self.ended_by_error.items())),
            "channel_mismatch": self.channel_mismatch,
            "networks_total": self.networks_total,
            "device_count_mismatch": self.device_count_mismatch,
            "controller_home_assistant": self.controller_home_assistant,
            "controller_other": self.controller_other,
            "controller_unknown": self.controller_unknown,
            "ha_thread_nodes": self.ha_thread_nodes,
            "ha_network_unknown": self.ha_network_unknown,
            "ha_network_unlisted": self.ha_network_unlisted,
            "ha_channel_mismatch": self.ha_channel_mismatch,
        }


def _bump(counts: dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1


def _clients_on(
    network: ThreadNetwork,
    clients: Sequence[UnifiThreadClient],
    sole: bool,
) -> int:
    """Count the clients on one network.

    A client without a network name counts only when UniFi lists exactly one
    network, the same rule as the topology view.
    """
    return sum(
        1
        for c in clients
        if c.network_name == network.name or (sole and c.network_name is None)
    )


def ha_network_counts(
    reports: Sequence[HaThreadReport], networks: Sequence[ThreadNetwork]
) -> tuple[int, int, int]:
    """Return (no network reported, network not listed, channel differs)."""
    unknown = unlisted = channel = 0
    for report in reports:
        if not report.known:
            unknown += 1
            continue
        same = [
            n
            for n in networks
            if _same_network(
                report.network_name, report.ext_pan_id, n.name, n.ext_pan_id
            )
            is True
        ]
        if not same:
            unlisted += 1
            continue
        channels = {n.channel for n in same if n.channel is not None}
        if report.channel is not None and channels and report.channel not in channels:
            channel += 1
    return unknown, unlisted, channel


def compute_drift(
    nodes: Sequence[MatterNode],
    clients: Sequence[UnifiThreadClient],
    networks: Sequence[ThreadNetwork] | None,
    ha_nodes: Sequence[HaThreadReport] | None,
    non_thread_ids: frozenset[str] = frozenset(),
) -> DriftSummary:
    """Compare the lists. Never raises on any field value; counts only."""
    client_ids = {c.thread_client_id for c in clients}
    channels = {n.channel for n in networks or () if n.channel is not None}
    not_commissioned: dict[str, int] = {}
    ended: dict[str, int] = {}
    commissioned = without_client = not_thread = channel_mismatch = 0
    ctrl_ha = ctrl_other = ctrl_unknown = 0
    for node in nodes:
        if node.status != STATUS_COMMISSIONED:
            _bump(not_commissioned, node.status)
            if node.status in STATUSES_ENDED:
                _bump(ended, node.error_code or NO_ERROR_CODE)
            continue
        commissioned += 1
        if node.client_id is not None and node.client_id in non_thread_ids:
            not_thread += 1
        elif node.client_id is None or node.client_id not in client_ids:
            without_client += 1
        if node.channel is not None and channels and node.channel not in channels:
            channel_mismatch += 1
        if node.controller is None:
            ctrl_unknown += 1
        elif node.controller == CONTROLLER_HOME_ASSISTANT:
            ctrl_ha += 1
        else:
            ctrl_other += 1
    count_mismatch = 0
    if networks is not None:
        sole = len(networks) == 1
        count_mismatch = sum(
            1
            for n in networks
            if n.device_count is not None
            and n.device_count != _clients_on(n, clients, sole)
        )
    ha_total: int | None = None
    ha_unknown = ha_unlisted = ha_channel = 0
    if ha_nodes is not None and networks is not None:
        ha_total = len(ha_nodes)
        ha_unknown, ha_unlisted, ha_channel = ha_network_counts(ha_nodes, networks)
    return DriftSummary(
        nodes_total=len(nodes),
        commissioned=commissioned,
        clients_total=len(client_ids),
        commissioned_without_client=without_client,
        commissioned_not_thread=not_thread,
        not_commissioned=not_commissioned,
        ended_by_error=ended,
        channel_mismatch=channel_mismatch,
        networks_total=len(networks) if networks is not None else None,
        device_count_mismatch=count_mismatch,
        controller_home_assistant=ctrl_ha,
        controller_other=ctrl_other,
        controller_unknown=ctrl_unknown,
        ha_thread_nodes=ha_total,
        ha_network_unknown=ha_unknown,
        ha_network_unlisted=ha_unlisted,
        ha_channel_mismatch=ha_channel,
    )


# ------------------------------------------------------------ fabric inventory


def fabric_key(fabric: ThreadFabric) -> str:
    """Return the stored key of a fabric: vendor id and a label hash.

    The label itself is never stored. Two fabrics of one vendor with the same
    label share a key, which only makes the alert quieter.
    """
    vendor = str(fabric.vendor_id) if fabric.vendor_id is not None else "none"
    digest = hashlib.sha256((fabric.label or "").encode()).hexdigest()[:16]
    return f"{vendor}:{digest}"


# Separates the fabric scope hashes from any other use of the same values.
_FABRIC_SCOPE_SALT: Final = "unifi_matter_sync fabric baseline scope"


def _scope_hash(kind: str, site: str, value: str) -> str:
    raw = "\x00".join((_FABRIC_SCOPE_SALT, kind, site.strip(), value))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def fabric_scope(
    site: str, network: str | None, ext_pan_id: str | None
) -> tuple[str, str | None]:
    """Return the stored identity of the scope a fabric baseline belongs to.

    (hash of site and network name, hash of site and extended PAN id or None
    when the id is not known). Hashes only: the store never holds a network
    name or an extended PAN id.
    """
    name = _scope_hash("name", site, network or "")
    ident = _scope_hash("id", site, ext_pan_id) if ext_pan_id is not None else None
    return name, ident


def same_fabric_scope(
    stored: tuple[str, str | None], current: tuple[str, str | None]
) -> bool:
    """Return True when a stored baseline scope is the current one.

    Both hashes include the site. Both ids known: they decide (a renamed
    network keeps its baseline). An id missing on either side: the names
    decide (an entry that gains the id of the same network keeps it).
    """
    (stored_name, stored_id), (name, ident) = stored, current
    if stored_id is not None and ident is not None:
        return stored_id == ident
    return stored_name == name


def network_fabrics(
    networks: Sequence[ThreadNetwork] | None,
) -> tuple[ThreadFabric, ...] | None:
    """Return the fabrics of all networks, None when no network lists any.

    None (not empty) when the networks were not read or no network record
    has a fabric list at all, so an older console never seeds a baseline.
    """
    if networks is None:
        return None
    lists = [n.fabrics for n in networks if n.fabrics is not None]
    if not lists:
        return None
    return tuple(f for fabrics in lists for f in fabrics)


def unknown_fabrics(
    fabrics: Sequence[ThreadFabric], known: frozenset[str]
) -> tuple[ThreadFabric, ...]:
    """Return the fabrics whose key is not in the baseline."""
    return tuple(f for f in fabrics if fabric_key(f) not in known)
