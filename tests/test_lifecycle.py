"""Repair issues across restarts (#37) and clean removal (#38). Fakes only."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    DOMAIN,
    ISSUE_AUTO_SYNC_PAUSED,
    ISSUE_WRITE_UNSUPPORTED,
)

from .fakes import FakeUnifiClient

UNIFI_FACTORY = "custom_components.unifi_matter_sync.async_create_unifi_client"


def _store_key(entry: MockConfigEntry) -> str:
    return f"{DOMAIN}.{entry.entry_id}"


def _prefill(hass_storage: dict[str, Any], entry: MockConfigEntry, **data: Any) -> None:
    hass_storage[_store_key(entry)] = {
        "version": 1,
        "minor_version": 1,
        "key": _store_key(entry),
        "data": {"mappings": {}, **data},
    }


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, client: FakeUnifiClient
) -> None:
    entry.add_to_hass(hass)
    with patch(UNIFI_FACTORY, return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


def _create_stale(hass: HomeAssistant, issue_id: str) -> None:
    # An issue left over from before the restart (the registry drops non
    # persistent issues at startup, but an old one must not linger either).
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=issue_id,
        translation_placeholders={"reason": "x", "code": "x", "version": "x"},
    )


# ------------------------------------------------------------------ #37


async def test_setup_recreates_the_pause_issue_from_the_store(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ha_nodes: dict[int, str],
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    _prefill(
        hass_storage,
        config_entry,
        auto_pause={"reason": "failed", "code": "COMMISSIONING_REJECTED"},
    )
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED) is None
    await _setup(hass, config_entry, fake_unifi)
    issue = registry.async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED)
    assert issue is not None
    assert issue.translation_key == ISSUE_AUTO_SYNC_PAUSED
    assert issue.translation_placeholders == {
        "reason": "failed",
        "code": "COMMISSIONING_REJECTED",
    }
    assert registry.async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED) is None


async def test_setup_pause_without_code_uses_none(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ha_nodes: dict[int, str],
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    _prefill(hass_storage, config_entry, auto_pause={"reason": "timeout"})
    await _setup(hass, config_entry, fake_unifi)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED)
    assert issue is not None
    assert issue.translation_placeholders == {"reason": "timeout", "code": "none"}


async def test_setup_recreates_the_latch_issue_from_the_store(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ha_nodes: dict[int, str],
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    _prefill(
        hass_storage,
        config_entry,
        write_latch={"reason": "http_403", "version": "11.0.104"},
    )
    await _setup(hass, config_entry, fake_unifi)
    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED)
    assert issue is not None
    assert issue.translation_placeholders == {
        "reason": "http_403",
        "version": "11.0.104",
    }
    assert registry.async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED) is None


async def test_setup_deletes_both_issues_when_the_store_has_neither(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ha_nodes: dict[int, str],
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    _prefill(hass_storage, config_entry)
    _create_stale(hass, ISSUE_AUTO_SYNC_PAUSED)
    _create_stale(hass, ISSUE_WRITE_UNSUPPORTED)
    await _setup(hass, config_entry, fake_unifi)
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, ISSUE_AUTO_SYNC_PAUSED) is None
    assert registry.async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED) is None


async def test_store_reset_latch_issue_is_kept_at_setup(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    config_entry: MockConfigEntry,
) -> None:
    # Write history in the options but no records in the store: setup
    # latches with store_reset, and the restore must not delete that issue.
    from custom_components.unifi_matter_sync.const import OPT_WRITE_HISTORY

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=config_entry.title,
        unique_id=config_entry.unique_id,
        data=dict(config_entry.data),
        options={OPT_WRITE_HISTORY: True},
    )
    await _setup(hass, entry, fake_unifi)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED)
    assert issue is not None
    assert issue.translation_placeholders["reason"] == "store_reset"


@pytest.mark.parametrize("state", ["auto_pause", "write_latch"])
async def test_issue_survives_a_reload(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ha_nodes: dict[int, str],
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    state: str,
) -> None:
    value = (
        {"reason": "failed", "code": None}
        if state == "auto_pause"
        else {"reason": "http_404", "version": "11.0.104"}
    )
    issue_id = (
        ISSUE_AUTO_SYNC_PAUSED if state == "auto_pause" else (ISSUE_WRITE_UNSUPPORTED)
    )
    _prefill(hass_storage, config_entry, **{state: value})
    await _setup(hass, config_entry, fake_unifi)
    # Simulate the registry dropping the non persistent issue on restart.
    ir.async_delete_issue(hass, DOMAIN, issue_id)
    with patch(UNIFI_FACTORY, return_value=fake_unifi):
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
