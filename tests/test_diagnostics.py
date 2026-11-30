"""Diagnostics redaction."""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    OPT_MANUAL_MAPPINGS,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.diagnostics import (
    TO_REDACT,
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.unifi.api import UnifiWriteUnsupported

from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_MANUAL_CODE,
    FAKE_PASSWORD,
    FAKE_PIN,
    FAKE_QR_CODE,
    code_leaks,
)


async def test_diagnostics_before_report(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert diag["report"] is None


async def test_diagnostics_redacted(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_MANUAL_MAPPINGS: {"1": "1000001"}}
    )
    await hass.services.async_call("unifi_matter_sync", "sync", {}, blocking=True)
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    text = json.dumps(diag, default=str)
    for secret in (
        "192.0.2.1",
        "ha-matter-sync",
        FAKE_PASSWORD,
        FAKE_FINGERPRINT,
        "fd00:db8",
        "02:00:5e",
        "1000001",
        "1000005",
        "Example Border Router",
        "00000000-0000-4000-8000-000000000001",
    ):
        assert secret not in text, secret
    assert diag["entry"]["data"]["password"] == "**REDACTED**"
    assert diag["report"]["results"][0]["node_id"] == "**REDACTED**"
    assert diag["report"]["only_in_unifi"][0]["ipv6_addresses"] == "**REDACTED**"
    assert diag["stored_mapping_count"] == 1


async def test_diagnostics_write_section_redacted(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    fake = setup_integration.runtime_data.client
    fake.add_outcomes = [UnifiWriteUnsupported("http_403")]
    await hass.services.async_call(
        "unifi_matter_sync",
        "sync",
        {"dry_run": False, "confirm": True},
        blocking=True,
        return_response=True,
    )
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert diag["write"] == {
        "write_mode": WRITE_MODE_API,
        "write_enabled": False,
        "latch": {"reason": "http_403", "version": "11.0.104"},
        # A 403 means nothing was processed, so nothing stays pending.
        "pending_count": 0,
        "unresolved_count": 0,
        "added_count": 0,
        "write_history": True,
    }
    text = json.dumps(diag, default=str)
    for secret in (FAKE_MANUAL_CODE, FAKE_QR_CODE, str(FAKE_PIN)):
        assert secret not in text
    assert code_leaks(text) == []


def test_diagnostics_redacts_new_fields() -> None:
    for key in (
        "setup_code",
        "share_code",
        "client_id",
        "unifi_node_id",
        "pending_unifi_nodes",
    ):
        assert key in TO_REDACT


async def test_diagnostics_redacts_notify_target(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration,
        options={"notify_service": "notify.mobile_app_example_person_phone"},
    )
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    text = json.dumps(diag, default=str)
    assert "example_person" not in text
    assert diag["entry"]["options"]["notify_service"] == "**REDACTED**"
