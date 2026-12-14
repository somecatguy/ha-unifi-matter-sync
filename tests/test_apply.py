"""Write mode (async_apply and the sync service) against fakes only."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import re
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import sync
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_UNTESTED_VERSION,
    ISSUE_UNTESTED_VERSION_WRITE,
    ISSUE_WRITE_UNSUPPORTED,
    NOTIFICATION_ID,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_CLEAR_PENDING,
    OPT_MANUAL_MAPPINGS,
    OPT_UNTESTED_WRITE_CONFIRMED,
    OPT_UNTESTED_WRITE_VERSION,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from custom_components.unifi_matter_sync.models import (
    ApplyOutcome,
    MatchState,
    MatchStrength,
)
from custom_components.unifi_matter_sync.sync import SyncManager
from custom_components.unifi_matter_sync.unifi.api import (
    AddResult,
    AddStatus,
    MatterNode,
    UnifiAddInProgress,
    UnifiAddOutcomeUnknown,
    UnifiCommissioningFailed,
    UnifiConnectionError,
    UnifiInvalidSetupCode,
    UnifiThreadClient,
    UnifiWriteUnsupported,
)

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_MANUAL_CODE,
    FAKE_PIN,
    FAKE_QR_CODE,
    FakeAdd,
    FakeMatterClient,
    FakeUnifiClient,
    code_leaks,
    configure_confirming,
    flat_schema,
)

SECRETS = (FAKE_MANUAL_CODE, FAKE_QR_CODE, str(FAKE_PIN))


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


def _assert_no_secrets(*texts: str) -> None:
    for text in texts:
        for secret in SECRETS:
            assert secret not in text
        assert code_leaks(text) == [], text


# Clock times such as 14:43:15.424231 can contain a short secret fragment by
# chance, so timestamps are removed before the log is searched.
_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2})?"
)


def _assert_full_log(caplog: pytest.LogCaptureFixture) -> None:
    """The whole log (all loggers) never holds the code in any common form."""
    code = FAKE_MANUAL_CODE
    text = _TIMESTAMP.sub("", caplog.text)
    for form in (
        *SECRETS,
        f"{code[:4]}-{code[4:7]}-{code[7:]}",
        f"{code[:4]} {code[4:7]} {code[7:]}",
    ):
        assert form not in text


def _our_logs(caplog: pytest.LogCaptureFixture) -> str:
    """Messages from this integration only (HA line numbers are random)."""
    return "\n".join(
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("custom_components.unifi_matter_sync")
    )


async def test_dry_run_in_api_mode_makes_no_write_calls(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    response = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert response is not None and response["missing"] == 1
    assert "add" not in fake_unifi.calls
    # v0.3.1: the report reads the node list once (GET, presence evidence).
    assert fake_unifi.calls == ["login", "info", "list", "nodes"]
    assert fake_matter_client.open_calls == []


async def test_confirm_required(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, "sync", {"dry_run": False}, blocking=True
        )
    assert err.value.translation_key == "confirm_required_for_write"
    with pytest.raises(ServiceValidationError):
        await _manager(api_entry).async_apply(None, confirm=False)
    assert fake_unifi.calls == ["login"]
    assert fake_matter_client.open_calls == []


async def test_add_one_then_idempotent_second_run(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    first = await _apply(hass)
    assert _outcomes(first) == [("Globe lamp", "added")]
    assert first["aborted"] is False
    assert first["missing"] == 0
    assert fake_matter_client.open_calls == [(6, None)]
    assert fake_matter_client.revoke_calls == []
    assert fake_unifi.add_codes == [FAKE_MANUAL_CODE]
    store = api_entry.runtime_data.store
    assert store.mappings["6"] == "1000100"
    assert store.pending_count == 0
    coordinator_report = api_entry.runtime_data.coordinator.data
    assert coordinator_report.missing_count == 0

    notification = pn._async_get_or_create_notifications(hass)[NOTIFICATION_ID]
    assert "Write run" in notification["message"]
    assert "Globe lamp: added" in notification["message"]

    second = await _apply(hass)
    assert second["missing"] == 0
    assert second["results"] == []
    assert fake_matter_client.open_calls == [(6, None)]
    assert fake_unifi.calls.count("add") == 1
    notification = pn._async_get_or_create_notifications(hass)[NOTIFICATION_ID]
    assert "Nothing to add." in notification["message"]
    _assert_full_log(caplog)
    _assert_no_secrets(
        _our_logs(caplog), repr(first), repr(second), notification["message"]
    )


async def test_identical_name_pair_resolved_by_stored_mapping(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    twin = {"vendor": "Example Twin Co", "model": "Twin Lamp Example"}
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {"node_id": 11, "name": "Twin lamp", **twin},
            {"node_id": 12, "name": "Twin lamp", **twin},
        ],
    )
    freezer.tick(timedelta(hours=1))
    # UniFi lists the new clients with the same name, vendor and model.
    fake_unifi.new_client_name = "Twin lamp"
    fake_unifi.new_client_vendor = twin["vendor"]
    fake_unifi.new_client_model = twin["model"]
    manager = _manager(api_entry)
    first = await manager.async_apply(None, max_devices=3, confirm=True)
    assert [(d.node.node_id, d.outcome) for d in first.devices] == [
        (6, ApplyOutcome.ADDED),
        (11, ApplyOutcome.ADDED),
        (12, ApplyOutcome.ADDED),
    ]
    assert [c[0] for c in fake_matter_client.open_calls] == [6, 11, 12]
    store = api_entry.runtime_data.store
    assert store.mappings["11"] != store.mappings["12"]

    second = await manager.async_apply(None, max_devices=3, confirm=True)
    assert second.report.missing_count == 0
    assert second.devices == ()
    by_id = {r.node.node_id: r for r in second.report.results}
    for node_id in (11, 12):
        assert by_id[node_id].state is MatchState.MATCHED
        assert by_id[node_id].strength is MatchStrength.STORED
    assert len(fake_matter_client.open_calls) == 3
    assert fake_unifi.calls.count("add") == 3


async def _add_mains_nodes(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> dict[int, str]:
    ids = add_ha_nodes(
        hass,
        matter_entry,
        client,
        [
            {"node_id": 11, "name": "Spare A", "vendor": "V1", "model": "Model A"},
            {"node_id": 12, "name": "Spare B", "vendor": "V1", "model": "Model B"},
        ],
    )
    freezer.tick(timedelta(hours=1))
    return ids


async def test_max_devices_default_is_one(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _add_mains_nodes(hass, matter_entry, fake_matter_client, freezer)
    response = await _apply(hass)
    assert _outcomes(response) == [
        ("Globe lamp", "added"),
        ("Spare A", "not_attempted"),
        ("Spare B", "not_attempted"),
    ]
    response = await _apply(hass, max_devices=2)
    assert _outcomes(response) == [("Spare A", "added"), ("Spare B", "added")]
    assert fake_unifi.calls.count("add") == 3


async def test_strictly_one_at_a_time_mains_first(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    extra = await _add_mains_nodes(hass, matter_entry, fake_matter_client, freezer)
    seen: list[tuple[int, int]] = []

    async def on_add() -> None:
        # Each add starts only after the previous one fully finished.
        seen.append((len(fake_matter_client.open_calls), fake_unifi.calls.count("add")))

    fake_unifi.on_add = on_add
    result = await _manager(api_entry).async_apply(
        [ha_nodes[7], extra[11]], max_devices=5, confirm=True
    )
    # Sleepy node 7 is targeted, so it is eligible, but goes after mains node 11.
    assert [c[0] for c in fake_matter_client.open_calls] == [11, 7]
    assert seen == [(1, 1), (2, 2)]
    assert [d.outcome for d in result.devices] == [ApplyOutcome.ADDED] * 2


async def test_sleepy_only_when_targeted(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    await _apply(hass, max_devices=10)
    assert [c[0] for c in fake_matter_client.open_calls] == [6]
    response = await _apply(hass, device_id=ha_nodes[7])
    assert _outcomes(response) == [("Remote", "added")]
    assert [c[0] for c in fake_matter_client.open_calls] == [6, 7]


async def test_targeted_non_missing_is_not_added(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    for node_id in (1, 4, 8, 9):  # ambiguous, matched, unavailable, not thread
        response = await _apply(hass, device_id=ha_nodes[node_id])
        assert [r["outcome"] for r in response["results"]] == ["not_missing"]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_manual_mapping_to_absent_client_is_never_added(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    hass.config_entries.async_update_entry(
        api_entry,
        options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_MANUAL_MAPPINGS: {"6": "9999"}},
    )
    await hass.async_block_till_done()
    response = await _apply(hass)
    assert response["missing"] == 1
    assert _outcomes(response) == [("Globe lamp", "mapped_client_absent")]
    assert fake_matter_client.open_calls == []


async def test_abort_on_failure_and_no_further_devices(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await _add_mains_nodes(hass, matter_entry, fake_matter_client, freezer)
    fake_unifi.add_outcomes = [
        UnifiCommissioningFailed("COMMISSIONING_REJECTED", 1000101)
    ]
    response = await _apply(hass, max_devices=3)
    assert _outcomes(response) == [
        ("Globe lamp", "failed"),
        ("Spare A", "not_attempted"),
        ("Spare B", "not_attempted"),
    ]
    assert response["aborted"] is True
    assert response["results"][0]["error_code"] == "COMMISSIONING_REJECTED"
    assert fake_matter_client.open_calls == [(6, None)]
    # Issue 36/59: UniFi got the code, so the window is left to expire.
    assert fake_matter_client.revoke_calls == []
    assert fake_unifi.calls.count("add") == 1
    assert "window left to expire by itself" in caplog.text
    _assert_full_log(caplog)
    _assert_no_secrets(_our_logs(caplog), repr(response))


# Issue 36/59: revoked only when the code provably never reached UniFi.
@pytest.mark.parametrize(
    ("outcome", "expected", "pending", "revoked"),
    [
        # UniFi took the code (FAILED, timeout, unknown): left to expire.
        (UnifiCommissioningFailed("COMMISSIONING_REJECTED"), "failed", True, False),
        (
            AddResult(success=False, node_id=1000101, status=AddStatus.TIMEOUT),
            "timeout",
            True,
            False,
        ),
        (UnifiAddOutcomeUnknown("x", 1000101), "outcome_unknown", True, False),
        # Refused before processing: revoked; a 4xx blocks for the TTL.
        (UnifiCommissioningFailed("HTTP_400"), "failed", True, True),
        # Nothing was sent: revoked and the block is lifted again.
        (RuntimeError("synthetic"), "error", False, True),
        (UnifiConnectionError("TimeoutError"), "error", False, True),
        (UnifiAddInProgress(), "in_progress_elsewhere", False, True),
        (UnifiInvalidSetupCode("bad"), "error", False, True),
        (UnifiWriteUnsupported("http_403"), "write_unsupported", False, True),
    ],
)
async def test_failure_paths_revoke_only_when_nothing_was_processed(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
    outcome: BaseException | AddResult,
    expected: str,
    pending: bool,
    revoked: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_unifi.add_outcomes = [outcome]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", expected)]
    assert response["aborted"] is True
    assert fake_matter_client.revoke_calls == ([6] if revoked else [])
    assert ("revoked" in caplog.text) is revoked
    assert ("window left to expire by itself" in caplog.text) is not revoked
    assert (api_entry.runtime_data.store.pending_count == 1) is pending
    assert "6" not in api_entry.runtime_data.store.mappings
    _assert_full_log(caplog)
    _assert_no_secrets(_our_logs(caplog), repr(response))


async def test_window_open_failure_does_not_revoke_and_aborts(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_matter_client.open_exc = RuntimeError("synthetic")
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "window_failed")]
    # F5: this run never got a window, so it revokes nothing.
    assert fake_matter_client.revoke_calls == []
    assert api_entry.runtime_data.store.pending_count == 0
    assert "add" not in fake_unifi.calls


async def test_revoke_unsupported_is_logged_as_such(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def broken(node_id: int) -> None:
        raise RuntimeError("no revoke")

    fake_matter_client.revoke_commissioning = broken  # type: ignore[method-assign]
    # Refused before processing, so the revoke is sent (issue 36/59).
    fake_unifi.add_outcomes = [UnifiCommissioningFailed("HTTP_400")]
    await _apply(hass)
    # Issue 59: a failing revoke is not reported as unsupported.
    assert "revoke failed: RuntimeError" in caplog.text
    assert "revoke unsupported" not in caplog.text


async def test_cancel_after_post_does_not_revoke_and_propagates(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.add_outcomes = [
        FakeAdd(asyncio.CancelledError(), post_sent=True, node_id=1000101)
    ]
    manager = _manager(api_entry)
    with pytest.raises(asyncio.CancelledError):
        await manager.async_apply(None, confirm=True)
    # Issue 36: UniFi may be commissioning, so the window is left alone.
    assert fake_matter_client.revoke_calls == []
    # F15: the lock is released and the node stays blocked, with its id.
    assert manager.busy is False
    store = api_entry.runtime_data.store
    assert store.pending["6"].unresolved is True
    assert store.pending["6"].unifi_node_id == 1000101


async def test_pending_ttl_blocks_second_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.add_outcomes = [UnifiCommissioningFailed("COMMISSIONING_REJECTED")]
    await _apply(hass)
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "pending_retry")]
    assert len(fake_matter_client.open_calls) == 1
    freezer.tick(timedelta(minutes=29))
    await _apply(hass)
    assert len(fake_matter_client.open_calls) == 1
    freezer.tick(timedelta(minutes=2))
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "added")]
    assert len(fake_matter_client.open_calls) == 2


async def test_pending_cleared_through_options(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.add_outcomes = [UnifiCommissioningFailed("COMMISSIONING_REJECTED")]
    await _apply(hass)
    result = await hass.config_entries.options.async_init(api_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_WRITE_MODE: WRITE_MODE_API, OPT_CLEAR_PENDING: ["6"]}
    )
    await hass.async_block_till_done()
    assert OPT_CLEAR_PENDING not in api_entry.options
    assert api_entry.runtime_data.store.pending_count == 0
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "added")]


async def test_already_present_costs_no_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    original = fake_unifi.async_list_thread_clients
    calls = 0

    async def list_clients() -> list[UnifiThreadClient]:
        nonlocal calls
        calls += 1
        if calls == 2:
            # Someone added it in the UniFi UI between plan and apply.
            fake_unifi.clients.append(
                UnifiThreadClient(
                    "1000200",
                    "Globe lamp",
                    "IKEA of Sweden",
                    "LAMPA Globe 1521lm",
                    "COMMISSIONED",
                    "online",
                    None,
                )
            )
        return await original()

    fake_unifi.async_list_thread_clients = list_clients  # type: ignore[method-assign]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "already_present")]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls
    # Only presence reads (plan, re-match, final report); the strict
    # pre-check that comes right before a window is never reached.
    assert fake_unifi.calls == [
        "login",
        *("info", "list", "nodes"),
        *("list", "nodes"),
        *("info", "list", "nodes"),
    ]
    assert api_entry.runtime_data.store.mappings["6"] == "1000200"


async def test_in_progress_elsewhere_checked_before_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.matter_nodes = [
        MatterNode(1000050, None, "COMMISSIONING", None, 1700000000000, None)
    ]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "in_progress_elsewhere")]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_concurrent_apply_refused(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def on_add() -> None:
        started.set()
        await release.wait()

    fake_unifi.on_add = on_add
    manager = _manager(api_entry)
    task = hass.async_create_task(manager.async_apply(None, confirm=True))
    await started.wait()
    with pytest.raises(ServiceValidationError) as err:
        await manager.async_apply(None, confirm=True)
    assert err.value.translation_key == "sync_in_progress"
    release.set()
    result = await task
    assert [d.outcome for d in result.devices] == [ApplyOutcome.ADDED]
    assert fake_unifi.calls.count("add") == 1


async def test_latch_degrades_to_guidance_and_blocks_writes(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _add_mains_nodes(hass, matter_entry, fake_matter_client, freezer)
    fake_unifi.add_outcomes = [UnifiWriteUnsupported("http_405")]
    response = await _apply(hass, max_devices=2)
    assert _outcomes(response) == [
        ("Globe lamp", "write_unsupported"),
        ("Spare A", "not_attempted"),
        ("Spare B", "not_attempted"),
    ]
    assert response["latched_reason"] == "http_405"
    assert len(response["guidance"]) == 3
    assert "generate_share_code" in response["guidance"][0]
    assert ha_nodes[6] in response["guidance"][0]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED)
    assert issue is not None
    assert issue.translation_placeholders == {
        "reason": "http_405",
        "version": "11.0.104",
        "entry": "UniFi Matter Sync",
    }
    store = api_entry.runtime_data.store
    assert store.write_latch == {"reason": "http_405", "version": "11.0.104"}
    assert _manager(api_entry).write_enabled is False

    with pytest.raises(ServiceValidationError) as err:
        await _apply(hass)
    assert err.value.translation_key == "write_latched"
    assert fake_unifi.calls.count("add") == 1
    # Report only still works.
    report = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert report is not None

    # Choosing api again in the options clears the latch and the issue.
    result = await hass.config_entries.options.async_init(api_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    schema = flat_schema(result["data_schema"])
    default = next(k for k in schema if k == CONF_WRITE_MODE).default()
    assert default == WRITE_MODE_REPORT_ONLY
    await configure_confirming(
        hass, result["flow_id"], {CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    assert store.write_latch is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED) is None


async def test_latch_from_node_list_before_any_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.nodes_exc = UnifiWriteUnsupported("http_404")
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "write_unsupported")]
    assert fake_matter_client.open_calls == []
    assert fake_matter_client.revoke_calls == []
    assert api_entry.runtime_data.store.write_latch is not None


async def test_unifi_error_before_window_aborts(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.nodes_exc = UnifiConnectionError("x")
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "error")]
    assert fake_matter_client.open_calls == []


async def test_untested_version_blocks_writes(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.version = "11.9.999"
    response = await _apply(hass)
    assert response["blocked_reason"]
    assert response["results"] == []
    assert fake_matter_client.open_calls == []
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION)

    # F6: the report toggle alone does not unlock writes.
    hass.config_entries.async_update_entry(
        api_entry,
        options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_ALLOW_UNTESTED_VERSION: True},
    )
    await hass.async_block_till_done()
    response = await _apply(hass)
    assert "untested" in response["blocked_reason"]
    assert fake_matter_client.open_calls == []
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE)
    assert issue is not None

    # The write toggle alone is not enough either: sync never binds it.
    hass.config_entries.async_update_entry(
        api_entry,
        options={
            **api_entry.options,
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
        },
    )
    await hass.async_block_till_done()
    response = await _apply(hass)
    assert "untested" in response["blocked_reason"]
    assert response["results"] == []
    assert fake_matter_client.open_calls == []
    assert OPT_UNTESTED_WRITE_VERSION not in api_entry.options
    assert OPT_UNTESTED_WRITE_CONFIRMED not in api_entry.options

    # Bound and confirmed for this version (as the options flow does).
    hass.config_entries.async_update_entry(
        api_entry,
        options={
            **api_entry.options,
            OPT_UNTESTED_WRITE_VERSION: "11.9.999",
            OPT_UNTESTED_WRITE_CONFIRMED: "11.9.999",
        },
    )
    await hass.async_block_till_done()
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "added")]
    assert api_entry.options[OPT_UNTESTED_WRITE_VERSION] == "11.9.999"
    record = api_entry.runtime_data.store.added["6"]
    assert record.version == "11.9.999"
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE) is None
    )

    # A different untested version switches the write toggle off by itself.
    fake_unifi.version = "11.9.1000"
    response = await _apply(hass)
    assert "untested" in response["blocked_reason"]
    assert api_entry.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is False
    assert OPT_UNTESTED_WRITE_VERSION not in api_entry.options
    assert OPT_UNTESTED_WRITE_CONFIRMED not in api_entry.options

    # Back on the tested version the write issue goes away.
    fake_unifi.version = "11.0.104"
    await _apply(hass)
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE) is None
    )


async def test_timeout_is_reconciled_by_a_later_run(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.add_outcomes = [
        AddResult(success=False, node_id=1000101, status=AddStatus.TIMEOUT)
    ]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "timeout")]
    store = api_entry.runtime_data.store
    assert store.pending["6"].unifi_node_id == 1000101
    assert store.pending["6"].unresolved is True
    # UniFi finished it later.
    fake_unifi.matter_nodes = [
        MatterNode(1000101, "1000101", "COMMISSIONED", None, 1700000000000, 1)
    ]
    fake_unifi.clients.append(
        UnifiThreadClient("1000101", "Node 1000101", "", "", None, "online", None)
    )
    response = await _apply(hass)
    assert response["missing"] == 0
    assert response["results"] == []
    assert store.mappings["6"] == "1000101"
    assert store.added["6"].unifi_node_id == 1000101
    assert store.pending_count == 0
    assert len(fake_matter_client.open_calls) == 1


async def test_reconcile_tolerates_unifi_errors(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.add_outcomes = [
        AddResult(success=False, node_id=1000101, status=AddStatus.TIMEOUT)
    ]
    await _apply(hass)
    fake_unifi.nodes_exc = UnifiConnectionError("x")
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "pending_retry")]


async def test_service_maps_unifi_errors(
    hass: HomeAssistant, api_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.list_exc = UnifiConnectionError("x")
    with pytest.raises(HomeAssistantError) as err:
        await _apply(hass)
    assert err.value.translation_key == "apply_failed"


async def test_service_without_response(
    hass: HomeAssistant, api_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    result = await hass.services.async_call(
        DOMAIN, "sync", {"dry_run": False, "confirm": True}, blocking=True
    )
    assert result is None
    assert fake_unifi.calls.count("add") == 1


async def test_report_only_entry_data_refuses_manager(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    manager = _manager(setup_integration)
    assert manager.write_mode == WRITE_MODE_REPORT_ONLY
    with pytest.raises(ServiceValidationError) as err:
        await manager.async_apply(None, confirm=True)
    assert err.value.translation_key == "write_mode_not_enabled"


async def test_unverified_node_means_in_progress_elsewhere(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.matter_nodes = [
        MatterNode(1000050, None, "UNVERIFIED", None, 1700000000000, None)
    ]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "in_progress_elsewhere")]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


@pytest.mark.parametrize(
    ("status", "unresolved"), [("REMOVED", False), ("UNVERIFIED", True)]
)
async def test_pending_attempt_by_node_status(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    status: str,
    unresolved: bool,
) -> None:
    fake_unifi.add_outcomes = [
        AddResult(success=False, node_id=1000101, status=AddStatus.TIMEOUT)
    ]
    await _apply(hass)
    fake_unifi.matter_nodes = [
        MatterNode(1000101, None, status, None, 1700000000000, None)
    ]
    await _apply(hass)
    store = api_entry.runtime_data.store
    assert store.pending["6"].unifi_node_id == 1000101
    assert store.pending["6"].unresolved is unresolved
    assert fake_unifi.calls.count("add") == 1


async def test_no_setup_code_latches_write_mode(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.add_outcomes = [
        UnifiCommissioningFailed("NO_SETUP_CODE", 1000101, "no_setup_code")
    ]
    response = await _apply(hass)
    assert _outcomes(response) == [("Globe lamp", "failed")]
    assert response["latched_reason"] == "no_setup_code"
    store = api_entry.runtime_data.store
    assert store.write_latch == {"reason": "no_setup_code", "version": "11.0.104"}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED)
    assert issue is not None
    assert issue.translation_key == "write_unsupported_unexpected"


async def test_checked_version_runs_without_toggles(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A version that is allowed only because it is in the checked tier.
    monkeypatch.setattr(sync, "ALLOWED_NETWORK_VERSIONS", frozenset({"11.9.999"}))
    fake_unifi.version = "11.9.999"
    response = await _apply(hass)
    assert not response.get("blocked_reason")
    assert _outcomes(response) == [("Globe lamp", "added")]
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION) is None
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE) is None

    fake_unifi.version = "11.9.1000"
    response = await _apply(hass)
    assert response["blocked_reason"]
    assert fake_unifi.calls.count("add") == 1
