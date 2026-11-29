"""SyncManager: plan (report only) and the guarded apply path (write mode api).

Apply rules, all enforced here:
- write mode must be api and not latched, and confirm must be True;
- only MISSING nodes are candidates (never AMBIGUOUS or SKIPPED, never a
  MISSING node whose manual mapping points at an absent client);
- sleepy nodes only when explicitly targeted, mains powered nodes first;
- devices strictly one at a time, at most max_devices (default 1);
- a node already present in UniFi costs no window and no fabric slot;
- any non-success exit revokes the commissioning window (best effort);
- a failure, timeout or unexpected error aborts the run;
- a failed or timed out attempt blocks a new window for ADD_PENDING_TTL.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from . import matter_source
from .const import (
    ADD_PENDING_TTL,
    CONF_WRITE_MODE,
    DEFAULT_SLEEPY_MODELS,
    DOMAIN,
    ISSUE_UNTESTED_VERSION,
    ISSUE_WRITE_UNSUPPORTED,
    MAX_DEVICES_DEFAULT,
    MAX_DEVICES_LIMIT,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_IGNORED_DEVICES,
    OPT_MANUAL_MAPPINGS,
    OPT_SLEEPY_MODELS,
    SHARE_TIMEOUT_DEFAULT,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from .matching import MatchConfig, match_nodes
from .models import (
    ApplyOutcome,
    ApplyReport,
    DeviceApplyResult,
    HaMatterNode,
    MatchResult,
    MatchState,
    MatchStrength,
    SyncReport,
)
from .notify import async_publish_report
from .store import MappingStore
from .unifi.api import (
    AddStatus,
    UnifiAddInProgress,
    UnifiClientProtocol,
    UnifiCommissioningFailed,
    UnifiError,
    UnifiInvalidSetupCode,
    UnifiWriteUnsupported,
)
from .unifi.endpoints import (
    NODE_STATUS_COMMISSIONED,
    NODE_STATUSES_IN_PROGRESS,
    TESTED_NETWORK_VERSIONS,
)

_LOGGER = logging.getLogger(__name__)

# Outcomes that let the run continue with the next device.
_CONTINUE = frozenset({ApplyOutcome.ADDED, ApplyOutcome.ALREADY_PRESENT})


@dataclass(frozen=True, slots=True)
class _Plan:
    report: SyncReport
    nodes: tuple[HaMatterNode, ...] = ()
    target_node_ids: frozenset[int] = field(default_factory=frozenset)


def _guidance(node: HaMatterNode) -> str:
    target = f"device_id {node.ha_device_id}" if node.ha_device_id else "its device"
    return (
        f"{node.name}: add it by hand. Call unifi_matter_sync.generate_share_code "
        f"with {target} and confirm true, then enter the code in the UniFi "
        "Network UI before the window expires."
    )


def _apply_line(result: DeviceApplyResult) -> str:
    line = f"{result.node.name}: {result.outcome.value}"
    if result.error_code:
        line += f" ({result.error_code})"
    return line


class SyncManager:
    """Build reports comparing HA Matter nodes with UniFi, and apply them."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: UnifiClientProtocol,
        store: MappingStore,
        options: Mapping[str, Any],
        entry_data: Mapping[str, Any] | None = None,
    ) -> None:
        """Initialize the manager."""
        self._hass = hass
        self._client = client
        self._store = store
        self._options = options
        self._entry_data: Mapping[str, Any] = entry_data or {}
        self._lock = asyncio.Lock()

    def update_options(self, options: Mapping[str, Any]) -> None:
        """Replace the options snapshot used by the next plan."""
        self._options = options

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

    async def async_plan(self, target_device_id: str | None = None) -> SyncReport:
        """Compare HA and UniFi and publish the report. Never writes anywhere."""
        async with self._lock:
            target_node_id = (
                matter_source.node_id_for_device(self._hass, target_device_id)
                if target_device_id
                else None
            )
            plan = await self._async_build(target_device_id, target_node_id)
            async_publish_report(self._hass, plan.report)
            return plan.report

    def _match_config(
        self, target_node_id: int | None, target_node_ids: frozenset[int]
    ) -> MatchConfig:
        options = self._options
        return MatchConfig(
            manual_mappings=dict(options.get(OPT_MANUAL_MAPPINGS, {})),
            stored_mappings=self._store.mappings,
            ignored=frozenset(options.get(OPT_IGNORED_DEVICES, [])),
            targeted_node_id=target_node_id,
            targeted_node_ids=target_node_ids,
            now=dt_util.utcnow(),
        )

    async def _async_learn(self, results: Iterable[MatchResult]) -> None:
        learned = {
            r.node.key: r.thread_client_id
            for r in results
            if r.strength is MatchStrength.NAME and r.thread_client_id
        }
        await self._store.async_update(learned)

    async def _async_build(
        self,
        target_device_id: str | None,
        target_node_id: int | None = None,
        target_node_ids: frozenset[int] = frozenset(),
    ) -> _Plan:
        options = self._options
        info = await self._client.async_get_controller_info()
        warnings: list[str] = []
        if info.version not in TESTED_NETWORK_VERSIONS:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                ISSUE_UNTESTED_VERSION,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_UNTESTED_VERSION,
                translation_placeholders={
                    "version": info.version,
                    "tested": ", ".join(sorted(TESTED_NETWORK_VERSIONS)),
                },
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
        else:
            ir.async_delete_issue(self._hass, DOMAIN, ISSUE_UNTESTED_VERSION)

        clients = await self._client.async_list_thread_clients()
        nodes = await matter_source.async_get_nodes(
            self._hass, options.get(OPT_SLEEPY_MODELS, list(DEFAULT_SLEEPY_MODELS))
        )
        outcome = match_nodes(
            nodes, clients, self._match_config(target_node_id, target_node_ids)
        )
        await self._async_learn(outcome.results)

        results = outcome.results
        only_in_unifi = outcome.only_in_unifi
        if target_node_id is not None:
            results = tuple(r for r in results if r.node.node_id == target_node_id)
            only_in_unifi = ()
        return _Plan(
            SyncReport(
                created_at=dt_util.utcnow(),
                controller_version=info.version,
                results=results,
                only_in_unifi=only_in_unifi,
                targeted_device_id=target_device_id,
                warnings=tuple(warnings),
            ),
            nodes=tuple(nodes),
            target_node_ids=target_node_ids,
        )

    # ------------------------------------------------------------------ apply

    async def async_apply(
        self,
        device_ids: Sequence[str] | None = None,
        max_devices: int = MAX_DEVICES_DEFAULT,
        confirm: bool = False,
        timeout: int | None = SHARE_TIMEOUT_DEFAULT,
    ) -> ApplyReport:
        """Add MISSING Matter Thread devices to UniFi, one at a time."""
        if confirm is not True:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="confirm_required_for_write"
            )
        self.check_write_allowed()
        if self._lock.locked():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="sync_in_progress"
            )
        async with self._lock:
            return await self._async_apply_locked(
                list(device_ids or ()),
                max(1, min(MAX_DEVICES_LIMIT, int(max_devices))),
                matter_source.clamp_timeout(timeout),
            )

    async def _async_apply_locked(
        self, device_ids: list[str], max_devices: int, timeout: int
    ) -> ApplyReport:
        targets = frozenset(
            matter_source.node_id_for_device(self._hass, device_id)
            for device_id in device_ids
        )
        plan = await self._async_build(None, target_node_ids=targets)
        if not plan.report.blocked_reason and await self._async_reconcile():
            plan = await self._async_build(None, target_node_ids=targets)
        report = plan.report
        if report.blocked_reason:
            async_publish_report(self._hass, report)
            return ApplyReport(report=report)

        now = dt_util.utcnow()
        devices: list[DeviceApplyResult] = []
        candidates: list[HaMatterNode] = []
        for result in report.results:
            node = result.node
            if targets and node.node_id not in targets:
                continue
            if result.state is not MatchState.MISSING or (
                result.strength is MatchStrength.MANUAL
            ):
                if targets:
                    devices.append(
                        DeviceApplyResult(
                            node,
                            ApplyOutcome.NOT_MISSING,
                            message=f"state {result.state.value}, not added",
                        )
                    )
                continue
            if self._store.pending_since(node.key, now, ADD_PENDING_TTL):
                devices.append(
                    DeviceApplyResult(
                        node,
                        ApplyOutcome.PENDING_RETRY,
                        message="a recent attempt failed or timed out; wait 30 "
                        "minutes or clear pending attempts in the options",
                    )
                )
                continue
            candidates.append(node)
        # Mains powered first, then by node id. Strictly one at a time.
        candidates.sort(key=lambda n: (n.is_sleepy, n.node_id))
        selected, overflow = candidates[:max_devices], candidates[max_devices:]

        aborted = False
        latched: str | None = None
        attempted = 0
        for node in selected:
            attempted += 1
            outcome = await self._async_apply_one(node, plan, report, timeout)
            devices.append(outcome)
            if outcome.outcome is ApplyOutcome.WRITE_UNSUPPORTED:
                latched = outcome.error_code
            if outcome.outcome not in _CONTINUE:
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
            results=final.results,
            only_in_unifi=final.only_in_unifi,
            warnings=final.warnings,
            apply_lines=tuple(_apply_line(d) for d in devices) or ("Nothing to add.",),
        )
        async_publish_report(self._hass, final)
        return ApplyReport(
            report=final,
            devices=tuple(devices),
            aborted=aborted,
            latched_reason=latched,
            guidance=guidance,
        )

    async def _async_latch(self, reason: str, version: str | None) -> None:
        detected = version or "unknown"
        await self._store.async_latch_write(reason, detected)
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            ISSUE_WRITE_UNSUPPORTED,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_WRITE_UNSUPPORTED,
            translation_placeholders={"reason": reason, "version": detected},
        )
        _LOGGER.warning("UniFi write mode switched off: %s", reason)

    async def _async_reconcile(self) -> bool:
        """Adopt earlier timed out adds that UniFi has since commissioned."""
        pending = self._store.pending_unifi_nodes
        if not pending:
            return False
        try:
            nodes = {n.node_id: n for n in await self._client.async_list_matter_nodes()}
        except UnifiError as err:
            _LOGGER.debug("Reconcile skipped: %s", type(err).__name__)
            return False
        changed = False
        for key, unifi_node_id in pending.items():
            node = nodes.get(unifi_node_id)
            if node is not None and node.status == NODE_STATUS_COMMISSIONED:
                await self._store.async_update(
                    {key: node.client_id or str(node.node_id)}
                )
                await self._store.async_clear_pending(key)
                changed = True
        return changed

    async def _async_current_result(
        self, node: HaMatterNode, plan: _Plan
    ) -> MatchResult:
        """Re-match against a fresh UniFi client list with the current store."""
        clients = await self._client.async_list_thread_clients()
        outcome = match_nodes(
            plan.nodes, clients, self._match_config(None, plan.target_node_ids)
        )
        await self._async_learn(outcome.results)
        return next(r for r in outcome.results if r.node.node_id == node.node_id)

    async def _async_apply_one(
        self, node: HaMatterNode, plan: _Plan, report: SyncReport, timeout: int
    ) -> DeviceApplyResult:
        version = report.controller_version
        try:
            current = await self._async_current_result(node, plan)
            if current.state is MatchState.MATCHED:
                # Already in UniFi: no window, no fabric slot.
                return DeviceApplyResult(node, ApplyOutcome.ALREADY_PRESENT)
            if current.state is not MatchState.MISSING or (
                current.strength is MatchStrength.MANUAL
            ):
                return DeviceApplyResult(
                    node,
                    ApplyOutcome.NOT_MISSING,
                    message=f"state {current.state.value}, not added",
                )
            unifi_nodes = await self._client.async_list_matter_nodes()
        except UnifiWriteUnsupported as err:
            await self._async_latch(err.reason, version)
            return DeviceApplyResult(
                node, ApplyOutcome.WRITE_UNSUPPORTED, error_code=err.reason
            )
        except UnifiError as err:
            _LOGGER.warning("Write run aborted: %s", type(err).__name__)
            return DeviceApplyResult(
                node, ApplyOutcome.ERROR, message=type(err).__name__
            )
        if any(n.status in NODE_STATUSES_IN_PROGRESS for n in unifi_nodes):
            return DeviceApplyResult(
                node,
                ApplyOutcome.IN_PROGRESS_ELSEWHERE,
                message="another add is queued or commissioning in UniFi",
            )

        await self._store.async_mark_pending(node.key, dt_util.utcnow())
        try:
            code = await matter_source.async_open_commissioning_window(
                self._hass, node.node_id, timeout
            )
            result = await self._client.async_add_matter_device(code, node.name)
        except UnifiWriteUnsupported as err:
            # Pending stays: an unexpected answer may still have queued an add.
            await matter_source.async_revoke_commissioning(self._hass, node.node_id)
            await self._async_latch(err.reason, version)
            return DeviceApplyResult(
                node, ApplyOutcome.WRITE_UNSUPPORTED, error_code=err.reason
            )
        except UnifiCommissioningFailed as err:
            await matter_source.async_revoke_commissioning(self._hass, node.node_id)
            await self._store.async_mark_pending(
                node.key, dt_util.utcnow(), err.node_id
            )
            _LOGGER.warning("UniFi commissioning failed: %s", err.error_code)
            return DeviceApplyResult(
                node,
                ApplyOutcome.FAILED,
                error_code=err.error_code,
                unifi_node_id=err.node_id,
                message="the failed node stays in UniFi until you remove it there",
            )
        except (UnifiAddInProgress, UnifiInvalidSetupCode) as err:
            # Nothing was sent to UniFi.
            await matter_source.async_revoke_commissioning(self._hass, node.node_id)
            await self._store.async_clear_pending(node.key)
            if isinstance(err, UnifiAddInProgress):
                return DeviceApplyResult(
                    node,
                    ApplyOutcome.IN_PROGRESS_ELSEWHERE,
                    message="another add is queued or commissioning in UniFi",
                )
            return DeviceApplyResult(
                node, ApplyOutcome.ERROR, message="invalid manual pairing code"
            )
        except BaseException as err:
            await matter_source.async_revoke_commissioning(self._hass, node.node_id)
            if not isinstance(err, Exception):
                raise
            _LOGGER.warning("Write run aborted: %s", type(err).__name__)
            return DeviceApplyResult(
                node, ApplyOutcome.ERROR, message=type(err).__name__
            )

        if (
            result.success
            and result.status is AddStatus.COMMISSIONED
            and result.thread_client_id
        ):
            # Authoritative: the UniFi client id of the node this run added.
            await self._store.async_update({node.key: result.thread_client_id})
            await self._store.async_clear_pending(node.key)
            return DeviceApplyResult(
                node, ApplyOutcome.ADDED, unifi_node_id=result.node_id
            )
        await matter_source.async_revoke_commissioning(self._hass, node.node_id)
        await self._store.async_mark_pending(node.key, dt_util.utcnow(), result.node_id)
        return DeviceApplyResult(
            node,
            ApplyOutcome.TIMEOUT,
            unifi_node_id=result.node_id,
            message="no outcome from UniFi in time; a later run reconciles it",
        )
