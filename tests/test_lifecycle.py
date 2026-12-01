"""Repair issues across restarts (#37) and clean removal (#38). Fakes only."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.components import (
    persistent_notification,
    persistent_notification as pn,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    AUTO_NOTIFICATION_ID,
    DOMAIN,
    ISSUE_AUTO_SYNC_PAUSED,
    ISSUE_CERTIFICATE_CHANGED,
    ISSUE_MISSING_PREFIX,
    ISSUE_WRITE_UNSUPPORTED,
    NOTIFICATION_ID,
)
from custom_components.unifi_matter_sync.issues import (
    async_create_auto_paused_issue,
    async_create_certificate_issue,
)
from custom_components.unifi_matter_sync.store import MappingStore
from custom_components.unifi_matter_sync.unifi.api import UnifiConnectionError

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
        "entry": "UniFi Matter Sync",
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
    assert issue.translation_placeholders == {
        "reason": "timeout",
        "code": "none",
        "entry": "UniFi Matter Sync",
    }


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
        "entry": "UniFi Matter Sync",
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
        ISSUE_AUTO_SYNC_PAUSED if state == "auto_pause" else ISSUE_WRITE_UNSUPPORTED
    )
    _prefill(hass_storage, config_entry, **{state: value})
    await _setup(hass, config_entry, fake_unifi)
    # Simulate the registry dropping the non persistent issue on restart.
    ir.async_delete_issue(hass, DOMAIN, issue_id)
    with patch(UNIFI_FACTORY, return_value=fake_unifi):
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


# ------------------------------------------------------------------ #38


def _domain_issues(hass: HomeAssistant) -> list[str]:
    return sorted(i for d, i in ir.async_get(hass).issues if d == DOMAIN)


def _notifications(hass: HomeAssistant) -> set[str]:
    return set(pn._async_get_or_create_notifications(hass))


async def test_remove_entry_cleans_storage_issues_and_notifications(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    entry = setup_integration
    # A report creates the notification, missing device issues and the store.
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    await entry.runtime_data.store.async_pause_auto("failed", "X")
    async_create_auto_paused_issue(hass, "failed", "X")
    async_create_certificate_issue(hass)
    persistent_notification.async_create(
        hass, "synthetic", notification_id=AUTO_NOTIFICATION_ID
    )
    # An issue and a notification of another integration stay.
    ir.async_create_issue(
        hass,
        "other_domain",
        "other_issue",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="other_issue",
    )
    persistent_notification.async_create(hass, "other", notification_id="other")
    assert _store_key(entry) in hass_storage
    issues = _domain_issues(hass)
    assert any(i.startswith(ISSUE_MISSING_PREFIX) for i in issues)
    assert {ISSUE_AUTO_SYNC_PAUSED, ISSUE_CERTIFICATE_CHANGED} <= set(issues)
    assert {NOTIFICATION_ID, AUTO_NOTIFICATION_ID} <= _notifications(hass)

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert _store_key(entry) not in hass_storage
    assert _domain_issues(hass) == []
    assert not {NOTIFICATION_ID, AUTO_NOTIFICATION_ID} & _notifications(hass)
    assert ir.async_get(hass).async_get_issue("other_domain", "other_issue")
    assert "other" in _notifications(hass)
    # Nothing was sent to UniFi while removing.
    assert "add" not in fake_unifi.calls


async def test_remove_entry_that_never_loaded(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ha_nodes: dict[int, str],
    config_entry: MockConfigEntry,
) -> None:
    # A store and issue from an earlier run, the entry now in setup retry.
    _prefill(hass_storage, config_entry, auto_pause={"reason": "failed"})
    async_create_auto_paused_issue(hass, "failed", None)
    client = FakeUnifiClient()
    client.login_exc = UnifiConnectionError()
    config_entry.add_to_hass(hass)
    with patch(UNIFI_FACTORY, return_value=client):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert _store_key(config_entry) not in hass_storage
    assert _domain_issues(hass) == []


async def test_store_async_remove(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    store = MappingStore(hass, "entry-x")
    await store.async_update({"1": "1000001"})
    assert f"{DOMAIN}.entry-x" in hass_storage
    await store.async_remove()
    assert f"{DOMAIN}.entry-x" not in hass_storage
