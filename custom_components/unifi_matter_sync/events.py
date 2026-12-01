"""Events, repair issues and the optional notify call for missing devices.

Nothing here carries a pairing code, address or id: only the entry id, the
device name, the model, the state and a sanitized UniFi error code.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import (
    DOMAIN,
    EVENT_CHANGED,
    EVENT_REASON_ADD,
    EVENT_REASON_MISSING_CHANGED,
    ISSUE_MISSING_SUMMARY,
    MAX_MISSING_ISSUES,
    NOTIFY_DOMAIN,
    OPT_NOTIFY_SERVICE,
)
from .display import display_name
from .models import DeviceApplyResult, MatchResult, MatchState, SyncReport
from .scope import LEGACY_IDS, EntryIds
from .store import MappingStore
from .unifi.api import sanitize_error_code

_LOGGER = logging.getLogger(__name__)

NOTIFY_TIMEOUT = 10
NOTIFY_TITLE = "UniFi Matter Sync"


def _missing_results(report: SyncReport) -> list[MatchResult]:
    results = [r for r in report.results if r.state is MatchState.MISSING]
    return sorted(results, key=lambda r: r.node.node_id)


def missing_entries(report: SyncReport) -> list[dict[str, str]]:
    """Return the missing devices as event objects (name, model, state)."""
    return [
        {"name": r.node.name, "model": r.node.model, "state": r.state.value}
        for r in _missing_results(report)
    ]


def issue_id(key: str, ids: EntryIds = LEGACY_IDS) -> str:
    """Return the repair issue id for a device key, without exposing the key."""
    return ids.missing_issue(key)


class MissingTracker:
    """Turn reports and add attempts into events, repairs and a notification."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        store: MappingStore,
        options: Callable[[], Mapping[str, Any]],
        ids: EntryIds = LEGACY_IDS,
    ) -> None:
        """Initialize with a callable that returns the current options."""
        self._hass = hass
        self._entry_id = entry_id
        self._store = store
        self._options = options
        self._ids = ids

    async def async_report(self, report: SyncReport) -> None:
        """Handle a finished report. Never raises."""
        if report.blocked_reason:
            return
        try:
            await self._async_report(report)
        except Exception as err:  # noqa: BLE001 - never fail a report
            _LOGGER.warning("Missing device events failed: %s", type(err).__name__)

    async def async_add_attempts(
        self, report: SyncReport, devices: Iterable[DeviceApplyResult]
    ) -> None:
        """Fire one event per add attempt. Never raises."""
        try:
            missing = missing_entries(report)
            for device in devices:
                self._hass.bus.async_fire(
                    EVENT_CHANGED,
                    {
                        "entry_id": self._entry_id,
                        "reason": EVENT_REASON_ADD,
                        "missing": missing,
                        "device": device.node.name,
                        "model": device.node.model,
                        "outcome": device.outcome.value,
                        "error_code": sanitize_error_code(device.error_code),
                    },
                )
        except Exception as err:  # noqa: BLE001 - never fail a write run
            _LOGGER.warning("Add events failed: %s", type(err).__name__)

    async def _async_report(self, report: SyncReport) -> None:
        results = _missing_results(report)
        names = {r.node.key: r.node.name for r in results}
        current = frozenset(names)
        previous = self._store.last_missing
        try:
            self._async_sync_issues(results)
        except Exception as err:  # noqa: BLE001 - issues must not block events
            _LOGGER.warning("Missing device repairs failed: %s", type(err).__name__)
        if current == previous:
            return
        grown = [display_name(names[k]) for k in sorted(current - previous)]
        await self._store.async_set_last_missing(current)
        self._hass.bus.async_fire(
            EVENT_CHANGED,
            {
                "entry_id": self._entry_id,
                "reason": EVENT_REASON_MISSING_CHANGED,
                "missing": missing_entries(report),
                "new_missing": grown,
            },
        )
        if grown:
            await self._async_notify(grown)

    def _async_sync_issues(self, results: list[MatchResult]) -> None:
        """Create an issue per missing device (capped) and clear the rest.

        Only this entry's own issues are cleared: another entry's missing
        device issues are never touched (issue 16).
        """
        ids = self._ids
        wanted: dict[str, MatchResult] = {
            issue_id(r.node.key, ids): r for r in results[:MAX_MISSING_ISSUES]
        }
        extra = len(results) - MAX_MISSING_ISSUES
        registry = ir.async_get(self._hass)
        for domain, existing in list(registry.issues):
            if (
                domain == DOMAIN
                and ids.owns_missing_issue(existing)
                and existing not in wanted
            ):
                ir.async_delete_issue(self._hass, DOMAIN, existing)
        for issue, result in wanted.items():
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                issue,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="missing_device",
                translation_placeholders=ids.placeholders(
                    name=display_name(result.node.name),
                    model=display_name(result.node.model or "unknown"),
                ),
            )
        if extra > 0:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                ids.issue(ISSUE_MISSING_SUMMARY),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_MISSING_SUMMARY,
                translation_placeholders=ids.placeholders(count=str(extra)),
            )
        else:
            ir.async_delete_issue(self._hass, DOMAIN, ids.issue(ISSUE_MISSING_SUMMARY))

    async def _async_notify(self, names: list[str]) -> None:
        """Call the configured notify service. Quiet when it is gone."""
        target = str(self._options().get(OPT_NOTIFY_SERVICE) or "").strip()
        if not target:
            return
        domain, _, service = target.partition(".")
        if domain != NOTIFY_DOMAIN:
            # An older stored value or a hand edited entry must never turn the
            # option into a general action hook.
            _LOGGER.debug("Notify target ignored: not a notify service")
            return
        prefix = (
            "Missing in UniFi: "
            if self._ids.legacy
            else f"Missing in UniFi ({self._ids.title}): "
        )
        message = prefix + ", ".join(names)
        try:
            if not service or not self._hass.services.has_service(domain, service):
                _LOGGER.debug("Notify service not available")
                return
            async with asyncio.timeout(NOTIFY_TIMEOUT):
                await self._hass.services.async_call(
                    domain,
                    service,
                    {"title": NOTIFY_TITLE, "message": message},
                    blocking=True,
                )
        except Exception as err:  # noqa: BLE001 - never fail a report
            _LOGGER.debug("Notify call failed: %s", type(err).__name__)
