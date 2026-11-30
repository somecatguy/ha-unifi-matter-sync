"""guide_sleepy_device (issue 9): read only manual add guidance.

All data is synthetic. The guide must never open or revoke a commissioning
window, never send UniFi anything but the report reads, never change stored
state and never carry a pairing code.
"""

from __future__ import annotations

import copy
from datetime import timedelta
import logging
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.auth.models import User
from homeassistant.components import persistent_notification as pn
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import guide
from custom_components.unifi_matter_sync.const import (
    DOMAIN,
    ISSUE_UNTESTED_VERSION,
    NOTIFICATION_ID,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_MANUAL_MAPPINGS,
)
from custom_components.unifi_matter_sync.models import (
    HaMatterNode,
    MatchResult,
    MatchState,
    SkipReason,
)
from custom_components.unifi_matter_sync.store import PendingAttempt
from custom_components.unifi_matter_sync.sync import GUIDE_AVAILABLE_MESSAGE
from custom_components.unifi_matter_sync.unifi.api import (
    MatterNode,
    UnifiConnectionError,
)

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_MANUAL_CODE,
    FAKE_PIN,
    FAKE_QR_CODE,
    UNIFI_VENDOR,
    FabricMatterClient,
    FakeUnifiClient,
    code_leaks,
    fabric_data,
)

REMOTE = 7  # sleepy BILRESA remote in tests/fixtures/ha_nodes.json
SMOKE = 8  # sleepy, unavailable
LAMP = 1  # mains powered
GUIDE_NOTIFICATION = guide.GUIDE_NOTIFICATION_ID
REPORT_NOTIFICATION = NOTIFICATION_ID
UNIFI_READS = {"info", "list", "nodes"}


def _note(hass: HomeAssistant, notification_id: str) -> dict[str, Any] | None:
    notes = pn._async_get_or_create_notifications(hass)
    note = notes.get(notification_id)
    return dict(note) if note is not None else None


async def _guide(hass: HomeAssistant, device_id: str, **kwargs: Any) -> dict[str, Any]:
    result = await hass.services.async_call(
        DOMAIN,
        guide.SERVICE_GUIDE_SLEEPY_DEVICE,
        {"device_id": device_id},
        blocking=True,
        return_response=True,
        **kwargs,
    )
    assert result is not None
    return dict(result)


def _store_snapshot(entry: MockConfigEntry) -> dict[str, Any]:
    store = entry.runtime_data.store
    return copy.deepcopy(
        {
            "mappings": store.mappings,
            "added": store.added,
            "pending": store.pending,
            "fabric": store.fabric,
            "latch": store.write_latch,
            "last_missing": store.last_missing,
            "options": dict(entry.options),
            "data": dict(entry.data),
        }
    )


def _assert_no_window_or_code(
    hass: HomeAssistant,
    client: FabricMatterClient,
    unifi: FakeUnifiClient,
    response: dict[str, Any],
    calls_before: int,
    log_text: str = "",
) -> None:
    assert client.open_calls == []
    assert client.open_call_args == []
    assert client.revoke_calls == []
    assert "add" not in unifi.calls
    assert unifi.add_codes == []
    # Only the report's GET requests (plus a login) reach UniFi.
    assert set(unifi.calls[calls_before:]) <= UNIFI_READS | {"login"}
    state = _note(hass, GUIDE_NOTIFICATION)
    texts = [repr(response), log_text]
    if state is not None:
        texts.extend([state["title"], state["message"]])
    for text in texts:
        assert code_leaks(text) == []
        assert FAKE_QR_CODE not in text and str(FAKE_PIN) not in text
        for key in ("manual_code", "qr_code", "pin", "expires_at"):
            assert key not in response


