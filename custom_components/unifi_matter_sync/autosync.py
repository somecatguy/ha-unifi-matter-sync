"""Optional automatic sync, off by default.

When the auto_sync option is on, a run starts AUTO_SYNC_FIRST_DELAY after
setup (or after enabling it, or after changing the interval) and then every
chosen interval, each in a background task so the timer is never blocked.
Runs never overlap and a failing run never cancels the schedule.

A run is a guarded write (the normal apply path, one device at most) only
when write mode is api, write mode is not latched and automatic adds are not
paused; otherwise it is the plain read-only report. Any non-success outcome
of an automatic add pauses automatic adds (persisted) and raises the
auto_sync_paused repair issue; read-only reports keep running. Only class
names are logged. With the name_sync option on, every run then also copies
Home Assistant names to UniFi through the same guarded path as the sync_names
action. A rename that is refused or does not verify pauses automatic renaming
until the entry is reloaded, so the same name is not sent on every run.
Notifications and the sensor hold only names, outcome keywords, sanitized codes and counts, never a pairing code or an address.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    AUTO_ADD_MIN_RUNS,
    AUTO_ADD_MIN_SPAN,
    AUTO_NAMES_NOTIFICATION_ID,
    AUTO_NOTIFICATION_ID,
    AUTO_SYNC_FIRST_DELAY,
    AUTO_SYNC_INTERVAL_DEFAULT,
    AUTO_SYNC_INTERVALS,
    DOMAIN,
    OPT_AUTO_SYNC,
    OPT_AUTO_SYNC_INTERVAL,
    OPT_NAME_SYNC,
    READD_MIN_RUNS,
    WRITE_MODE_API,
)
from .display import display_name
from .issues import async_create_auto_paused_issue, async_create_certificate_issue
from .models import (
    ApplyOutcome,
    ApplyReport,
    DeviceApplyResult,
    HaMatterNode,
    MatchResult,
    MatchState,
    SkipReason,
    SyncReport,
)
from .name_sync import NameResult
from .unifi.api import UnifiAuthError, UnifiCertificateChanged

if TYPE_CHECKING:
    from .coordinator import UnifiMatterSyncConfigEntry
    from .sync import SyncManager

_LOGGER = logging.getLogger(__name__)

# Non-success terminal outcomes of an add: automatic adds pause after any of
# them. in_progress_elsewhere is not a failure; the next run retries.
PAUSE_OUTCOMES = frozenset(
    {
        ApplyOutcome.FAILED,
        ApplyOutcome.WINDOW_FAILED,
        ApplyOutcome.OUTCOME_UNKNOWN,
        ApplyOutcome.TIMEOUT,
        ApplyOutcome.ERROR,
        ApplyOutcome.WRITE_UNSUPPORTED,
    }
)
AUTO_TITLE = "UniFi Matter Sync automatic add"
AUTO_NAMES_TITLE = "UniFi Matter Sync automatic name sync"
# Outcomes of a sent rename that stop automatic renaming.
NAME_PAUSE_RESULTS = frozenset(
    {NameResult.NOT_CHANGED, NameResult.UNKNOWN, NameResult.REFUSED}
)
# How long unload waits for a cancelled run to settle (store writes, and a
# revoke of at most REVOKE_TIMEOUT when nothing was sent).
SHUTDOWN_TIMEOUT = 15.0
# UniFi error codes and latch reasons (http_403, unknown_status:X) only.
_CODE = re.compile(r"[A-Za-z0-9_:]{1,64}")


def sanitize_code(value: object) -> str | None:
    """Return a short code or reason keyword, OTHER for anything else."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and _CODE.fullmatch(value):
        return value
    return "OTHER"


def auto_interval(options: Mapping[str, Any]) -> timedelta:
    """Return the configured interval, the default for unknown values."""
    key = str(options.get(OPT_AUTO_SYNC_INTERVAL, AUTO_SYNC_INTERVAL_DEFAULT))
    return AUTO_SYNC_INTERVALS.get(key, AUTO_SYNC_INTERVALS[AUTO_SYNC_INTERVAL_DEFAULT])


