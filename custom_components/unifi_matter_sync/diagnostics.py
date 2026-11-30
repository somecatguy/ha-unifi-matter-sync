"""Diagnostics with aggressive redaction."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import (
    AUTO_SYNC_INTERVAL_DEFAULT,
    CONF_FINGERPRINT,
    OPT_AUTO_SYNC,
    OPT_AUTO_SYNC_INTERVAL,
    OPT_IGNORED_DEVICES,
    OPT_MANUAL_MAPPINGS,
    OPT_NOTIFY_SERVICE,
)
from .coordinator import UnifiMatterSyncConfigEntry
from .health import ThreadHealthCoordinator
from .models import MatchState

TO_REDACT = {
    CONF_HOST,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_FINGERPRINT,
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
}


def _health_counts(health: ThreadHealthCoordinator) -> dict[str, Any]:
    """Thread health polling state and counts only: no names, ids or addresses."""
    data = health.data
    networks = data.networks if data is not None else None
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
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: UnifiMatterSyncConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    data = entry.runtime_data
    report = data.coordinator.data
    report_dict: dict[str, Any] | None = None
    if report is not None:
        report_dict = {
            "created_at": report.created_at.isoformat(),
            "controller_version": report.controller_version,
            "blocked_reason": report.blocked_reason,
            "present_offline": sum(
                1 for r in report.results if r.state is MatchState.PRESENT_OFFLINE
            ),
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
    return async_redact_data(
        {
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
        },
        TO_REDACT,
    )
