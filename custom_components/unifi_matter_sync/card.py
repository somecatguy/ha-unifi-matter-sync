"""Serve the Thread topology Lovelace card and load it in the frontend.

The card is a single plain JavaScript module shipped in `www/`. It is served
from a static path and added to every frontend page as an extra module URL,
so no separate HACS install or dashboard resource is needed. The URL carries
the integration version as a query, so a new release is not hidden behind a
cached old file.
"""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import quote

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig  # type: ignore[attr-defined]
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CARD_FILENAME = "topology-card.js"
CARD_PATH = Path(__file__).parent / "www" / CARD_FILENAME
CARD_URL = f"/{DOMAIN}/{CARD_FILENAME}"
DATA_CARD_URL: HassKey[str] = HassKey(f"{DOMAIN}_card_url")


async def async_register_card(hass: HomeAssistant) -> str | None:
    """Serve the card and add it to the frontend, once per Home Assistant run.

    Returns the module URL, or None when the frontend or the HTTP server is
    not loaded (the integration then works without the card). A second call,
    for example after a config entry reload, changes nothing.
    """
    if (url := hass.data.get(DATA_CARD_URL)) is not None:
        return url
    if hass.http is None or "frontend" not in hass.config.components:
        _LOGGER.debug("Frontend not loaded; the topology card is not registered")
        return None
    integration = await async_get_integration(hass, DOMAIN)
    # Checked again after the await: a concurrent call may have won.
    if (url := hass.data.get(DATA_CARD_URL)) is not None:
        return url
    version = quote(str(integration.version or "0"), safe="")
    url = f"{CARD_URL}?v={version}"
    hass.data[DATA_CARD_URL] = url
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_PATH), True)]
    )
    add_extra_js_url(hass, url)
    return url