# Why automatic adds are off for a run (the run is then a plain report).
ADDS_OFF_AUTO_SYNC = "auto_sync_off"
ADDS_OFF_REPORT_ONLY = "report_only"
ADDS_OFF_LATCHED = "write_latched"
ADDS_OFF_PAUSED = "adds_paused"
# More than one entry and this one has no Thread network scope of its own
# (issue 16): unknown scope means unknown evidence, so nothing is added.
ADDS_OFF_SCOPE = "thread_scope"
# At most this many devices are explained on the sensor; the rest are counted.
MAX_EXPLAINED_DEVICES = 20
# Write run outcomes that mean the device was skipped, and the reason keyword.
_SKIP_REASONS: dict[ApplyOutcome, str] = {
    ApplyOutcome.ALREADY_ADDED: "add_record",
    ApplyOutcome.PENDING_RETRY: "pending_attempt",
    ApplyOutcome.MAPPED_CLIENT_ABSENT: "mapping",
    ApplyOutcome.THREAD_NOT_CONFIRMED: "thread_not_confirmed",
    ApplyOutcome.FABRICS_FULL: "fabrics_full",
    ApplyOutcome.MISSING_UNCONFIRMED: "missing_unconfirmed",
    ApplyOutcome.NOT_ATTEMPTED: "one_add_per_run",
}
# Report rows skipped before matching that an automatic add never touches,
# listed so a user can see why such a device is not added.
_SKIPPED_ROWS = frozenset(
    {SkipReason.SLEEPY, SkipReason.UNAVAILABLE, SkipReason.PENDING}
)


@dataclass
class AutoRunState:
    """What the last automatic run did. Names, keywords and counts only."""

    last_run: datetime | None = None
    result: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    # Run level: why no automatic observation counted (sync.HOLD_*), and why
    # adds were off for this run (ADDS_OFF_*).
    hold_reason: str | None = None
    adds_off_reason: str | None = None
    # Per device: sanitised name, outcome and reason keywords, observation
    # count and the earliest time the debounce allows an add. Bounded.
    devices: tuple[dict[str, Any], ...] = ()
    devices_not_listed: int = 0


def earliest_add(
    runs: int,
    first: datetime | None,
    last_run: datetime,
    interval: timedelta,
    min_runs: int = AUTO_ADD_MIN_RUNS,
) -> datetime:
    """Return the earliest run time at which the debounce allows an add.

    This is an "at the earliest" time: it assumes every later run, one
    interval apart, confirms the device missing and nothing holds, so a console
    restart (uptime guard), a changed UniFi node count or a run skipped for the
    write lock only delay it. Without a streak the next run is observation one.
    With the shortest interval (15 minutes) the span is never the binding
    condition, so the loop below only matters if the constants change.
    """
    start = first if runs > 0 and first is not None else last_run + interval
    step = max(1, min_runs - runs)
    while last_run + step * interval - start < AUTO_ADD_MIN_SPAN:
        step += 1
    return last_run + step * interval


