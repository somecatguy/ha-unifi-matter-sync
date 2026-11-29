"""SyncManager: v0.1 only plans and reports. There is no apply path."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from . import matter_source
from .const import (
    DEFAULT_SLEEPY_MODELS,
    DOMAIN,
    ISSUE_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_IGNORED_DEVICES,
    OPT_MANUAL_MAPPINGS,
    OPT_SLEEPY_MODELS,
)
from .matching import MatchConfig, match_nodes
from .models import MatchStrength, SyncReport
from .notify import async_publish_report
from .store import MappingStore
from .unifi.api import UnifiClientProtocol
from .unifi.endpoints import TESTED_NETWORK_VERSIONS


class SyncManager:
    """Build read-only reports comparing HA Matter nodes with UniFi."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: UnifiClientProtocol,
        store: MappingStore,
        options: Mapping[str, Any],
    ) -> None:
        """Initialize the manager."""
        self._hass = hass
        self._client = client
        self._store = store
        self._options = options
        self._lock = asyncio.Lock()

    def update_options(self, options: Mapping[str, Any]) -> None:
        """Replace the options snapshot used by the next plan."""
        self._options = options

    async def async_plan(self, target_device_id: str | None = None) -> SyncReport:
        """Compare HA and UniFi and publish the report. Never writes anywhere."""
        async with self._lock:
            report = await self._async_build(target_device_id)
            async_publish_report(self._hass, report)
            return report

    async def _async_build(self, target_device_id: str | None) -> SyncReport:
        options = self._options
        target_node_id = (
            matter_source.node_id_for_device(self._hass, target_device_id)
            if target_device_id
            else None
        )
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
                return SyncReport(
                    created_at=dt_util.utcnow(),
                    controller_version=info.version,
                    blocked_reason=(
                        f"UniFi Network {info.version} is untested. Enable "
                        "'allow untested version' in the options to run the report."
                    ),
                    targeted_device_id=target_device_id,
                )
            warnings.append(f"UniFi Network {info.version} is untested.")
        else:
            ir.async_delete_issue(self._hass, DOMAIN, ISSUE_UNTESTED_VERSION)

        clients = await self._client.async_list_thread_clients()
        nodes = await matter_source.async_get_nodes(
            self._hass, options.get(OPT_SLEEPY_MODELS, list(DEFAULT_SLEEPY_MODELS))
        )
        outcome = match_nodes(
            nodes,
            clients,
            MatchConfig(
                manual_mappings=dict(options.get(OPT_MANUAL_MAPPINGS, {})),
                stored_mappings=self._store.mappings,
                ignored=frozenset(options.get(OPT_IGNORED_DEVICES, [])),
                targeted_node_id=target_node_id,
                now=dt_util.utcnow(),
            ),
        )
        learned = {
            r.node.key: r.thread_client_id
            for r in outcome.results
            if r.strength is MatchStrength.NAME and r.thread_client_id
        }
        await self._store.async_update(learned)

        results = outcome.results
        only_in_unifi = outcome.only_in_unifi
        if target_node_id is not None:
            results = tuple(r for r in results if r.node.node_id == target_node_id)
            only_in_unifi = ()
        return SyncReport(
            created_at=dt_util.utcnow(),
            controller_version=info.version,
            results=results,
            only_in_unifi=only_in_unifi,
            targeted_device_id=target_device_id,
            warnings=tuple(warnings),
        )
