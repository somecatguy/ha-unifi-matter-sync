"""Diagnostics with aggressive redaction."""

from __future__ import annotations

import re
import sys
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    __version__ as HA_VERSION,
)
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import (
    AUTO_ADD_MIN_RUNS,
    AUTO_ADD_MIN_SPAN,
    AUTO_SYNC_INTERVAL_DEFAULT,
    CONF_ENTRY_LABEL,
    CONF_FINGERPRINT,
    CONF_SITE,
    CONF_THREAD_EXT_PAN_ID,
    CONF_THREAD_NETWORK,
    CONF_WRITE_MODE,
    CONSOLE_MIN_UPTIME,
    DOMAIN,
    FABRIC_ALERTS_DEFAULT,
    HEALTH_INTERVAL_DEFAULT,
    HEALTH_POLLING_DEFAULT,
    HEALTH_READ_NODES_DEFAULT,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    OPT_AUTO_SYNC_INTERVAL,
    OPT_DIAGNOSTICS_NAMES,
    OPT_FABRIC_ALERTS,
    OPT_HEALTH_INTERVAL,
    OPT_HEALTH_POLLING,
    OPT_HEALTH_READ_NODES,
    OPT_IGNORED_DEVICES,
    OPT_MANUAL_MAPPINGS,
    OPT_NOTIFY_SERVICE,
    OPT_SLEEPY_MODELS,
    WRITE_MODE_REPORT_ONLY,
)
from .coordinator import UnifiMatterSyncConfigEntry
from .drift import network_fabrics
from .health import ThreadHealthCoordinator
from .link import link_settings
from .models import MatchState
from .scope import other_entries

TO_REDACT = {
    CONF_HOST,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_FINGERPRINT,
    # The site name is often a user chosen place or customer name.
    CONF_SITE,
    # Thread network names are labels the user chose: kept out as well.
    CONF_THREAD_EXT_PAN_ID,
    CONF_THREAD_NETWORK,
    CONF_ENTRY_LABEL,
    OPT_MANUAL_MAPPINGS,
    OPT_IGNORED_DEVICES,
    OPT_NOTIFY_SERVICE,
    "manual_code",
    "qr_code",
    "setup_pin_code",
    "setup_code",
    "share_code",
    "client_id",
    "unifi_node_id",
    "pending_unifi_nodes",
    "apply_lines",
    "mac",
    "macs",
    "ipv6_addresses",
    "serial",
    "serial_number",
    "unique_id",
    "thread_client_id",
    "node_id",
    "ha_device_id",
    "parent_chain",
    "border_router",
    "mappings",
    # Matter fabric labels are chosen by each controller's owner.
    "label",
}


_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9 _-]")
_NAME_DIGITS = re.compile(r"\d{4,}")
NAME_MAX_LENGTH = 32


def sanitize_name(name: str) -> str:
    """Return a device name reduced to a harmless label.

    Only ASCII letters, digits, space, hyphen and underscore survive, digit
    runs of four or more (they could be part of a code or a serial) become
    one hash sign and the result is cut to NAME_MAX_LENGTH. A name can still
    hold a person's name: names are off in diagnostics unless asked for.
    """
    text = _NAME_UNSAFE.sub("?", name)
    text = _NAME_DIGITS.sub("#", text)
    return text[:NAME_MAX_LENGTH]


