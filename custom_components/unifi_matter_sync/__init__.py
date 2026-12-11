"""UniFi Matter Sync: report Matter Thread devices missing in UniFi, and add them.

Adding is opt in (write mode api), guarded and one device per run by default.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .autosync import AutoSync
from .card import async_register_card
from .const import (
    AUTO_NAMES_NOTIFICATION_ID,
    AUTO_NOTIFICATION_ID,
    DOCTOR_NOTIFICATION_ID,
    DOMAIN,
    GUIDE_NOTIFICATION_ID,
    ISSUE_CERTIFICATE_CHANGED,
    LATCH_STORE_RESET,
    NOTIFICATION_ID,
    OPT_WRITE_HISTORY,
)
from .coordinator import (
    UnifiMatterSyncConfigEntry,
    UnifiMatterSyncCoordinator,
    UnifiMatterSyncData,
)
from .events import MissingTracker
from .health import ThreadHealthCoordinator
from .issues import (
    async_create_certificate_issue,
    async_delete_entry_issues,
    async_sync_scope_issue,
    async_sync_state_issues,
)
from .scope import entry_ids, other_entries, scope_view
from .services import async_setup_services
from .store import MappingStore
from .sync import SyncManager
from .unifi import async_create_unifi_client
from .unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiClientProtocol,
    UnifiError,
)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.SENSOR,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register services and the topology card once."""
    async_setup_services(hass)
    await async_register_card(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: UnifiMatterSyncConfigEntry
) -> bool:
    """Set up from a config entry. Only logs in; no report runs at startup.

    Every repair issue and notification it touches is this entry's own
    (scope.EntryIds): a setup or reload never deletes another entry's.
    """
    ids = entry_ids(entry)
    client = async_create_unifi_client(hass, entry.data)
    try:
        await client.async_login()
    except UnifiCertificateChanged as err:
        await client.async_close()
        async_create_certificate_issue(hass, ids)
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="certificate_changed"
        ) from err
    except UnifiAuthError as err:
        await client.async_close()
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="invalid_auth"
        ) from err
    except UnifiError as err:
        await client.async_close()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="cannot_connect"
        ) from err
    try:
        return await _async_finish_setup(hass, entry, client)
    except BaseException:
        # Anything after the login must not leave the session (and its login
        # slot) open: nothing else would close it for a failed setup.
        await client.async_close()
        raise


async def _async_finish_setup(
    hass: HomeAssistant,
    entry: UnifiMatterSyncConfigEntry,
    client: UnifiClientProtocol,
) -> bool:
    """Load the store, build the runtime data and forward the platforms."""
    ids = entry_ids(entry)
    ir.async_delete_issue(hass, DOMAIN, ids.issue(ISSUE_CERTIFICATE_CHANGED))

    store = MappingStore(hass, entry.entry_id)
    await store.async_load()

    def _update_options(options: dict[str, Any]) -> None:
        hass.config_entries.async_update_entry(entry, options=options)

    sync_manager = SyncManager(
        hass,
        client,
        store,
        entry.options,
        entry_data=entry.data,
        options_updater=_update_options,
        tracker=MissingTracker(hass, entry.entry_id, store, lambda: entry.options, ids),
        ids=ids,
        scope=lambda: scope_view(hass, entry),
    )
    if (
        entry.options.get(OPT_WRITE_HISTORY)
        and not store.has_write_history
        and store.write_latch is None
    ):
        # An add was sent before, but the records are gone: without them a
        # device could be added twice, so write mode waits for the user.
        await sync_manager.async_latch(LATCH_STORE_RESET, None)
    # The pause and the latch survive restarts in the store, their repair
    # issues do not: recreate (or delete) them from the stored state.
    async_sync_state_issues(hass, store.auto_pause, store.write_latch, ids)
    # More than one entry: an entry without its own Thread network scope is
    # report only, and says so right away (issue 16).
    async_sync_scope_issue(hass, scope_view(hass, entry).write_block(), ids)
    coordinator = UnifiMatterSyncCoordinator(hass, entry, sync_manager)
    auto_sync = AutoSync(hass, entry)
    health = ThreadHealthCoordinator(hass, entry, client, sync_manager)
    entry.runtime_data = UnifiMatterSyncData(
        client=client,
        store=store,
        sync_manager=sync_manager,
        coordinator=coordinator,
        auto_sync=auto_sync,
        health=health,
    )
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Off by default; when on, the first run is AUTO_SYNC_FIRST_DELAY away.
    auto_sync.async_configure(entry.options)
    entry.async_on_unload(auto_sync.async_cancel)
    # Read only Thread health polling (on by default): first poll shortly
    # after setup, then every interval.
    health.async_start()
    entry.async_on_unload(health.async_stop)
    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: UnifiMatterSyncConfigEntry
) -> None:
    """Use new options on the next report without reloading."""
    entry.runtime_data.sync_manager.update_options(entry.options)
    # Reschedules only when the toggle or the interval changed.
    entry.runtime_data.auto_sync.async_configure(entry.options)
    # Reschedules only when the health toggle or interval changed.
    entry.runtime_data.health.async_configure(entry.options)


async def async_unload_entry(
    hass: HomeAssistant, entry: UnifiMatterSyncConfigEntry
) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # Home Assistant cancels background tasks only after this returns, so
        # a running automatic sync is stopped here first: it must never meet
        # a detached session halfway through an add.
        await entry.runtime_data.auto_sync.async_shutdown()
        entry.runtime_data.sync_manager.clear_fabric_cache()
        await entry.runtime_data.client.async_close()
    return unloaded


async def async_remove_entry(
    hass: HomeAssistant, entry: UnifiMatterSyncConfigEntry
) -> None:
    """Remove what this entry left behind: storage, repairs and notifications.

    Only this entry's own store, repair issues and notifications go; another
    entry's stay (issue 16). Nothing is changed in UniFi or Matter: devices
    added to UniFi stay there.
    """
    ids = entry_ids(entry)
    await MappingStore(hass, entry.entry_id).async_remove()
    async_delete_entry_issues(
        hass, ids, last_entry=not other_entries(hass, entry.entry_id)
    )
    for notification_id in (
        NOTIFICATION_ID,
        AUTO_NOTIFICATION_ID,
        AUTO_NAMES_NOTIFICATION_ID,
        DOCTOR_NOTIFICATION_ID,
        GUIDE_NOTIFICATION_ID,
    ):
        persistent_notification.async_dismiss(hass, ids.notification(notification_id))
