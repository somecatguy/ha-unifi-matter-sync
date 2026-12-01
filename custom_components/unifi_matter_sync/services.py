"""Admin-only services of UniFi Matter Sync.

sync, generate_share_code, doctor, guide_sleepy_device, remove_stale_fabric
and sync_names. remove_stale_fabric and sync_names are guarded, off by default
and act on one device per call.

Every service acts on one config entry (issue 16): the optional
config_entry_id, else the only entry, else the one entry responsible for the
named device's Thread network. Anything else is refused as ambiguous; no
entry is ever guessed.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Any, NoReturn

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_CONFIG_ENTRY_ID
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
    SERVICE_SYNC_NAMES,
    SHARE_TIMEOUT_DEFAULT,
)
from .coordinator import UnifiMatterSyncConfigEntry
from .display import display_name
from .doctor import async_run_doctor, summarize
from .issues import async_create_certificate_issue
from .models import ApplyReport, MatchState, SyncReport
from .scope import Ownership, entry_ids, other_entries, scope_view
from .sync import async_global_exclusive
from .unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiError,
    UnifiSessionExpired,
)

_ENTRY_FIELD = probatio.Optional(ATTR_CONFIG_ENTRY_ID)

SYNC_SCHEMA = probatio.Schema(
    {
        _ENTRY_FIELD: cv.string,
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
        _ENTRY_FIELD: cv.string,
        probatio.Required(ATTR_DEVICE_ID): cv.string,
        probatio.Required(ATTR_CONFIRM): cv.boolean,
    }
)

DOCTOR_SCHEMA = probatio.Schema({_ENTRY_FIELD: cv.string})
GUIDE_SCHEMA = probatio.Schema(
    {_ENTRY_FIELD: cv.string, probatio.Required(ATTR_DEVICE_ID): cv.string}
)

# One explicit device per call: a single id string, never a list or a pattern.
# confirm is required; dry_run defaults to true, so a removal needs both
# dry_run false and confirm true.
REMOVE_FABRIC_SCHEMA = probatio.Schema(
    {
        _ENTRY_FIELD: cv.string,
        probatio.Required(ATTR_DEVICE_ID): probatio.All(
            cv.string, probatio.Length(min=1)
        ),
        probatio.Required(ATTR_CONFIRM): cv.boolean,
        probatio.Optional(ATTR_DRY_RUN, default=True): cv.boolean,
    }
)

# Names: dry_run defaults to true and confirm is needed for a real run. The
# device is optional (without it the first device that would be renamed).
SYNC_NAMES_SCHEMA = probatio.Schema(
    {
        _ENTRY_FIELD: cv.string,
        probatio.Optional(ATTR_DEVICE_ID): probatio.All(
            cv.string, probatio.Length(min=1)
        ),
        probatio.Optional(ATTR_CONFIRM, default=False): cv.boolean,
        probatio.Optional(ATTR_DRY_RUN, default=True): cv.boolean,
    }
)

SLEEPY_WARNING = (
    "This device is sleepy. Wake it (for example press its button) right "
    "before using the code, or commissioning may time out."
)


def _refuse(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


async def _async_owner(
    hass: HomeAssistant,
    entries: list[UnifiMatterSyncConfigEntry],
    device_id: str,
) -> UnifiMatterSyncConfigEntry:
    """Return the one entry responsible for a device's Thread network.

    Reads only the Matter server's cache. Refuses when no entry or more than
    one entry is responsible (unknown network name, no scope, shared scope).
    """
    node_id = matter_source.node_id_for_device(hass, device_id)
    nodes = await matter_source.async_get_nodes(hass)
    node = next((n for n in nodes if n.node_id == node_id), None)
    if node is None:
        raise _refuse("device_not_matter")
    owners = [
        e
        for e in entries
        if scope_view(hass, e).classify(node.thread_network, node.thread_ext_pan_id)
        is Ownership.IN
    ]
    if len(owners) != 1:
        raise _refuse("entry_ambiguous")
    return owners[0]


async def _async_resolve(
    hass: HomeAssistant,
    call: ServiceCall,
    *,
    device_id: str | None = None,
    loaded: bool = True,
) -> UnifiMatterSyncConfigEntry:
    """Return the entry a call acts on; never guess between entries.

    1. config_entry_id names it (it must be an entry of this integration);
    2. otherwise the only entry of this integration;
    3. otherwise the one entry responsible for device_id's Thread network.
    Anything else is refused with entry_ambiguous. With loaded=True the
    entry must be loaded.
    """
    entry: UnifiMatterSyncConfigEntry | None
    if entry_id := call.data.get(ATTR_CONFIG_ENTRY_ID):
        entry = hass.config_entries.async_get_entry(str(entry_id))
        if entry is None or entry.domain != DOMAIN:
            raise _refuse("entry_not_found")
    else:
        entries: list[UnifiMatterSyncConfigEntry] = other_entries(hass, "")
        if not entries:
            raise _refuse("not_loaded")
        if loaded:
            # A failing entry cannot serve the call: prefer the loaded ones
            # and fall back to all of them only when none is loaded.
            running = [e for e in entries if e.state is ConfigEntryState.LOADED]
            entries = running or entries
        if len(entries) == 1:
            entry = entries[0]
        elif device_id:
            entry = await _async_owner(hass, entries, device_id)
        else:
            raise _refuse("entry_ambiguous")
    if loaded and entry.state is not ConfigEntryState.LOADED:
        raise _refuse("not_loaded")
    return entry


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
        "out_of_scope": report.out_of_scope,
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
        async_create_certificate_issue(hass, entry_ids(entry))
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
    device_id: str | None = call.data.get(ATTR_DEVICE_ID)
    entry = await _async_resolve(hass, call, device_id=device_id)
    data = entry.runtime_data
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


async def _async_share_entry(
    hass: HomeAssistant, call: ServiceCall, device_id: str
) -> UnifiMatterSyncConfigEntry | None:
    """Return the entry whose options a share code uses, None for defaults.

    An invalid config_entry_id is refused. Otherwise an entry is only used
    when exactly one can be told to own the device; when that is unclear
    (second console without scope, shared scope, device without network
    name) the default sleepy models and the process wide lock are used,
    the same as with no entry at all.
    """
    if call.data.get(ATTR_CONFIG_ENTRY_ID):
        return await _async_resolve(hass, call, device_id=device_id, loaded=False)
    if not other_entries(hass, ""):
        return None
    try:
        return await _async_resolve(hass, call, device_id=device_id, loaded=False)
    except ServiceValidationError as err:
        if err.translation_key != "entry_ambiguous":
            raise
        return None


async def _async_generate_share_code(call: ServiceCall) -> dict[str, Any]:
    hass = call.hass
    if call.data[ATTR_CONFIRM] is not True:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="confirm_required"
        )
    device_id = call.data[ATTR_DEVICE_ID]
    # Without any entry the share still works (it is Home Assistant's own
    # Matter device), guarded by the process wide write lock only.
    entry = await _async_share_entry(hass, call, device_id)
    sleepy = (
        entry.options.get(OPT_SLEEPY_MODELS, DEFAULT_SLEEPY_MODELS)
        if entry is not None
        else DEFAULT_SLEEPY_MODELS
    )
    node_id = matter_source.node_id_for_device(hass, device_id)
    nodes = await matter_source.async_get_nodes(hass, list(sleepy))
    node = next((n for n in nodes if n.node_id == node_id), None)
    if node is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="device_not_matter"
        )
    # A sleepy device is only ever targeted explicitly here, so it is allowed
    # with a warning instead of being refused.
    warnings = [SLEEPY_WARNING] if node.is_sleepy else []
    # Never share while a write run (or another share) of any entry is
    # using a window: the entry's lock and the process wide write lock.
    guard: AbstractAsyncContextManager[None] = (
        entry.runtime_data.sync_manager.async_exclusive()
        if entry is not None and entry.state is ConfigEntryState.LOADED
        else async_global_exclusive(hass)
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
    entry = await _async_resolve(call.hass, call, loaded=False)
    return summarize(await async_run_doctor(call.hass, entry))


async def _async_guide_sleepy_device(call: ServiceCall) -> dict[str, Any]:
    """Return manual add guidance for one sleepy device. Read only, no code."""
    device_id = call.data[ATTR_DEVICE_ID]
    entry = await _async_resolve(call.hass, call, device_id=device_id)
    result = await guide.async_guide(call.hass, entry, device_id)
    return result.as_response()


async def _async_remove_stale_fabric(call: ServiceCall) -> dict[str, Any]:
    hass = call.hass
    entry = await _async_resolve(hass, call, device_id=call.data[ATTR_DEVICE_ID])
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


async def _async_sync_names(call: ServiceCall) -> dict[str, Any]:
    hass = call.hass
    device_id: str | None = call.data.get(ATTR_DEVICE_ID)
    entry = await _async_resolve(hass, call, device_id=device_id)
    try:
        report = await entry.runtime_data.sync_manager.async_sync_names(
            device_id,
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
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="name_sync_failed"
        ) from err
    return report.as_dict(display_name)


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
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SYNC_NAMES,
        _async_sync_names,
        schema=SYNC_NAMES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
