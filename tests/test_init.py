"""Setup and unload tests."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import DOMAIN, ISSUE_CERTIFICATE_CHANGED
from custom_components.unifi_matter_sync.unifi import async_create_unifi_client
from custom_components.unifi_matter_sync.unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
    UnifiRateLimited,
)
from custom_components.unifi_matter_sync.unifi.client import UnifiClient

from .conftest import ENTRY_DATA
from .fakes import FakeUnifiClient


async def test_setup_and_unload(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    assert setup_integration.state is ConfigEntryState.LOADED
    assert hass.services.has_service(DOMAIN, "sync")
    assert hass.services.has_service(DOMAIN, "generate_share_code")
    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    assert setup_integration.state is ConfigEntryState.NOT_LOADED
    assert fake_unifi.closed


async def _setup_with(
    hass: HomeAssistant, entry: MockConfigEntry, client: FakeUnifiClient
) -> None:
    entry.add_to_hass(hass)
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=client,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.parametrize("exc", [UnifiConnectionError(), UnifiRateLimited()])
async def test_setup_not_ready(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    exc: Exception,
) -> None:
    client = FakeUnifiClient()
    client.login_exc = exc
    await _setup_with(hass, config_entry, client)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert client.closed


async def test_setup_auth_failed_starts_reauth(
    hass: HomeAssistant, matter_entry: MockConfigEntry, config_entry: MockConfigEntry
) -> None:
    client = FakeUnifiClient()
    client.login_exc = UnifiAuthError()
    with patch(
        "custom_components.unifi_matter_sync.config_flow.async_fetch_fingerprint"
    ):
        await _setup_with(hass, config_entry, client)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == SOURCE_REAUTH for f in flows)


async def test_setup_certificate_changed(
    hass: HomeAssistant, matter_entry: MockConfigEntry, config_entry: MockConfigEntry
) -> None:
    client = FakeUnifiClient()
    client.login_exc = UnifiCertificateChanged()
    await _setup_with(hass, config_entry, client)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_CERTIFICATE_CHANGED)


async def test_real_session_is_detached_without_home_assistant_warning(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    # Regression: closing a Home Assistant created session logs a warning.
    client = async_create_unifi_client(hass, ENTRY_DATA)
    await client.async_close()
    assert "closes the Home Assistant aiohttp session" not in caplog.text


async def test_real_client_factory_uses_dedicated_session(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.unifi_matter_sync.unifi.async_create_clientsession"
    ) as create:
        client = async_create_unifi_client(hass, ENTRY_DATA)
    assert isinstance(client, UnifiClient)
    kwargs = create.call_args.kwargs
    assert kwargs["cookie_jar"].__class__.__name__ == "CookieJar"
    assert "verify_ssl" not in kwargs
