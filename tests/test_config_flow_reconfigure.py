"""#11: reconfigure flow (fakes only, synthetic data)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_FINGERPRINT,
    CONF_SITE,
    CONF_WRITE_MODE,
    OPT_IGNORED_DEVICES,
    WRITE_MODE_REPORT_ONLY,
)
from custom_components.unifi_matter_sync.unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
)

from .conftest import CONTROLLER_ID, ENTRY_DATA
from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_PASSWORD,
    OTHER_FINGERPRINT,
    FakeUnifiClient,
    fixture_thread_clients,
)

FLOW = "custom_components.unifi_matter_sync.config_flow"
SETUP = "custom_components.unifi_matter_sync.async_create_unifi_client"
NEW_PASSWORD = "fake-rotated-password-not-real"
OTHER_CONTROLLER = "00000000-0000-4000-8000-0000000000ff"
SECRET_TEXT = "synthetic-secret-in-message"
SAME_HOST_INPUT = {
    CONF_HOST: "192.0.2.1",
    CONF_PORT: 8443,
    CONF_USERNAME: "ha-matter-sync-2",
    CONF_PASSWORD: NEW_PASSWORD,
    CONF_SITE: "lab",
}
NEW_HOST_INPUT = {**SAME_HOST_INPUT, CONF_HOST: "192.0.2.2"}
CONFIRM = {"confirm_fingerprint": True}
DECLINE = {"confirm_fingerprint": False}


@pytest.fixture(autouse=True)
def reload_unifi() -> Iterator[FakeUnifiClient]:
    """The client a reload after a successful flow sets up with."""
    client = FakeUnifiClient(fixture_thread_clients())
    with patch(SETUP, return_value=client):
        yield client


@pytest.fixture
def flow_unifi() -> Iterator[FakeUnifiClient]:
    """The client the flow creates; records every call it gets."""
    client = FakeUnifiClient(fixture_thread_clients())
    with patch(f"{FLOW}.async_create_unifi_client", return_value=client) as create:
        client.create = create  # type: ignore[attr-defined]
        yield client


@pytest.fixture
def fetch_fp() -> Iterator[AsyncMock]:
    """The certificate read; returns the pinned fingerprint by default."""
    with patch(
        f"{FLOW}.async_fetch_fingerprint", AsyncMock(return_value=FAKE_FINGERPRINT)
    ) as mock:
        yield mock


async def _start(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    return dict(result)


async def _submit(
    hass: HomeAssistant, result: dict[str, Any], data: dict[str, Any]
) -> dict[str, Any]:
    out = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    await hass.async_block_till_done()
    return dict(out)


def _suggested(result: dict[str, Any]) -> dict[str, Any]:
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


async def test_form_is_prefilled_without_the_password(
    hass: HomeAssistant, matter_entry: MockConfigEntry, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    result = await _start(hass, config_entry)
    assert _suggested(result) == {
        CONF_HOST: "192.0.2.1",
        CONF_PORT: 443,
        CONF_USERNAME: "ha-matter-sync",
        CONF_SITE: "default",
    }
    assert FAKE_PASSWORD not in repr(result)


async def test_success_reloads_and_keeps_options_and_store(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    entry = setup_integration
    hass.config_entries.async_update_entry(entry, options={OPT_IGNORED_DEVICES: ["1"]})
    await entry.runtime_data.store.async_update({"5": "1000005"})
    old_runtime = entry.runtime_data
    result = await _start(hass, entry)
    reloaded = FakeUnifiClient(fixture_thread_clients())
    with patch(SETUP, return_value=reloaded):
        result = await _submit(hass, result, SAME_HOST_INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    # Same host and pinned fingerprint: no confirm step, one validation.
    fetch_fp.assert_awaited_once_with("192.0.2.1", 8443)
    # Issue 16: the Thread networks are read in the same session.
    assert flow_unifi.calls == ["login", "info", "list", "networks", "close"]
    assert entry.data == {
        **SAME_HOST_INPUT,
        CONF_FINGERPRINT: FAKE_FINGERPRINT,
        CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY,
        # Issue 16: the form's Thread network field (no scope kept as None).
        "thread_network": None,
    }
    assert entry.unique_id == CONTROLLER_ID
    assert entry.options == {OPT_IGNORED_DEVICES: ["1"]}
    # Reloaded with the new data, the stored mappings came back.
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not old_runtime
    assert reloaded.calls[0] == "login"
    assert dict(entry.runtime_data.store.mappings) == {"5": "1000005"}


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (UnifiAuthError(), "invalid_auth"),
        (UnifiConnectionError(), "cannot_connect"),
        (UnifiCertificateChanged(), "certificate_mismatch"),
        (RuntimeError(SECRET_TEXT), "unknown"),
    ],
)
async def test_validation_errors_keep_the_entry(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
    error: str,
) -> None:
    config_entry.add_to_hass(hass)
    flow_unifi.login_exc = exc
    result = await _start(hass, config_entry)
    result = await _submit(hass, result, SAME_HOST_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": error}
    assert flow_unifi.closed
    assert config_entry.data == ENTRY_DATA
    # The form keeps what was typed, except the password.
    assert _suggested(result)[CONF_USERNAME] == "ha-matter-sync-2"
    assert NEW_PASSWORD not in repr(result)
    assert NEW_PASSWORD not in caplog.text
    assert SECRET_TEXT not in caplog.text


@pytest.mark.parametrize(
    ("exc", "error"),
    [(UnifiConnectionError(), "cannot_connect"), (ValueError(SECRET_TEXT), "unknown")],
)
async def test_unreachable_console_sends_nothing(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
    error: str,
) -> None:
    config_entry.add_to_hass(hass)
    result = await _start(hass, config_entry)
    with patch(f"{FLOW}.async_fetch_fingerprint", AsyncMock(side_effect=exc)):
        result = await _submit(hass, result, NEW_HOST_INPUT)
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": error}
    flow_unifi.create.assert_not_called()  # type: ignore[attr-defined]
    assert config_entry.data == ENTRY_DATA
    assert SECRET_TEXT not in caplog.text


async def test_changed_certificate_needs_confirmation(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    config_entry.add_to_hass(hass)
    fetch_fp.return_value = OTHER_FINGERPRINT
    result = await _start(hass, config_entry)
    result = await _submit(hass, result, SAME_HOST_INPUT)
    assert result["step_id"] == "reconfigure_fingerprint"
    placeholders = result["description_placeholders"]
    assert placeholders["old_fingerprint"].startswith("AB:AB:")
    assert placeholders["fingerprint"].startswith("CD:CD:")
    assert placeholders["host"] == "192.0.2.1"
    # Without the confirmation: still on the step, nothing was sent.
    result = await _submit(hass, result, DECLINE)
    assert result["step_id"] == "reconfigure_fingerprint"
    assert result["errors"] == {"base": "fingerprint_not_confirmed"}
    flow_unifi.create.assert_not_called()  # type: ignore[attr-defined]
    assert flow_unifi.calls == []
    assert config_entry.data == ENTRY_DATA
    # With it: the new fingerprint is pinned for the login and stored.
    result = await _submit(hass, result, CONFIRM)
    assert result["reason"] == "reconfigure_successful"
    sent = flow_unifi.create.call_args.args[1]  # type: ignore[attr-defined]
    assert sent[CONF_FINGERPRINT] == OTHER_FINGERPRINT
    assert config_entry.data[CONF_FINGERPRINT] == OTHER_FINGERPRINT
    assert config_entry.data[CONF_PASSWORD] == NEW_PASSWORD


@pytest.mark.parametrize("fingerprint", [FAKE_FINGERPRINT, OTHER_FINGERPRINT])
async def test_new_host_always_needs_confirmation(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
    fingerprint: str,
) -> None:
    # Even the pinned certificate on a new address is confirmed again.
    config_entry.add_to_hass(hass)
    fetch_fp.return_value = fingerprint
    result = await _start(hass, config_entry)
    result = await _submit(hass, result, NEW_HOST_INPUT)
    assert result["step_id"] == "reconfigure_new_console"
    assert result["description_placeholders"]["old_host"] == "192.0.2.1"
    assert result["description_placeholders"]["host"] == "192.0.2.2"
    fetch_fp.assert_awaited_once_with("192.0.2.2", 8443)
    result = await _submit(hass, result, DECLINE)
    assert result["errors"] == {"base": "fingerprint_not_confirmed"}
    flow_unifi.create.assert_not_called()  # type: ignore[attr-defined]
    result = await _submit(hass, result, CONFIRM)
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data[CONF_HOST] == "192.0.2.2"
    assert config_entry.data[CONF_FINGERPRINT] == fingerprint
    assert config_entry.unique_id == CONTROLLER_ID


async def test_host_spelling_is_not_a_new_console(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    entry = MockConfigEntry(
        domain="unifi_matter_sync",
        unique_id=CONTROLLER_ID,
        data={**ENTRY_DATA, CONF_HOST: "unifi.example.invalid"},
    )
    entry.add_to_hass(hass)
    result = await _start(hass, entry)
    result = await _submit(
        hass, result, {**SAME_HOST_INPUT, CONF_HOST: " UniFi.Example.Invalid "}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "UniFi.Example.Invalid"


@pytest.mark.parametrize(
    ("user_input", "confirm"), [(SAME_HOST_INPUT, False), (NEW_HOST_INPUT, True)]
)
async def test_different_controller_is_refused(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
    user_input: dict[str, Any],
    confirm: bool,
) -> None:
    config_entry.add_to_hass(hass)
    flow_unifi.controller_id = OTHER_CONTROLLER
    result = await _start(hass, config_entry)
    result = await _submit(hass, result, user_input)
    if confirm:
        result = await _submit(hass, result, CONFIRM)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_controller"
    assert config_entry.data == ENTRY_DATA
    assert config_entry.unique_id == CONTROLLER_ID


# Mutation checks: each mutant removes one rule of the flow. The invariant
# helpers below must catch every mutant, so the tests above cannot pass
# against a flow that skipped one of these rules.


async def _logged_in_before_confirm(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: FakeUnifiClient,
    user_input: dict[str, Any],
) -> bool:
    """Submit the form; True when a login happened without a confirm step."""
    result = await _start(hass, entry)
    await _submit(hass, result, user_input)
    return "login" in client.calls


async def _took_over(
    hass: HomeAssistant, entry: MockConfigEntry, client: FakeUnifiClient
) -> bool:
    """True when a different console replaced the configured one."""
    client.controller_id = OTHER_CONTROLLER
    result = await _start(hass, entry)
    await _submit(hass, result, SAME_HOST_INPUT)
    return entry.data != ENTRY_DATA


def _never_other_console(*args: Any, **kwargs: Any) -> bool:
    return False


MUTANTS: dict[str, Callable[[], Any]] = {
    "host_change_not_detected": lambda: patch(f"{FLOW}._same_host", return_value=True),
    "certificate_change_not_detected": lambda: patch(
        f"{FLOW}.normalize_fingerprint", return_value="0" * 64
    ),
    # Issue 16: the identity check compares the console part of the unique
    # id (the site may differ), so the mutant disables that helper.
    "controller_identity_not_checked": lambda: patch(
        f"{FLOW}.UnifiMatterSyncConfigFlow._other_console",
        _never_other_console,
    ),
}


@pytest.mark.parametrize("mutant", [None, *MUTANTS])
async def test_mutants_break_an_invariant(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
    mutant: str | None,
) -> None:
    config_entry.add_to_hass(hass)
    with ExitStack() as stack:
        if mutant is not None:
            stack.enter_context(MUTANTS[mutant]())
        if mutant == "controller_identity_not_checked":
            broken = await _took_over(hass, config_entry, flow_unifi)
        elif mutant == "certificate_change_not_detected":
            fetch_fp.return_value = OTHER_FINGERPRINT
            broken = await _logged_in_before_confirm(
                hass, config_entry, flow_unifi, SAME_HOST_INPUT
            )
        else:
            broken = await _logged_in_before_confirm(
                hass, config_entry, flow_unifi, NEW_HOST_INPUT
            )
    assert broken is (mutant is not None)


async def test_real_flow_keeps_every_invariant(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    # The unmutated counterpart of each mutant scenario above.
    config_entry.add_to_hass(hass)
    fetch_fp.return_value = OTHER_FINGERPRINT
    assert not await _logged_in_before_confirm(
        hass, config_entry, flow_unifi, SAME_HOST_INPUT
    )
    flow_unifi.calls.clear()
    fetch_fp.return_value = FAKE_FINGERPRINT
    assert not await _logged_in_before_confirm(
        hass, config_entry, flow_unifi, NEW_HOST_INPUT
    )
    assert not await _took_over(hass, config_entry, flow_unifi)