async def test_eligible_sleepy_device_gets_steps(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    before = _store_snapshot(setup_integration)
    report_state = _note(hass, REPORT_NOTIFICATION)
    issues = set(ir.async_get(hass).issues)
    calls = len(fake_unifi.calls)

    response = await _guide(hass, ha_nodes[REMOTE])

    assert response["eligible"] is True
    assert response["reason"] is None
    assert response["device"] == "Remote"
    steps = " ".join(response["steps"])
    for needle in (
        "Settings, Devices and services, Matter",
        "Share device",
        "Add Device, then Matter",
        "enter the code",
        "pressing its button",
        "300 seconds",
    ):
        assert needle in steps
    assert response["commissioning_window_seconds"] == 300
    assert "300 seconds" in response["time_limits"]
    assert "awake" in response["time_limits"]
    assert "COMMISSIONING_REJECTED" in response["if_rejected"]
    assert "Manage fabrics" in response["if_rejected"]
    assert "unifi_matter_sync.sync" in response["confirm_afterwards"]
    assert "matched" in response["confirm_afterwards"]
    assert guide.NO_CODE_NOTE in response["notes"]
    assert response["docs"].endswith("docs/sleepy-devices.md")

    # The guide is also a persistent notification of its own.
    note = _note(hass, GUIDE_NOTIFICATION)
    assert note is not None
    assert "Share device" in note["message"]
    assert "COMMISSIONING_REJECTED" in note["message"]
    assert "Remote" in note["title"]

    _assert_no_window_or_code(
        hass, fake_matter_client, fake_unifi, response, calls, caplog.text
    )
    # Nothing changed: store, options, issues, the report notification.
    assert _store_snapshot(setup_integration) == before
    assert set(ir.async_get(hass).issues) == issues
    after_report = _note(hass, REPORT_NOTIFICATION)
    assert (after_report is None) == (report_state is None)
    if report_state is not None and after_report is not None:
        assert after_report == report_state


async def test_unreadable_fabric_table_adds_a_note(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_matter_client.fabric_tables[REMOTE] = TimeoutError()
    calls = len(fake_unifi.calls)
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is True
    assert response["notes"][0] == guide.FABRIC_UNREAD_NOTE
    _assert_no_window_or_code(hass, fake_matter_client, fake_unifi, response, calls)


async def test_mains_device_is_refused_without_unifi_reads(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    calls = len(fake_unifi.calls)
    response = await _guide(hass, ha_nodes[LAMP])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_NOT_SLEEPY
    assert "unifi_matter_sync.sync" in response["message"]
    assert response["steps"] == []
    assert response["if_rejected"] == ""
    assert response["commissioning_window_seconds"] is None
    assert fake_unifi.calls[calls:] == []
    note = _note(hass, GUIDE_NOTIFICATION)
    assert note is not None
    assert "no guide" in note["title"]
    assert guide.REASON_NOT_SLEEPY in note["message"]
    _assert_no_window_or_code(hass, fake_matter_client, fake_unifi, response, calls)


async def test_unavailable_sleepy_device_is_refused(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    calls = len(fake_unifi.calls)
    response = await _guide(hass, ha_nodes[SMOKE])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_UNAVAILABLE
    assert "Wake it" in response["message"]
    _assert_no_window_or_code(hass, fake_matter_client, fake_unifi, response, calls)


async def test_add_record_is_refused(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    store = setup_integration.runtime_data.store
    await store.async_record_added(str(REMOTE), dt_util.utcnow(), 77, "11.0.104", None)
    before = _store_snapshot(setup_integration)
    calls = len(fake_unifi.calls)
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_ADD_RECORD
    assert _store_snapshot(setup_integration) == before
    _assert_no_window_or_code(hass, fake_matter_client, fake_unifi, response, calls)


@pytest.mark.parametrize("unresolved", [True, False])
async def test_pending_attempt_is_refused(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
    unresolved: bool,
) -> None:
    store = setup_integration.runtime_data.store
    await store.async_set_pending(
        str(REMOTE), PendingAttempt(dt_util.utcnow(), None, unresolved, 300)
    )
    before = _store_snapshot(setup_integration)
    calls = len(fake_unifi.calls)
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_PENDING
    assert "clear pending attempts" in response["message"]
    # The guide never resolves or releases an attempt.
    assert _store_snapshot(setup_integration) == before
    _assert_no_window_or_code(hass, fake_matter_client, fake_unifi, response, calls)


async def test_stored_mapping_is_refused(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    store = setup_integration.runtime_data.store
    await store.async_update({str(REMOTE): "9999999"})
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_STORED_MAPPING
    assert store.mappings[str(REMOTE)] == "9999999"


async def test_manual_mapping_is_refused(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_MANUAL_MAPPINGS: {str(REMOTE): "9999999"}}
    )
    await hass.async_block_till_done()
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_MANUAL_MAPPING


async def test_node_list_unreadable_is_unconfirmed(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.nodes_exc = UnifiConnectionError()
    calls = len(fake_unifi.calls)
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_UNCONFIRMED
    assert "node list could not be read" in response["message"]
    _assert_no_window_or_code(hass, fake_matter_client, fake_unifi, response, calls)


async def test_unifi_fabric_on_device_is_refused(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_matter_client.fabric_tables[REMOTE] = [
        fabric_data(),
        fabric_data(UNIFI_VENDOR, index=2),
    ]
    calls = len(fake_unifi.calls)
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is False
    assert response["reason"] in (guide.REASON_STALE, guide.REASON_UNCONFIRMED)
    _assert_no_window_or_code(hass, fake_matter_client, fake_unifi, response, calls)


async def test_proven_stale_fabric_is_refused(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    sync_manager = setup_integration.runtime_data.sync_manager
    node = next(
        r.node
        for r in (await sync_manager.async_inspect(ha_nodes[REMOTE])).results
        if r.node.node_id == REMOTE
    )
    stale = MatchResult(node, MatchState.STALE_UNIFI_FABRIC)
    result = guide.evaluate(stale, "Remote", None)
    assert result.eligible is False
    assert result.reason == guide.REASON_STALE
    assert "COMMISSIONING_REJECTED" in result.message


async def test_orphan_node_of_model_is_present_offline(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.matter_nodes = [
        MatterNode(
            node_id=3000001,
            client_id=None,
            status="COMMISSIONED",
            error_code=None,
            created_at=1700000000000,
            finished_at=1700000015000,
            device_name="BILRESA remote",
        )
    ]
    # The device's own table must not rule UniFi out for present_offline.
    setup_integration.runtime_data.sync_manager.clear_fabric_cache()
    client = hass.config_entries.async_loaded_entries("matter")[
        0
    ].runtime_data.adapter.matter_client
    client.fabric_tables[REMOTE] = TimeoutError()
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_PRESENT_OFFLINE


async def test_matched_sleepy_device_is_refused(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration,
        options={
            OPT_MANUAL_MAPPINGS: {str(REMOTE): fake_unifi.clients[0].thread_client_id}
        },
    )
    await hass.async_block_till_done()
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_NOT_MISSING
    assert "state matched" in response["message"]


async def test_thread_not_confirmed_and_fabrics_full(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    matter_entry = hass.config_entries.async_loaded_entries("matter")[0]
    ids = add_ha_nodes(
        hass,
        matter_entry,  # type: ignore[arg-type]
        fake_matter_client,
        [
            {
                "node_id": 41,
                "name": "Leak sensor",
                "vendor": "Example Sensor Co",
                "model": "HEIMAN Smoke Leak",
                "battery": True,
                "feature_map": None,
            },
            {
                "node_id": 42,
                "name": "Door sensor",
                "vendor": "Example Sensor Co",
                "model": "HEIMAN Smoke Door",
                "battery": True,
                "fabrics": (5, 5),
            },
        ],
    )
    freezer.tick(timedelta(hours=1))
    response = await _guide(hass, ids[41])
    assert response["reason"] == guide.REASON_THREAD, response["message"]
    response = await _guide(hass, ids[42])
    assert response["reason"] == guide.REASON_FABRICS_FULL
    assert fake_matter_client.open_calls == []


async def test_untested_version_blocks_without_repair_issue(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FabricMatterClient,
) -> None:
    fake_unifi.version = "99.0.1"
    issues = set(ir.async_get(hass).issues)
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is False
    assert response["reason"] == guide.REASON_BLOCKED
    assert "99.0.1" in response["message"]
    assert set(ir.async_get(hass).issues) == issues
    # Allowed untested reports still guide, and still create no issue.
    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_ALLOW_UNTESTED_VERSION: True}
    )
    await hass.async_block_till_done()
    issues = set(ir.async_get(hass).issues)
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is True
    assert set(ir.async_get(hass).issues) == issues
    assert fake_matter_client.open_calls == []


async def test_changed_or_unknown_fabric_blocks(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    store = setup_integration.runtime_data.store
    store._fabric = "00000000000000BB"
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["reason"] == guide.REASON_BLOCKED
    assert "changed" in response["message"]
    # The guide does not bind the store to the new fabric.
    assert store.fabric == "00000000000000BB"


async def test_unknown_fabric_blocks(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "custom_components.unifi_matter_sync.sync.matter_source.current_fabric",
        lambda hass: None,
    )
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["reason"] == guide.REASON_BLOCKED
    assert "could not be identified" in response["message"]


async def test_not_evaluated_and_non_matter_device(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    config_entry: MockConfigEntry,
) -> None:
    assert guide.evaluate(None, "x", None).reason == guide.REASON_NOT_EVALUATED
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("other", "x")}
    )
    with pytest.raises(ServiceValidationError) as err:
        await _guide(hass, device.id)
    assert err.value.translation_key == "device_not_matter"


async def test_node_missing_from_matter_server(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FabricMatterClient,
) -> None:
    fake_matter_client.nodes = [
        n for n in fake_matter_client.nodes if n.node_id != REMOTE
    ]
    with pytest.raises(ServiceValidationError) as err:
        await _guide(hass, ha_nodes[REMOTE])
    assert err.value.translation_key == "device_not_matter"


async def test_unifi_error_is_report_failed(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.list_exc = UnifiConnectionError()
    with pytest.raises(HomeAssistantError) as err:
        await _guide(hass, ha_nodes[REMOTE])
    assert err.value.translation_key == "report_failed"


async def test_refused_while_a_write_holds_the_lock(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
) -> None:
    sync_manager = setup_integration.runtime_data.sync_manager
    calls = len(fake_unifi.calls)
    async with sync_manager.async_exclusive():
        with pytest.raises(ServiceValidationError) as err:
            # Refused at once; waiting for the lock here would deadlock.
            await _guide(hass, ha_nodes[REMOTE])
    assert err.value.translation_key == "sync_in_progress"
    assert fake_unifi.calls[calls:] == []


async def test_admin_only(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    hass_read_only_user: User,
    fake_unifi: FakeUnifiClient,
) -> None:
    calls = len(fake_unifi.calls)
    with pytest.raises(Unauthorized):
        await _guide(
            hass, ha_nodes[REMOTE], context=Context(user_id=hass_read_only_user.id)
        )
    assert fake_unifi.calls[calls:] == []
    assert _note(hass, GUIDE_NOTIFICATION) is None


async def test_response_required(
    hass: HomeAssistant, setup_integration: MockConfigEntry, ha_nodes: dict[int, str]
) -> None:
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            guide.SERVICE_GUIDE_SLEEPY_DEVICE,
            {"device_id": ha_nodes[REMOTE]},
            blocking=True,
        )


async def test_not_loaded(
    hass: HomeAssistant, setup_integration: MockConfigEntry, ha_nodes: dict[int, str]
) -> None:
    await hass.config_entries.async_unload(setup_integration.entry_id)
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError):
        await _guide(hass, ha_nodes[REMOTE])


HOSTILE = "[x](javascript:alert(1)) <img src=y> `code` | www.example.invalid"


async def test_hostile_name_is_sanitised(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    dr.async_get(hass).async_update_device(ha_nodes[REMOTE], name_by_user=HOSTILE)
    for device in (ha_nodes[REMOTE], ha_nodes[LAMP]):
        dr.async_get(hass).async_update_device(device, name_by_user=HOSTILE)
        response = await _guide(hass, device)
        note = _note(hass, GUIDE_NOTIFICATION)
        assert note is not None
        texts = [
            repr(response),
            note["title"],
            # The only link in the notification is the docs link.
            note["message"].replace(f"]({guide.DOCS_URL})", ""),
        ]
        for text in texts:
            for bad in ("<", ">", "`", "](", "javascript:", "www.example", "|"):
                assert bad not in text, (bad, text)


def test_render_eligible_and_refused() -> None:
    node = HaMatterNode(
        node_id=1,
        name="Remote",
        vendor="v",
        model="m",
        available=True,
        is_sleepy=True,
        is_bridge=False,
        is_thread=True,
        is_test_node=False,
        ha_device_id=None,
        thread_confirmed=True,
        unifi_fabric=False,
    )
    eligible = guide.evaluate(MatchResult(node, MatchState.MISSING), "Remote", None)
    assert eligible.eligible is True
    assert guide.FABRIC_UNREAD_NOTE not in eligible.notes
    text = guide.render(eligible)
    assert "1. " in text and "6. " in text
    refused = guide.evaluate(
        MatchResult(node, MatchState.SKIPPED, reason=SkipReason.IGNORED),
        "Remote",
        None,
    )
    assert refused.reason == guide.REASON_NOT_MISSING
    assert "skipped (ignored)" in refused.message
    assert "Reason: not_missing" in guide.render(refused)
    unconfirmed = guide.evaluate(
        MatchResult(node, MatchState.MISSING, unconfirmed=True), "Remote", None
    )
    assert unconfirmed.message == guide._REASON_MESSAGES[guide.REASON_UNCONFIRMED]


async def test_report_rows_name_the_guide(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    # Bulk report: the sleepy row says a guide is available.
    response = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert response is not None
    remote = next(d for d in response["devices"] if d["name"] == "Remote")
    assert remote["state"] == "skipped"
    assert "guide available" in remote["message"]
    report = _note(hass, REPORT_NOTIFICATION)
    assert report is not None
    assert "guide_sleepy_device" in report["message"]
    # Targeted report: a confirmed missing sleepy row names it too.
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"device_id": ha_nodes[REMOTE]},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    assert response["devices"][0]["state"] == "missing"
    assert GUIDE_AVAILABLE_MESSAGE in response["devices"][0]["message"]
    # A mains powered missing row does not.
    assert all(
        GUIDE_AVAILABLE_MESSAGE not in (d["message"] or "")
        for d in response["devices"]
        if d["name"] != "Remote"
    )


async def test_targeted_row_without_note_when_add_record(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    store = setup_integration.runtime_data.store
    await store.async_record_added(str(REMOTE), dt_util.utcnow(), 77, "11.0.104", None)
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"device_id": ha_nodes[REMOTE]},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    assert GUIDE_AVAILABLE_MESSAGE not in (response["devices"][0]["message"] or "")


def test_no_code_or_window_api_in_guide_module() -> None:
    """The guide module never names a window, revoke or code API."""
    from pathlib import Path

    source = Path(guide.__file__).read_text()
    for forbidden in (
        "open_commissioning_window",
        "async_open_commissioning_window",
        "revoke_commissioning",
        "send_device_command",
        "manual_code",
        "qr_code",
        "setup_pin",
        "async_add_matter_device",
        FAKE_MANUAL_CODE,
    ):
        assert forbidden not in source


async def test_existing_repair_issue_is_left_alone(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    """A report on a tested version deletes the untested issue; the guide not."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_UNTESTED_VERSION,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_UNTESTED_VERSION,
        translation_placeholders={"version": "1", "tested": "2"},
    )
    response = await _guide(hass, ha_nodes[REMOTE])
    assert response["eligible"] is True
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION)


async def test_guide_note_only_on_confirmed_sleepy_rows(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
) -> None:
    # Bulk report: the mains powered missing row names no guide.
    response = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert response is not None
    missing = [d for d in response["devices"] if d["state"] == "missing"]
    assert missing
    assert all(GUIDE_AVAILABLE_MESSAGE not in (d["message"] or "") for d in missing)
    # Targeted, but the absence is not confirmed: no guide either.
    fake_unifi.nodes_exc = UnifiConnectionError()
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"device_id": ha_nodes[REMOTE]},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    row = response["devices"][0]
    assert row["state"] == "missing" and row["unconfirmed"] is True
    assert GUIDE_AVAILABLE_MESSAGE not in (row["message"] or "")
