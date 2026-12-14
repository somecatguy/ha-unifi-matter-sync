"""SyncManager: plan (report only) and the guarded apply path (write mode api).

Apply rules, all enforced here:
- write mode must be api and not latched, and confirm must be True;
- an untested Network version needs its own write toggle, bound to it;
- only MISSING nodes with a confirmed Thread transport are candidates (never
  AMBIGUOUS, SKIPPED or missing_unconfirmed), and never a node with any
  manual or stored mapping or a recorded earlier add;
- a node whose fabric table still holds UniFi's fabric (STALE_UNIFI_FABRIC)
  is never added and no window is opened for it, also when targeted and in
  the fresh re-match; a fabric is never removed here;
- right before a window the node's fabric table must have been read fresh
  and successfully without UniFi's fabric; unknown is FABRIC_UNKNOWN, never
  a window; the fresh re-match uses the strict UniFi node list;
- sleepy nodes only when explicitly targeted, mains powered nodes first;
- devices strictly one at a time, at most max_devices (default 1);
- a node that matches a fresh UniFi list costs no window;
- the window is revoked only when this run opened it and the add POST was
  provably not processed; after a POST it is left to expire by itself;
- a failure, timeout, commissioning window error or unexpected error aborts
  the run;
- an attempt whose POST may have reached UniFi stays blocked until reconcile
  or a manual clear; a FAILED or REMOVED attempt blocks for ADD_PENDING_TTL.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from . import fabric_removal, matter_source, name_sync
from .const import (
    ADD_PENDING_TTL,
    AUTO_ADD_MIN_RUNS,
    AUTO_ADD_MIN_SPAN,
    CONF_WRITE_MODE,
    CONSOLE_MIN_UPTIME,
    DEFAULT_SLEEPY_MODELS,
    DOMAIN,
    EVENT_FABRIC_REMOVED,
    EVENT_NAME_SYNCED,
    ISSUE_UNTESTED_VERSION,
    ISSUE_UNTESTED_VERSION_WRITE,
    ISSUE_UNTESTED_VERSION_WRITE_REPORTS_VERIFIED,
    LATCH_FABRIC_CHANGED,
    MAX_DEVICES_DEFAULT,
    MAX_DEVICES_LIMIT,
    OPT_ALLOW_FABRIC_REMOVAL,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_IGNORED_DEVICES,
    OPT_MANUAL_MAPPINGS,
    OPT_NAME_SYNC,
    OPT_ONLY_UNIFI_CONSOLE,
    OPT_READD_DISAPPEARED,
    OPT_SLEEPY_MODELS,
    OPT_UNTESTED_WRITE_CONFIRMED,
    OPT_UNTESTED_WRITE_VERSION,
    OPT_WRITE_HISTORY,
    READD_COOLDOWN,
    READD_MAX_ATTEMPTS,
    READD_MIN_RUNS,
    SHARE_TIMEOUT_DEFAULT,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from .display import display_name, plain_text
from .events import MissingTracker
from .issues import (
    async_create_readd_issue,
    async_create_write_unsupported_issue,
    async_delete_readd_issue,
    async_sync_scope_issue,
)
from .matching import (
    MISSING_UNCONFIRMED_MESSAGE,
    PRESENT_OFFLINE_MESSAGE,
    STALE_UNIFI_FABRIC_MESSAGE,
    MatchConfig,
    match_nodes,
)
from .models import (
    ApplyOutcome,
    ApplyReport,
    DeviceApplyResult,
    HaMatterNode,
    MatchOutcome,
    MatchResult,
    MatchState,
    MatchStrength,
    NameAction,
    NameRow,
    SyncReport,
)
from .notify import async_publish_report
from .scope import (
    LEGACY_IDS,
    OUT_OF_SCOPE_MESSAGE,
    UNSCOPED,
    EntryIds,
    Ownership,
    ScopeView,
    apply_scope,
    split_nodes,
)
from .store import (
    STAGE_POST_STARTED,
    STAGE_WINDOW_REQUESTED,
    MappingStore,
    PendingAttempt,
)
from .unifi.api import (
    AddAttempt,
    AddStatus,
    MatterNode,
    MatterShareCode,
    UnifiAddInProgress,
    UnifiAddOutcomeUnknown,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiClientProtocol,
    UnifiCommissioningFailed,
    UnifiError,
    UnifiInvalidName,
    UnifiInvalidSetupCode,
    UnifiNameOutcomeUnknown,
    UnifiNameRefused,
    UnifiSessionExpired,
    UnifiThreadClient,
    UnifiWriteUnsupported,
    manual_code_tag,
    sanitize_error_code,
)
from .unifi.endpoints import (
    ALLOWED_NETWORK_VERSIONS,
    NODE_STATUS_COMMISSIONED,
    NODE_STATUSES_ENDED,
    NODE_STATUSES_IN_PROGRESS,
    READ_CHECKED_NETWORK_VERSIONS,
)

_LOGGER = logging.getLogger(__name__)


def report_allowed_versions() -> frozenset[str]:
    """Return the versions on which reports run without the untested toggle.

    The write set (tested and checked) plus the reports verified versions.
    Read at call time from the module globals, so a test that patches
    ALLOWED_NETWORK_VERSIONS or READ_CHECKED_NETWORK_VERSIONS here sees it.
    """
    return ALLOWED_NETWORK_VERSIONS | READ_CHECKED_NETWORK_VERSIONS


# One write at a time in the whole Home Assistant process (issue 16): a write
# run, a share and a stale fabric removal of ANY config entry hold this lock,
# so two entries never open commissioning windows or change devices at the
# same time. Reports and health polls do not take it.
_WRITE_LOCK: HassKey[asyncio.Lock] = HassKey(f"{DOMAIN}_write_lock")


def write_lock(hass: HomeAssistant) -> asyncio.Lock:
    """Return the process wide write lock."""
    return hass.data.setdefault(_WRITE_LOCK, asyncio.Lock())


@asynccontextmanager
async def async_global_exclusive(hass: HomeAssistant) -> AsyncIterator[None]:
    """Hold the process wide write lock without waiting; refuse when taken."""
    lock = write_lock(hass)
    if lock.locked():
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="write_running_elsewhere"
        )
    async with lock:
        yield


# Outcomes that let the run continue with the next device.
_CONTINUE = frozenset(
    {ApplyOutcome.ADDED, ApplyOutcome.ALREADY_PRESENT, ApplyOutcome.NOT_MISSING}
)
# A stale fabric, an absence that is no longer confirmed (UniFi's fabric on
# the device without proof that UniFi lost it) or a fabric table that could
# not be read, found by the fresh re-match before the window, skips that
# device without a window and lets the run go on; it does not count as a
# change.
_NEXT_DEVICE = _CONTINUE | {
    ApplyOutcome.STALE_UNIFI_FABRIC,
    ApplyOutcome.MISSING_UNCONFIRMED,
    ApplyOutcome.FABRIC_UNKNOWN,
}
# Only name matches are persisted. IPv6 matches are derived again every run,
# so a wrong or stale pairing never becomes a permanent mapping, and a stored
# mapping that IPv6 evidence contradicts is removed (see _async_learn).
_LEARNED = frozenset({MatchStrength.NAME})
_WINDOW_FAILED_MESSAGE = (
    "Home Assistant's Matter server could not open a commissioning window "
    "({error_class}). Nothing was sent to UniFi."
)
FABRIC_UNKNOWN_MESSAGE = (
    "the device's fabric table could not be read right before the window, "
    "so it is unknown whether UniFi's fabric is still on it; nothing was "
    "opened or sent. Try again later, or check the device's fabrics in Home "
    "Assistant"
)
NODE_LIST_UNAVAILABLE_MESSAGE = (
    "UniFi's Matter node list could not be read, so the absence is not confirmed"
)
_SESSION_MESSAGE = (
    "the UniFi session expired and a new login is throttled; try again in "
    "about a minute"
)


# Reconcile by time: UniFi created_at must fall inside the attempt, allowing
# this much clock skew before it, and window + grace + this much after it.
RECONCILE_SKEW_BEFORE = timedelta(seconds=120)
RECONCILE_SLACK_AFTER = timedelta(seconds=60)
ADD_GRACE = timedelta(seconds=30)
# An unresolved attempt without a node id is released automatically only
# this long after its window, grace and slack ended, and only when nothing
# can have come of it (see SyncManager._release_reason).
RELEASE_MARGIN = timedelta(hours=1)
# created_at is only trusted as epoch milliseconds inside this range
# (2001 to 5138), anything else keeps the attempt blocked.
_MS_MIN, _MS_MAX = 10**12, 10**14


def _window_end(attempt: PendingAttempt) -> datetime:
    window = timedelta(seconds=attempt.window_seconds or SHARE_TIMEOUT_DEFAULT)
    return attempt.since + window + ADD_GRACE


def _window_over(attempt: PendingAttempt, now: datetime) -> bool:
    return now >= _window_end(attempt)


def _time_candidates(
    attempt: PendingAttempt, nodes: Sequence[MatterNode], claimed: set[int]
) -> list[MatterNode] | None:
    """Return unclaimed nodes created during the attempt, or None if unsure.

    None (stay blocked) when any unclaimed node has no plausible millisecond
    created_at, because then it cannot be ruled in or out.
    """
    window = timedelta(seconds=attempt.window_seconds or SHARE_TIMEOUT_DEFAULT)
    low = (attempt.since - RECONCILE_SKEW_BEFORE).timestamp() * 1000
    high = (
        attempt.since + window + ADD_GRACE + RECONCILE_SLACK_AFTER
    ).timestamp() * 1000
    found: list[MatterNode] = []
    for node in nodes:
        if node.node_id in claimed:
            continue
        created = node.created_at
        if created is None or not _MS_MIN <= created < _MS_MAX:
            return None
        if low <= created <= high:
            found.append(node)
    return found


def _reauth_reason(err: BaseException) -> str | None:
    """Return the reauth translation key for auth and certificate errors."""
    cause = err.cause if isinstance(err, UnifiAddOutcomeUnknown) else err
    if isinstance(cause, UnifiCertificateChanged):
        return "certificate_changed"
    if isinstance(cause, UnifiAuthError):
        return "invalid_auth"
    return None


FABRIC_UNKNOWN_BLOCK = (
    "Home Assistant's Matter fabric could not be identified, so stored add "
    "records cannot be tied to it. Nothing is added; reports keep running."
)
FABRIC_CHANGED_BLOCK = (
    "Home Assistant's Matter fabric changed since the last report. Run the "
    "report once so the stored records are bound again."
)
_NOT_SETTLED_MESSAGE = (
    "missing in {seen} automatic run(s) so far; an automatic add needs "
    f"{AUTO_ADD_MIN_RUNS} in a row at least "
    f"{int(AUTO_ADD_MIN_SPAN.total_seconds() // 60)} minutes apart"
)
# Why an automatic run cannot count as a debounce observation: a keyword
# (shown on the Last automatic sync sensor) and its sentence (shown in the
# not_settled message).
HOLD_BLOCKED = "blocked"
HOLD_NO_FABRIC = "no_fabric"
HOLD_UPTIME_UNKNOWN = "uptime_unknown"
HOLD_RESTARTED = "console_restarted"
HOLD_NO_NODE_LIST = "node_list_unreadable"
HOLD_EMPTY_NODE_LIST = "empty_node_list"
HOLD_MESSAGES: dict[str, str] = {
    HOLD_BLOCKED: "the report was blocked",
    HOLD_NO_FABRIC: "Home Assistant's Matter fabric is unknown",
    HOLD_UPTIME_UNKNOWN: "UniFi did not report its uptime",
    HOLD_RESTARTED: "the UniFi Network application restarted recently",
    HOLD_NO_NODE_LIST: "UniFi's Matter node list could not be read",
    HOLD_EMPTY_NODE_LIST: (
        "UniFi's Matter node list is empty while Thread clients are listed"
    ),
}
# A device with a permanent add record is never added again (issue 78: say
# so, and how to undo it).
ADD_RECORD_MESSAGE = (
    "has an add record, clear it in the integration settings if you removed "
    "it from UniFi on purpose"
)
ADD_RECORD_REPORT_MESSAGE = f"This device {ADD_RECORD_MESSAGE}."
# Re-adding a device that disappeared from UniFi (opt in). The report note and
# the write run message when the option is on: what will happen, or the one
# condition that is not met.
READD_GONE = "This device has an add record but UniFi no longer lists it."
READD_WAITING_MESSAGE = (
    f"{READD_GONE} It will be added again after {READD_MIN_RUNS} automatic "
    "reports in a row confirm it missing ({seen} so far)."
)
READD_READY_MESSAGE = f"{READD_GONE} It will be added again by the next write run."
READD_BLOCKED_MESSAGE = (
    f"{READD_GONE} It is not added again because {{why}}. To stop this "
    "for good, clear its add record in the integration settings."
)
READD_WHY: dict[str, str] = {
    "write_mode": "write mode is not api",
    "write_latched": "write mode is switched off",
    "unconfirmed": "its absence from UniFi is not confirmed",
    "unavailable": "Home Assistant shows the device as unavailable",
    "sleepy": "it is a sleepy device",
    "ignored": "it is on the ignored devices list",
    "no_evidence": (
        "it reports no IPv6 address of its own, so its absence from UniFi is not proven"
    ),
    "gave_up": (
        f"{READD_MAX_ATTEMPTS} attempts failed (see the repair issue); clear "
        "its add record in the integration settings to try again"
    ),
    "cooldown": (
        "the last attempt was less than "
        f"{int(READD_COOLDOWN.total_seconds() // 3600)} hours ago"
    ),
}
SCOPE_WRITE_BLOCK = (
    "More than one UniFi entry is set up and this entry has no Thread network "
    "scope of its own (none chosen, or the same as another entry's), so "
    "nothing is added. Choose its Thread network with Reconfigure."
)


@dataclass(frozen=True, slots=True)
class _Plan:
    report: SyncReport
    nodes: tuple[HaMatterNode, ...] = ()
    target_node_ids: frozenset[int] = field(default_factory=frozenset)
    # Home Assistant's Matter fabric for this plan, None when unknown.
    fabric: str | None = None
    # Network application uptime in seconds from sysinfo, None when unknown.
    uptime: int | None = None
    # Length of UniFi's Matter node list, None when it was not read.
    unifi_node_count: int | None = None
    client_count: int = 0
    # Nodes of another Thread network, left out of the comparison.
    excluded: tuple[HaMatterNode, ...] = ()
    # The UniFi Thread clients of this plan (the name sync reads them again).
    clients: tuple[UnifiThreadClient, ...] = ()


def _hold_for(
    blocked: bool,
    fabric: str | None,
    uptime: int | None,
    node_count: int | None,
    client_count: int,
) -> str | None:
    """Return why a run cannot be trusted (see HOLD_MESSAGES), or None."""
    if blocked:
        return HOLD_BLOCKED
    if fabric is None:
        return HOLD_NO_FABRIC
    if uptime is None:
        return HOLD_UPTIME_UNKNOWN
    if uptime < CONSOLE_MIN_UPTIME.total_seconds():
        return HOLD_RESTARTED
    if node_count is None:
        return HOLD_NO_NODE_LIST
    if node_count == 0 and client_count > 0:
        return HOLD_EMPTY_NODE_LIST
    return None


@dataclass(frozen=True, slots=True)
class _Streak:
    """Consecutive automatic runs that saw one node confirmed missing."""

    first: datetime
    runs: int
    unifi_node_count: int | None
    # Of those runs, the consecutive ones in which the node also had IPv6
    # evidence of its own (a re-add needs it, see READD_MIN_RUNS).
    evidence_runs: int = 0


def _readd_why(keyword: str) -> str:
    """Return the sentence for a re-add blocker keyword."""
    return READD_WHY.get(keyword) or HOLD_MESSAGES.get(keyword, keyword)


def _guidance(node: HaMatterNode) -> str:
    target = f"device_id {node.ha_device_id}" if node.ha_device_id else "its device"
    return (
        f"{node.name}: add it by hand. Call unifi_matter_sync.generate_share_code "
        f"with {target} and confirm true, then enter the code in the UniFi "
        "Network UI before the window expires."
    )


def _present_offline(node: HaMatterNode) -> DeviceApplyResult:
    return DeviceApplyResult(
        node, ApplyOutcome.ALREADY_PRESENT, message=PRESENT_OFFLINE_MESSAGE
    )


def _stale_fabric(
    node: HaMatterNode, message: str = STALE_UNIFI_FABRIC_MESSAGE
) -> DeviceApplyResult:
    return DeviceApplyResult(
        node,
        ApplyOutcome.STALE_UNIFI_FABRIC,
        message=message or STALE_UNIFI_FABRIC_MESSAGE,
    )


# Report states whose advice depends on whether UniFi's fabric is still on the
# device; a cached True among them is read again by a manual report.
_REFRESH_STATES = frozenset(
    {MatchState.MISSING, MatchState.STALE_UNIFI_FABRIC, MatchState.AMBIGUOUS}
)


def _cached_unifi_fabric(outcome: MatchOutcome) -> frozenset[int]:
    """Return node ids whose cached verdict holds UniFi's fabric, if they matter."""
    return frozenset(
        r.node.node_id
        for r in outcome.results
        if r.state in _REFRESH_STATES
        and r.node.unifi_fabric is True
        and r.node.fabric_cached
    )


