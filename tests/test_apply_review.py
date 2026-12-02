"""Regression tests for the v0.2 review findings (F1 to F15). Fakes only."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
import json
import logging
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification as pn
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_CERTIFICATE_CHANGED,
    ISSUE_WRITE_UNSUPPORTED,
    NOTIFICATION_ID,
    OPT_CLEAR_ADD_RECORDS,
    OPT_CLEAR_PENDING,
    OPT_WRITE_HISTORY,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.store import PendingAttempt
from custom_components.unifi_matter_sync.sync import SyncManager
from custom_components.unifi_matter_sync.unifi.api import (
    AddResult,
    AddStatus,
    MatterNode,
    UnifiAddOutcomeUnknown,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiCommissioningFailed,
    UnifiSessionExpired,
)
from custom_components.unifi_matter_sync.unifi.client import (
    parse_matter_node,
    parse_thread_client,
)

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_MANUAL_CODE,
    OUR_CODE_TAG,
    FakeAdd,
    FakeMatterClient,
    FakeUnifiClient,
    code_leaks,
    configure_confirming,
    load_fixture,
)

UNKNOWN = "custom_components.unifi_matter_sync"


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    """The integration with write mode api."""
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


def _manager(entry: MockConfigEntry) -> SyncManager:
    manager: SyncManager = entry.runtime_data.sync_manager
    return manager


async def _apply(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"dry_run": False, "confirm": True, **data},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    return dict(response)


def _outcomes(response: dict[str, Any]) -> list[tuple[str, str]]:
    return [(r["name"], r["outcome"]) for r in response["results"]]


async def _settings(
    hass: HomeAssistant, entry: MockConfigEntry, data: dict[str, Any]
) -> None:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    await configure_confirming(
        hass, result["flow_id"], {CONF_WRITE_MODE: WRITE_MODE_API, **data}
    )
    await hass.async_block_till_done()


# ----------------------------------------------------------------- F1


async def test_f1_client_id_differs_from_active_id_never_readded(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    # matter/nodes client_id and the active-clients id differ, and the new
    # client is "Node <id>" with no vendor or model, so nothing matches it.
    fake_unifi.active_id_offset = 500000
    first = await _apply(hass)
    assert _outcomes(first) == [("Globe lamp", "added")]
    store = api_entry.runtime_data.store
    assert store.added["6"].unifi_node_id == 1000100
    second = await _apply(hass)
    # Honest: still reported missing, but never added a second time.
    assert second["missing"] == 1
    assert _outcomes(second) == [("Globe lamp", "already_added")]
    assert len(fake_matter_client.open_calls) == 1
    assert fake_unifi.calls.count("add") == 1


async def test_f1_commissioned_without_client_id_is_recorded(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.commission_without_client_id = True
    first = await _apply(hass)
    assert _outcomes(first) == [("Globe lamp", "added")]
    store = api_entry.runtime_data.store
    assert "6" not in store.mappings
    assert store.added["6"].unifi_node_id == 1000100
    second = await _apply(hass)
    assert _outcomes(second) == [("Globe lamp", "already_added")]
    assert len(fake_matter_client.open_calls) == 1

    # Clearing add records in the options allows a new add.
    await _settings(hass, api_entry, {OPT_CLEAR_ADD_RECORDS: ["6"]})
    assert store.added == {}
    third = await _apply(hass)
    assert _outcomes(third) == [("Globe lamp", "added")]
    assert len(fake_matter_client.open_calls) == 2


async def test_f1_stored_mapping_to_absent_client_is_never_added(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    # The fixture pair: matter/nodes says client_id 1000007, the active list
    # names the same device "Node 1000007" under id 2000007.
    nodes = [parse_matter_node(r) for r in load_fixture("unifi_matter_nodes.json")]
    after = [
        c
        for r in load_fixture("unifi_active_clients_after_add.json")
        if (c := parse_thread_client(r)) is not None
    ]
    assert nodes[0].client_id == "1000007"
    assert after[0].thread_client_id == "2000007"
    assert (after[0].name, after[0].vendor, after[0].model) == ("Node 1000007", "", "")
    fake_unifi.clients.extend(after)
    await api_entry.runtime_data.store.async_update({"6": "1000007"})
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "mapped_client_absent")]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


# ----------------------------------------------------------------- F2


@pytest.mark.parametrize(
    "scripted",
    [
        UnifiAddOutcomeUnknown("UnifiAuthError", 1000101, cause=UnifiAuthError()),
        FakeAdd(asyncio.CancelledError(), post_sent=True, node_id=1000101),
        AddResult(success=False, node_id=None, status=AddStatus.TIMEOUT),
        # What the client returns for a 202 with an empty body and no outcome.
        FakeAdd(
            AddResult(
                success=False,
                node_id=None,
                status=AddStatus.TIMEOUT,
                latch_reason="unexpected_response",
            ),
            post_sent=True,
        ),
    ],
    ids=["auth_error_in_poll", "cancel_after_post", "timeout_no_id", "empty_202"],
)
async def test_f2_post_maybe_sent_stays_blocked_after_31_minutes(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
    scripted: Any,
) -> None:
    fake_unifi.add_outcomes = [scripted]
    manager = _manager(api_entry)
    with contextlib.suppress(asyncio.CancelledError):
        await manager.async_apply(None, confirm=True)
    store = api_entry.runtime_data.store
    assert store.pending["6"].unresolved is True
    if store.write_latch is not None:
        await store.async_clear_write_latch()
    freezer.tick(timedelta(minutes=31))
    result = await manager.async_apply(None, confirm=True)
    assert [d.outcome.value for d in result.devices] == ["pending_retry"]
    assert len(fake_matter_client.open_calls) == 1
    assert fake_unifi.calls.count("add") == 1
    # Only an explicit clear releases it.
    await _settings(hass, api_entry, {OPT_CLEAR_PENDING: ["6"]})
    result = await manager.async_apply(None, confirm=True)
    assert [d.outcome.value for d in result.devices] == ["added"]


async def _timeout_without_id(api_entry: MockConfigEntry, fake: FakeUnifiClient) -> Any:
    fake.add_outcomes = [
        AddResult(success=False, node_id=None, status=AddStatus.TIMEOUT)
    ]
    await _manager(api_entry).async_apply(None, confirm=True)
    return api_entry.runtime_data.store.pending["6"]


def _node(node_id: int, status: str, created_ms: int) -> MatterNode:
    # Our add: UniFi shows the suffix of the code that was sent (issue 57).
    return MatterNode(
        node_id,
        str(node_id),
        status,
        None,
        created_ms,
        None,
        setup_code_tag=OUR_CODE_TAG,
    )


async def test_f2_reconcile_by_created_at_adopts_single_new_node(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    pending = await _timeout_without_id(api_entry, fake_unifi)
    since_ms = int(pending.since.timestamp() * 1000)
    fake_unifi.matter_nodes = [
        _node(1000007, "COMMISSIONED", since_ms - 600000),  # older: ignored
        _node(1000150, "COMMISSIONED", since_ms + 1000),
    ]
    result = await _manager(api_entry).async_apply(None, confirm=True)
    store = api_entry.runtime_data.store
    assert store.added["6"].unifi_node_id == 1000150
    assert "6" not in store.pending
    assert [d.outcome.value for d in result.devices] == ["already_added"]
    assert len(fake_matter_client.open_calls) == 1


async def test_f2_reconcile_with_two_candidates_stays_blocked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    pending = await _timeout_without_id(api_entry, fake_unifi)
    since_ms = int(pending.since.timestamp() * 1000)
    fake_unifi.matter_nodes = [
        _node(1000150, "COMMISSIONED", since_ms + 1000),
        _node(1000151, "COMMISSIONED", since_ms + 2000),
    ]
    result = await _manager(api_entry).async_apply(None, confirm=True)
    assert [d.outcome.value for d in result.devices] == ["pending_retry"]
    assert api_entry.runtime_data.store.added == {}
    assert len(fake_matter_client.open_calls) == 1


async def test_f2_reconcile_failed_node_becomes_ttl_block(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    pending = await _timeout_without_id(api_entry, fake_unifi)
    since_ms = int(pending.since.timestamp() * 1000)
    fake_unifi.matter_nodes = [_node(1000150, "FAILED", since_ms + 1000)]
    await _manager(api_entry).async_apply(None, confirm=True)
    store = api_entry.runtime_data.store
    assert store.pending["6"] == PendingAttempt(pending.since, 1000150, False, 300)
    freezer.tick(timedelta(minutes=31))
    fake_unifi.matter_nodes = []
    result = await _manager(api_entry).async_apply(None, confirm=True)
    assert [d.outcome.value for d in result.devices] == ["added"]


# ----------------------------------------------------------------- F3


@pytest.mark.parametrize("status", ["QUEUED", "COMMISSIONING"])
async def test_f3_no_revoke_while_unifi_is_commissioning(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
    status: str,
) -> None:
    caplog.set_level(logging.INFO)
    fake_unifi.add_outcomes = [
        FakeAdd(
            UnifiAddOutcomeUnknown("UnifiConnectionError", 1000101),
            post_sent=True,
            node_id=1000101,
            last_status=status,
        )
    ]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "outcome_unknown")]
    assert fake_matter_client.revoke_calls == []
    assert "window left to expire by itself" in caplog.text


async def test_n4_no_revoke_at_deadline_while_commissioning(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    # N4: not even after the deadline while UniFi was last seen commissioning.
    fake_unifi.add_outcomes = [
        FakeAdd(
            AddResult(success=False, node_id=1000101, status=AddStatus.TIMEOUT),
            post_sent=True,
            node_id=1000101,
            last_status="COMMISSIONING",
        )
    ]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "timeout")]
    assert fake_matter_client.revoke_calls == []


async def test_n4_no_revoke_at_deadline_when_no_progress_seen(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    # Issue 59: at the deadline the window has expired; a revoke is pointless
    # and, with an unknown status, could abort UniFi mid commissioning.
    fake_unifi.add_outcomes = [
        AddResult(success=False, node_id=None, status=AddStatus.TIMEOUT)
    ]
    await _apply(hass)
    assert fake_matter_client.revoke_calls == []


async def test_f3_no_revoke_after_terminal_failed(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    # Issue 36/59: UniFi had the code, so the window is left to expire (at
    # most its length) instead of revoked.
    fake_unifi.add_outcomes = [
        FakeAdd(
            UnifiCommissioningFailed("COMMISSIONING_REJECTED", 1000101),
            post_sent=True,
            node_id=1000101,
            last_status="FAILED",
        )
    ]
    await _apply(hass)
    assert fake_matter_client.revoke_calls == []


async def test_f3_empty_202_then_commissioned_records_add_then_latches(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.add_outcomes = [
        AddResult(
            success=True,
            thread_client_id="1000101",
            node_id=1000101,
            status=AddStatus.COMMISSIONED,
            latch_reason="unexpected_response",
        )
    ]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "added")]
    assert fake_matter_client.revoke_calls == []
    store = api_entry.runtime_data.store
    assert store.added["6"].unifi_node_id == 1000101
    assert store.write_latch == {
        "reason": "unexpected_response",
        "version": "11.0.104",
    }


async def test_f3_failed_with_latch_reason_latches(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.add_outcomes = [
        UnifiCommissioningFailed(
            "COMMISSIONING_REJECTED", 1000101, "unexpected_response"
        )
    ]
    await _apply(hass)
    assert api_entry.runtime_data.store.write_latch is not None


# ----------------------------------------------------------------- F4


async def test_f4_unconfirmed_thread_is_never_added(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    ids = add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": 13,
                "name": "Unknown link",
                "vendor": "V9",
                "model": "M9",
                "feature_map": None,
            }
        ],
    )
    freezer.tick(timedelta(hours=1))
    # The report still treats it as Thread (unchanged v0.1 behaviour).
    report = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert report is not None and report["missing"] == 2
    response = await _apply(hass, device_id=ids[13])
    assert _outcomes(response) == [("Unknown link", "thread_not_confirmed")]
    assert response["results"][0]["message"] == "Thread not confirmed"
    assert fake_matter_client.open_calls == []


async def test_fabrics_full_is_never_added(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    ids = add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": 14,
                "name": "Full",
                "vendor": "V8",
                "model": "M8",
                "fabrics": (5, 5),
            },
            {
                "node_id": 15,
                "name": "Room",
                "vendor": "V8",
                "model": "M7",
                "fabrics": (5, 2),
            },
        ],
    )
    freezer.tick(timedelta(hours=1))
    response = await _apply(hass, device_id=ids[14])
    assert _outcomes(response) == [("Full", "fabrics_full")]
    response = await _apply(hass, device_id=ids[15])
    assert _outcomes(response) == [("Room", "added")]
    assert [c[0] for c in fake_matter_client.open_calls] == [15]


# ----------------------------------------------------------------- F5


async def test_f5_share_refused_while_apply_runs(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def on_add() -> None:
        started.set()
        await release.wait()

    fake_unifi.on_add = on_add
    task = hass.async_create_task(_manager(api_entry).async_apply(None, confirm=True))
    await started.wait()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "generate_share_code",
            {"device_id": ha_nodes[1], "confirm": True},
            blocking=True,
            return_response=True,
        )
    assert err.value.translation_key == "sync_in_progress"
    release.set()
    await task
    assert [c[0] for c in fake_matter_client.open_calls] == [6]
    assert fake_matter_client.revoke_calls == []


async def test_f5_apply_refused_while_share_runs(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.open_wait = asyncio.Event()
    task = hass.async_create_task(
        hass.services.async_call(
            DOMAIN,
            "generate_share_code",
            {"device_id": ha_nodes[1], "confirm": True},
            blocking=True,
            return_response=True,
        )
    )
    while not fake_matter_client.open_calls:
        await asyncio.sleep(0)
    with pytest.raises(ServiceValidationError) as err:
        await _apply(hass)
    assert err.value.translation_key == "sync_in_progress"
    fake_matter_client.open_wait.set()
    share = await task
    assert share is not None
    assert "add" not in fake_unifi.calls
    assert fake_matter_client.revoke_calls == []


# ----------------------------------------------------------------- F7


async def test_f7_revoke_timeout_releases_the_lock(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The freezer fixture freezes loop time, so the real 10 s timeout is
    # tested in test_matter_source; here the revoke fails the way the timeout
    # makes it fail, and the run must still finish and release the lock.
    caplog.set_level(logging.INFO)

    async def hang_then_timeout(node_id: int) -> None:
        fake_matter_client.revoke_calls.append(node_id)
        raise TimeoutError

    fake_matter_client.revoke_commissioning = hang_then_timeout  # type: ignore[method-assign]
    # Refused before processing, so a revoke is sent (issue 36/59).
    fake_unifi.add_outcomes = [UnifiCommissioningFailed("HTTP_400")]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "failed")]
    assert fake_matter_client.revoke_calls == [6]
    assert "revoke failed: TimeoutError" in caplog.text
    assert _manager(api_entry).busy is False


# ----------------------------------------------------------------- F10d


async def test_f10_error_code_sanitized_everywhere(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_unifi.add_outcomes = [UnifiCommissioningFailed("rejected <b>9158</b>")]
    response = await _apply(hass)
    assert response["results"][0]["error_code"] == "OTHER"
    message = pn._async_get_or_create_notifications(hass)[NOTIFICATION_ID]["message"]
    assert "<b>" not in message and "<b>" not in caplog.text


# ----------------------------------------------------------------- F11


async def test_f11_marker_set_on_first_post(
    hass: HomeAssistant, api_entry: MockConfigEntry
) -> None:
    assert OPT_WRITE_HISTORY not in api_entry.options
    await _apply(hass)
    assert api_entry.options[OPT_WRITE_HISTORY] is True
    assert api_entry.runtime_data.store.has_write_history is True


async def test_f11_store_reset_latches_until_rearmed(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    # Options say a POST was sent before, but the store file is gone.
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_WRITE_HISTORY: True},
    )
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    store = config_entry.runtime_data.store
    assert store.write_latch == {"reason": "store_reset", "version": "unknown"}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED)
    assert issue is not None
    assert issue.translation_placeholders["reason"] == "store_reset"
    with pytest.raises(ServiceValidationError) as err:
        await _apply(hass)
    assert err.value.translation_key == "write_latched"
    assert fake_matter_client.open_calls == []

    await _settings(hass, config_entry, {})
    assert store.write_latch is None
    assert store.has_write_history is True
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "added")]


# ----------------------------------------------------------------- F12


@pytest.mark.parametrize(
    ("cause", "key", "issue"),
    [
        (UnifiAuthError(), "invalid_auth", False),
        (UnifiCertificateChanged(), "certificate_changed", True),
    ],
)
async def test_f12_auth_errors_in_write_path_start_reauth(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    cause: Exception,
    key: str,
    issue: bool,
) -> None:
    fake_unifi.add_outcomes = [
        UnifiAddOutcomeUnknown(type(cause).__name__, 1000101, cause=cause)  # type: ignore[arg-type]
    ]
    with (
        patch(
            "custom_components.unifi_matter_sync.config_flow.async_fetch_fingerprint"
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await _apply(hass)
    assert err.value.translation_key == key
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == SOURCE_REAUTH for f in flows)
    has_issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_CERTIFICATE_CHANGED)
    assert (has_issue is not None) is issue


@pytest.mark.parametrize(
    ("exc", "key"),
    [
        (UnifiAuthError(), "invalid_auth"),
        (UnifiCertificateChanged(), "certificate_changed"),
        (UnifiSessionExpired(), "session_throttled"),
    ],
)
async def test_f12_plan_errors_in_write_path(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    exc: Exception,
    key: str,
) -> None:
    fake_unifi.info_exc = exc
    with (
        patch(
            "custom_components.unifi_matter_sync.config_flow.async_fetch_fingerprint"
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await _apply(hass)
    assert err.value.translation_key == key


async def test_f12_session_expired_in_poll_has_clear_message(
    hass: HomeAssistant, api_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.add_outcomes = [
        UnifiAddOutcomeUnknown("x", 1000101, cause=UnifiSessionExpired())
    ]
    response = await _apply(hass)
    assert "re-login" in response["results"][0]["message"] or (
        "login is throttled" in response["results"][0]["message"]
    )


async def test_f12_session_expired_before_window(
    hass: HomeAssistant, api_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.nodes_exc = UnifiSessionExpired()
    response = await _apply(hass)
    assert "login is throttled" in response["results"][0]["message"]


# ----------------------------------------------------------------- F15


async def test_f15_no_code_fragment_anywhere(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    first = await _apply(hass)
    fake_unifi.add_outcomes = [UnifiCommissioningFailed("COMMISSIONING_REJECTED")]
    await api_entry.runtime_data.store.async_clear_add_records(["6"], [])
    second = await _apply(hass)
    diag = await async_get_config_entry_diagnostics(hass, api_entry)
    notification = pn._async_get_or_create_notifications(hass)[NOTIFICATION_ID]
    ours = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith(UNKNOWN)
    )
    for text in (
        ours,
        json.dumps(first),
        json.dumps(second),
        json.dumps(diag, default=str),
        notification["message"],
    ):
        assert code_leaks(text) == [], text
    assert FAKE_MANUAL_CODE not in caplog.text


def test_f15_code_leak_helper_detects_fragments() -> None:
    assert code_leaks(f"x {FAKE_MANUAL_CODE} y")
    assert code_leaks("7391-582-6041")
    assert code_leaks("7391 582 6041")
    assert code_leaks("... 5826 ...")
    assert (
        code_leaks("2026-01-01T00:00:00.582604+00:00 0123456789abcdef0123456789abcdef")
        == []
    )


def test_code_leak_helper_ignores_random_ids_and_timestamps() -> None:
    """Issue 146: random ids and times must not look like a leaked fragment."""
    for noise in (
        "node 12a8260f-6041-4b2c-9d3e-0f1e2d3c4b5a done",  # dashed UUID groups
        "ts 1796508260123 ms",  # epoch milliseconds
        "id abc8260def and 6041abcd",  # digits inside a short hex id
        "fabric 00000000000000AA site 5826x",
    ):
        assert code_leaks(noise) == [], noise


def test_code_leak_helper_still_catches_standalone_fragments() -> None:
    assert code_leaks("last four 6041")
    assert code_leaks("masked *******6041")
    assert code_leaks("value=58260 here")  # a longer fragment of the code
    assert code_leaks("n 7391582604 n")  # ten digits of the code, one token
