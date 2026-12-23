"""Diagnostics redaction."""

from __future__ import annotations

import json
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    OPT_DIAGNOSTICS_NAMES,
    OPT_MANUAL_MAPPINGS,
    OPT_NOTIFY_SERVICE,
    OPT_UNTESTED_WRITE_CONFIRMED,
    OPT_UNTESTED_WRITE_VERSION,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.diagnostics import (
    NAME_MAX_LENGTH,
    TO_REDACT,
    async_get_config_entry_diagnostics,
    sanitize_name,
)
from custom_components.unifi_matter_sync.models import MatchState
from custom_components.unifi_matter_sync.unifi.api import UnifiWriteUnsupported

from .fakes import (
    FAKE_FABRIC,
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
    assert diag["entry"]["data"]["site"] == "**REDACTED**"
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


# Every key whose value must never reach the download. A test below proves each
# one is redacted, and that dropping one from TO_REDACT is detected.
SENSITIVE_KEYS = (
    "host",
    "site",
    "username",
    "password",
    "fingerprint",
    "manual_mappings",
    "ignored_devices",
    "notify_service",
    "manual_code",
    "qr_code",
    "setup_pin_code",
    "setup_code",
    "share_code",
    "client_id",
    "unifi_node_id",
    "pending_unifi_nodes",
    "apply_lines",
    "mac",
    "macs",
    "ipv6_addresses",
    "serial",
    "serial_number",
    "unique_id",
    "thread_client_id",
    "node_id",
    "ha_device_id",
    "parent_chain",
    "border_router",
    "mappings",
)
SENTINEL = "SECRET-SENTINEL-VALUE"


def leaked_keys(redact: set[str] | frozenset[str]) -> list[str]:
    """Return [SENTINEL] when any sensitive value survives the redaction."""
    payload: dict[str, Any] = {key: SENTINEL for key in SENSITIVE_KEYS}
    payload["nested"] = [{key: SENTINEL for key in SENSITIVE_KEYS}]
    text = json.dumps(async_redact_data(payload, redact))
    return [SENTINEL] if SENTINEL in text else []


def test_every_sensitive_key_is_redacted() -> None:
    assert set(SENSITIVE_KEYS) <= set(TO_REDACT)
    assert leaked_keys(TO_REDACT) == []


def test_mutation_removing_a_redaction_is_caught() -> None:
    """Mutation check: the leak detector goes red when any redaction is gone."""
    for key in SENSITIVE_KEYS:
        mutated = set(TO_REDACT) - {key}
        assert leaked_keys(mutated) == [SENTINEL], key


async def test_bundle_has_counts_and_states(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration,
        options={
            OPT_AUTO_SYNC: True,
            OPT_NOTIFY_SERVICE: "notify.mobile_app_example_person_phone",
            OPT_MANUAL_MAPPINGS: {"1": "1000001"},
        },
    )
    await hass.services.async_call("unifi_matter_sync", "sync", {}, blocking=True)
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    versions = diag["versions"]
    assert versions["integration"] == "1.5.0"
    assert versions["home_assistant"]
    assert versions["unifi_network"] == "11.0.104"
    settings = diag["settings"]
    assert settings["write_mode"] == "report_only"
    assert settings["auto_sync"] is True
    assert settings["notify_configured"] is True
    assert settings["manual_mappings_count"] == 1
    assert "notify.mobile" not in json.dumps(settings)
    assert diag["debounce"] == {
        "min_runs": 2,
        "min_span_minutes": 10,
        "console_min_uptime_minutes": 15,
    }
    report = diag["report"]
    counts = report["state_counts"]
    assert set(counts) == {state.value for state in MatchState}
    assert sum(counts.values()) == report["results_total"] > 0
    assert report["fabric_evidence"]["matter_nodes_total"] > 0
    assert diag["matter_fabric"]["known"] is True
    assert diag["store_sizes"]["mapping_count"] == 1
    assert diag["store_sizes"]["auto_paused"] is False
    assert "last_result" in diag["auto_sync"]
    assert diag["names_included"] is False


async def test_write_toggle_counts_only_when_confirmed_for_this_version(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    """The raw toggle is not shown as on: only bound and confirmed counts."""
    await hass.services.async_call("unifi_matter_sync", "sync", {}, blocking=True)
    for extra, expected in (
        ({}, False),
        ({OPT_UNTESTED_WRITE_VERSION: "11.0.104"}, False),
        ({OPT_UNTESTED_WRITE_CONFIRMED: "11.0.104"}, False),
        (
            {
                OPT_UNTESTED_WRITE_VERSION: "11.0.99",
                OPT_UNTESTED_WRITE_CONFIRMED: "11.0.99",
            },
            False,
        ),
        (
            {
                OPT_UNTESTED_WRITE_VERSION: "11.0.104",
                OPT_UNTESTED_WRITE_CONFIRMED: "11.0.104",
            },
            True,
        ),
    ):
        hass.config_entries.async_update_entry(
            setup_integration,
            options={OPT_ALLOW_UNTESTED_VERSION_WRITE: True, **extra},
        )
        diag = await async_get_config_entry_diagnostics(hass, setup_integration)
        assert diag["settings"]["allow_untested_version_write"] is expected, extra


async def test_bundle_never_holds_the_fabric_id_or_names(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await hass.services.async_call("unifi_matter_sync", "sync", {}, blocking=True)
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    text = json.dumps(diag, default=str)
    assert FAKE_FABRIC.lower() not in text.lower()
    for name in ("Hall lamp", "Desk lamp", "Smoke detector", "Remote"):
        assert name not in text
    assert "device_name" not in text


async def test_names_are_optional_and_sanitised(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_DIAGNOSTICS_NAMES: True}
    )
    await hass.services.async_call("unifi_matter_sync", "sync", {}, blocking=True)
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    names = {r["device_name"] for r in diag["report"]["results"]}
    assert "Hall lamp" in names
    assert diag["names_included"] is True
    assert "1000001" not in json.dumps(diag, default=str)


def test_sanitize_name() -> None:
    assert sanitize_name("Hall lamp") == "Hall lamp"
    assert sanitize_name("a@b.example:1") == "a?b?example?1"
    assert sanitize_name("Plug 73915826041") == "Plug #"
    assert len(sanitize_name("x" * 200)) == NAME_MAX_LENGTH