class _Explainer:
    """Build the per device explanation of one automatic run."""

    def __init__(
        self,
        manager: SyncManager,
        hold: str | None,
        adds_off: str | None,
        last_run: datetime,
        interval: timedelta,
    ) -> None:
        self._manager = manager
        self._hold = hold
        self._adds_off = adds_off
        self._last_run = last_run
        self._interval = interval

    def entry(
        self,
        node: HaMatterNode,
        outcome: str,
        reason: str | None = None,
        *,
        debounced: bool = False,
    ) -> dict[str, Any]:
        runs, first = self._manager.auto_observations(node.key)
        min_runs = (
            READD_MIN_RUNS
            if self._manager.readd_waiting(node.key)
            else AUTO_ADD_MIN_RUNS
        )
        earliest = (
            earliest_add(
                runs, first, self._last_run, self._interval, min_runs
            ).isoformat()
            if debounced
            else None
        )
        return {
            "name": display_name(node.name),
            "outcome": outcome,
            "reason": reason,
            "observations": runs,
            "earliest_add": earliest,
        }

    def from_device(self, device: DeviceApplyResult) -> dict[str, Any]:
        outcome = device.outcome
        if outcome is ApplyOutcome.NOT_SETTLED:
            return self.entry(
                device.node, outcome.value, self._hold or "debounce", debounced=True
            )
        if (reason := _SKIP_REASONS.get(outcome)) is not None:
            return self.entry(device.node, "skipped", reason)
        return self.entry(device.node, outcome.value)

    def from_row(self, result: MatchResult) -> dict[str, Any] | None:
        node = result.node
        if result.state is MatchState.STALE_UNIFI_FABRIC:
            return self.entry(node, ApplyOutcome.STALE_UNIFI_FABRIC.value)
        if result.state is MatchState.SKIPPED:
            if result.reason is not None and result.reason in _SKIPPED_ROWS:
                return self.entry(node, "skipped", result.reason.value)
            return None
        if result.state is not MatchState.MISSING:
            return None
        if result.unconfirmed:
            return self.entry(node, "skipped", "missing_unconfirmed")
        if (skip := self._manager.add_skip_reason(result, self._last_run)) is not None:
            return self.from_device(skip)
        if self._hold is not None:
            return self.entry(
                node, ApplyOutcome.NOT_SETTLED.value, self._hold, debounced=True
            )
        return self.entry(node, "skipped", self._adds_off, debounced=True)


def explain_run(
    manager: SyncManager,
    report: SyncReport,
    devices: tuple[DeviceApplyResult, ...] | None,
    adds_off: str | None,
    last_run: datetime,
    interval: timedelta,
) -> tuple[str | None, tuple[dict[str, Any], ...], int]:
    """Return the hold reason, the explained devices and how many were cut.

    devices is the write run's per device result, None for a report run.
    """
    hold = manager.auto_hold
    if hold is None and report.blocked_reason:
        hold = "blocked"
    explainer = _Explainer(manager, hold, adds_off, last_run, interval)
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for device in devices or ():
        seen.add(device.node.key)
        entries.append(explainer.from_device(device))
    for result in report.results:
        if result.node.key in seen:
            continue
        if devices and result.state is not MatchState.SKIPPED:
            # A write run already explained every row it considered.
            continue
        if (entry := explainer.from_row(result)) is not None:
            entries.append(entry)
    listed = tuple(entries[:MAX_EXPLAINED_DEVICES])
    return hold, listed, len(entries) - len(listed)


def _counts(report: SyncReport) -> dict[str, int]:
    return {
        "missing": report.count(MatchState.MISSING),
        "matched": report.count(MatchState.MATCHED),
        "ambiguous": report.count(MatchState.AMBIGUOUS),
        "present_offline": report.count(MatchState.PRESENT_OFFLINE),
        "skipped": report.count(MatchState.SKIPPED),
    }


