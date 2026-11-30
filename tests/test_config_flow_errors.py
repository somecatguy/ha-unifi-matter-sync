"""#45: consistent config flow error handling and logging (fakes only)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import CONF_SITE, DOMAIN

from .fakes import FAKE_FINGERPRINT, FAKE_PASSWORD, FakeUnifiClient

FLOW = "custom_components.unifi_matter_sync.config_flow"
SECRET_TEXT = "synthetic-secret-in-message"
USER_INPUT = {
    CONF_HOST: "192.0.2.1",
    CONF_PORT: 443,
    CONF_USERNAME: "ha-matter-sync",
    CONF_PASSWORD: FAKE_PASSWORD,
    CONF_SITE: "default",
}
LOG_LINE = "Unexpected error in the config flow: {}"


def _error_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]


def _assert_no_secrets(caplog: pytest.LogCaptureFixture) -> None:
    assert SECRET_TEXT not in caplog.text
    assert FAKE_PASSWORD not in caplog.text


@pytest.fixture
def flow_unifi() -> FakeUnifiClient:
    return FakeUnifiClient()


@pytest.mark.parametrize("exc", [ValueError(SECRET_TEXT), UnicodeError(SECRET_TEXT)])
async def test_reauth_unexpected_fingerprint_error_is_a_form_error(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    # Before: only UnifiConnectionError was caught and the flow crashed.
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    with patch(f"{FLOW}.async_fetch_fingerprint", AsyncMock(side_effect=exc)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: "u", CONF_PASSWORD: FAKE_PASSWORD}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "unknown"}
    assert _error_lines(caplog) == [LOG_LINE.format(type(exc).__name__)]
    _assert_no_secrets(caplog)


async def test_reauth_unexpected_validation_error_is_logged(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config_entry.add_to_hass(hass)
    flow_unifi.login_exc = RuntimeError(SECRET_TEXT)
    result = await config_entry.start_reauth_flow(hass)
    with (
        patch(f"{FLOW}.async_create_unifi_client", return_value=flow_unifi),
        patch(
            f"{FLOW}.async_fetch_fingerprint",
            AsyncMock(return_value=FAKE_FINGERPRINT),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: "u", CONF_PASSWORD: FAKE_PASSWORD}
        )
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "unknown"}
    assert _error_lines(caplog) == [LOG_LINE.format("RuntimeError")]
    _assert_no_secrets(caplog)


@pytest.mark.parametrize("where", ["fingerprint", "validate"])
async def test_user_step_unexpected_errors_logged_at_error_level(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
    where: str,
) -> None:
    fetch = AsyncMock(return_value=FAKE_FINGERPRINT)
    if where == "fingerprint":
        fetch.side_effect = ValueError(SECRET_TEXT)
    else:
        flow_unifi.login_exc = RuntimeError(SECRET_TEXT)
    with (
        patch(f"{FLOW}.async_fetch_fingerprint", fetch),
        patch(f"{FLOW}.async_create_unifi_client", return_value=flow_unifi),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )
        if where == "validate":
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"confirm_fingerprint": True}
            )
    assert result["errors"] == {"base": "unknown"}
    expected = "ValueError" if where == "fingerprint" else "RuntimeError"
    assert _error_lines(caplog) == [LOG_LINE.format(expected)]
    _assert_no_secrets(caplog)


async def test_known_errors_are_not_logged_as_errors(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from custom_components.unifi_matter_sync.unifi.api import UnifiConnectionError

    with patch(
        f"{FLOW}.async_fetch_fingerprint",
        AsyncMock(side_effect=UnifiConnectionError()),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )
    assert result["errors"] == {"base": "cannot_connect"}
    assert _error_lines(caplog) == []
