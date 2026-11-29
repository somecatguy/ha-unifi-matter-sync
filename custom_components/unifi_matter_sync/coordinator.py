"""Coordinator holding the latest SyncReport. It never polls on its own.

Scheduled runs only happen through the optional AutoSync (off by default).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .autosync import AutoSync
from .const import DOMAIN, ISSUE_CERTIFICATE_CHANGED
from .models import SyncReport
from .store import MappingStore
from .sync import SyncManager
from .unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiClientProtocol,
    UnifiError,
)

if TYPE_CHECKING:
    from .health import ThreadHealthCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass
class UnifiMatterSyncData:
    """Runtime data for a config entry."""

    client: UnifiClientProtocol
    store: MappingStore
    sync_manager: SyncManager
    coordinator: UnifiMatterSyncCoordinator
    auto_sync: AutoSync
    health: ThreadHealthCoordinator


type UnifiMatterSyncConfigEntry = ConfigEntry[UnifiMatterSyncData]


def async_create_certificate_issue(hass: HomeAssistant) -> None:
    """Create the certificate changed repair issue."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_CERTIFICATE_CHANGED,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_CERTIFICATE_CHANGED,
    )


class UnifiMatterSyncCoordinator(DataUpdateCoordinator[SyncReport]):
    """Holds the most recent report. Refreshed only on request."""

    config_entry: UnifiMatterSyncConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnifiMatterSyncConfigEntry,
        sync_manager: SyncManager,
    ) -> None:
        """Initialize without an update interval."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=None,
        )
        self._sync_manager = sync_manager

    async def _async_update_data(self) -> SyncReport:
        try:
            return await self._sync_manager.async_plan()
        except UnifiCertificateChanged as err:
            async_create_certificate_issue(self.hass)
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="certificate_changed"
            ) from err
        except UnifiAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except UnifiError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from err
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err