def _unconfirm(result: MatchResult) -> MatchResult:
    if result.state is not MatchState.MISSING or result.unconfirmed:
        return result
    return replace(result, unconfirmed=True, message=NODE_LIST_UNAVAILABLE_MESSAGE)


def _apply_line(result: DeviceApplyResult) -> str:
    line = f"{display_name(result.node.name)}: {result.outcome.value}"
    if result.error_code:
        line += f" ({result.error_code})"
    if result.outcome is ApplyOutcome.ALREADY_ADDED:
        line += f", {ADD_RECORD_MESSAGE}"
    return line


def _add_record_note(result: MatchResult, added: Mapping[str, Any]) -> MatchResult:
    """Say on a MISSING row that an add record keeps it from being added."""
    if result.state is not MatchState.MISSING or result.node.key not in added:
        return result
    message = (
        f"{result.message} {ADD_RECORD_REPORT_MESSAGE}"
        if result.message
        else ADD_RECORD_REPORT_MESSAGE
    )
    return replace(result, message=message)


# A confirmed missing sleepy device (in a targeted report) can be added by
# hand with the guide (issue 9). The bulk report skips sleepy devices with
# matching.SLEEPY_MESSAGE, which names the guide too.
GUIDE_AVAILABLE_MESSAGE = (
    "Guide available: call unifi_matter_sync.guide_sleepy_device for this device."
)


def _guide_note(
    result: MatchResult, added: Mapping[str, Any], pending: Mapping[str, Any]
) -> MatchResult:
    """Say on a confirmed MISSING sleepy row that the manual add guide applies."""
    node = result.node
    if (
        result.state is not MatchState.MISSING
        or result.unconfirmed
        or not node.is_sleepy
        or node.key in added
        or node.key in pending
    ):
        return result
    message = (
        f"{result.message} {GUIDE_AVAILABLE_MESSAGE}"
        if result.message
        else GUIDE_AVAILABLE_MESSAGE
    )
    return replace(result, message=message)


