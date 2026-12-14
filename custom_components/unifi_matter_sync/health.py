"""Thread health: read only polling of UniFi Thread clients and networks.

One poll is one request pair: the active client list and the Thread network
list, both GET. With the opt in health_read_nodes option a poll also reads
the UniFi Matter node list (a third GET) for the drift sensor. The client is
shared with the report, so the login throttle and the 429 circuit breaker
apply to polls too. Polls are skipped while a
write run or a share holds the sync lock and never run faster than the
interval while polls succeed. After a failed poll the next one runs after
about one minute, then the wait doubles per failure (up to four times the
interval) until a poll succeeds.

Matched devices come from the report matcher (manual, stored, IPv6 or name),
run read only: nothing is learned or stored. The models here never hold an
address, MAC, extended PAN id or UniFi id.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    BORDER_ROUTER_STALE_AFTER,
    CONF_SITE,
    DEFAULT_SITE,
    DEVICE_ENTITY_KEYS,
    DOMAIN,
    FABRIC_ALERTS_DEFAULT,
    HEALTH_BACKOFF_FIRST,
    HEALTH_BACKOFF_MAX_FACTOR,
    HEALTH_FIRST_DELAY,
    HEALTH_INTERVAL_DEFAULT,
    HEALTH_INTERVAL_MAX,
    HEALTH_INTERVAL_MIN,
    HEALTH_POLLING_DEFAULT,
    HEALTH_READ_NODES_DEFAULT,
    HEALTH_STALE_AFTER,
    ISSUE_UNKNOWN_FABRIC,
    OPT_FABRIC_ALERTS,
    OPT_HEALTH_INTERVAL,
    OPT_HEALTH_POLLING,
    OPT_HEALTH_READ_NODES,
)
from .display import display_name
from .drift import (
    DriftSummary,
    compute_drift,
    fabric_key,
    fabric_scope,
    ha_reports,
    network_fabrics,
    same_fabric_scope,
    unknown_fabrics,
)
from .issues import (
    async_create_certificate_issue,
    async_sync_scope_renamed_issue,
    async_sync_unknown_fabric_issue,
)
from .link import LinkSettings, LinkTracker, link_settings
from .models import MatchOutcome, MatchState
from .scope import same_network
from .topology import BorderRouter, TopologyNode
from .unifi.api import (
    MatterNode,
    ParentKind,
    ThreadBorderRouter,
    ThreadFabric,
    ThreadNetwork,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiClientProtocol,
    UnifiError,
    UnifiRateLimited,
    UnifiThreadClient,
)

if TYPE_CHECKING:
    from .coordinator import UnifiMatterSyncConfigEntry
    from .sync import SyncManager

_LOGGER = logging.getLogger(__name__)

# Labels listed in the unknown fabric repair and attributes.
MAX_LISTED_FABRICS = 10


def fabric_label(fabric: ThreadFabric) -> str:
    """Return a display safe name of a fabric: its label, else its vendor."""
    if fabric.label:
        return display_name(fabric.label)
    if fabric.vendor_name:
        return display_name(fabric.vendor_name)
    return "unnamed fabric"


def fabric_labels(fabrics: Sequence[ThreadFabric]) -> list[str]:
    """Return sorted, unique, display safe labels, capped."""
    return sorted({fabric_label(f) for f in fabrics})[:MAX_LISTED_FABRICS]


def router_stale(router: ThreadBorderRouter, now: datetime) -> bool | None:
    """Return True when a border router looks stale, None when unknown.

    Stale: UniFi says it is not fresh, or last saw it more than
    BORDER_ROUTER_STALE_AFTER ago. Unknown: neither signal is sent.
    """
    if router.fresh is False:
        return True
    if router.last_seen is not None:
        return now - router.last_seen > BORDER_ROUTER_STALE_AFTER
    return False if router.fresh is True else None


def health_settings(options: Mapping[str, Any]) -> tuple[bool, int]:
    """Return (polling on, interval minutes) with the interval clamped."""
    enabled = bool(options.get(OPT_HEALTH_POLLING, HEALTH_POLLING_DEFAULT))
    raw = options.get(OPT_HEALTH_INTERVAL, HEALTH_INTERVAL_DEFAULT)
    try:
        minutes = int(float(raw))
    except TypeError, ValueError:
        minutes = HEALTH_INTERVAL_DEFAULT
    return enabled, max(HEALTH_INTERVAL_MIN, min(HEALTH_INTERVAL_MAX, minutes))


def health_backoff(interval: timedelta, failures: int) -> timedelta:
    """Return the wait before the next poll after `failures` failed polls.

    60 s, 120 s, 240 s and so on, never more than four times the interval.
    """
    cap = interval * HEALTH_BACKOFF_MAX_FACTOR
    if failures <= 0:
        return interval
    # Bound the exponent so a long outage cannot overflow the timedelta.
    doublings = min(failures - 1, 32)
    return min(HEALTH_BACKOFF_FIRST * (1 << doublings), cap)


@dataclass(frozen=True, slots=True)
class DeviceHealth:
    """Thread health of one matched HA device. No address, MAC or UniFi id.

    `ha_device_id` is the Home Assistant device the entities attach to; it is
    never put into an entity attribute.
    """

    ha_device_id: str = field(repr=False)
    signal_dbm: int | None = None
    online: bool | None = None
    last_seen: datetime | None = None
    parent_name: str | None = None
    parent_kind: ParentKind | None = None
    network_name: str | None = None
    # Link alerts (opt in): None while the option is off. The parent itself
    # is never kept here, only how often it changed.
    weak_link: bool | None = None
    parent_flapping: bool | None = None
    parent_changes_window: int | None = None
    last_parent_change: datetime | None = None


@dataclass(frozen=True, slots=True)
class HealthData:
    """Result of one successful poll."""

    # Keyed by the HA Matter node key (the node id as text).
    devices: Mapping[str, DeviceHealth] = field(default_factory=dict)
    # None when the Thread network list could not be read on this poll.
    networks: tuple[ThreadNetwork, ...] | None = None
    clients_total: int = 0
    unmatched_clients: int = 0
    created_at: datetime | None = field(default=None, compare=False)
    # Inputs for the topology view. Keys are internal (UniFi client ids and
    # positional router keys) and are never rendered.
    topology_nodes: tuple[TopologyNode, ...] = field(default=(), repr=False)
    topology_routers: tuple[BorderRouter, ...] = field(default=(), repr=False)
    # Node keys whose per device entities are to be removed: they matched in
    # no successful poll for HEALTH_STALE_AFTER.
    stale_keys: frozenset[str] = frozenset()
    # Drift counts; None unless health_read_nodes is on and the node list
    # was read on this poll.
    drift: DriftSummary | None = None
    # Fabrics UniFi lists that are not in the stored baseline. None when no
    # network lists fabrics on this poll.
    unknown_fabrics: tuple[ThreadFabric, ...] | None = None
    # router_stale() of every border router of `networks`, in order, taken
    # at poll time: part of the equality, so a router that goes stale while
    # nothing else changes still updates the entities.
    routers_stale: tuple[bool | None, ...] = ()


def device_entity_node_key(entry_id: str, unique_id: str) -> str | None:
    """Return the node key of a per device entity unique id, else None."""
    prefix = f"{entry_id}_"
    if not unique_id.startswith(prefix):
        return None
    node_key, _, key = unique_id[len(prefix) :].partition("_")
    if not node_key.isdigit() or key not in DEVICE_ENTITY_KEYS:
        return None
    return node_key


def build_topology(
    names: Mapping[str, str],
    clients: Sequence[UnifiThreadClient],
    networks: tuple[ThreadNetwork, ...] | None,
) -> tuple[tuple[TopologyNode, ...], tuple[BorderRouter, ...]]:
    """Build topology inputs from UniFi ids; `names` maps client id to HA name.

    Conservative: a parent is linked only when it is certain.

    - A Thread device parent is linked by client id, only when that client
      exists and is not known to be on another Thread network. UniFi may
      reference a router by something that is not a client id (unverified);
      that is left unresolved.
    - A border router parent is linked when the parent name matches exactly
      one border router, looking only at the device's own network when it is
      known. A parent known to be a border router (by MAC) with one border
      router in the device's network is linked to it.
    - Anything else stays unresolved (`parent_key` None) and is drawn under a
      "Parent unknown" root of the device's network, never under a border
      router of another network. A device without a network name takes the
      only network when UniFi lists exactly one, else stays without one.
    """
    names_of_networks = {n.name for n in networks or ()}
    sole_network = (
        next(iter(names_of_networks)) if len(names_of_networks) == 1 else None
    )
    routers = tuple(
        BorderRouter(f"br:{i}", router.name, network.name)
        for i, (network, router) in enumerate(
            (n, r) for n in networks or () for r in n.border_routers
        )
    )
    by_id = {c.thread_client_id: c for c in clients}

    def network_of(client: UnifiThreadClient) -> str | None:
        return client.network_name or sole_network

    nodes: list[TopologyNode] = []
    for client in clients:
        net = network_of(client)
        parent: str | None = None
        if client.parent_kind is ParentKind.THREAD_DEVICE:
            target = by_id.get(client.parent_id or "")
            if target is not None and target is not client:
                other = network_of(target)
                if net is None or other is None or net == other:
                    parent = target.thread_client_id
        else:
            local = [r for r in routers if net is None or r.network == net]
            same = [r for r in local if r.name == (client.parent_name or "")]
            if len(same) == 1:
                parent = same[0].key
            elif (
                client.parent_kind is ParentKind.BORDER_ROUTER
                and net is not None
                and len(local) == 1
            ):
                parent = local[0].key
        nodes.append(
            TopologyNode(
                key=client.thread_client_id,
                name=names.get(client.thread_client_id) or client.name,
                status="online"
                if client.online
                else "offline"
                if client.online is False
                else None,
                signal_dbm=client.signal_dbm,
                parent_key=parent,
                network=net,
            )
        )
    return tuple(nodes), routers


def build_health_data(
    outcome: MatchOutcome,
    clients: Sequence[UnifiThreadClient],
    networks: tuple[ThreadNetwork, ...] | None,
    tracker: LinkTracker | None = None,
    settings: LinkSettings | None = None,
) -> HealthData:
    """Join matcher output with the client list. Unmatched clients are counted.

    With a tracker and enabled link settings each matched device also gets its
    weak link and parent flapping state.
    """
    now = dt_util.utcnow()
    link_on = tracker is not None and settings is not None and settings.enabled
    by_id = {c.thread_client_id: c for c in clients}
    devices: dict[str, DeviceHealth] = {}
    matched_ids: set[str] = set()
    names: dict[str, str] = {}
    for result in outcome.results:
        if result.state is not MatchState.MATCHED or not result.thread_client_id:
            continue
        client = by_id.get(result.thread_client_id)
        if client is None:
            continue
        matched_ids.add(client.thread_client_id)
        if result.node.name:
            names[client.thread_client_id] = result.node.name
        if result.node.ha_device_id is None:
            continue
        link = (
            tracker.observe(
                result.node.key,
                client.signal_dbm,
                client.parent_id or client.parent_name,
                now,
                settings,
            )
            if link_on and tracker is not None and settings is not None
            else None
        )
        devices[result.node.key] = DeviceHealth(
            ha_device_id=result.node.ha_device_id,
            signal_dbm=client.signal_dbm,
            online=client.online,
            last_seen=client.last_seen,
            parent_name=(
                display_name(client.parent_name) if client.parent_name else None
            ),
            parent_kind=client.parent_kind,
            network_name=client.network_name,
            weak_link=link.weak if link else None,
            parent_flapping=link.flapping if link else None,
            parent_changes_window=link.changes_in_window if link else None,
            last_parent_change=link.last_parent_change if link else None,
        )
    if tracker is not None:
        if link_on:
            tracker.prune(devices)
        else:
            tracker.clear()
    topology_nodes, topology_routers = build_topology(names, clients, networks)
    return HealthData(
        devices=devices,
        networks=networks,
        clients_total=len(by_id),
        unmatched_clients=sum(1 for cid in by_id if cid not in matched_ids),
        created_at=now,
        topology_nodes=topology_nodes,
        topology_routers=topology_routers,
    )


class ThreadHealthCoordinator(DataUpdateCoordinator[HealthData | None]):
    """Polls UniFi for Thread health. Read only."""

    config_entry: UnifiMatterSyncConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnifiMatterSyncConfigEntry,
        client: UnifiClientProtocol,
        sync_manager: SyncManager,
    ) -> None:
        """Initialize from the entry options. Nothing is requested yet."""
        enabled, minutes = health_settings(entry.options)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.entry_id} thread_health",
            update_interval=timedelta(minutes=minutes) if enabled else None,
            always_update=False,
        )
        self._client = client
        self._sync_manager = sync_manager
        self._enabled = enabled
        self._interval = timedelta(minutes=minutes)
        self._failures = 0
        self._unsub_first: Callable[[], None] | None = None
        # Node keys matched on the last successful poll (None before the
        # first one) and since when each missing key has not matched.
        self._last_keys: frozenset[str] | None = None
        self._absent: dict[str, datetime] = {}
        # Link alert memory: in memory only, empty after every restart.
        self._links = LinkTracker()

    @property
    def enabled(self) -> bool:
        """Return True when health polling is on."""
        return self._enabled

    @property
    def interval(self) -> timedelta:
        """Return the configured interval (without backoff)."""
        return self._interval

    @property
    def failures(self) -> int:
        """Return the number of failed polls in a row."""
        return self._failures

    @callback
    def async_start(self) -> None:
        """Schedule the first poll shortly after setup, when polling is on."""
        self._cancel_first()
        if not self._enabled:
            return
        self._unsub_first = async_call_later(
            self.hass,
            HEALTH_FIRST_DELAY,
            HassJob(self._first_poll, "unifi_matter_sync first health poll"),
        )

    @callback
    def _first_poll(self, _now: datetime) -> None:
        self._unsub_first = None
        self.config_entry.async_create_background_task(
            self.hass, self.async_refresh(), name=f"{self.name} first poll"
        )

    @callback
    def _cancel_first(self) -> None:
        if self._unsub_first is not None:
            self._unsub_first()
            self._unsub_first = None

    @callback
    def async_stop(self) -> None:
        """Cancel the first poll timer (unload)."""
        self._cancel_first()

    @callback
    def async_configure(self, options: Mapping[str, Any]) -> None:
        """Apply changed options: reschedule, or stop and clear the data."""
        enabled, minutes = health_settings(options)
        interval = timedelta(minutes=minutes)
        if enabled == self._enabled and interval == self._interval:
            return
        self._enabled = enabled
        self._interval = interval
        self._failures = 0
        self._unschedule_refresh()
        if not enabled:
            self._cancel_first()
            self.update_interval = None
            async_sync_scope_renamed_issue(self.hass, False, self._sync_manager.ids)
            async_sync_unknown_fabric_issue(self.hass, None, [], self._sync_manager.ids)
            # Polling is off: entities show unavailable, not stale values.
            self.data = None
            self.async_update_listeners()
            return
        self.update_interval = interval
        if self.data is None:
            self.async_start()
        else:
            # Next poll one full interval from now, never sooner.
            self._schedule_refresh()

    def _backoff(self) -> None:
        """Wait about one minute after the first failure, then double.

        The wait is capped at HEALTH_BACKOFF_MAX_FACTOR times the interval and
        reset to the interval by the next successful poll.
        """
        self._failures += 1
        self.update_interval = health_backoff(self._interval, self._failures)

    async def _async_networks(self) -> tuple[ThreadNetwork, ...] | None:
        """Read the Thread networks, or None.

        Anything but a certificate or throttle error only leaves the network
        sensors unavailable for this poll. The client list already succeeded on
        this session, so a 403 here is a missing permission, not bad
        credentials, and must not start a reauth.
        """
        try:
            return tuple(await self._client.async_list_thread_networks())
        except UnifiCertificateChanged, UnifiRateLimited:
            raise
        except UnifiError as err:
            _LOGGER.debug("Thread network list not available: %s", type(err).__name__)
            return None

    async def _async_matter_nodes(self) -> list[MatterNode] | None:
        """Read the UniFi Matter node list for the drift sensor, or None.

        Opt in (health_read_nodes). A refusal (View Only), an unknown status
        or any other UniFi error only leaves the drift sensor unavailable:
        nothing is latched and no reauth starts here.
        """
        if not bool(
            self.config_entry.options.get(
                OPT_HEALTH_READ_NODES, HEALTH_READ_NODES_DEFAULT
            )
        ):
            return None
        try:
            return await self._client.async_list_matter_nodes()
        except UnifiCertificateChanged, UnifiRateLimited:
            raise
        except UnifiError as err:
            _LOGGER.debug("Matter node list not available: %s", type(err).__name__)
            return None

    def _fabric_scope(self) -> tuple[str, str | None]:
        """Return the scope hashes of the entry's site and Thread network."""
        view = self._sync_manager.scope()
        site = str(self.config_entry.data.get(CONF_SITE, DEFAULT_SITE))
        return fabric_scope(site, view.own, view.own_id)

    async def _async_check_fabric_scope(self) -> None:
        """Keep the baseline only while it belongs to the entry's scope.

        A baseline stored without a scope, or of the same site and network
        (the same extended PAN id after a rename, or the same name when an id
        is missing on either side), takes the current scope and keeps its
        keys. A baseline of another site or network says nothing here: it is
        dropped, and the next poll that lists fabrics takes a new one.
        """
        store = self.config_entry.runtime_data.store
        if store.known_fabrics is None:
            return
        scope = self._fabric_scope()
        stored = store.known_fabrics_scope
        if stored is None or same_fabric_scope(stored, scope):
            await store.async_set_known_fabrics(store.known_fabrics, scope=scope)
            return
        ids = self._sync_manager.ids
        issue_id = ids.issue(ISSUE_UNKNOWN_FABRIC)
        if ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id) is not None:
            _LOGGER.warning(
                "The site or Thread network of this entry changed while an "
                "unknown fabric alert was open; the fabric baseline is dropped "
                "and the next fabric list is taken as known"
            )
        await store.async_clear_known_fabrics()
        async_sync_unknown_fabric_issue(self.hass, None, [], ids)

    async def _async_track_fabrics(
        self, fabrics: tuple[ThreadFabric, ...] | None
    ) -> tuple[ThreadFabric, ...] | None:
        """Compare the fabrics with the stored baseline; return the unknown ones.

        The baseline belongs to the entry's site and Thread network
        (_async_check_fabric_scope). The first poll of that scope that sees
        at least one fabric stores the list as the baseline, silently; an
        empty list is not taken. With fabric_alerts on, a fabric outside the
        baseline raises the unknown_fabric repair issue, which also lists the
        listed fabrics that are already in the baseline. With it off the
        issue is removed.
        """
        alerts = bool(
            self.config_entry.options.get(OPT_FABRIC_ALERTS, FABRIC_ALERTS_DEFAULT)
        )
        ids = self._sync_manager.ids
        await self._async_check_fabric_scope()
        if fabrics is None:
            if not alerts:
                async_sync_unknown_fabric_issue(self.hass, None, [], ids)
            return None
        store = self.config_entry.runtime_data.store
        known = store.known_fabrics
        if known is None:
            if not fabrics:
                async_sync_unknown_fabric_issue(self.hass, None, [], ids)
                return ()
            await store.async_set_known_fabrics(
                (fabric_key(f) for f in fabrics), scope=self._fabric_scope()
            )
            known = store.known_fabrics or frozenset()
        unknown = unknown_fabrics(fabrics, known)
        accepted = [f for f in fabrics if fabric_key(f) in known]
        async_sync_unknown_fabric_issue(
            self.hass,
            fabric_labels(unknown) if alerts else None,
            fabric_labels(accepted),
            ids,
        )
        return unknown

    async def _async_update_data(self) -> HealthData | None:
        if not self._enabled:
            return None
        if self._sync_manager.write_running:
            _LOGGER.debug("Thread health poll skipped: a write run is active")
            return self.data
        try:
            clients = await self._client.async_list_thread_clients()
            networks = await self._async_networks()
            matter_nodes = await self._async_matter_nodes()
            outcome = await self._sync_manager.async_match_for_health(clients)
        except UnifiCertificateChanged as err:
            async_create_certificate_issue(self.hass, self._sync_manager.ids)
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="certificate_changed"
            ) from err
        except UnifiAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except UnifiError as err:
            self._backoff()
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from err
        except HomeAssistantError as err:
            self._backoff()
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="matter_unavailable"
            ) from err
        if self._failures:
            self._failures = 0
            self.update_interval = self._interval
        view = self._sync_manager.scope()
        own = view.own
        mine: tuple[ThreadNetwork, ...] = ()
        if own is not None and networks is not None:
            mine = tuple(
                n
                for n in networks
                if same_network(own, view.own_id, n.name, n.ext_pan_id) is True
            )
        # The scope is a stored network (name, and id when known): when UniFi
        # no longer lists it (re-formed, or renamed and no id stored) every
        # node is silently out of scope.
        async_sync_scope_renamed_issue(
            self.hass,
            own is not None and networks is not None and len(networks) > 0 and not mine,
            self._sync_manager.ids,
        )
        # The drift check needs every client and every network: the UniFi
        # Matter node list is not per network, so a node on another Thread
        # network is neither without a client nor on a wrong channel. The
        # setup doctor compares the same unscoped lists.
        all_clients = clients
        all_networks = networks
        if own is not None:
            # Issue 16: the network sensors and the topology show the entry's
            # own Thread network only. A client without a network name stays.
            # A client carries the name only, so a renamed network's clients
            # are recognised by the name UniFi lists for the matching id.
            if networks is not None:
                networks = mine
            names = {own, *(n.name for n in mine)}
            clients = [c for c in clients if c.network_name in (None, *names)]
        data = build_health_data(
            outcome,
            clients,
            networks,
            self._links,
            link_settings(self.config_entry.options),
        )
        drift = (
            compute_drift(
                matter_nodes,
                all_clients,
                all_networks,
                ha_reports(r.node for r in outcome.results),
                self._client.non_thread_client_ids(),
            )
            if matter_nodes is not None
            else None
        )
        now = dt_util.utcnow()
        return replace(
            data,
            stale_keys=self._stale_keys(frozenset(data.devices)),
            routers_stale=tuple(
                router_stale(r, now) for n in networks or () for r in n.border_routers
            ),
            drift=drift,
            unknown_fabrics=await self._async_track_fabrics(network_fabrics(networks)),
        )

    def _registry_keys(self) -> frozenset[str]:
        """Node keys of the per device entities this entry has registered."""
        entry_id = self.config_entry.entry_id
        entries = er.async_entries_for_config_entry(er.async_get(self.hass), entry_id)
        return frozenset(
            key
            for e in entries
            if (key := device_entity_node_key(entry_id, e.unique_id)) is not None
        )

    def _stale_keys(self, current: frozenset[str]) -> frozenset[str]:
        """Track since when keys are missing; return the keys that went stale.

        The first poll after setup starts from the registered entities, so
        entities left from before a restart are cleaned up too.
        """
        previous = self._last_keys
        if previous is None:
            previous = self._registry_keys()
        self._last_keys = current
        now = dt_util.utcnow()
        for key in (previous | self._absent.keys()) - current:
            self._absent.setdefault(key, now)
        for key in current:
            self._absent.pop(key, None)
        stale = frozenset(
            k for k, since in self._absent.items() if now - since >= HEALTH_STALE_AFTER
        )
        for key in stale:
            del self._absent[key]
        return stale
