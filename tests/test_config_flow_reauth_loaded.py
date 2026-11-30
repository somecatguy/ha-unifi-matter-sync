"""#87: reauth on a loaded entry reloads it without the deprecated pattern."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_FINGERPRINT,
    OPT_IGNORED_DEVICES,
)
from custom_components.unifi_matter_sync.unifi.api import UnifiAuthError

from .fakes import (
    FAKE_FINGERPRINT,
    OTHER_FINGERPRINT,
    FakeUnifiClient,
    fixture_thread_clients,
)

FLOW = "custom_components.unifi_matter_sync.config_flow"
SETUP = "custom_components.unifi_matter_sync.async_create_unifi_client"
NEW_PASSWORD = "fake-rotated-password-not-real"
CREDS = {CONF_USERNAME: "ha-matter-sync", CONF_PASSWORD: NEW_PASSWORD}

# The deprecation is logged through report_usage; fail on any warning-style
# regression in this module as well as on the log text below.
pytestmark = pytest.mark.filterwarnings("error::DeprecationWarning")


@pytest.fixture
def flow_unifi() -> Iterator[FakeUnifiClient]:
    """The client the flow creates for validation."""
    client = FakeUnifiClient(fixture_thread_clients())
    with patch(f"{FLOW}.async_create_unifi_client", return_value=client):
        yield client


def _assert_no_deprecation(caplog: pytest.LogCaptureFixture) -> None:
    text = caplog.text
    assert "update listener" not in text
    assert "should use it for scheduling a reload" not in text
    assert NEW_PASSWORD not in text


async def _start_on_loaded(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, Any]:
    assert entry.state is ConfigEntryState.LOADED
    assert entry.update_listeners
    hass.config_entries.async_update_entry(entry, options={OPT_IGNORED_DEVICES: ["1"]})
    await entry.runtime_data.store.async_update({"5": "1000005"})
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    return dict(result)


async def test_success_on_loaded_entry_reloads_once(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = setup_integration
    result = await _start_on_loaded(hass, entry)
    old_runtime = entry.runtime_data
    reloaded = FakeUnifiClient(fixture_thread_clients())
    with (
        patch(
            f"{FLOW}.async_fetch_fingerprint", AsyncMock(return_value=FAKE_FINGERPRINT)
        ),
        patch(SETUP, return_value=reloaded) as create,
    ):
        out = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)
        await hass.async_block_till_done()
    assert out["type"] is FlowResultType.ABORT
    assert out["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == NEW_PASSWORD
    assert entry.options == {OPT_IGNORED_DEVICES: ["1"]}
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not old_runtime
    assert create.call_count == 1  # one reload, one new client
    assert dict(entry.runtime_data.store.mappings) == {"5": "1000005"}
    _assert_no_deprecation(caplog)


async def test_changed_certificate_needs_confirmation_then_reloads(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = setup_integration
    result = await _start_on_loaded(hass, entry)
    reloaded = FakeUnifiClient(fixture_thread_clients())
    with patch(
        f"{FLOW}.async_fetch_fingerprint", AsyncMock(return_value=OTHER_FINGERPRINT)
    ):
        out = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)
    assert out["step_id"] == "reauth_fingerprint"
    # Nothing is stored before the explicit confirmation.
    assert entry.data[CONF_FINGERPRINT] == FAKE_FINGERPRINT
    out = await hass.config_entries.flow.async_configure(
        out["flow_id"], {"confirm_fingerprint": False}
    )
    assert out["errors"] == {"base": "fingerprint_not_confirmed"}
    assert entry.data[CONF_FINGERPRINT] == FAKE_FINGERPRINT
    with patch(SETUP, return_value=reloaded) as create:
        out = await hass.config_entries.flow.async_configure(
            out["flow_id"], {"confirm_fingerprint": True}
        )
        await hass.async_block_till_done()
    assert out["reason"] == "reauth_successful"
    assert entry.data[CONF_FINGERPRINT] == OTHER_FINGERPRINT
    assert entry.data[CONF_PASSWORD] == NEW_PASSWORD
    assert entry.options == {OPT_IGNORED_DEVICES: ["1"]}
    assert entry.state is ConfigEntryState.LOADED
    assert create.call_count == 1
    assert dict(entry.runtime_data.store.mappings) == {"5": "1000005"}
    _assert_no_deprecation(caplog)


async def test_wrong_password_changes_nothing_and_does_not_reload(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = setup_integration
    result = await _start_on_loaded(hass, entry)
    old_runtime = entry.runtime_data
    old_password = entry.data[CONF_PASSWORD]
    flow_unifi.login_exc = UnifiAuthError()
    with (
        patch(
            f"{FLOW}.async_fetch_fingerprint", AsyncMock(return_value=FAKE_FINGERPRINT)
        ),
        patch(SETUP) as create,
    ):
        out = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)
        await hass.async_block_till_done()
    assert out["step_id"] == "reauth_confirm"
    assert out["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_PASSWORD] == old_password
    assert entry.runtime_data is old_runtime
    assert create.call_count == 0
    _assert_no_deprecation(caplog)