class SyncManager:
    """Build reports comparing HA Matter nodes with UniFi, and apply them."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: UnifiClientProtocol,
        store: MappingStore,
        options: Mapping[str, Any],
        entry_data: Mapping[str, Any] | None = None,
        options_updater: Callable[[dict[str, Any]], None] | None = None,
        tracker: MissingTracker | None = None,
        *,
        ids: EntryIds = LEGACY_IDS,
        scope: Callable[[], ScopeView] | None = None,
    ) -> None:
        """Initialize the manager.

        scope returns the entry's current ScopeView (read on every run, so
        adding or removing another entry takes effect without a reload);
        without it every node is in scope, as with a single entry.
        """
        self._hass = hass
        self._ids = ids
        self._scope_view: Callable[[], ScopeView] = scope or (lambda: UNSCOPED)
        self._client = client
        self._store = store
        self._options = options
        self._entry_data: Mapping[str, Any] = entry_data or {}
        self._options_updater = options_updater
        self._tracker = tracker
        self._lock = asyncio.Lock()
        # In memory only; dropped with the manager and cleared on unload.
        self._fabrics = matter_source.FabricReader()
        self._exclusive = False
        # Blocked reason of the last published report notification. In memory
        # only: the missing set it is compared with is in the store.
        self._published_blocked: str | None = None
        # Per node key, the keyed tag of the last four digits of the code sent
        # in this process (see unifi.api.manual_code_tag). Memory only: never
        # stored, logged or shown; lost on restart, which keeps an unmatched
        # attempt blocked.
        self._code_tags: dict[str, str] = {}
        # Debounce of automatic adds, per node key of _streak_fabric. Memory
        # only: a restart starts every streak again (the cautious way).
        self._streaks: dict[str, _Streak] = {}
        self._streak_fabric: str | None = None
        self._auto_hold: str | None = None
        # Set when UniFi refused the name PUT (403, 404, 405): no further name
        # change is sent until the entry is reloaded. Memory only.
        self._name_refused: str | None = None
        # The last name sync call of this process, kept for diagnostics.
        self.last_name_sync: name_sync.NameSyncReport | None = None

    @property
    def ids(self) -> EntryIds:
        """Return the entry's repair issue and notification ids."""
        return self._ids

    def scope(self) -> ScopeView:
        """Return the entry's current Thread network scope view."""
        return self._scope_view()

    def clear_streaks(self) -> None:
        """Forget every debounce streak (the scope changed: new observations)."""
        self._streaks = {}

    def ownership(self, node: HaMatterNode) -> Ownership:
        """Return whether this entry is responsible for a node."""
        return self.scope().classify(node.thread_network, node.thread_ext_pan_id)

    def scope_write_block(self) -> str | None:
        """Return why this entry may not write because of its scope."""
        return self.scope().write_block()

    def _sync_scope_issue(self, view: ScopeView) -> None:
        async_sync_scope_issue(self._hass, view.write_block(), self._ids)

    def clear_fabric_cache(self) -> None:
        """Forget every cached fabric table result."""
        self._fabrics.clear()

    def _fabric_wanted(self, targets: frozenset[int]) -> Callable[[HaMatterNode], bool]:
        """Return which nodes need a fabric read for a report.

        Only nodes that can end up missing (and so feed the counts) are read.
        Sleepy and unavailable nodes are read only when explicitly targeted.
        """
        ignored = frozenset(self._options.get(OPT_IGNORED_DEVICES, []))

        def wanted(node: HaMatterNode) -> bool:
            if node.node_id in targets:
                return True
            if node.is_sleepy or not node.available:
                return False
            return not (
                node.is_bridge
                or node.is_test_node
                or not node.is_thread
                or node.key in ignored
            )

        return wanted

    def update_options(self, options: Mapping[str, Any]) -> None:
        """Replace the options snapshot used by the next plan."""
        if options.get(OPT_READD_DISAPPEARED, False) and not self._options.get(
            OPT_READD_DISAPPEARED, False
        ):
            # Switched on now: reports seen before it was on do not count.
            self.clear_streaks()
        self._options = options

    def _set_options(self, options: dict[str, Any]) -> None:
        self._options = options
        if self._options_updater is not None:
            self._options_updater(options)

    @property
    def busy(self) -> bool:
        """Return True while a report, write run or share holds the lock."""
        return self._lock.locked()

    @property
    def write_running(self) -> bool:
        """Return True while a write run or a share holds the lock."""
        return self._exclusive

    @asynccontextmanager
    async def async_exclusive(self) -> AsyncIterator[None]:
        """Hold the lock without waiting; refuse when anything else holds it.

        Also takes the process wide write lock, so a write of another entry
        refuses this one (and the other way round).
        """
        if self._lock.locked():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="sync_in_progress"
            )
        if write_lock(self._hass).locked():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="write_running_elsewhere"
            )
        # Both locks are free and nothing awaits in between, so neither
        # acquire below waits.
        async with self._lock, write_lock(self._hass):
            self._exclusive = True
            try:
                yield
            finally:
                self._exclusive = False

    async def async_match_for_health(
        self, clients: Sequence[UnifiThreadClient]
    ) -> MatchOutcome:
        """Match HA nodes against a UniFi client list for the health sensors.

        Same matcher and mappings as the report, but read only: nothing is
        learned or stored, no notification is published and the UniFi Matter
        node list is not read. Raises HomeAssistantError when Matter is not
        available.
        """
        nodes = await matter_source.async_get_nodes(
            self._hass,
            self._options.get(OPT_SLEEPY_MODELS, list(DEFAULT_SLEEPY_MODELS)),
        )
        view = self.scope()
        self._sync_scope_issue(view)
        # Nodes of another entry's Thread network get no health entities here.
        nodes, _ = split_nodes(nodes, view)
        # Records of another fabric never apply; the change itself is
        # handled (and stored) by the next report.
        scoped = self._store.scoped_to(matter_source.current_fabric(self._hass))
        return match_nodes(
            nodes, clients, self._match_config(None, frozenset(), scoped=scoped)
        )

    @property
    def write_mode(self) -> str:
        """Return the configured write mode (options win over entry data)."""
        return str(
            self._options.get(
                CONF_WRITE_MODE,
                self._entry_data.get(CONF_WRITE_MODE, WRITE_MODE_REPORT_ONLY),
            )
        )

    @property
    def write_enabled(self) -> bool:
        """Return True when write mode is api and not latched off."""
        return self.write_mode == WRITE_MODE_API and self._store.write_latch is None

    def check_write_allowed(self) -> None:
        """Raise a translated ServiceValidationError unless writes are allowed."""
        if self.write_mode != WRITE_MODE_API:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="write_mode_not_enabled"
            )
        if (latch := self._store.write_latch) is not None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="write_latched",
                translation_placeholders={
                    "reason": latch["reason"],
                    "version": latch["version"],
                },
            )
        if (block := self.scope_write_block()) is not None:
            # More than one entry: unknown scope means unknown evidence.
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key=block
            )

    def _publish(
        self, report: SyncReport, automatic: bool, attempted: bool = False
    ) -> None:
        """Publish the report notification, for automatic runs only on change.

        Manual runs (button, sync service) always update it. An automatic run
        updates it only when an add was attempted, the blocked reason changed
        or the missing set changed (compared with the stored set before the
        tracker updates it), so a dismissed notification does not come back
        on every interval. Call before MissingTracker.async_report.
        """
        if automatic and not attempted and not self._report_changed(report):
            return
        self._published_blocked = report.blocked_reason
        async_publish_report(self._hass, report, self._ids)

    def _report_changed(self, report: SyncReport) -> bool:
        """Return True when the report differs from the published one."""
        if report.blocked_reason != self._published_blocked:
            return True
        if report.blocked_reason:
            return False
        missing = frozenset(
            r.node.key for r in report.results if r.state is MatchState.MISSING
        )
        return missing != self._store.last_missing

    async def async_plan(
        self, target_device_id: str | None = None, *, automatic: bool = False
    ) -> SyncReport:
        """Compare HA and UniFi and publish the report. Never writes anywhere."""
        async with self._lock:
            target_node_id = (
                matter_source.node_id_for_device(self._hass, target_device_id)
                if target_device_id
                else None
            )
            # A manual report reads cached UniFi fabric verdicts of missing,
            # stale and ambiguous devices again; automatic runs use the cache.
            plan = await self._async_build(
                target_device_id, target_node_id, refresh=not automatic
            )
            if automatic:
                self._auto_observe(plan, dt_util.utcnow())
            self._publish(plan.report, automatic)
            if self._tracker is not None:
                await self._tracker.async_report(plan.report)
            return plan.report

    async def async_inspect(self, target_device_id: str) -> SyncReport:
        """Build a targeted report that changes nothing (sleepy guide, issue 9).

        Same evidence as a manual report for that device (fresh fabric read
        of cached UniFi verdicts, the UniFi node list), but nothing is
        published, learned, bound, stored or tracked, and only the existing
        UniFi read requests are sent. Refused while a write run or a share
        holds the lock. A report whose records cannot be tied to the current
        Matter fabric is blocked.
        """
        if self.write_running:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="sync_in_progress"
            )
        async with self._lock:
            target_node_id = matter_source.node_id_for_device(
                self._hass, target_device_id
            )
            plan = await self._async_build(
                target_device_id, target_node_id, refresh=True, read_only=True
            )
            report = plan.report
            if report.blocked_reason:
                return report
            if plan.fabric is None:
                return replace(report, blocked_reason=FABRIC_UNKNOWN_BLOCK)
            if self._store.fabric not in (None, plan.fabric):
                return replace(report, blocked_reason=FABRIC_CHANGED_BLOCK)
            return report

    def record_block(self, node: HaMatterNode) -> str | None:
        """Return which stored record of a node rules out a manual add guide."""
        if node.key in self._store.added:
            return "add_record"
        if node.key in self._store.pending:
            return "pending_attempt"
        if node.key in self._store.mappings:
            return "stored_mapping"
        return None

    def _match_config(
        self,
        target_node_id: int | None,
        target_node_ids: frozenset[int],
        *,
        scoped: bool = True,
    ) -> MatchConfig:
        options = self._options
        return MatchConfig(
            manual_mappings=dict(options.get(OPT_MANUAL_MAPPINGS, {})),
            stored_mappings=self._store.mappings if scoped else {},
            ignored=frozenset(options.get(OPT_IGNORED_DEVICES, [])),
            targeted_node_id=target_node_id,
            targeted_node_ids=target_node_ids,
            now=dt_util.utcnow(),
            added_keys=frozenset(self._store.added) if scoped else frozenset(),
        )

    async def _async_bind_fabric(self, fabric: str | None, version: str) -> None:
        """Tie the stored records to the current Matter fabric.

        A change of fabric (a Matter server reset or reinstall) keeps the
        old records but stops applying them, forgets every in memory per
        node state, and latches write mode when writes are or were in use,
        so the user reviews mappings before anything is added again.
        """
        if not await self._store.async_bind_fabric(fabric):
            return
        self._fabrics.clear()
        self._code_tags.clear()
        self._streaks.clear()
        _LOGGER.warning("Home Assistant's Matter fabric changed")
        if (
            self.write_mode == WRITE_MODE_API or self._store.has_write_history
        ) and self._store.write_latch is None:
            await self.async_latch(LATCH_FABRIC_CHANGED, version)

    async def _async_learn(self, outcome: MatchOutcome, fabric: str | None) -> None:
        """Drop stored mappings that address evidence contradicts, then learn.

        Nothing is stored while the fabric is unknown: a record could not be
        tied to the fabric its node id belongs to.
        """
        if fabric is None:
            return
        if outcome.contradicted_mappings:
            removed = await self._store.async_drop_mappings(
                outcome.contradicted_mappings
            )
            if removed:
                _LOGGER.info(
                    "Removed %s stored mapping(s) that address evidence contradicts",
                    removed,
                )
        learned = {
            r.node.key: r.thread_client_id
            for r in outcome.results
            if r.strength in _LEARNED and r.thread_client_id
        }
        await self._store.async_update(learned)

    async def _async_plan_nodes(self) -> list[MatterNode] | None:
        """Read the UniFi Matter node list for planning, or None.

        Plan time only: any failure (403, 404, 405, an unknown shape or
        status, a connection error) degrades to today's behaviour. It never
        raises and never latches write mode; the write path keeps its own
        strict read. Only the error class is logged.
        """
        try:
            return await self._client.async_list_matter_nodes()
        except Exception as err:  # noqa: BLE001 - degrade, never raise
            _LOGGER.debug("Matter node list not available: %s", type(err).__name__)
            return None

    async def _async_build(
        self,
        target_device_id: str | None,
        target_node_id: int | None = None,
        target_node_ids: frozenset[int] = frozenset(),
        *,
        for_write: bool = False,
        refresh: bool = False,
        read_only: bool = False,
    ) -> _Plan:
        """Build a plan. refresh=True only for a manual report (issue 75).

        read_only=True (the sleepy device guide, issue 9) changes nothing:
        no repair issue is created or deleted, the fabric is not bound and
        no mapping is learned or dropped.
        """
        options = self._options
        info = await self._client.async_get_controller_info()
        warnings: list[str] = []
        report_allowed = report_allowed_versions()
        if info.version not in report_allowed:
            if not read_only:
                ir.async_create_issue(
                    self._hass,
                    DOMAIN,
                    self._ids.issue(ISSUE_UNTESTED_VERSION),
                    is_fixable=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key=ISSUE_UNTESTED_VERSION,
                    translation_placeholders=self._ids.placeholders(
                        version=info.version,
                        tested=", ".join(sorted(report_allowed)),
                    ),
                )
            if not options.get(OPT_ALLOW_UNTESTED_VERSION, False):
                return _Plan(
                    SyncReport(
                        created_at=dt_util.utcnow(),
                        controller_version=info.version,
                        blocked_reason=(
                            f"UniFi Network {info.version} is untested. Enable "
                            "'allow untested version' in the options to run the "
                            "report."
                        ),
                        targeted_device_id=target_device_id,
                    )
                )
            warnings.append(f"UniFi Network {info.version} is untested.")
        elif not read_only:
            ir.async_delete_issue(
                self._hass, DOMAIN, self._ids.issue(ISSUE_UNTESTED_VERSION)
            )

        clients = await self._client.async_list_thread_clients()
        unifi_nodes = await self._async_plan_nodes()
        nodes = await matter_source.async_get_nodes(
            self._hass, options.get(OPT_SLEEPY_MODELS, list(DEFAULT_SLEEPY_MODELS))
        )
        # Issue 16: nodes of another entry's Thread network are left out
        # before anything is read from a device or compared.
        view = self.scope()
        nodes, excluded = split_nodes(nodes, view)
        if not read_only:
            self._sync_scope_issue(view)
        fabric = matter_source.current_fabric(self._hass)
        if not read_only:
            await self._async_bind_fabric(fabric, info.version)
        targets = target_node_ids | (
            {target_node_id} if target_node_id is not None else set()
        )
        if any(n.node_id in targets for n in excluded):
            warnings.append(
                "The selected device is on another Thread network than this "
                "entry's scope, so this entry does not compare it."
            )
        nodes = await self._fabrics.async_update_nodes(
            self._hass, nodes, self._fabric_wanted(frozenset(targets))
        )
        config = self._match_config(target_node_id, target_node_ids)
        outcome = match_nodes(
            nodes, clients, config, unifi_nodes, self._client.non_thread_client_ids()
        )
        if refresh and (recheck := _cached_unifi_fabric(outcome)):
            # Manual report (issue 75): read those devices again so a fabric
            # the user just removed is not reported from the cache.
            nodes = await self._fabrics.async_refresh_nodes(
                self._hass, nodes, lambda n: n.node_id in recheck
            )
            outcome = match_nodes(
                nodes,
                clients,
                config,
                unifi_nodes,
                self._client.non_thread_client_ids(),
            )
        if not read_only:
            await self._async_learn(outcome, fabric)

        # A missing or stale verdict about a node another entry may own is
        # not evidence (issue 16).
        results = apply_scope(outcome.results, view)
        if unifi_nodes is None and not for_write:
            # Without the node list the orphan rule could not run: a missing
            # row is not confirmed, so it is reported but never added. A write
            # run instead reads the list strictly before any window (and fails
            # or latches there), so its candidates are kept for that read.
            results = tuple(_unconfirm(r) for r in results)
        added = self._store.added
        if not read_only:
            await self._async_sync_readd(results)
        note_now = dt_util.utcnow()
        note_hold = _hold_for(
            False,
            fabric,
            info.uptime,
            len(unifi_nodes) if unifi_nodes is not None else None,
            len(clients),
        )
        results = tuple(self._record_note(r, note_hold, note_now) for r in results)
        pending = self._store.pending
        results = tuple(_guide_note(r, added, pending) for r in results)
        only_in_unifi = outcome.only_in_unifi
        if target_node_id is not None:
            results = tuple(r for r in results if r.node.node_id == target_node_id)
            only_in_unifi = ()
        name_rows = (
            name_sync.plan_names(
                results,
                unifi_nodes,
                clients,
            )
            if options.get(OPT_NAME_SYNC, False) and unifi_nodes is not None
            else None
        )
        return _Plan(
            SyncReport(
                created_at=dt_util.utcnow(),
                controller_version=info.version,
                results=results,
                only_in_unifi=only_in_unifi,
                targeted_device_id=target_device_id,
                warnings=tuple(warnings),
                ipv6_evidence=outcome.ipv6_evidence,
                orphan_nodes=outcome.orphan_nodes,
                node_list_available=unifi_nodes is not None,
                fabric_evidence=outcome.fabric_evidence,
                node_client_ids=outcome.node_client_ids,
                out_of_scope=sum(1 for n in excluded if n.is_thread),
                name_rows=name_rows,
            ),
            nodes=tuple(nodes),
            target_node_ids=target_node_ids,
            fabric=fabric,
            uptime=info.uptime,
            unifi_node_count=len(unifi_nodes) if unifi_nodes is not None else None,
            client_count=len(clients),
            excluded=tuple(excluded),
            clients=tuple(clients),
        )

    # --------------------------------------------------------------- debounce

    @staticmethod
    def _hold_reason(plan: _Plan) -> str | None:
        """Return why this run cannot count as an automatic observation."""
        return _hold_for(
            plan.report.blocked_reason is not None,
            plan.fabric,
            plan.uptime,
            plan.unifi_node_count,
            plan.client_count,
        )

    @property
    def auto_hold(self) -> str | None:
        """Return the hold keyword of the last automatic observation."""
        return self._auto_hold

    def auto_observations(self, key: str) -> tuple[int, datetime | None]:
        """Return a node's consecutive automatic observations and the first.

        For a device waiting to be re-added the count is of the runs in which
        it also had IPv6 evidence of its own, as a re-add needs.
        """
        streak = self._streaks.get(key)
        if streak is None:
            return 0, None
        return (
            streak.evidence_runs if self.readd_waiting(key) else streak.runs,
            streak.first,
        )

    def add_skip_reason(
        self, result: MatchResult, now: datetime
    ) -> DeviceApplyResult | None:
        """Return why a MISSING row would not be added, or None (read only)."""
        readd, gated = self._readd_gate(result, self._auto_hold, now)
        if gated is not None:
            return gated
        return self._skip_reason(result, now, readd=readd)

    def readd_waiting(self, key: str) -> bool:
        """Return True when a device with an add record is waiting to be re-added."""
        return key in self._store.added and bool(
            self._options.get(OPT_READD_DISAPPEARED, False)
        )

    def _auto_observe(self, plan: _Plan, now: datetime) -> str | None:
        """Record one automatic run in the debounce. Returns a hold reason.

        A run that cannot be trusted (see _hold_reason) ends every streak.
        Otherwise a node confirmed missing (MISSING and not unconfirmed)
        continues its streak when the UniFi node count is unchanged and the
        console has not restarted since the streak began; any other node's
        streak ends.
        """
        hold = self._hold_reason(plan)
        self._auto_hold = hold
        if hold is not None or plan.fabric != self._streak_fabric:
            self._streaks = {}
            self._streak_fabric = plan.fabric
        if hold is not None:
            return hold
        streaks: dict[str, _Streak] = {}
        for result in plan.report.results:
            if result.state is not MatchState.MISSING or result.unconfirmed:
                continue
            key = result.node.key
            previous = self._streaks.get(key)
            evidence = 1 if result.own_evidence else 0
            if (
                previous is not None
                and previous.unifi_node_count == plan.unifi_node_count
                and plan.uptime is not None
                and plan.uptime >= (now - previous.first).total_seconds()
            ):
                streaks[key] = replace(
                    previous,
                    runs=previous.runs + 1,
                    evidence_runs=(previous.evidence_runs + 1) * evidence,
                )
            else:
                streaks[key] = _Streak(now, 1, plan.unifi_node_count, evidence)
        self._streaks = streaks
        return None

    # ---------------------------------------------- re-add after disappearing

    def _readd_blocker(
        self, result: MatchResult, hold: str | None, now: datetime
    ) -> str | None:
        """Return the first re-add condition that is not met, or None.

        The keyword is a READD_WHY or a HOLD_MESSAGES key. The debounce
        (READD_MIN_RUNS reports) is checked separately, see _readd_settled.
        """
        node = result.node
        if self.write_mode != WRITE_MODE_API:
            return "write_mode"
        if self._store.write_latch is not None:
            return "write_latched"
        if hold is not None:
            return hold
        if result.unconfirmed:
            return "unconfirmed"
        if not node.available:
            return "unavailable"
        if node.is_sleepy:
            return "sleepy"
        if node.key in self._options.get(OPT_IGNORED_DEVICES, []):
            return "ignored"
        if not result.own_evidence:
            return "no_evidence"
        state = self._store.readd.get(node.key)
        if state is not None:
            if state.attempts >= READD_MAX_ATTEMPTS:
                return "gave_up"
            if now - state.last_attempt < READD_COOLDOWN:
                return "cooldown"
        return None

    def _readd_settled(
        self, node: HaMatterNode, now: datetime
    ) -> DeviceApplyResult | None:
        """Return NOT_SETTLED unless the device was missing in enough reports."""
        streak = self._streaks.get(node.key)
        seen = streak.evidence_runs if streak is not None else 0
        if (
            streak is not None
            and seen >= READD_MIN_RUNS
            and now - streak.first >= AUTO_ADD_MIN_SPAN
        ):
            return None
        return DeviceApplyResult(
            node,
            ApplyOutcome.NOT_SETTLED,
            message=READD_WAITING_MESSAGE.format(seen=seen),
        )

    def _readd_gate(
        self, result: MatchResult, hold: str | None, now: datetime
    ) -> tuple[bool, DeviceApplyResult | None]:
        """Decide a MISSING device with an add record: (re-add, skip result).

        (False, None): the re-add option does not apply, or the row is one the
        normal skip reasons explain better (not confirmed, manual mapping), so
        the caller carries on as before. (False, result): not added, with the
        reason. (True, None): every condition is met, the device is added
        again, still through every guard of the normal add.
        """
        node = result.node
        record = self._store.added.get(node.key)
        if (
            record is None
            or not self._options.get(OPT_READD_DISAPPEARED, False)
            or result.unconfirmed
            or result.strength is MatchStrength.MANUAL
        ):
            return False, None
        if (why := self._readd_blocker(result, hold, now)) is not None:
            return False, DeviceApplyResult(
                node,
                ApplyOutcome.ALREADY_ADDED,
                unifi_node_id=record.unifi_node_id,
                message=READD_BLOCKED_MESSAGE.format(why=_readd_why(why)),
            )
        if (unsettled := self._readd_settled(node, now)) is not None:
            return False, unsettled
        return True, None

    def _record_note(
        self, result: MatchResult, hold: str | None, now: datetime
    ) -> MatchResult:
        """Say on a MISSING row with an add record what happens to it."""
        if (
            result.state is not MatchState.MISSING
            or result.node.key not in self._store.added
        ):
            return result
        if not self._options.get(OPT_READD_DISAPPEARED, False):
            return _add_record_note(result, self._store.added)
        if (why := self._readd_blocker(result, hold, now)) is not None:
            note = READD_BLOCKED_MESSAGE.format(why=_readd_why(why))
        elif self._readd_settled(result.node, now) is None:
            note = READD_READY_MESSAGE
        else:
            streak = self._streaks.get(result.node.key)
            seen = streak.evidence_runs if streak is not None else 0
            note = READD_WAITING_MESSAGE.format(seen=seen)
        message = f"{result.message} {note}" if result.message else note
        return replace(result, message=message)

    async def _async_sync_readd(self, results: Sequence[MatchResult]) -> None:
        """Keep the re-add state and its repair issues in step with the report.

        A device that is matched again, or whose add record is gone (cleared
        in the settings), forgets its attempts and its repair issue. A device
        whose attempts ran out keeps its issue, which is raised again here
        because the issue registry does not persist it across a restart.
        """
        readd = self._store.readd
        if not readd:
            return
        by_key = {r.node.key: r for r in results}
        for key, state in readd.items():
            result = by_key.get(key)
            if key not in self._store.added or (
                result is not None and result.state is MatchState.MATCHED
            ):
                await self._store.async_clear_readd(key)
                async_delete_readd_issue(self._hass, key, self._ids)
            elif state.attempts >= READD_MAX_ATTEMPTS:
                async_create_readd_issue(
                    self._hass,
                    key,
                    display_name(result.node.name) if result else f"node {key}",
                    state.last_outcome,
                    state.last_code,
                    state.attempts,
                    self._ids,
                )

    async def _async_after_readd(
        self, node: HaMatterNode, outcome: DeviceApplyResult, before: int
    ) -> None:
        """Note why a re-add attempt failed, and give up after the last one."""
        state = self._store.readd.get(node.key)
        if (
            state is None
            or state.attempts <= before
            or outcome.outcome is ApplyOutcome.ADDED
        ):
            return
        code = sanitize_error_code(outcome.error_code)
        await self._store.async_note_readd_failure(
            node.key, outcome.outcome.value, code
        )
        if state.attempts >= READD_MAX_ATTEMPTS:
            async_create_readd_issue(
                self._hass,
                node.key,
                display_name(node.name),
                outcome.outcome.value,
                code,
                state.attempts,
                self._ids,
            )
            _LOGGER.warning("Re-adding a device was given up after repeated failures")

    def _settled(self, node: HaMatterNode, now: datetime) -> DeviceApplyResult | None:
        """Return NOT_SETTLED unless the node's absence is settled."""
        streak = self._streaks.get(node.key)
        if (
            streak is not None
            and streak.runs >= AUTO_ADD_MIN_RUNS
            and now - streak.first >= AUTO_ADD_MIN_SPAN
        ):
            return None
        return DeviceApplyResult(
            node,
            ApplyOutcome.NOT_SETTLED,
            message=_NOT_SETTLED_MESSAGE.format(
                seen=streak.runs if streak is not None else 0
            ),
        )

    # ------------------------------------------------- stale fabric removal

    async def async_remove_stale_fabric(
        self, device_id: str, *, confirm: bool, dry_run: bool
    ) -> fabric_removal.FabricRemovalReport:
        """Remove UniFi's stale fabric from ONE device (issue 15). Guarded.

        Called only by the remove_stale_fabric service, never by a report,
        a write run or the automatic sync. Every check raises a translated
        refusal before anything is sent to the device:
        - the opt in option and the only UniFi console option are on, and confirm is True unless dry_run;
        - one explicit device id of Home Assistant's Matter fabric, with the
          stored records bound to that fabric;
        - nothing else holds the lock;
        - the device is stale_unifi_fabric in a match computed now: fresh
          UniFi client list, strict UniFi node list, a fresh unfiltered
          fabric table read; not sleepy, available, no pending attempt and
          no add record;
        - the fabric is chosen by fabric_removal.select_unifi_fabric.
        Then ONE RemoveFabric is sent (never retried), the table is read
        again and the verified result is returned. No UniFi request is made
        after the eligibility reads.
        """
        if not self._options.get(OPT_ALLOW_FABRIC_REMOVAL, False):
            raise fabric_removal.refuse("disabled")
        if not dry_run and confirm is not True:
            raise fabric_removal.refuse("confirm_required")
        if not isinstance(device_id, str) or not device_id.strip():
            raise fabric_removal.refuse("device_required")
        if not dry_run:
            # Irreversible: same write mode, latch and scope rules as an add.
            self.check_write_allowed()
        async with self.async_exclusive():
            return await self._async_remove_stale_fabric_locked(
                device_id, dry_run=dry_run
            )

    async def _async_remove_stale_fabric_locked(
        self, device_id: str, *, dry_run: bool
    ) -> fabric_removal.FabricRemovalReport:
        hass = self._hass
        # Irreversible and acts on the whole node: a child device (one socket
        # of a power strip, issue 159) is refused, never resolved to its node.
        if matter_source.is_child_device(hass, device_id):
            raise fabric_removal.refuse("child_device")
        # Refuses a device that is not Matter or belongs to another fabric.
        node_id = matter_source.node_id_for_device(hass, device_id)
        fabric = matter_source.current_fabric(hass)
        if fabric is None or self._store.fabric != fabric:
            raise fabric_removal.refuse("ha_fabric_unknown")
        if not matter_source.fabric_removal_supported(hass):
            raise fabric_removal.refuse("unsupported")
        info = await self._client.async_get_controller_info()
        # The read tier gate holds for a dry run and a real removal alike.
        if info.version not in report_allowed_versions() and not self._options.get(
            OPT_ALLOW_UNTESTED_VERSION, False
        ):
            raise fabric_removal.refuse("untested_version", version=str(info.version))
        if not dry_run and self._untested_write_block(info.version) is not None:
            # The version bound write toggle, as for every other write.
            raise fabric_removal.refuse(
                "untested_version_write", version=str(info.version)
            )
        if info.uptime is None or info.uptime < CONSOLE_MIN_UPTIME.total_seconds():
            # Same settling rule as the automatic add (see _hold_reason).
            raise fabric_removal.refuse("console_unsettled")
        clients = await self._client.async_list_thread_clients()
        # Strict: an error propagates, so the absence is always proven here.
        unifi_nodes = await self._client.async_list_matter_nodes()
        nodes = await matter_source.async_get_nodes(
            hass, self._options.get(OPT_SLEEPY_MODELS, list(DEFAULT_SLEEPY_MODELS))
        )
        node = next((n for n in nodes if n.node_id == node_id), None)
        if node is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="device_not_matter"
            )
        if self.ownership(node) is not Ownership.IN:
            # Another console may list it: its absence here proves nothing.
            raise fabric_removal.refuse("out_of_scope")
        if not unifi_nodes and clients:
            # Thread clients are listed but no Matter node: a partial load.
            raise fabric_removal.refuse("node_list_empty")
        # A fabric table cannot tell which UniFi console owns a UniFi fabric
        # (issue 115): fail closed unless the user stated it is the only one
        # and no other entry could be the owner.
        if not self._options.get(OPT_ONLY_UNIFI_CONSOLE, False):
            raise fabric_removal.refuse("only_console_unconfirmed")
        if len(hass.config_entries.async_entries(DOMAIN)) > 1:
            raise fabric_removal.refuse("several_entries")
        if not node.available:
            raise fabric_removal.refuse("unavailable")
        if node.is_sleepy:
            raise fabric_removal.refuse("sleepy")
        if node.key in self._store.pending:
            raise fabric_removal.refuse("pending")
        if node.key in self._store.added:
            raise fabric_removal.refuse("add_record")
        table = await matter_source.async_read_fabric_table(hass, node_id)
        if table is None or table.unifi_fabric is None:
            raise fabric_removal.refuse("table_unknown")
        nodes = [
            replace(
                n,
                unifi_fabric=table.unifi_fabric,
                fabric_count=table.fabric_count,
                fabric_cached=False,
            )
            if n.node_id == node_id
            else n
            for n in nodes
        ]
        outcome = match_nodes(
            nodes,
            clients,
            self._match_config(node_id, frozenset()),
            unifi_nodes,
            self._client.non_thread_client_ids(),
        )
        result = next((r for r in outcome.results if r.node.node_id == node_id), None)
        if (
            result is None
            or result.state is not MatchState.STALE_UNIFI_FABRIC
            or result.unconfirmed
        ):
            raise fabric_removal.refuse(
                "not_stale",
                state=result.state.value if result is not None else "unknown",
            )
        index, own_index = fabric_removal.select_unifi_fabric(table)
        name = display_name(node.name)
        if dry_run:
            return fabric_removal.FabricRemovalReport(
                name, fabric_removal.RemovalResult.WOULD_REMOVE
            )
        _LOGGER.warning("Removing a stale UniFi fabric from device %s", name)
        error = await matter_source.async_remove_fabric(hass, node_id, index)
        # Whatever happened, the cached verdict is out of date now.
        self._fabrics.forget(node_id)
        after = await matter_source.async_read_fabric_table(hass, node_id)
        verdict = fabric_removal.verify_removed(after, own_index)
        _LOGGER.warning(
            "Stale UniFi fabric removal on device %s (entry %s): %s%s",
            name,
            self._ids.entry_id,
            verdict.value,
            f" ({error})" if error else "",
        )
        # Durable, queryable record (logbook, automations): no index or id.
        hass.bus.async_fire(
            EVENT_FABRIC_REMOVED,
            {
                "entry_id": self._ids.entry_id,
                "device": name,
                "result": verdict.value,
                "error": error,
            },
        )
        return fabric_removal.FabricRemovalReport(name, verdict, error)

    # --------------------------------------------------------------- name sync

    async def async_sync_names(
        self, device_id: str | None, *, confirm: bool, dry_run: bool
    ) -> name_sync.NameSyncReport:
        """Copy Home Assistant device names to UniFi (issue 12). Guarded.

        Home Assistant is the master: every matched device whose UniFi name
        differs gets the Home Assistant name, a set UniFi name included.
        Called only by the sync_names service, never by a report, a write run
        or the automatic sync. Refusals are translated and nothing is sent:
        - the name_sync option is on;
        - a real run needs confirm True, write mode api, no latch, a
          single clear scope and no earlier refusal of the name PUT;
        - nothing else holds the lock (also the process wide write lock).
        A dry run only reads. A real run renames the named device, else every
        device that differs, one after the other under the lock. Before each
        PUT the node list is read again; each PUT is sent once and never
        retried; the run stops at the first refusal or unexpected answer; the
        node list is read again afterwards and each node is judged by it.
        """
        if not self._options.get(OPT_NAME_SYNC, False):
            raise name_sync.refuse("disabled")
        if not dry_run:
            if confirm is not True:
                raise name_sync.refuse("confirm_required")
            self.check_write_allowed()
            if self._name_refused is not None:
                raise name_sync.refuse("refused", reason=self._name_refused)
        async with self.async_exclusive():
            return await self._async_sync_names_locked(device_id, dry_run=dry_run)

    async def _async_sync_names_locked(
        self, device_id: str | None, *, dry_run: bool
    ) -> name_sync.NameSyncReport:
        target = (
            matter_source.node_id_for_device(self._hass, device_id)
            if device_id
            else None
        )
        plan = await self._async_build(device_id, target, read_only=True)
        blocked = plan.report.blocked_reason
        if not blocked and plan.fabric is None:
            blocked = FABRIC_UNKNOWN_BLOCK
        if not blocked and self._store.fabric not in (None, plan.fabric):
            blocked = FABRIC_CHANGED_BLOCK
        if not blocked and not dry_run:
            blocked = self._untested_write_block(plan.report.controller_version)
        if blocked:
            raise name_sync.refuse("blocked", reason=plain_text(blocked))
        rows = plan.report.name_rows
        if rows is None:
            raise name_sync.refuse("node_list_unavailable")
        todo = name_sync.pending_renames(rows, target)
        if not todo:
            return self._remember_names(
                name_sync.NameSyncReport(
                    name_sync.NameResult.NOTHING_TO_DO, dry_run, rows
                )
            )
        if dry_run:
            return self._remember_names(
                name_sync.NameSyncReport(
                    name_sync.NameResult.WOULD_RENAME, dry_run, rows
                )
            )
        return await self._async_send_names(plan, rows, todo)

    async def _async_send_names(
        self,
        plan: _Plan,
        rows: tuple[NameRow, ...],
        todo: list[NameRow],
    ) -> name_sync.NameSyncReport:
        """Send the name PUTs one by one, read back and say what happened."""
        results: dict[int, tuple[name_sync.NameResult | None, str | None]] = {}
        sent: dict[int, NameRow] = {}
        stopped = False
        for row in todo:
            if stopped:
                results[row.node.node_id] = (name_sync.NameResult.NOT_ATTEMPTED, None)
                continue
            # Read again right before each PUT (strict): the plan may be old.
            fresh = next(
                (
                    r
                    for r in name_sync.plan_names(
                        plan.report.results,
                        await self._client.async_list_matter_nodes(),
                        plan.clients,
                    )
                    if r.node.node_id == row.node.node_id
                ),
                None,
            )
            if (
                fresh is None
                or fresh.action is not NameAction.WOULD_RENAME
                or fresh.unifi_node_id != row.unifi_node_id
                or fresh.ha_name != row.ha_name
            ):
                results[row.node.node_id] = (
                    name_sync.NameResult.CHANGED_SINCE_PREVIEW,
                    None,
                )
                continue
            row = fresh
            unifi_node_id = row.unifi_node_id
            if unifi_node_id is None:  # pragma: no cover - a rename row has one
                continue
            _LOGGER.warning(
                "Renaming UniFi Matter node (entry %s) from %.100r to %.100r",
                self._ids.entry_id,
                row.unifi_name,
                row.ha_name,
            )
            error: str | None = None
            refused = False
            try:
                await self._client.async_set_matter_node_name(
                    unifi_node_id, row.ha_name
                )
            except UnifiNameRefused as err:
                self._name_refused = err.reason
                refused, error = True, err.reason
            except UnifiNameOutcomeUnknown as err:
                error = err.reason
            except UnifiInvalidName as err:
                if not sent:
                    raise name_sync.refuse("invalid_name", reason=err.reason) from err
                error = err.reason
            except UnifiError:
                # Login, throttle, certificate, connect: the PUT was not
                # processed. What was sent before is still judged below, so
                # the error only propagates when nothing was sent.
                if not sent:
                    raise
                error = "not_processed"
            except Exception as err:  # noqa: BLE001 - unknown outcome, never lost
                error = type(err).__name__
            if refused:
                results[row.node.node_id] = (name_sync.NameResult.REFUSED, error)
                sent[row.node.node_id] = row
                stopped = True
                continue
            if error is not None:
                # An unexpected answer: judged by the read below, run stops.
                results[row.node.node_id] = (None, error)
                sent[row.node.node_id] = row
                stopped = True
                continue
            results[row.node.node_id] = (None, None)
            sent[row.node.node_id] = row
        try:
            after: (
                list[MatterNode] | None
            ) = await self._client.async_list_matter_nodes()
        except Exception:  # noqa: BLE001 - the results are then unknown
            after = None
        changes: list[name_sync.NameChange] = []
        for planned in todo:
            result, error = results[planned.node.node_id]
            row = sent.get(planned.node.node_id, planned)
            if result is None and row.unifi_node_id is not None:
                result = name_sync.verify_name(after, row.unifi_node_id, row.ha_name)
            assert result is not None
            changes.append(name_sync.NameChange(row, result, error))
            if planned.node.node_id in sent:
                _LOGGER.warning(
                    "UniFi Matter node name change (entry %s): %s%s",
                    self._ids.entry_id,
                    result.value,
                    f" ({error})" if error else "",
                )
                # Durable, queryable record (logbook, automations).
                self._hass.bus.async_fire(
                    EVENT_NAME_SYNCED,
                    {
                        "entry_id": self._ids.entry_id,
                        "node_id": row.unifi_node_id,
                        "old": row.unifi_name,
                        "new": row.ha_name,
                        "result": result.value,
                    },
                )
        report = self._remember_names(
            name_sync.NameSyncReport(
                name_sync.overall(changes), False, rows, tuple(changes)
            )
        )
        # A refusal with nothing changed before it is a clear error; after
        # earlier changes the report carries it per node instead.
        first = next(
            (
                c
                for c in changes
                if c.result
                not in (
                    name_sync.NameResult.CHANGED_SINCE_PREVIEW,
                    name_sync.NameResult.NOT_ATTEMPTED,
                )
            ),
            None,
        )
        if first is not None and first.result is name_sync.NameResult.REFUSED:
            raise name_sync.refuse("refused", reason=first.error or "refused")
        return report

    def _remember_names(
        self, report: name_sync.NameSyncReport
    ) -> name_sync.NameSyncReport:
        self.last_name_sync = report
        return report

    # ------------------------------------------------------------------ apply

    async def async_apply(
        self,
        device_ids: Sequence[str] | None = None,
        max_devices: int = MAX_DEVICES_DEFAULT,
        confirm: bool = False,
        *,
        automatic: bool = False,
    ) -> ApplyReport:
        """Add MISSING Matter Thread devices to UniFi, one at a time."""
        if confirm is not True:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="confirm_required_for_write"
            )
        self.check_write_allowed()
        async with self.async_exclusive():
            return await self._async_apply_locked(
                list(device_ids or ()),
                max(1, min(MAX_DEVICES_LIMIT, int(max_devices))),
                SHARE_TIMEOUT_DEFAULT,
                automatic,
            )

    def _untested_write_block(self, version: str | None) -> str | None:
        """Return a blocked reason when writes on this version are not allowed.

        On every version outside the write set, the toggle counts only when
        the options flow bound it to exactly this version AND the user
        confirmed that version there. Sync never binds or confirms.
        """
        issue_id = self._ids.issue(ISSUE_UNTESTED_VERSION_WRITE)
        if version in ALLOWED_NETWORK_VERSIONS:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            return None
        options = dict(self._options)
        allowed = bool(options.get(OPT_ALLOW_UNTESTED_VERSION_WRITE, False))
        bound = options.get(OPT_UNTESTED_WRITE_VERSION)
        confirmed = options.get(OPT_UNTESTED_WRITE_CONFIRMED)
        stale = (bound is not None and bound != version) or (
            confirmed is not None and confirmed != version
        )
        if allowed and stale:
            # The version changed since the toggle was confirmed: switch it off.
            options[OPT_ALLOW_UNTESTED_VERSION_WRITE] = False
            options.pop(OPT_UNTESTED_WRITE_VERSION, None)
            options.pop(OPT_UNTESTED_WRITE_CONFIRMED, None)
            self._set_options(options)
            allowed = False
        if version is None or bound != version or confirmed != version:
            allowed = False
        reports_verified = version in READ_CHECKED_NETWORK_VERSIONS
        if not allowed:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_UNTESTED_VERSION_WRITE_REPORTS_VERIFIED
                if reports_verified
                else ISSUE_UNTESTED_VERSION_WRITE,
                translation_placeholders=self._ids.placeholders(
                    version=str(version),
                    tested=", ".join(sorted(ALLOWED_NETWORK_VERSIONS)),
                ),
            )
            if reports_verified:
                return (
                    f"Reports on UniFi Network {version} are verified, writes "
                    "are not: they need 'allow writes on an untested version' "
                    "bound to exactly this version. Switch it on in the options "
                    "and confirm the version shown."
                )
            return (
                f"Writes on untested UniFi Network {version} need 'allow writes "
                "on an untested version' switched on in the options and "
                "confirmed for this version."
            )
        # The options listener does not reload, so clear the issue here.
        ir.async_delete_issue(self._hass, DOMAIN, issue_id)
        return None

    def _skip_reason(
        self, result: MatchResult, now: datetime, *, readd: bool = False
    ) -> DeviceApplyResult | None:
        """Return why a MISSING node must not be added, or None.

        readd: the caller has already checked every re-add condition for a
        device with an add record (see _readd_gate), so its add record and
        the stored mapping of that earlier add do not block it.
        """
        node = result.node
        if result.unconfirmed:
            return DeviceApplyResult(
                node,
                ApplyOutcome.MISSING_UNCONFIRMED,
                message=result.message or MISSING_UNCONFIRMED_MESSAGE,
            )
        if result.strength is MatchStrength.MANUAL:
            return DeviceApplyResult(
                node,
                ApplyOutcome.MAPPED_CLIENT_ABSENT,
                message="the manual mapping points at a client UniFi does not "
                "list; fix the mapping in the options",
            )
        if not node.thread_confirmed:
            return DeviceApplyResult(
                node, ApplyOutcome.THREAD_NOT_CONFIRMED, message="Thread not confirmed"
            )
        if (record := self._store.added.get(node.key)) is not None and not readd:
            return DeviceApplyResult(
                node,
                ApplyOutcome.ALREADY_ADDED,
                unifi_node_id=record.unifi_node_id,
                message=ADD_RECORD_MESSAGE,
            )
        if node.key in self._store.mappings and not readd:
            return DeviceApplyResult(
                node,
                ApplyOutcome.MAPPED_CLIENT_ABSENT,
                message="the stored mapping points at a client UniFi does not "
                "list; check the UniFi UI, then clear add records or map it "
                "manually in the options",
            )
        if self._store.is_blocked(node.key, now, ADD_PENDING_TTL):
            pending = self._store.pending[node.key]
            return DeviceApplyResult(
                node,
                ApplyOutcome.PENDING_RETRY,
                unifi_node_id=pending.unifi_node_id,
                message=(
                    "an earlier add may still be in UniFi and its outcome is "
                    "unknown; check the UniFi UI, then clear pending attempts "
                    "in the options"
                    if pending.unresolved
                    else "a recent attempt failed; wait 30 minutes or clear "
                    "pending attempts in the options"
                ),
            )
        if node.fabrics_full:
            return DeviceApplyResult(
                node,
                ApplyOutcome.FABRICS_FULL,
                message="the device reports no free fabric slot",
            )
        return None

    async def _async_apply_locked(
        self,
        device_ids: list[str],
        max_devices: int,
        timeout: int,
        automatic: bool = False,
    ) -> ApplyReport:
        targets = frozenset(
            matter_source.node_id_for_device(self._hass, device_id)
            for device_id in device_ids
        )
        plan = await self._async_build(None, target_node_ids=targets, for_write=True)
        if (
            not plan.report.blocked_reason
            and plan.fabric is not None
            and await self._async_reconcile(plan.report.controller_version, plan.nodes)
        ):
            plan = await self._async_build(
                None, target_node_ids=targets, for_write=True
            )
        now = dt_util.utcnow()
        # Automatic runs: this run is one observation for the debounce.
        hold = self._auto_observe(plan, now) if automatic else None
        report = plan.report
        if not report.blocked_reason and plan.fabric is None:
            # Records written now could not be tied to a fabric: no write.
            report = replace(report, blocked_reason=FABRIC_UNKNOWN_BLOCK)
        if not report.blocked_reason and (latch := self._store.write_latch):
            # Latched while this run planned (a Matter fabric change).
            report = replace(
                report,
                blocked_reason=f"Write mode was switched off ({latch['reason']}).",
            )
        if not report.blocked_reason and self.scope_write_block() is not None:
            # Another entry appeared while this run planned (issue 16).
            report = replace(report, blocked_reason=SCOPE_WRITE_BLOCK)
        if not report.blocked_reason and (
            blocked := self._untested_write_block(report.controller_version)
        ):
            report = replace(report, blocked_reason=blocked)
        if report.blocked_reason:
            self._publish(report, automatic)
            return ApplyReport(report=report)

        devices: list[DeviceApplyResult] = [
            DeviceApplyResult(n, ApplyOutcome.NOT_MISSING, message=OUT_OF_SCOPE_MESSAGE)
            for n in plan.excluded
            if n.node_id in targets
        ]
        candidates: list[HaMatterNode] = []
        readd_nodes: set[str] = set()
        readd_hold = self._hold_reason(plan)
        for result in report.results:
            node = result.node
            if targets and node.node_id not in targets:
                continue
            if result.state is MatchState.PRESENT_OFFLINE:
                if targets:
                    devices.append(_present_offline(node))
                continue
            if result.state is MatchState.STALE_UNIFI_FABRIC:
                # Reported like a skipped MISSING node, targeted or not. The
                # plan's message says when the verdict came from the cache.
                devices.append(_stale_fabric(node, result.message))
                continue
            if result.state is not MatchState.MISSING:
                if targets:
                    devices.append(
                        DeviceApplyResult(
                            node,
                            ApplyOutcome.NOT_MISSING,
                            message=f"state {result.state.value}, not added",
                        )
                    )
                continue
            readd, gated = self._readd_gate(result, readd_hold, now)
            if gated is not None:
                devices.append(gated)
                continue
            if (skip := self._skip_reason(result, now, readd=readd)) is not None:
                devices.append(skip)
                continue
            if automatic:
                if hold is not None:
                    devices.append(
                        DeviceApplyResult(
                            node,
                            ApplyOutcome.NOT_SETTLED,
                            message=f"no automatic add: {HOLD_MESSAGES[hold]}",
                        )
                    )
                    continue
                if (unsettled := self._settled(node, now)) is not None:
                    devices.append(unsettled)
                    continue
            candidates.append(node)
            if readd:
                readd_nodes.add(node.key)
        # New devices before re-adds, mains powered first, then by node id.
        # Strictly one at a time, and at most one re-add per run.
        candidates.sort(key=lambda n: (n.key in readd_nodes, n.is_sleepy, n.node_id))
        first_readd = next((n for n in candidates if n.key in readd_nodes), None)
        extra_readds = [
            n for n in candidates if n.key in readd_nodes and n is not first_readd
        ]
        candidates = [n for n in candidates if n not in extra_readds]
        selected, overflow = candidates[:max_devices], candidates[max_devices:]
        overflow.extend(extra_readds)

        aborted = False
        latched: str | None = None
        attempted = 0
        attempts: list[DeviceApplyResult] = []
        for node in selected:
            attempted += 1
            is_readd = node.key in readd_nodes
            before = state.attempts if (state := self._store.readd.get(node.key)) else 0
            outcome = await self._async_apply_one(
                node, plan, report, timeout, readd=is_readd
            )
            devices.append(outcome)
            if is_readd:
                await self._async_after_readd(node, outcome, before)
            attempts.append(outcome)
            if self._store.write_latch is not None:
                latched = self._store.write_latch["reason"]
            if outcome.outcome not in _NEXT_DEVICE or latched is not None:
                aborted = True
                break
        devices.extend(
            DeviceApplyResult(n, ApplyOutcome.NOT_ATTEMPTED)
            for n in [*selected[attempted:], *overflow]
        )

        guidance: tuple[str, ...] = ()
        if latched is not None:
            guidance = tuple(
                _guidance(d.node)
                for d in devices
                if d.outcome
                in (ApplyOutcome.WRITE_UNSUPPORTED, ApplyOutcome.NOT_ATTEMPTED)
            )

        final = report
        if any(d.outcome in _CONTINUE for d in devices):
            final = (await self._async_build(None, target_node_ids=targets)).report
        final = SyncReport(
            created_at=final.created_at,
            controller_version=final.controller_version,
            blocked_reason=final.blocked_reason,
            results=final.results
            if final.node_list_available
            else tuple(_unconfirm(r) for r in final.results),
            only_in_unifi=final.only_in_unifi,
            warnings=final.warnings,
            ipv6_evidence=final.ipv6_evidence,
            orphan_nodes=final.orphan_nodes,
            node_list_available=final.node_list_available,
            fabric_evidence=final.fabric_evidence,
            node_client_ids=final.node_client_ids,
            apply_lines=tuple(_apply_line(d) for d in devices) or ("Nothing to add.",),
        )
        self._publish(final, automatic, attempted=bool(attempts))
        if self._tracker is not None:
            await self._tracker.async_report(final)
            await self._tracker.async_add_attempts(final, attempts)
        return ApplyReport(
            report=final,
            devices=tuple(devices),
            aborted=aborted,
            latched_reason=latched,
            guidance=guidance,
            reauth_reason=next(
                (d.reauth_reason for d in devices if d.reauth_reason), None
            ),
        )

    async def async_latch(self, reason: str, version: str | None) -> None:
        """Switch write mode off for this entry and raise the repair issue."""
        detected = version or "unknown"
        await self._store.async_latch_write(reason, detected)
        async_create_write_unsupported_issue(self._hass, reason, detected, self._ids)
        _LOGGER.warning("UniFi write mode switched off: %s", reason)

    async def _async_reconcile(
        self, version: str | None, ha_nodes: Sequence[HaMatterNode] = ()
    ) -> bool:
        """Resolve attempts whose outcome was unknown, using the node list.

        Without a node id, a node is adopted only when it was created during
        the attempt, no other record claims it and its masked setup code ends
        in the digits of the code this process sent (compared by tag). Any
        other candidate is someone else's add: never adopted. No candidate
        with the suffix, several, or no tag (after a restart) keep it blocked.

        An attempt that provably never reached UniFi is released (see
        _release_reason); every other one stays blocked.
        """
        unresolved = {k: p for k, p in self._store.pending.items() if p.unresolved}
        if not unresolved:
            return False
        now = dt_util.utcnow()
        released = False
        for key, attempt in list(unresolved.items()):
            if _window_over(attempt, now) and attempt.stage == STAGE_WINDOW_REQUESTED:
                # The code never left Home Assistant and the window is over.
                await self._release(key, "no code was sent")
                del unresolved[key]
                released = True
        if not unresolved:
            return released
        try:
            nodes = await self._client.async_list_matter_nodes()
        except UnifiError as err:
            _LOGGER.debug("Reconcile skipped: %s", type(err).__name__)
            return False
        by_id = {n.node_id: n for n in nodes}
        # Claimed by any record, also those kept for an earlier fabric.
        claimed = set(self._store.claimed_unifi_node_ids)
        changed = released
        fabrics = {n.key: n.unifi_fabric for n in ha_nodes}
        for key, attempt in unresolved.items():
            node_id = attempt.unifi_node_id
            if node_id is None:
                found = _time_candidates(attempt, nodes, claimed)
                if found is None:
                    continue
                if not found and self._never_arrived(attempt, now, fabrics.get(key)):
                    await self._release(key, "nothing arrived in UniFi")
                    changed = True
                    continue
                tag = self._code_tags.get(key)
                ours = [n for n in found if tag is not None and n.setup_code_tag == tag]
                if len(ours) != 1:
                    continue
                node_id = ours[0].node_id
                claimed.add(node_id)
                await self._store.async_set_pending(
                    key, replace(attempt, unifi_node_id=node_id)
                )
            node = by_id.get(node_id)
            if node is None:
                continue
            if node.status == NODE_STATUS_COMMISSIONED:
                await self._store.async_record_added(
                    key, dt_util.utcnow(), node_id, version, node.client_id
                )
                changed = True
            elif node.status in NODE_STATUSES_ENDED:
                await self._store.async_set_pending(
                    key,
                    PendingAttempt(
                        attempt.since,
                        node_id,
                        unresolved=False,
                        window_seconds=attempt.window_seconds,
                    ),
                )
        return changed

    async def _async_current_result(
        self, node: HaMatterNode, plan: _Plan
    ) -> tuple[MatchResult, list[MatterNode]]:
        """Re-match against fresh UniFi lists with the current store.

        The node list is read strictly (an error raises, so the orphan rule
        always runs here) and returned for the in-progress check. The node's
        fabric table is read again without the cache, right before a
        commissioning window could be opened.
        """
        clients = await self._client.async_list_thread_clients()
        unifi_nodes = await self._client.async_list_matter_nodes()
        nodes = await self._fabrics.async_update_nodes(
            self._hass,
            plan.nodes,
            lambda candidate: candidate.node_id == node.node_id,
            fresh=True,
        )
        outcome = match_nodes(
            nodes,
            clients,
            self._match_config(None, plan.target_node_ids),
            unifi_nodes,
            self._client.non_thread_client_ids(),
        )
        await self._async_learn(outcome, plan.fabric)
        result = next(r for r in outcome.results if r.node.node_id == node.node_id)
        return result, unifi_nodes

    @staticmethod
    def _never_arrived(
        attempt: PendingAttempt, now: datetime, unifi_fabric: bool | None
    ) -> bool:
        """Return True when a sent attempt provably came to nothing.

        Called only after the node list was read and every node in it has a
        plausible created_at with none inside the attempt. On top, the
        attempt's window, grace and slack ended RELEASE_MARGIN ago, and the
        device's fabric table was read without UniFi's fabric. Anything
        unknown keeps the block. A later add still needs the fresh fabric
        read and the strict node list right before its window.
        """
        return (
            now >= _window_end(attempt) + RECONCILE_SLACK_AFTER + RELEASE_MARGIN
            and unifi_fabric is False
        )

    async def _release(self, key: str, why: str) -> None:
        await self._store.async_clear_pending(key)
        self._code_tags.pop(key, None)
        # Only the reason; no node id, key or code.
        _LOGGER.info("Pending add attempt released: %s", why)

    def _remember_code(self, key: str, code: MatterShareCode) -> None:
        """Keep only the tag of the code's last four digits, in memory."""
        tag = manual_code_tag(code.manual_code)
        if tag is None:
            self._code_tags.pop(key, None)
        else:
            self._code_tags[key] = tag

    async def _async_mark_write_history(self) -> None:
        await self._store.async_mark_write_history()
        if not self._options.get(OPT_WRITE_HISTORY):
            self._set_options({**self._options, OPT_WRITE_HISTORY: True})

    async def _async_settle(
        self,
        node: HaMatterNode,
        attempt: AddAttempt,
        since: datetime,
        code: MatterShareCode | None,
        window: int,
    ) -> None:
        """Record an unclean exit and revoke only when that is provably safe."""
        if attempt.post_sent:
            await self._store.async_set_pending(
                node.key,
                PendingAttempt(
                    since, attempt.node_id, unresolved=True, window_seconds=window
                ),
            )
        else:
            await self._store.async_clear_pending(node.key)
        await self._async_revoke_if_safe(node, attempt, code)

    async def _async_revoke_if_safe(
        self,
        node: HaMatterNode,
        attempt: AddAttempt,
        code: MatterShareCode | None,
    ) -> None:
        """Revoke a window this run opened, only if UniFi never got the code.

        Per the Matter spec a revoke expires an armed fail-safe, so it would
        abort a commissioning UniFi may have started. Once the add POST may
        have reached UniFi (queued, commissioning, timed out, failed or an
        unknown outcome) the window is left to expire by itself, at most the
        window length. After expiry a revoke is pointless and is not sent.
        """
        if code is None:
            return  # this run opened no window
        if attempt.post_sent:
            _LOGGER.info("window left to expire by itself: the add may be in UniFi")
            return
        if dt_util.utcnow() >= code.expires_at:
            _LOGGER.debug("window already expired, no revoke")
            return
        await matter_source.async_revoke_commissioning(self._hass, node.node_id)

    async def _async_apply_one(
        self,
        node: HaMatterNode,
        plan: _Plan,
        report: SyncReport,
        timeout: int,
        *,
        readd: bool = False,
    ) -> DeviceApplyResult:
        version = report.controller_version
        if self.scope_write_block() is not None or (
            self.ownership(node) is not Ownership.IN
        ):
            # Checked again right before the window: another entry may have
            # been added or reconfigured since the plan (issue 16).
            return DeviceApplyResult(
                node, ApplyOutcome.NOT_MISSING, message=OUT_OF_SCOPE_MESSAGE
            )
        try:
            current, unifi_nodes = await self._async_current_result(node, plan)
            if current.state is MatchState.MATCHED:
                # Matches a fresh UniFi list: no window is opened.
                return DeviceApplyResult(node, ApplyOutcome.ALREADY_PRESENT)
            if current.state is MatchState.PRESENT_OFFLINE:
                # UniFi lists a commissioned node of this model: no window.
                return _present_offline(node)
            if current.state is MatchState.STALE_UNIFI_FABRIC:
                # The device still holds UniFi's fabric: no window.
                return _stale_fabric(node)
            if current.state is not MatchState.MISSING:
                return DeviceApplyResult(
                    node,
                    ApplyOutcome.NOT_MISSING,
                    message=f"state {current.state.value}, not added",
                )
            if (
                skip := self._skip_reason(current, dt_util.utcnow(), readd=readd)
            ) is not None:
                return skip
            if readd and not current.own_evidence:
                # The fresh match no longer has evidence of the device's own.
                return DeviceApplyResult(
                    node,
                    ApplyOutcome.MISSING_UNCONFIRMED,
                    message=READD_BLOCKED_MESSAGE.format(why=READD_WHY["no_evidence"]),
                )
        except UnifiWriteUnsupported as err:
            await self.async_latch(err.reason, version)
            return DeviceApplyResult(
                node, ApplyOutcome.WRITE_UNSUPPORTED, error_code=err.reason
            )
        except UnifiError as err:
            return self._error_result(node, err)
        if current.node.unifi_fabric is not False:
            # Unknown is never proof that UniFi's fabric is absent: no window.
            _LOGGER.info("No window: fabric table unknown right before the window")
            return DeviceApplyResult(
                node, ApplyOutcome.FABRIC_UNKNOWN, message=FABRIC_UNKNOWN_MESSAGE
            )
        if any(n.status in NODE_STATUSES_IN_PROGRESS for n in unifi_nodes):
            return DeviceApplyResult(
                node,
                ApplyOutcome.IN_PROGRESS_ELSEWHERE,
                message="another add is queued or commissioning in UniFi",
            )

        since = dt_util.utcnow()
        if readd:
            # Counted before anything is sent: a crash mid add still rests the
            # device for the cooldown.
            await self._store.async_note_readd_attempt(node.key, since)
        # Blocked before anything is sent, so a crash mid add stays blocked.
        await self._store.async_set_pending(
            node.key,
            PendingAttempt(since, window_seconds=timeout, stage=STAGE_WINDOW_REQUESTED),
        )
        await self._async_mark_write_history()
        attempt = AddAttempt()
        code: MatterShareCode | None = None
        try:
            code = await matter_source.async_open_commissioning_window(
                self._hass, node.node_id
            )
            self._remember_code(node.key, code)
            # From here the code may reach UniFi: written before the client
            # gets it, so a restart after this point stays blocked.
            await self._store.async_set_pending(
                node.key,
                PendingAttempt(since, window_seconds=timeout, stage=STAGE_POST_STARTED),
            )
            result = await self._client.async_add_matter_device(
                code, node.name, attempt
            )
        except UnifiCommissioningFailed as err:
            # Terminal: UniFi said FAILED (or rejected the request outright).
            # Revoked only when the request was refused before processing.
            await self._async_revoke_if_safe(node, attempt, code)
            await self._store.async_set_pending(
                node.key,
                PendingAttempt(
                    since, err.node_id, unresolved=False, window_seconds=timeout
                ),
            )
            if err.latch_reason:
                await self.async_latch(err.latch_reason, version)
            _LOGGER.warning("UniFi commissioning failed: %s", err.error_code)
            return DeviceApplyResult(
                node,
                ApplyOutcome.FAILED,
                error_code=err.error_code,
                unifi_node_id=err.node_id,
                message="the failed node stays in UniFi until you remove it there",
            )
        except BaseException as err:
            await self._async_settle(node, attempt, since, code, timeout)
            if not isinstance(err, Exception):
                raise
            return await self._async_unclean_result(node, err, attempt, version)

        if result.status is AddStatus.COMMISSIONED:
            # Permanent record: this node is never added again automatically.
            await self._store.async_record_added(
                node.key,
                dt_util.utcnow(),
                result.node_id,
                version,
                result.thread_client_id,
            )
            if result.latch_reason:
                await self.async_latch(result.latch_reason, version)
            return DeviceApplyResult(
                node,
                ApplyOutcome.ADDED,
                unifi_node_id=result.node_id,
                message=""
                if result.thread_client_id
                else "UniFi gave no client id; the add is recorded",
            )
        attempt.post_sent = True
        attempt.node_id = result.node_id
        await self._async_settle(node, attempt, since, code, timeout)
        if result.latch_reason:
            await self.async_latch(result.latch_reason, version)
        return DeviceApplyResult(
            node,
            ApplyOutcome.TIMEOUT,
            unifi_node_id=result.node_id,
            message="no outcome from UniFi in time; it stays blocked until a "
            "later run reconciles it or you clear pending attempts",
        )

    def _error_result(self, node: HaMatterNode, err: Exception) -> DeviceApplyResult:
        _LOGGER.warning("Write run aborted: %s", type(err).__name__)
        message = (
            _SESSION_MESSAGE
            if isinstance(err, UnifiSessionExpired)
            else type(err).__name__
        )
        return DeviceApplyResult(
            node,
            ApplyOutcome.ERROR,
            message=message,
            reauth_reason=_reauth_reason(err),
        )

    async def _async_unclean_result(
        self,
        node: HaMatterNode,
        err: Exception,
        attempt: AddAttempt,
        version: str | None,
    ) -> DeviceApplyResult:
        if isinstance(err, matter_source.CommissioningWindowError):
            # Logged by matter_source; nothing was sent, pending was cleared.
            return DeviceApplyResult(
                node,
                ApplyOutcome.WINDOW_FAILED,
                error_code=err.error_code,
                message=_WINDOW_FAILED_MESSAGE.format(error_class=err.error_class),
            )
        if isinstance(err, UnifiAddOutcomeUnknown):
            if err.latch_reason:
                await self.async_latch(err.latch_reason, version)
            _LOGGER.warning("UniFi add outcome unknown: %s", err.reason)
            cause = err.cause
            return DeviceApplyResult(
                node,
                ApplyOutcome.OUTCOME_UNKNOWN,
                unifi_node_id=attempt.node_id,
                message=_SESSION_MESSAGE
                if isinstance(cause, UnifiSessionExpired)
                else "UniFi may still add it; it stays blocked until reconciled",
                reauth_reason=_reauth_reason(err),
            )
        if isinstance(err, UnifiWriteUnsupported):
            await self.async_latch(err.reason, version)
            return DeviceApplyResult(
                node, ApplyOutcome.WRITE_UNSUPPORTED, error_code=err.reason
            )
        if isinstance(err, UnifiAddInProgress):
            return DeviceApplyResult(
                node,
                ApplyOutcome.IN_PROGRESS_ELSEWHERE,
                message="another add is queued or commissioning in UniFi",
            )
        if isinstance(err, UnifiInvalidSetupCode):
            return DeviceApplyResult(
                node, ApplyOutcome.ERROR, message="invalid manual pairing code"
            )
        return self._error_result(node, err)
