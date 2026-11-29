"""UniFi Network access for UniFi Matter Sync."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import aiohttp
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from ..const import CONF_FINGERPRINT, CONF_SITE
from .client import UnifiClient


def async_create_unifi_client(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> UnifiClient:
    """Create a client with a dedicated session (never the shared HA session)."""
    session = async_create_clientsession(
        hass, cookie_jar=aiohttp.CookieJar(unsafe=True)
    )
    return UnifiClient(
        session,
        host=data[CONF_HOST],
        port=int(data[CONF_PORT]),
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        site=data[CONF_SITE],
        fingerprint=data[CONF_FINGERPRINT],
    )
