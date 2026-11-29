"""Admin-only services: sync (report only in v0.1) and generate_share_code."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.service import async_register_admin_service
import probatio

from . import matter_source
from .const import (
    ATTR_CONFIRM,
    ATTR_DEVICE_ID,
    ATTR_DRY_RUN,
    ATTR_TIMEOUT,
    DEFAULT_SLEEPY_MODELS,
    DOMAIN,
    ISSUE_WRITE_UNSUPPORTED,
    OPT_SLEEPY_MODELS,
    SERVICE_GENERATE_SHARE_CODE,
    SERVICE_SYNC,
    SHARE_TIMEOUT_DEFAULT,
    SHARE_TIMEOUT_MAX,
    SHARE_TIMEOUT_MIN,
)
from .coordinator import UnifiMatterSyncConfigEntry
from .models import MatchState, SyncReport
from .unifi.api import UnifiError

SYNC_SCHEMA = probatio.Schema(
    {
        probatio.Optional(ATTR_DRY_RUN, default=True): cv.boolean,
        probatio.Optional(ATTR_CONFIRM, default=False): cv.boolean,
        probatio.Optional(ATTR_DEVICE_ID): cv.string,
    }
)

SHARE_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_DEVICE_ID): cv.string,
        probatio.Required(ATTR_CONFIRM): cv.boolean,
        probatio.Optional(ATTR_TIMEOUT, default=SHARE_TIMEOUT_DEFAULT): probatio.All(
            probatio.Coerce(int),
            probatio.Clamp(min=SHARE_TIMEOUT_MIN, max=SHARE_TIMEOUT_MAX),
        ),
    }
)

SLEEPY_WARNING = (
    "This device is sleepy. Wake it (for example press its button) right "
    "before using the code, or commissioning may time out."
)


def _get_entry(hass: HomeAssistant) -> UnifiMatterSyncConfigEntry:
    entries: list[UnifiMatterSyncConfigEntry] = (
        hass.config_entries.async_loaded_entries(DOMAIN)
    )
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_loaded"
        )
    return entries[0]


def summarize_report(report: SyncReport) -> dict[str, Any]:
    """Return a service response summary. No addresses or identifiers."""
    return {
        "controller_version": report.controller_version,
        "blocked_reason": report.blocked_reason,
        "missing": report.count(MatchState.MISSING),
        "ambiguous": report.count(MatchState.AMBIGUOUS),
        "matched": report.count(MatchState.MATCHED),
        "skipped": report.count(MatchState.SKIPPED),
        "only_in_unifi": len(report.only_in_unifi),
        "devices": [
            {
                "name": r.node.name,
                "vendor": r.node.vendor,
                "model": r.node.model,
                "state": r.state.value,
                "reason": r.reason.value if r.reason else None,
                "strength": r.strength.value if r.strength else None,
                "message": r.message,
            }
            for r in report.results
        ],
    }


async def _async_sync(call: ServiceCall) -> dict[str, Any] | None:
    hass = call.hass
    if not call.data[ATTR_DRY_RUN]:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_WRITE_UNSUPPORTED,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_WRITE_UNSUPPORTED,
        )
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="write_mode_not_available_in_v0_1",
        )
    entry = _get_entry(hass)
    data = entry.runtime_data
    device_id: str | None = call.data.get(ATTR_DEVICE_ID)
    if device_id:
        try:
            report = await data.sync_manager.async_plan(device_id)
        except UnifiError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="report_failed"
            ) from err
    else:
        await data.coordinator.async_refresh()
        if not data.coordinator.last_update_success or data.coordinator.data is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="report_failed"
            )
        report = data.coordinator.data
    return summarize_report(report) if call.return_response else None


def _sleepy_models(hass: HomeAssistant) -> list[str]:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if entries:
        return list(entries[0].options.get(OPT_SLEEPY_MODELS, DEFAULT_SLEEPY_MODELS))
    return list(DEFAULT_SLEEPY_MODELS)


async def _async_generate_share_code(call: ServiceCall) -> dict[str, Any]:
    hass = call.hass
    if call.data[ATTR_CONFIRM] is not True:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="confirm_required"
        )
    node_id = matter_source.node_id_for_device(hass, call.data[ATTR_DEVICE_ID])
    timeout = matter_source.clamp_timeout(call.data[ATTR_TIMEOUT])
    nodes = await matter_source.async_get_nodes(hass, _sleepy_models(hass))
    node = next((n for n in nodes if n.node_id == node_id), None)
    if node is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="device_not_matter"
        )
    # A sleepy device is only ever targeted explicitly here, so it is allowed
    # with a warning instead of being refused.
    warnings = [SLEEPY_WARNING] if node.is_sleepy else []
    try:
        code = await matter_source.async_open_commissioning_window(
            hass, node_id, timeout
        )
        return {
            "manual_code": code.manual_code,
            "qr_code": code.qr_code,
            "expires_at": code.expires_at.isoformat(),
            "timeout": timeout,
            "warnings": warnings,
        }
    except BaseException as err:
        await matter_source.async_revoke_commissioning(hass, node_id)
        if isinstance(err, HomeAssistantError) or not isinstance(err, Exception):
            raise
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="commissioning_window_failed"
        ) from err


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the admin services."""
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SYNC,
        _async_sync,
        schema=SYNC_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_GENERATE_SHARE_CODE,
        _async_generate_share_code,
        schema=SHARE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
