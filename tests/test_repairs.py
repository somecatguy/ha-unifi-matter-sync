"""Repair fix flows (repairs.py). Fakes only: no UniFi or Home Assistant writes.

Each fix flow runs through the real repairs HTTP API, the way the Fix button
does. None of them may reach UniFi: the fake client records every call.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync.const import (
    CONF_ENTRY_LABEL,
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_AUTO_SYNC_PAUSED,
    ISSUE_CERTIFICATE_CHANGED,
    ISSUE_UNKNOWN_FABRIC,
    ISSUE_UNTESTED_VERSION,
    ISSUE_UNTESTED_VERSION_WRITE,
    ISSUE_WRITE_UNSUPPORTED,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    OPT_FABRIC_ALERTS,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from custom_components.unifi_matter_sync.drift import fabric_key
from custom_components.unifi_matter_sync.issues import (
    async_create_auto_paused_issue,
    async_create_certificate_issue,
    async_create_readd_issue,
    async_create_write_unsupported_issue,
    async_sync_scope_issue,
    async_sync_scope_renamed_issue,
    async_sync_unknown_fabric_issue,
)
from custom_components.unifi_matter_sync.repairs import resolve_entry
from custom_components.unifi_matter_sync.scope import entry_ids
from custom_components.unifi_matter_sync.unifi.api import (
    ThreadFabric,
    ThreadNetwork,
    UnifiCertificateChanged,
)
from custom_components.unifi_matter_sync.unifi.client import parse_thread_network

from .conftest import CONTROLLER_ID, ENTRY_DATA
from .fakes import FakeUnifiClient, load_fixture

UNTESTED = "11.9.999"
FIX = "/api/repairs/issues/fix"
UNIFI_FACTORY = "custom_components.unifi_matter_sync.async_create_unifi_client"
NEW_FABRIC = ThreadFabric(label="Example Guest Fabric", vendor_id=65523)


@pytest.fixture
async def client(hass: HomeAssistant, hass_client: Any) -> Any:
    """Return an HTTP client with the repairs API loaded."""
    assert await async_setup_component(hass, "repairs", {})
    await hass.async_block_till_done()
    return await hass_client()


async def _start(client: Any, issue_id: str) -> tuple[int, dict[str, Any]]:
    resp = await client.post(FIX, json={"handler": DOMAIN, "issue_id": issue_id})
    return resp.status, await resp.json()


async def _submit(client: Any, flow_id: str) -> dict[str, Any]:
    resp = await client.post(f"{FIX}/{flow_id}", json={})
    assert resp.status == 200
    result: dict[str, Any] = await resp.json()
    return result


async def _fix(client: Any, issue_id: str) -> dict[str, Any]:
    """Start a fix flow, expect the confirm form, submit it."""
    status, form = await _start(client, issue_id)
    assert status == 200, form
    assert form["type"] == "form" and form["step_id"] == "confirm", form
    return await _submit(client, form["flow_id"])


def _issue(hass: HomeAssistant, issue_id: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


async def _set(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.async_block_till_done()


async def _press(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entity_id = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{entry.entry_id}_dry_run"
    )
    assert entity_id is not None
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()


async def _untested_issue(
    hass: HomeAssistant, entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> str:
    """Run a report on an untested version; return the issue id it raised."""
    fake_unifi.version = UNTESTED
    await _press(hass, entry)
    issue_id = entry_ids(entry).issue(ISSUE_UNTESTED_VERSION)
    issue = _issue(hass, issue_id)
    assert issue is not None and issue.is_fixable is True
    assert issue.data == {"entry_id": entry.entry_id}
    return issue_id


def _writer_mocks(fake_unifi: FakeUnifiClient) -> tuple[AsyncMock, AsyncMock]:
    add = AsyncMock(side_effect=AssertionError("add must not be called"))
    rename = AsyncMock(side_effect=AssertionError("rename must not be called"))
    fake_unifi.async_add_matter_device = add  # type: ignore[method-assign]
    fake_unifi.async_set_matter_node_name = rename  # type: ignore[method-assign]
    return add, rename


# ------------------------------------------------------------ untested version


async def test_untested_fix_sets_option_only(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    client: Any,
) -> None:
    entry = setup_integration
    issue_id = await _untested_issue(hass, entry, fake_unifi)
    before = dict(entry.options)
    status, form = await _start(client, issue_id)
    assert status == 200 and form["step_id"] == "confirm"
    assert form["description_placeholders"]["version"] == UNTESTED
    assert form["description_placeholders"]["entry"] == "UniFi Matter Sync"
    result = await _submit(client, form["flow_id"])
    await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert entry.options == {**before, OPT_ALLOW_UNTESTED_VERSION: True}
    assert not entry.options.get(OPT_ALLOW_UNTESTED_VERSION_WRITE)
    assert _issue(hass, issue_id) is None
    # The next report runs with the warning; the issue stays gone while the
    # option is on.
    await _press(hass, entry)
    report = entry.runtime_data.coordinator.data
    assert report.blocked_reason is None and report.missing_count == 1
    assert report.warnings
    assert _issue(hass, issue_id) is None


async def test_untested_issue_follows_the_option(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    entry = setup_integration
    issue_id = await _untested_issue(hass, entry, fake_unifi)
    # On: the next report removes the issue and runs with the warning.
    await _set(hass, entry, **{OPT_ALLOW_UNTESTED_VERSION: True})
    await _press(hass, entry)
    report = entry.runtime_data.coordinator.data
    assert report.blocked_reason is None and report.warnings
    assert _issue(hass, issue_id) is None
    # Off again: the issue is back, fixable, and the report is blocked.
    await _set(hass, entry, **{OPT_ALLOW_UNTESTED_VERSION: False})
    await _press(hass, entry)
    report = entry.runtime_data.coordinator.data
    assert report.blocked_reason
    issue = _issue(hass, issue_id)
    assert issue is not None and issue.is_fixable is True


async def test_untested_fix_refused_when_untested_write_toggle_on(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    client: Any,
) -> None:
    entry = setup_integration
    issue_id = await _untested_issue(hass, entry, fake_unifi)
    await _set(hass, entry, **{OPT_ALLOW_UNTESTED_VERSION_WRITE: True})
    status, result = await _start(client, issue_id)
    assert status == 200
    assert result["type"] == "abort" and result["reason"] == "untested_write_on"
    assert not entry.options.get(OPT_ALLOW_UNTESTED_VERSION)
    assert _issue(hass, issue_id) is not None


async def test_untested_fix_refused_with_api_and_auto_sync(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    client: Any,
) -> None:
    entry = setup_integration
    issue_id = await _untested_issue(hass, entry, fake_unifi)
    await _set(hass, entry, **{CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True})
    status, result = await _start(client, issue_id)
    assert result["type"] == "abort" and result["reason"] == "api_auto_sync"
    assert not entry.options.get(OPT_ALLOW_UNTESTED_VERSION)

    # Checked again on submit: the form was opened while it was safe.
    await _set(hass, entry, **{OPT_AUTO_SYNC: False})
    status, form = await _start(client, issue_id)
    assert form["type"] == "form"
    await _set(hass, entry, **{OPT_AUTO_SYNC: True})
    result = await _submit(client, form["flow_id"])
    assert result["type"] == "abort" and result["reason"] == "api_auto_sync"
    assert not entry.options.get(OPT_ALLOW_UNTESTED_VERSION)


async def test_untested_fix_allowed_with_api_and_auto_sync_off(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    client: Any,
) -> None:
    # Write mode api without automatic sync: no unattended run exists, and a
    # manual write still needs the untested write toggle.
    entry = setup_integration
    issue_id = await _untested_issue(hass, entry, fake_unifi)
    await _set(hass, entry, **{CONF_WRITE_MODE: WRITE_MODE_API})
    result = await _fix(client, issue_id)
    assert result["type"] == "create_entry"
    assert entry.options[OPT_ALLOW_UNTESTED_VERSION] is True


async def test_next_automatic_run_after_untested_fix_writes_nothing(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
    single_auto_observation: None,
    client: Any,
) -> None:
    entry = setup_integration
    fake_unifi.version = UNTESTED
    await _set(
        hass, entry, **{CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY, OPT_AUTO_SYNC: True}
    )
    # The first automatic run is blocked and raises the issue.
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    issue_id = entry_ids(entry).issue(ISSUE_UNTESTED_VERSION)
    assert entry.runtime_data.coordinator.data.blocked_reason
    assert _issue(hass, issue_id) is not None

    result = await _fix(client, issue_id)
    assert result["type"] == "create_entry"
    add, rename = _writer_mocks(fake_unifi)

    # The next automatic run reports the missing device and adds nothing.
    freezer.tick(timedelta(hours=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    report = entry.runtime_data.coordinator.data
    assert report.blocked_reason is None and report.missing_count == 1
    add.assert_not_awaited()
    rename.assert_not_awaited()
    assert "add" not in fake_unifi.calls and "set_name" not in fake_unifi.calls
    assert not entry.options.get(OPT_ALLOW_UNTESTED_VERSION_WRITE)


# ------------------------------------------------------------- certificate


async def test_certificate_fix_starts_reauth(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    client: Any,
) -> None:
    entry = setup_integration
    async_create_certificate_issue(hass, entry_ids(entry))
    issue = _issue(hass, ISSUE_CERTIFICATE_CHANGED)
    assert issue is not None and issue.is_fixable is True
    assert issue.data == {"entry_id": entry.entry_id}
    calls = list(fake_unifi.calls)
    result = await _fix(client, ISSUE_CERTIFICATE_CHANGED)
    await hass.async_block_till_done()
    assert result["type"] == "abort" and result["reason"] == "reauth_started"
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
    assert flows[0]["context"]["entry_id"] == entry.entry_id
    # Nothing is trusted by the fix itself: the issue stays until setup works.
    assert _issue(hass, ISSUE_CERTIFICATE_CHANGED) is not None
    assert fake_unifi.calls == calls


async def test_certificate_fix_works_for_entry_not_loaded(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    client: Any,
) -> None:
    # Matter (and its websocket API) is set up by ha_nodes before the HTTP
    # client freezes the router.
    # A certificate change at setup leaves the entry not loaded.
    fake_unifi.login_exc = UnifiCertificateChanged()
    config_entry.add_to_hass(hass)
    with patch(UNIFI_FACTORY, return_value=fake_unifi):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert _issue(hass, ISSUE_CERTIFICATE_CHANGED) is not None
    result = await _fix(client, ISSUE_CERTIFICATE_CHANGED)
    assert result["type"] == "abort" and result["reason"] == "reauth_started"
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1 and flows[0]["context"]["source"] == SOURCE_REAUTH


# ------------------------------------------------------------------ fabrics


def _fabric_networks() -> list[ThreadNetwork]:
    records = load_fixture("unifi_thread_networks_fabrics.json")["data"]
    return [n for r in records if (n := parse_thread_network(r)) is not None]


async def _fabric_setup(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    *extra: ThreadFabric,
) -> frozenset[str]:
    """Take the baseline, then list `extra` too; return the baseline."""
    fake_unifi.thread_networks = _fabric_networks()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={OPT_FABRIC_ALERTS: True})
    with patch(UNIFI_FACTORY, return_value=fake_unifi):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    health = entry.runtime_data.health
    await health.async_refresh()
    baseline = entry.runtime_data.store.known_fabrics
    assert baseline is not None and len(baseline) == 2
    await _list_fabrics(entry, fake_unifi, *extra)
    return baseline


async def _list_fabrics(
    entry: MockConfigEntry, fake_unifi: FakeUnifiClient, *extra: ThreadFabric
) -> None:
    """List the fixture fabrics plus `extra`, and poll."""
    network = _fabric_networks()[0]
    fake_unifi.thread_networks = [
        replace(network, fabrics=(*(network.fabrics or ()), *extra))
    ]
    await entry.runtime_data.health.async_refresh()


async def test_fabric_acknowledge_updates_baseline(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    client: Any,
) -> None:
    baseline = await _fabric_setup(hass, config_entry, fake_unifi, NEW_FABRIC)
    health = config_entry.runtime_data.health
    store = config_entry.runtime_data.store
    issue = _issue(hass, ISSUE_UNKNOWN_FABRIC)
    assert issue is not None and issue.is_fixable is True
    assert issue.data == {"entry_id": config_entry.entry_id}

    calls = list(fake_unifi.calls)
    status, form = await _start(client, ISSUE_UNKNOWN_FABRIC)
    placeholders = form["description_placeholders"]
    assert placeholders["fabrics"] == "- Example Guest Fabric (65523)"
    assert placeholders["count"] == "1"
    result = await _submit(client, form["flow_id"])
    assert result["type"] == "create_entry"
    assert store.known_fabrics == baseline | {fabric_key(NEW_FABRIC)}
    # The binary sensor follows right away, without a UniFi request.
    assert health.data is not None and health.data.unknown_fabrics == ()
    # Keys only: the label itself is never stored.
    assert all("Example" not in key for key in store.known_fabrics)
    assert _issue(hass, ISSUE_UNKNOWN_FABRIC) is None
    assert fake_unifi.calls == calls

    # The next poll finds nothing unknown and raises nothing.
    await health.async_refresh()
    assert _issue(hass, ISSUE_UNKNOWN_FABRIC) is None


async def test_fabric_same_label_two_vendors_lists_both(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    client: Any,
) -> None:
    other = ThreadFabric(label="Example Guest Fabric", vendor_id=65524)
    baseline = await _fabric_setup(hass, config_entry, fake_unifi, NEW_FABRIC, other)
    status, form = await _start(client, ISSUE_UNKNOWN_FABRIC)
    placeholders = form["description_placeholders"]
    assert placeholders["fabrics"] == (
        "- Example Guest Fabric (65523)\n- Example Guest Fabric (65524)"
    )
    assert placeholders["count"] == "2"
    result = await _submit(client, form["flow_id"])
    assert result["type"] == "create_entry"
    assert config_entry.runtime_data.store.known_fabrics == baseline | {
        fabric_key(NEW_FABRIC),
        fabric_key(other),
    }


async def test_fabric_labels_that_look_the_same_are_marked(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    client: Any,
) -> None:
    # A zero width space makes another key that renders the same.
    twin = ThreadFabric(label="Example Guest Fabric\u200b", vendor_id=65523)
    assert fabric_key(twin) != fabric_key(NEW_FABRIC)
    await _fabric_setup(hass, config_entry, fake_unifi, NEW_FABRIC, twin)
    status, form = await _start(client, ISSUE_UNKNOWN_FABRIC)
    placeholders = form["description_placeholders"]
    line = "- Example Guest Fabric (65523) (2 fabrics with this label)"
    assert placeholders["fabrics"] == f"{line}\n{line}"
    assert placeholders["count"] == "2"


async def test_fabric_confirm_folds_lookalike_punctuation(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    client: Any,
) -> None:
    # Fullwidth parentheses and semicolon fold to ASCII and are stripped.
    fake = ThreadFabric(label="Example\uff0865521\uff09\uff1b Home", vendor_id=65523)
    await _fabric_setup(hass, config_entry, fake_unifi, fake)
    status, form = await _start(client, ISSUE_UNKNOWN_FABRIC)
    assert form["description_placeholders"]["fabrics"] == (
        "- Example 65521 Home (65523)"
    )


async def test_fabric_more_than_the_cap_aborts(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    client: Any,
) -> None:
    many = [ThreadFabric(label=f"Example {i:02}", vendor_id=65523) for i in range(21)]
    baseline = await _fabric_setup(hass, config_entry, fake_unifi, *many)
    status, result = await _start(client, ISSUE_UNKNOWN_FABRIC)
    assert result["type"] == "abort"
    assert result["reason"] == "too_many_unknown_fabrics"
    assert config_entry.runtime_data.store.known_fabrics == baseline
    assert _issue(hass, ISSUE_UNKNOWN_FABRIC) is not None
    # At the cap the form shows every one.
    await _list_fabrics(config_entry, fake_unifi, *many[:20])
    status, form = await _start(client, ISSUE_UNKNOWN_FABRIC)
    assert form["type"] == "form"
    lines = form["description_placeholders"]["fabrics"].split("\n")
    assert lines == [f"- Example {i:02} (65523)" for i in range(20)]
    assert form["description_placeholders"]["count"] == "20"


async def test_fabric_set_changed_between_form_and_submit_aborts(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    client: Any,
) -> None:
    baseline = await _fabric_setup(hass, config_entry, fake_unifi, NEW_FABRIC)
    store = config_entry.runtime_data.store
    status, form = await _start(client, ISSUE_UNKNOWN_FABRIC)
    assert form["description_placeholders"]["count"] == "1"
    other = ThreadFabric(label="Example Other Fabric", vendor_id=65524)
    await _list_fabrics(config_entry, fake_unifi, NEW_FABRIC, other)
    calls = list(fake_unifi.calls)
    result = await _submit(client, form["flow_id"])
    assert result["type"] == "abort"
    assert result["reason"] == "unknown_fabrics_changed"
    assert store.known_fabrics == baseline
    assert fake_unifi.calls == calls
    # Opened again: both are shown, and both are added.
    status, form = await _start(client, ISSUE_UNKNOWN_FABRIC)
    assert form["description_placeholders"]["count"] == "2"
    result = await _submit(client, form["flow_id"])
    assert result["type"] == "create_entry"
    assert store.known_fabrics == baseline | {
        fabric_key(NEW_FABRIC),
        fabric_key(other),
    }
    assert fake_unifi.calls == calls


async def test_fabric_acknowledge_without_unknown_fabric_aborts(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    client: Any,
) -> None:
    entry = setup_integration
    async_sync_unknown_fabric_issue(
        hass, ["Example Guest Fabric"], [], entry_ids(entry)
    )
    before = entry.runtime_data.store.known_fabrics
    status, result = await _start(client, ISSUE_UNKNOWN_FABRIC)
    assert result["type"] == "abort" and result["reason"] == "no_unknown_fabric"
    assert entry.runtime_data.store.known_fabrics == before


# ------------------------------------------------------- entry resolution


def _entry(hass: HomeAssistant, unique_id: str, label: str | None) -> MockConfigEntry:
    data = dict(ENTRY_DATA)
    if label is not None:
        data[CONF_ENTRY_LABEL] = label
    entry = MockConfigEntry(domain=DOMAIN, unique_id=unique_id, data=data)
    entry.add_to_hass(hass)
    return entry


async def test_resolve_entry_by_data_and_by_both_id_styles(
    hass: HomeAssistant,
) -> None:
    legacy = _entry(hass, CONTROLLER_ID, None)
    labelled = _entry(hass, "console-b", "B")
    other = MockConfigEntry(domain="other_domain", data={})
    other.add_to_hass(hass)
    issue = ISSUE_UNTESTED_VERSION
    own = f"{issue}_{labelled.entry_id}"
    # The data wins, and never resolves to an entry of another integration.
    assert resolve_entry(hass, issue, {"entry_id": labelled.entry_id}) is labelled
    assert resolve_entry(hass, own, {"entry_id": legacy.entry_id}) is legacy
    assert resolve_entry(hass, issue, {"entry_id": other.entry_id}) is None
    assert resolve_entry(hass, issue, {"entry_id": "gone"}) is None
    # No data (an issue from before the data was added): the id decides.
    assert resolve_entry(hass, issue, None) is legacy
    assert resolve_entry(hass, own, None) is labelled
    assert resolve_entry(hass, own, {}) is labelled
    assert resolve_entry(hass, ISSUE_CERTIFICATE_CHANGED, None) is legacy
    assert resolve_entry(hass, f"{ISSUE_CERTIFICATE_CHANGED}_x", None) is None
    # Two entries with the original global ids: ambiguous, never guessed.
    _entry(hass, "console-c", None)
    assert resolve_entry(hass, issue, None) is None
    assert resolve_entry(hass, own, None) is labelled


async def test_legacy_issue_without_data_resolves_entry(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    client: Any,
) -> None:
    # As raised by an earlier version: same id, no data.
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_UNTESTED_VERSION,
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_UNTESTED_VERSION,
        translation_placeholders={"version": UNTESTED, "tested": "", "entry": "x"},
    )
    result = await _fix(client, ISSUE_UNTESTED_VERSION)
    assert result["type"] == "create_entry"
    assert setup_integration.options[OPT_ALLOW_UNTESTED_VERSION] is True


async def test_multi_entry_fix_changes_only_its_entry(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    client: Any,
) -> None:
    first = setup_integration
    second = _entry(hass, "console-b", "B")
    with patch(UNIFI_FACTORY, return_value=FakeUnifiClient(version=UNTESTED)):
        assert await hass.config_entries.async_setup(second.entry_id)
        await hass.async_block_till_done()
    issue_id = await _untested_issue(hass, second, second.runtime_data.client)
    assert issue_id == f"{ISSUE_UNTESTED_VERSION}_{second.entry_id}"
    result = await _fix(client, issue_id)
    assert result["type"] == "create_entry"
    assert second.options[OPT_ALLOW_UNTESTED_VERSION] is True
    assert not first.options.get(OPT_ALLOW_UNTESTED_VERSION)


async def test_entry_not_loaded_aborts(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    client: Any,
) -> None:
    entry = setup_integration
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    ids = entry_ids(entry)
    for create in (
        lambda: async_sync_unknown_fabric_issue(hass, ["Example"], [], ids),
        lambda: ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_UNTESTED_VERSION,
            data={"entry_id": entry.entry_id},
            is_fixable=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_UNTESTED_VERSION,
        ),
    ):
        create()
    for issue_id in (ISSUE_UNKNOWN_FABRIC, ISSUE_UNTESTED_VERSION):
        status, result = await _start(client, issue_id)
        assert result["type"] == "abort", issue_id
        assert result["reason"] == "entry_not_loaded", issue_id
    assert not entry.options.get(OPT_ALLOW_UNTESTED_VERSION)

    # An entry that is gone, and a fixable id this entry does not own.
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_CERTIFICATE_CHANGED,
        data={"entry_id": "gone"},
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_CERTIFICATE_CHANGED,
    )
    status, result = await _start(client, ISSUE_CERTIFICATE_CHANGED)
    assert result["reason"] == "entry_not_loaded"
    ir.async_create_issue(
        hass,
        DOMAIN,
        "untested_version_other",
        data={"entry_id": entry.entry_id},
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_UNTESTED_VERSION,
    )
    status, result = await _start(client, "untested_version_other")
    assert result["reason"] == "entry_not_loaded"


# ------------------------------------------------------------- not fixable


async def test_write_pause_and_other_issues_stay_unfixable(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    client: Any,
) -> None:
    entry = setup_integration
    ids = entry_ids(entry)
    await _press(hass, entry)  # raises the missing device issue
    async_create_write_unsupported_issue(hass, "http_403", "11.0.104", ids)
    async_create_auto_paused_issue(hass, "add_failed", None, ids)
    async_create_readd_issue(hass, "6", "Plug", "failed", None, 3, ids)
    async_sync_scope_issue(hass, "thread_scope_required", ids)
    async_sync_scope_renamed_issue(hass, True, ids)
    assert entry.runtime_data.sync_manager._untested_write_block(UNTESTED)
    registry = ir.async_get(hass)
    issues = {i for (d, i) in registry.issues if d == DOMAIN}
    for required in (
        ISSUE_WRITE_UNSUPPORTED,
        ISSUE_AUTO_SYNC_PAUSED,
        ISSUE_UNTESTED_VERSION_WRITE,
    ):
        assert required in issues
    assert any(i.startswith("missing_device") for i in issues)
    assert any(i.startswith("readd_failed_") for i in issues)
    assert any(i.startswith("thread_scope") for i in issues)
    calls = list(fake_unifi.calls)
    for issue_id in issues:
        issue = registry.async_get_issue(DOMAIN, issue_id)
        assert issue is not None and issue.is_fixable is False, issue_id
        status, _ = await _start(client, issue_id)
        assert status == 400, issue_id
    assert fake_unifi.calls == calls


async def test_fix_flow_never_calls_unifi_writer(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    client: Any,
) -> None:
    entry = setup_integration
    issue_id = await _untested_issue(hass, entry, fake_unifi)
    async_create_certificate_issue(hass, entry_ids(entry))
    add, rename = _writer_mocks(fake_unifi)
    calls = list(fake_unifi.calls)
    assert (await _fix(client, issue_id))["type"] == "create_entry"
    assert (await _fix(client, ISSUE_CERTIFICATE_CHANGED))["type"] == "abort"
    await hass.async_block_till_done()
    add.assert_not_awaited()
    rename.assert_not_awaited()
    # Not even a read: a fix flow only changes local state.
    assert fake_unifi.calls == calls