class AutoSync:
    """Schedules and runs automatic syncs for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: UnifiMatterSyncConfigEntry) -> None:
        """Initialize; nothing is scheduled until async_configure."""
        self._hass = hass
        self._entry = entry
        self._config: tuple[bool, timedelta] | None = None
        self._unsub_first: CALLBACK_TYPE | None = None
        self._unsub_interval: CALLBACK_TYPE | None = None
        self._task: asyncio.Task[None] | None = None
        self._listeners: list[Callable[[], None]] = []
        # Memory only, like the refusal latch of the name PUT.
        self._names_paused = False
        self.state = AutoRunState()

    @property
    def scheduled(self) -> bool:
        """Return True while a first run or an interval is scheduled."""
        return self._unsub_first is not None or self._unsub_interval is not None

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call listener after every automatic run."""
        self._listeners.append(listener)

        def remove() -> None:
            self._listeners.remove(listener)

        return remove

    @callback
    def async_configure(self, options: Mapping[str, Any]) -> None:
        """Apply the options. Reschedules only when toggle or interval change."""
        config = (bool(options.get(OPT_AUTO_SYNC, False)), auto_interval(options))
        if config == self._config:
            return
        self.async_cancel()
        self._config = config
        enabled, _ = config
        if enabled:
            self._unsub_first = async_call_later(
                self._hass, AUTO_SYNC_FIRST_DELAY, self._on_first
            )

    @callback
    def async_cancel(self) -> None:
        """Cancel the schedule. A run in progress finishes (unload cancels it)."""
        if self._unsub_first is not None:
            self._unsub_first()
            self._unsub_first = None
        if self._unsub_interval is not None:
            self._unsub_interval()
            self._unsub_interval = None
        self._config = None

    async def async_shutdown(self) -> None:
        """Cancel the schedule and a running run, and wait for it to end.

        Called on unload before the UniFi session is detached. A cancelled
        add settles itself: an attempt whose POST may have been sent stays
        blocked, and its window is left to expire.
        """
        self.async_cancel()
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        _, pending = await asyncio.wait({task}, timeout=SHUTDOWN_TIMEOUT)
        if pending:
            _LOGGER.warning("Automatic sync run did not stop in time")

    @callback
    def _on_first(self, _now: datetime) -> None:
        self._unsub_first = None
        if self._config is None:
            return
        self._unsub_interval = async_track_time_interval(
            self._hass, self._on_interval, self._config[1]
        )
        self._start()

    @callback
    def _on_interval(self, _now: datetime) -> None:
        self._start()

    @callback
    def _start(self) -> None:
        if self._task is not None and not self._task.done():
            # Never overlap and never queue up runs.
            return
        self._task = self._entry.async_create_background_task(
            self._hass, self.async_run(), f"{DOMAIN} automatic sync"
        )

    def _adds_off_reason(self) -> str | None:
        """Return why this run adds nothing, None when adds are allowed."""
        data = self._entry.runtime_data
        if not self._entry.options.get(OPT_AUTO_SYNC, False):
            return ADDS_OFF_AUTO_SYNC
        # Write mode api (options win over the setup data) and not latched.
        if data.sync_manager.write_mode != WRITE_MODE_API:
            return ADDS_OFF_REPORT_ONLY
        if not data.sync_manager.write_enabled:
            return ADDS_OFF_LATCHED
        if data.sync_manager.scope_write_block() is not None:
            return ADDS_OFF_SCOPE
        if data.store.auto_pause is not None:
            return ADDS_OFF_PAUSED
        return None

    async def async_run(self) -> None:
        """Run one automatic sync. Never raises (except cancellation)."""
        data = self._entry.runtime_data
        manager = data.sync_manager
        if manager.busy:
            # A manual run or a share is active: skip quietly.
            return
        adds_off = self._adds_off_reason()
        devices: tuple[DeviceApplyResult, ...] | None = None
        try:
            if adds_off is None:
                applied = await manager.async_apply(
                    None, max_devices=1, confirm=True, automatic=True
                )
                data.coordinator.async_set_updated_data(applied.report)
                result = await self._async_after_apply(applied)
                report = applied.report
                devices = applied.devices
            else:
                report = await manager.async_plan(automatic=True)
                data.coordinator.async_set_updated_data(report)
                result = "report"
        except ServiceValidationError:
            # Lost the race for the lock: skip quietly.
            return
        except UnifiCertificateChanged:
            self._reauth("certificate_changed")
            self._finish("error", None)
            return
        except UnifiAuthError:
            self._reauth("invalid_auth")
            self._finish("error", None)
            return
        except Exception as err:  # noqa: BLE001 - a run must never break the timer
            _LOGGER.warning("Automatic sync run failed: %s", type(err).__name__)
            self._finish("error", None)
            return
        await self._async_sync_names()
        self._finish(result, report, devices, adds_off)

    async def _async_sync_names(self) -> None:
        """Copy names to UniFi when the option is on. Never raises."""
        if self._names_paused or not self._entry.options.get(OPT_NAME_SYNC, False):
            return
        manager = self._entry.runtime_data.sync_manager
        try:
            report = await manager.async_sync_names(None, confirm=True, dry_run=False)
        except ServiceValidationError as err:
            # Writes not allowed, blocked or busy: nothing was sent, except
            # for a refusal of the PUT itself.
            if err.translation_key == "name_sync_refused":
                self._pause_names(NameResult.REFUSED)
            else:
                _LOGGER.debug("Automatic name sync skipped: %s", err.translation_key)
            return
        except UnifiCertificateChanged:
            self._reauth("certificate_changed")
            return
        except UnifiAuthError:
            self._reauth("invalid_auth")
            return
        except Exception as err:  # noqa: BLE001 - a run must never break the timer
            _LOGGER.warning("Automatic name sync failed: %s", type(err).__name__)
            return
        for change in report.changes:
            if change.result in NAME_PAUSE_RESULTS:
                self._pause_names(change.result)
                return

    def _pause_names(self, result: NameResult) -> None:
        self._names_paused = True
        _LOGGER.warning("Automatic name sync paused: %s", result.value)
        ids = self._entry.runtime_data.sync_manager.ids
        persistent_notification.async_create(
            self._hass,
            f"Automatic name sync is paused: {result.value}. Check the names in "
            "the UniFi Network app, then reload the integration to try again.",
            title=ids.notification_title(AUTO_NAMES_TITLE),
            notification_id=ids.notification(AUTO_NAMES_NOTIFICATION_ID),
        )

    def _reauth(self, reason: str) -> None:
        if reason == "certificate_changed":
            async_create_certificate_issue(
                self._hass, self._entry.runtime_data.sync_manager.ids
            )
        self._entry.async_start_reauth(self._hass)

    async def _async_after_apply(self, applied: ApplyReport) -> str:
        if applied.reauth_reason:
            self._reauth(applied.reauth_reason)
        attempted = [
            d
            for d in applied.devices
            if d.outcome is ApplyOutcome.ADDED or d.outcome in PAUSE_OUTCOMES
        ]
        if applied.report.blocked_reason:
            return "blocked"
        if not attempted:
            return "nothing_added"
        device = attempted[0]
        code = sanitize_code(device.error_code)
        self._notify_add(device.node.name, device.outcome, code)
        if device.outcome in PAUSE_OUTCOMES:
            await self._async_pause(device.outcome.value, code)
            return device.outcome.value
        return "added"

    async def _async_pause(self, reason: str, code: str | None) -> None:
        await self._entry.runtime_data.store.async_pause_auto(reason, code)
        async_create_auto_paused_issue(
            self._hass, reason, code, self._entry.runtime_data.sync_manager.ids
        )
        _LOGGER.warning("Automatic adds paused: %s", reason)

    def _notify_add(self, name: str, outcome: ApplyOutcome, code: str | None) -> None:
        text = f"{name}: {outcome.value}"
        if code:
            text += f" ({code})"
        if outcome is not ApplyOutcome.ADDED:
            text += (
                ". Automatic adds are paused; see the repair issue. Reports keep "
                "running."
            )
        ids = self._entry.runtime_data.sync_manager.ids
        persistent_notification.async_create(
            self._hass,
            text,
            title=ids.notification_title(AUTO_TITLE),
            notification_id=ids.notification(AUTO_NOTIFICATION_ID),
        )

    def _finish(
        self,
        result: str,
        report: SyncReport | None,
        devices: tuple[DeviceApplyResult, ...] | None = None,
        adds_off: str | None = None,
    ) -> None:
        now = dt_util.utcnow()
        hold: str | None = None
        explained: tuple[dict[str, Any], ...] = ()
        cut = 0
        if report is not None:
            hold, explained, cut = explain_run(
                self._entry.runtime_data.sync_manager,
                report,
                devices,
                adds_off,
                now,
                auto_interval(self._entry.options),
            )
        self.state = AutoRunState(
            last_run=now,
            result=result,
            counts=_counts(report) if report is not None else {},
            hold_reason=hold,
            adds_off_reason=adds_off if report is not None else None,
            devices=explained,
            devices_not_listed=cut,
        )
        for listener in list(self._listeners):
            listener()
