"""Diagnostics redaction."""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import OPT_MANUAL_MAPPINGS
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .fakes import FAKE_FINGERPRINT, FAKE_PASSWORD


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
