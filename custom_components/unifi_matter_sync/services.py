"""Admin-only services of UniFi Matter Sync.

sync, generate_share_code, doctor, guide_sleepy_device and
remove_stale_fabric. remove_stale_fabric is guarded, off by default and acts
on one device per call.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any, NoReturn

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
import probatio

from . import guide, matter_source
from .const import (
    ATTR_CONFIRM,
    ATTR_DEVICE_ID,
    ATTR_DRY_RUN,
    ATTR_MAX_DEVICES,
    DEFAULT_SLEEPY_MODELS,
    DOMAIN,
    MAX_DEVICES_DEFAULT,
    MAX_DEVICES_LIMIT,
    OPT_SLEEPY_MODELS,
    SERVICE_DOCTOR,
    SERVICE_GENERATE_SHARE_CODE,
    SERVICE_REMOVE_STALE_FABRIC,
    SERVICE_SYNC,
    SHARE_TIMEOUT_DEFAULT,
)
from .coordinator import UnifiMatterSyncConfigEntry
from .doctor import async_run_doctor, summarize
from .issues import async_create_certificate_issue
from .models import ApplyReport, MatchState, SyncReport
from .unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiError,
    UnifiSessionExpired,
)

SYNC_SCHEMA = probatio.Schema(
    {
        probatio.Optional(ATTR_DRY_RUN, default=True): cv.boolean,
        probatio.Optional(ATTR_CONFIRM, default=False): cv.boolean,
        probatio.Optional(ATTR_DEVICE_ID): cv.string,
        probatio.Optional(ATTR_MAX_DEVICES, default=MAX_DEVICES_DEFAULT): probatio.All(
            probatio.Coerce(int),
            probatio.Range(min=1, max=MAX_DEVICES_LIMIT),
        ),
    }
)

SHARE_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_DEVICE_ID): cv.string,
        probatio.Required(ATTR_CONFIRM): cv.boolean,
    }
)

DOCTOR_SCHEMA = probatio.Schema({})
GUIDE_SCHEMA = probatio.Schema({probatio.Required(ATTR_DEVICE_ID): cv.string})

# One explicit device per call: a single id string, never a list or a pattern.
# confirm is required; dry_run defaults to true, so a removal needs both
# dry_run false and confirm true.
REMOVE_FABRIC_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_DEVICE_ID): probatio.All(
            cv.string, probatio.Length(min=1)
        ),
        probatio.Required(ATTR_CONFIRM): cv.boolean,
        probatio.Optional(ATTR_DRY_RUN, default=True): cv.boolean,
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
        "missing_unconfirmed": sum(1 for r in report.results if r.unconfirmed),
        "present_offline": report.count(MatchState.PRESENT_OFFLINE),
        "orphan_nodes": report.orphan_nodes,
        "node_list_available": report.node_list_available,
        "ambiguous": report.count(MatchState.AMBIGUOUS),
        "matched": report.count(MatchState.MATCHED),
        "skipped": report.count(MatchState.SKIPPED),
        "only_in_unifi": len(report.only_in_unifi),
        "ipv6_evidence": report.ipv6_evidence.as_dict()
        if report.ipv6_evidence is not None
        else None,
        "stale_unifi_fabric": report.count(MatchState.STALE_UNIFI_FABRIC),
        "fabric_evidence": report.fabric_evidence.as_dict()
        if report.fabric_evidence is not None
        else None,
        "devices": [
            {
                "name": r.node.name,
                "vendor": r.node.vendor,
                "model": r.node.model,
                "state": r.state.value,
                "reason": r.reason.value if r.reason else None,
                "strength": r.strength.value if r.strength else None,
                "message": r.message,
                "unconfirmed": r.unconfirmed,
            }
            for r in report.results
        ],
    }


def _raise_reauth(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    reason: str,
    err: Exception | None,
) -> NoReturn:
    """Raise like the coordinator does: repair issue if needed, then reauth."""
    if reason == "certificate_changed":
        async_create_certificate_issue(hass)
    entry.async_start_reauth(hass)
    raise HomeAssistantError(translation_domain=DOMAIN, translation_key=reason) from err


def summarize_apply(applied: ApplyReport) -> dict[str, Any]:
    """Return the write run response. Never contains a code."""
    return {
        **summarize_report(applied.report),
        "write": True,
        "aborted": applied.aborted,
        "latched_reason": applied.latched_reason,
        "guidance": list(applied.guidance),
        "results": [
            {
                "name": d.node.name,
                "vendor": d.node.vendor,
                "model": d.node.model,
                "outcome": d.outcome.value,
                "error_code": d.error_code,
                "message": d.message,
            }
            for d in applied.devices
        ],
    }


async def _async_sync(call: ServiceCall) -> dict[str, Any] | None:
    hass = call.hass
    entry = _get_entry(hass)
    data = entry.runtime_data
    device_id: str | None = call.data.get(ATTR_DEVICE_ID)
    if not call.data[ATTR_DRY_RUN]:
        # Writes need dry_run false AND confirm true AND write mode api AND
        # no latch. Each check raises a translated ServiceValidationError.
        if call.data[ATTR_CONFIRM] is not True:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="confirm_required_for_write",
            )
        data.sync_manager.check_write_allowed()
        try:
            applied = await data.sync_manager.async_apply(
                [device_id] if device_id else None,
                max_devices=call.data[ATTR_MAX_DEVICES],
                confirm=True,
            )
        except UnifiCertificateChanged as err:
            _raise_reauth(hass, entry, "certificate_changed", err)
        except UnifiAuthError as err:
            _raise_reauth(hass, entry, "invalid_auth", err)
        except UnifiSessionExpired as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="session_throttled"
            ) from err
        except UnifiError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="apply_failed"
            ) from err
        data.coordinator.async_set_updated_data(applied.report)
        if applied.reauth_reason:
            _raise_reauth(hass, entry, applied.reauth_reason, None)
        return summarize_apply(applied) if call.return_response else None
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
    nodes = await matter_source.async_get_nodes(hass, _sleepy_models(hass))
    node = next((n for n in nodes if n.node_id == node_id), None)
    if node is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="device_not_matter"
        )
    # A sleepy device is only ever targeted explicitly here, so it is allowed
    # with a warning instead of being refused.
    warnings = [SLEEPY_WARNING] if node.is_sleepy else []
    # Never share while a write run (or another share) is using a window.
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    guard: AbstractAsyncContextManager[None] = (
        entries[0].runtime_data.sync_manager.async_exclusive()
        if entries
        else nullcontext()
    )
    async with guard:
        opened = False
        try:
            code = await matter_source.async_open_commissioning_window(hass, node_id)
            opened = True
            return {
                "manual_code": code.manual_code,
                "qr_code": code.qr_code,
                "expires_at": code.expires_at.isoformat(),
                "timeout": SHARE_TIMEOUT_DEFAULT,
                "warnings": warnings,
            }
        except BaseException as err:
            # Only revoke a window this call opened.
            if opened:
                await matter_source.async_revoke_commissioning(hass, node_id)
            if isinstance(err, HomeAssistantError) or not isinstance(err, Exception):
                raise
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="commissioning_window_failed",
            ) from err


async def _async_doctor(call: ServiceCall) -> dict[str, Any]:
    """Run the read only setup doctor; also posts its notification."""
    return summarize(await async_run_doctor(call.hass))


async def _async_guide_sleepy_device(call: ServiceCall) -> dict[str, Any]:
    """Return manual add guidance for one sleepy device. Read only, no code."""
    entry = _get_entry(call.hass)
    result = await guide.async_guide(call.hass, entry, call.data[ATTR_DEVICE_ID])
    return result.as_response()


async def _async_remove_stale_fabric(call: ServiceCall) -> dict[str, Any]:
    hass = call.hass
    entry = _get_entry(hass)
    try:
        removal = await entry.runtime_data.sync_manager.async_remove_stale_fabric(
            call.data[ATTR_DEVICE_ID],
            confirm=call.data[ATTR_CONFIRM],
            dry_run=call.data[ATTR_DRY_RUN],
        )
    except UnifiCertificateChanged as err:
        _raise_reauth(hass, entry, "certificate_changed", err)
    except UnifiAuthError as err:
        _raise_reauth(hass, entry, "invalid_auth", err)
    except UnifiSessionExpired as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="session_throttled"
        ) from err
    except UnifiError as err:
        # UniFi's lists could not be read: the absence is not proven.
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="remove_fabric_unifi_unreadable",
        ) from err
    return removal.as_dict()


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
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DOCTOR,
        _async_doctor,
        schema=DOCTOR_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        guide.SERVICE_GUIDE_SLEEPY_DEVICE,
        _async_guide_sleepy_device,
        schema=GUIDE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REMOVE_STALE_FABRIC,
        _async_remove_stale_fabric,
        schema=REMOVE_FABRIC_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