def _health_counts(health: ThreadHealthCoordinator) -> dict[str, Any]:
    """Thread health polling state and counts only: no names, ids or addresses."""
    data = health.data
    networks = data.networks if data is not None else None
    fabrics = network_fabrics(networks)
    return {
        "polling": health.enabled,
        "interval_minutes": int(health.interval.total_seconds() // 60),
        "last_poll_success": health.last_update_success,
        "failures_in_a_row": health.failures,
        "has_data": data is not None,
        "matched_devices": len(data.devices) if data is not None else 0,
        "clients_total": data.clients_total if data is not None else 0,
        "unmatched_clients": data.unmatched_clients if data is not None else 0,
        "networks": len(networks) if networks is not None else None,
        "border_routers": sum(len(n.border_routers) for n in networks)
        if networks is not None
        else None,
        "border_routers_online": sum(n.border_routers_online for n in networks)
        if networks is not None
        else None,
        # Counts and keywords only (drift.py).
        "drift": data.drift.as_dict()
        if data is not None and data.drift is not None
        else None,
        # Labels are redacted (TO_REDACT); vendor ids are public numbers.
        "fabrics": [{"label": f.label, "vendor_id": f.vendor_id} for f in fabrics]
        if fabrics is not None
        else None,
        "unknown_fabrics": len(data.unknown_fabrics)
        if data is not None and data.unknown_fabrics is not None
        else None,
    }


def _state_counts(report: Any) -> dict[str, int]:
    """Return how many results are in each state (every state, zeros too)."""
    return {state.value: report.count(state) for state in MatchState}


def _settings(entry: UnifiMatterSyncConfigEntry) -> dict[str, Any]:
    """Return the options as booleans, counts and keywords. No targets."""
    options = entry.options
    link = link_settings(options)
    return {
        "write_mode": options.get(
            CONF_WRITE_MODE, entry.data.get(CONF_WRITE_MODE, WRITE_MODE_REPORT_ONLY)
        ),
        "auto_sync": bool(options.get(OPT_AUTO_SYNC, False)),
        "auto_sync_interval_minutes": str(
            options.get(OPT_AUTO_SYNC_INTERVAL, AUTO_SYNC_INTERVAL_DEFAULT)
        ),
        # Whether a target is set, never which service it is.
        "notify_configured": bool(options.get(OPT_NOTIFY_SERVICE)),
        "health_polling": bool(options.get(OPT_HEALTH_POLLING, HEALTH_POLLING_DEFAULT)),
        "health_interval_minutes": options.get(
            OPT_HEALTH_INTERVAL, HEALTH_INTERVAL_DEFAULT
        ),
        "health_read_nodes": bool(
            options.get(OPT_HEALTH_READ_NODES, HEALTH_READ_NODES_DEFAULT)
        ),
        "fabric_alerts": bool(options.get(OPT_FABRIC_ALERTS, FABRIC_ALERTS_DEFAULT)),
        "link_alerts": link.enabled,
        "weak_signal_dbm": link.weak_dbm,
        "weak_signal_polls": link.weak_polls,
        "parent_flap_changes": link.flap_changes,
        "parent_flap_window_minutes": int(link.flap_window.total_seconds() // 60),
        "allow_untested_version": bool(options.get(OPT_ALLOW_UNTESTED_VERSION, False)),
        "allow_untested_version_write": bool(
            options.get(OPT_ALLOW_UNTESTED_VERSION_WRITE, False)
        ),
        "ignored_devices_count": len(options.get(OPT_IGNORED_DEVICES) or ()),
        "manual_mappings_count": len(options.get(OPT_MANUAL_MAPPINGS) or ()),
        "sleepy_models_count": len(options.get(OPT_SLEEPY_MODELS) or ()),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: UnifiMatterSyncConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    data = entry.runtime_data
    report = data.coordinator.data
    include_names = bool(entry.options.get(OPT_DIAGNOSTICS_NAMES, False))
    integration = await async_get_integration(hass, DOMAIN)
    report_dict: dict[str, Any] | None = None
    if report is not None:
        report_dict = {
            "created_at": report.created_at.isoformat(),
            "controller_version": report.controller_version,
            "blocked_reason": report.blocked_reason,
            "present_offline": sum(
                1 for r in report.results if r.state is MatchState.PRESENT_OFFLINE
            ),
            "results_total": len(report.results),
            "state_counts": _state_counts(report),
            "only_in_unifi_count": len(report.only_in_unifi),
            "warnings_count": len(report.warnings),
            "orphan_nodes": report.orphan_nodes,
            "node_list_available": report.node_list_available,
            # Counts only: how many node records name a known active client.
            "node_client_ids": report.node_client_ids.as_dict()
            if report.node_client_ids is not None
            else None,
            "ipv6_evidence": report.ipv6_evidence.as_dict()
            if report.ipv6_evidence is not None
            else None,
            # Counts only: no fabric id, key, node id or label.
            "fabric_evidence": report.fabric_evidence.as_dict()
            if report.fabric_evidence is not None
            else None,
            "results": [
                {
                    "node_id": r.node.node_id,
                    "ha_device_id": r.node.ha_device_id,
                    "vendor": r.node.vendor,
                    "model": r.node.model,
                    "available": r.node.available,
                    "is_sleepy": r.node.is_sleepy,
                    "state": r.state.value,
                    "reason": r.reason.value if r.reason else None,
                    "strength": r.strength.value if r.strength else None,
                    "thread_client_id": r.thread_client_id,
                    "message": r.message,
                }
                for r in report.results
            ],
            "only_in_unifi": [
                {
                    "thread_client_id": c.thread_client_id,
                    "vendor": c.vendor,
                    "model": c.model,
                    "status": c.status,
                    "matter_status": c.matter_status,
                    "ipv6_addresses": list(c.ipv6_addresses),
                    "border_router": c.border_router,
                    "parent_chain": list(c.parent_chain),
                }
                for c in report.only_in_unifi
            ],
        }
    if report_dict is not None and include_names:
        for item, result in zip(report_dict["results"], report.results, strict=True):
            item["device_name"] = sanitize_name(result.node.name)
    store = data.store
    return async_redact_data(
        {
            "versions": {
                "integration": str(integration.version),
                "home_assistant": HA_VERSION,
                "python": f"{sys.version_info.major}.{sys.version_info.minor}",
                "unifi_network": report.controller_version
                if report is not None
                else None,
            },
            "settings": _settings(entry),
            "debounce": {
                "min_runs": AUTO_ADD_MIN_RUNS,
                "min_span_minutes": int(AUTO_ADD_MIN_SPAN.total_seconds() // 60),
                "console_min_uptime_minutes": int(
                    CONSOLE_MIN_UPTIME.total_seconds() // 60
                ),
            },
            # Booleans and counts only: never the fabric id.
            "matter_fabric": {
                "known": store.fabric is not None,
                "records_of_other_fabrics": store.other_fabric_count,
            },
            "store_sizes": {
                "mapping_count": len(store.mappings),
                "pending": store.pending_count,
                "added_records": len(store.added),
                "last_missing": len(store.last_missing),
                "auto_paused": store.auto_pause is not None,
                "write_latched": store.write_latch is not None,
                "known_fabrics": len(store.known_fabrics)
                if store.known_fabrics is not None
                else None,
            },
            "names_included": include_names,
            "entry": {
                "title": "redacted",
                "data": dict(entry.data),
                "options": dict(entry.options),
                "unique_id": entry.unique_id,
            },
            "stored_mapping_count": len(data.store.mappings),
            "write": {
                "write_mode": data.sync_manager.write_mode,
                "write_enabled": data.sync_manager.write_enabled,
                "latch": dict(latch) if (latch := data.store.write_latch) else None,
                "pending_count": data.store.pending_count,
                "unresolved_count": sum(
                    1 for p in data.store.pending.values() if p.unresolved
                ),
                "added_count": len(data.store.added),
                "write_history": data.store.has_write_history,
            },
            "report": report_dict,
            "auto_sync": {
                "enabled": bool(entry.options.get(OPT_AUTO_SYNC, False)),
                "interval": str(
                    entry.options.get(
                        OPT_AUTO_SYNC_INTERVAL, AUTO_SYNC_INTERVAL_DEFAULT
                    )
                ),
                "scheduled": data.auto_sync.scheduled,
                "last_run": data.auto_sync.state.last_run.isoformat()
                if data.auto_sync.state.last_run
                else None,
                "last_result": data.auto_sync.state.result,
                "last_counts": dict(data.auto_sync.state.counts),
                "pause": dict(pause) if (pause := data.store.auto_pause) else None,
            },
            "thread_health": _health_counts(data.health),
            # Issue 16: booleans, counts and keywords only, never a name.
            "scope": {
                "thread_network_set": (view := data.sync_manager.scope()).own
                is not None,
                "other_entries": len(other_entries(hass, entry.entry_id)),
                "ids_carry_entry": not data.sync_manager.ids.legacy,
                "write_block": view.write_block(),
                "out_of_scope_last_report": report.out_of_scope
                if report is not None
                else None,
            },
        },
        TO_REDACT,
    )
