"""Issue 12: name sync from Home Assistant to UniFi. Fakes and synthetic data only.

The one request is the maintainer's capture of the UniFi Network 11 UI:
PUT matter/nodes/{node_id} with {"name": <str>}. Its response, lowest role and
name limits are NOT verified, so every unexpected answer is tested to stop
and report, never to retry.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import aiohttp
from homeassistant.components import persistent_notification
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import name_sync
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    EVENT_NAME_SYNCED,
    OPT_MANUAL_MAPPINGS,
    OPT_NAME_SYNC,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from custom_components.unifi_matter_sync.models import (
    HaMatterNode,
    MatchResult,
    MatchState,
    MatchStrength,
    NameAction,
    NameSkip,
    SyncReport,
)
from custom_components.unifi_matter_sync.notify import render_report
from custom_components.unifi_matter_sync.unifi import endpoints
from custom_components.unifi_matter_sync.unifi.api import (
    MatterNode,
    UnifiClientProtocol,
    UnifiInvalidName,
    UnifiNameOutcomeUnknown,
    UnifiNameRefused,
    UnifiRateLimited,
    UnifiThreadClient,
    clean_node_name,
)
from custom_components.unifi_matter_sync.unifi.client import (
    UnifiClient,
    parse_matter_node,
)

from .conftest import FakeChildDevice, add_child
from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_PASSWORD,
    FakeResponse,
    FakeSession,
    FakeUnifiClient,
    commissioned_nodes,
)

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / "unifi_matter_sync"
NODE = "/proxy/network/v2/api/site/default/matter/nodes/2000000"


# ------------------------------------------------------------- name rules


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("Hall lamp", "Hall lamp"),
        ("  Hall lamp \t", "Hall lamp"),
        ("Lampa å ö", "Lampa å ö"),
    ],
)
def test_clean_node_name_accepts(raw: str, clean: str) -> None:
    assert clean_node_name(raw) == clean


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        (None, "empty"),
        (5, "empty"),
        ("a\nb", "control_characters"),
        ("a\x00b", "control_characters"),
        ("a b", "control_characters"),
        ("a​b", "control_characters"),
        ("x" * 65, "too_long"),
    ],
)
def test_clean_node_name_refuses(raw: object, reason: str) -> None:
    with pytest.raises(UnifiInvalidName) as err:
        clean_node_name(raw)
    assert err.value.reason == reason


def test_name_limit_is_the_documented_conservative_value() -> None:
    assert endpoints.NODE_NAME_MAX_LENGTH == 64
    assert clean_node_name("x" * 64) == "x" * 64


def test_matter_node_parses_both_names_and_ignores_hostile_values() -> None:
    record = {
        "node_id": 1,
        "status": "COMMISSIONED",
        "name": "Hall",
        "display_name": "Node 1",
    }
    node = parse_matter_node(record)
    assert (node.name, node.display_name) == ("Hall", "Node 1")
    assert "Hall" not in repr(node)
    hostile = parse_matter_node({**record, "name": 5, "display_name": ["x"]})
    assert (hostile.name, hostile.display_name) == (None, None)


# ----------------------------------------------------------------- client


def make(session: FakeSession) -> UnifiClient:
    return UnifiClient(
        session,  # type: ignore[arg-type]
        host="192.0.2.1",
        port=443,
        username="ha-matter-sync",
        password=FAKE_PASSWORD,
        site="default",
        fingerprint=FAKE_FINGERPRINT,
    )


def login_ok() -> FakeResponse:
    return FakeResponse(200, headers={"x-csrf-token": "csrf-1"})


def puts(session: FakeSession) -> list[dict[str, Any]]:
    return [r for r in session.requests if r["method"] == "PUT"]


async def test_put_is_exact_and_sent_once() -> None:
    session = FakeSession([login_ok(), FakeResponse(200, {"name": "Hall lamp"})])
    await make(session).async_set_matter_node_name(2000000, "  Hall lamp ")
    (put,) = puts(session)
    assert urlsplit(put["url"]).path == NODE
    assert put["json"] == {"name": "Hall lamp"}
    assert put["headers"]["x-csrf-token"] == "csrf-1"
    assert put["allow_redirects"] is False
    # Nothing else was sent besides the login.
    assert [r["method"] for r in session.requests] == ["POST", "PUT"]


@pytest.mark.parametrize(
    "response", [FakeResponse(204), FakeResponse(200, raw=b"<html>")]
)
async def test_any_2xx_is_accepted_whatever_the_body(response: FakeResponse) -> None:
    session = FakeSession([login_ok(), response])
    await make(session).async_set_matter_node_name(2000000, "Hall lamp")
    assert len(puts(session)) == 1


@pytest.mark.parametrize("status", [403, 404, 405])
async def test_refusal_is_a_clear_error_and_not_retried(status: int) -> None:
    session = FakeSession([login_ok(), FakeResponse(status)])
    with pytest.raises(UnifiNameRefused) as err:
        await make(session).async_set_matter_node_name(2000000, "Hall lamp")
    assert err.value.reason == f"http_{status}"
    assert len(puts(session)) == 1


@pytest.mark.parametrize("status", [400, 409, 422, 500, 502])
async def test_unexpected_status_is_outcome_unknown_and_not_retried(
    status: int,
) -> None:
    session = FakeSession([login_ok(), FakeResponse(status)])
    with pytest.raises(UnifiNameOutcomeUnknown) as err:
        await make(session).async_set_matter_node_name(2000000, "Hall lamp")
    assert err.value.reason == f"http_{status}"
    assert len(puts(session)) == 1


async def test_429_is_rate_limited_and_not_retried() -> None:
    session = FakeSession([login_ok(), FakeResponse(429)])
    with pytest.raises(UnifiRateLimited):
        await make(session).async_set_matter_node_name(2000000, "Hall lamp")
    assert len(puts(session)) == 1


@pytest.mark.parametrize("exc", [TimeoutError(), aiohttp.ClientPayloadError("x")])
async def test_lost_response_is_outcome_unknown_and_not_retried(
    exc: BaseException,
) -> None:
    session = FakeSession([login_ok(), exc])
    with pytest.raises(UnifiNameOutcomeUnknown):
        await make(session).async_set_matter_node_name(2000000, "Hall lamp")
    assert len(puts(session)) == 1


async def test_401_means_not_processed_so_one_repeat_after_a_new_login() -> None:
    session = FakeSession(
        [login_ok(), FakeResponse(401), login_ok(), FakeResponse(200)]
    )
    client = make(session)
    await client.async_login()
    # The login throttle is a monotonic clock; move it past the minimum.
    client._last_login = None
    await client.async_set_matter_node_name(2000000, "Hall lamp")
    assert len(puts(session)) == 2


@pytest.mark.parametrize("node_id", [-1, True, "2000000", 2.5, None, 10**20])
async def test_bad_node_id_sends_nothing(node_id: object) -> None:
    session = FakeSession([login_ok()])
    with pytest.raises(Exception, match="invalid node id"):
        await make(session).async_set_matter_node_name(node_id, "Hall lamp")  # type: ignore[arg-type]
    assert session.requests == []


@pytest.mark.parametrize("name", ["", "  ", "a\nb", "x" * 65])
async def test_bad_name_sends_nothing(name: str) -> None:
    session = FakeSession([login_ok()])
    with pytest.raises(UnifiInvalidName):
        await make(session).async_set_matter_node_name(2000000, name)
    assert session.requests == []


async def test_only_the_one_put_pair_is_possible() -> None:
    client = make(FakeSession())
    for method, template in (
        ("DELETE", endpoints.MATTER_NODE),
        ("PATCH", endpoints.MATTER_NODE),
        ("PUT", endpoints.MATTER_NODES),
        ("PUT", endpoints.ACTIVE_CLIENTS),
        ("PUT", "/proxy/network/v2/api/site/{site}/matter/nodes/{node_id}/ai-icon"),
        ("GET", endpoints.MATTER_NODE),
        ("POST", endpoints.MATTER_NODE),
    ):
        with pytest.raises(Exception, match="request not allowed"):
            await client._send(method, template, {"name": "x"}, "1")


def test_endpoint_template_is_the_captured_path() -> None:
    assert endpoints.MATTER_NODE == (
        "/proxy/network/v2/api/site/{site}/matter/nodes/{node_id}"
    )
    assert endpoints.METHOD_PUT == "PUT"


def test_fake_and_real_client_satisfy_protocol() -> None:
    assert isinstance(FakeUnifiClient(), UnifiClientProtocol)
    assert callable(UnifiClient.async_set_matter_node_name)


# --------------------------------------------------------------- planning


def ha(
    node_id: int = 1, name: str = "Hall lamp", model: str = "LAMPA G95 806lm"
) -> HaMatterNode:
    return HaMatterNode(
        node_id=node_id,
        name=name,
        vendor="IKEA",
        model=model,
        available=True,
        is_sleepy=False,
        is_bridge=False,
        is_thread=True,
        is_test_node=False,
        ha_device_id=f"dev{node_id}",
    )


def thread(cid: str = "100", name: str = "LAMPA G95 806lm") -> UnifiThreadClient:
    return UnifiThreadClient(cid, name, "IKEA", "LAMPA G95 806lm", None, None, None)


def unifi(
    node_id: int = 900,
    cid: str | None = "100",
    status: str = "COMMISSIONED",
    **kw: Any,
) -> MatterNode:
    return MatterNode(node_id, cid, status, None, None, None, **kw)


def matched(
    node: HaMatterNode | None = None,
    strength: MatchStrength = MatchStrength.MANUAL,
    cid: str | None = "100",
    state: MatchState = MatchState.MATCHED,
) -> MatchResult:
    return MatchResult(node or ha(), state, strength=strength, thread_client_id=cid)


def plan(
    result: MatchResult,
    nodes: list[MatterNode] | None = None,
    client: UnifiThreadClient | None = None,
) -> Any:
    rows = name_sync.plan_names(
        [result],
        [unifi()] if nodes is None else nodes,
        [client or thread()],
    )
    return rows[0] if rows else None


def test_default_named_node_would_be_renamed() -> None:
    row = plan(matched())
    assert row.action is NameAction.WOULD_RENAME
    assert (row.ha_name, row.unifi_name, row.unifi_node_id) == (
        "Hall lamp",
        "LAMPA G95 806lm",
        900,
    )


@pytest.mark.parametrize(
    ("unifi_kw", "client_name"),
    [
        ({}, "LAMPA G95 806lm"),
        ({"display_name": "Node 900"}, "Node 900"),
        ({"name": "Kitchen light"}, "LAMPA G95 806lm"),
        ({"display_name": "Kitchen light"}, "LAMPA G95 806lm"),
        ({}, "Kitchen light"),
    ],
)
def test_home_assistant_is_the_master_so_any_differing_name_is_replaced(
    unifi_kw: dict[str, str], client_name: str
) -> None:
    """A name set by hand in UniFi is replaced like a default one."""
    row = plan(matched(), [unifi(**unifi_kw)], thread(name=client_name))
    assert row.action is NameAction.WOULD_RENAME
    assert row.reason is None
    assert row.ha_name == "Hall lamp"


def test_already_equal_is_never_a_write_whatever_the_case() -> None:
    row = plan(matched(), [unifi(name="  HALL  lamp ")])
    assert row.action is NameAction.ALREADY_EQUAL
    row = plan(matched(), [unifi(display_name="Hall lamp")])
    assert row.action is NameAction.ALREADY_EQUAL
    row = plan(matched(), [unifi()], thread(name="hall lamp"))
    assert row.action is NameAction.ALREADY_EQUAL


@pytest.mark.parametrize(
    "state",
    [
        MatchState.MISSING,
        MatchState.AMBIGUOUS,
        MatchState.PRESENT_OFFLINE,
        MatchState.STALE_UNIFI_FABRIC,
    ],
)
def test_only_matched_devices_are_renamed(state: MatchState) -> None:
    row = plan(matched(state=state, cid=None))
    assert row.action is NameAction.SKIPPED
    assert row.reason is NameSkip.NOT_MATCHED


def test_devices_the_report_did_not_compare_have_no_row() -> None:
    result = MatchResult(ha(), MatchState.SKIPPED)
    assert name_sync.plan_names([result], [unifi()], [thread()]) == ()


def test_name_only_match_is_skipped_unless_names_are_already_equal() -> None:
    row = plan(matched(strength=MatchStrength.NAME))
    assert row.reason is NameSkip.MATCHED_BY_NAME
    row = plan(matched(strength=MatchStrength.NAME), [unifi(name="Hall lamp")])
    assert row.action is NameAction.ALREADY_EQUAL
    for strength in (MatchStrength.STORED, MatchStrength.IPV6):
        assert plan(matched(strength=strength)).action is NameAction.WOULD_RENAME


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("", NameSkip.HA_NAME_INVALID),
        ("a\nb", NameSkip.HA_NAME_INVALID),
        ("x" * 65, NameSkip.HA_NAME_INVALID),
        ("LAMPA G95 806lm", NameSkip.NO_HA_NAME),
        ("Node 1", NameSkip.NO_HA_NAME),
    ],
)
def test_unusable_home_assistant_names_are_skipped(name: str, reason: NameSkip) -> None:
    row = plan(matched(ha(name=name)))
    assert row.action is NameAction.SKIPPED
    assert row.reason is reason


def test_unifi_node_problems_skip_the_device() -> None:
    assert plan(matched(), []).reason is NameSkip.NO_UNIFI_NODE
    assert plan(matched(), [unifi(), unifi(901)]).reason is NameSkip.SEVERAL_UNIFI_NODES
    assert plan(matched(), [unifi(status="QUEUED")]).reason is (
        NameSkip.NODE_NOT_COMMISSIONED
    )
    assert plan(matched(cid=None)).reason is NameSkip.NOT_MATCHED
    assert plan(matched(), [unifi(cid="other")]).reason is NameSkip.NO_UNIFI_NODE


def test_verify_never_assumes_success() -> None:
    node = unifi(name="Hall lamp")
    assert (
        name_sync.verify_name([node], 900, "hall lamp") is name_sync.NameResult.RENAMED
    )
    assert (
        name_sync.verify_name([unifi(display_name="Hall lamp")], 900, "Hall lamp")
        is name_sync.NameResult.RENAMED
    )
    assert name_sync.verify_name([unifi()], 900, "Hall lamp") is (
        name_sync.NameResult.NOT_CHANGED
    )
    assert (
        name_sync.verify_name([node], 901, "Hall lamp") is name_sync.NameResult.UNKNOWN
    )
    assert name_sync.verify_name([node, node], 900, "Hall lamp") is (
        name_sync.NameResult.UNKNOWN
    )
    assert name_sync.verify_name(None, 900, "Hall lamp") is name_sync.NameResult.UNKNOWN


def test_report_notification_has_a_name_preview_and_escapes_names() -> None:
    result = matched(ha(name="Hall [lamp](https://x.example)"))
    rows = name_sync.plan_names([result], [unifi(name="Kitchen")], [thread()])
    report = SyncReport(
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        controller_version="x",
        results=(result,),
        name_rows=rows,
    )
    text = render_report(report)
    assert "Name sync preview (1)" in text
    assert "would rename" in text
    assert "renames nothing" in text
    assert "](" not in text
    # Option off: no section at all.
    assert "Name sync preview" not in render_report(replace(report, name_rows=None))


# --------------------------------------------------------------- service


@pytest.fixture
async def name_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> MockConfigEntry:
    """Write mode api, name sync on, two manual matches (Hall and Desk lamp)."""
    fake_unifi.matter_nodes = commissioned_nodes(fake_unifi.clients)
    hass.config_entries.async_update_entry(
        setup_integration,
        options={
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_NAME_SYNC: True,
            OPT_MANUAL_MAPPINGS: {"1": "1000001", "2": "1000002"},
        },
    )
    await hass.async_block_till_done()
    return setup_integration


async def names(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "sync_names", data, blocking=True, return_response=True
    )
    assert response is not None
    return dict(response)


async def write(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    return await names(hass, dry_run=False, confirm=True, **data)


def events(hass: HomeAssistant) -> list[Event]:
    seen: list[Event] = []
    hass.bus.async_listen(EVENT_NAME_SYNCED, seen.append)
    return seen


def by_name(response: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {d["name"]: d for d in response["devices"]}


async def test_dry_run_is_the_default_and_lists_every_compared_device(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    response = await names(hass)
    assert response["dry_run"] is True
    assert response["result"] == "would_rename"
    rows = by_name(response)
    assert rows["Hall lamp"]["action"] == "would_rename"
    assert rows["Hall lamp"]["unifi_name"] == "LAMPA G95 806lm"
    assert rows["Hall lamp"]["ha_name"] == "Hall lamp"
    assert rows["Desk lamp"]["action"] == "would_rename"
    # Matched by name only, and its Home Assistant name is just the model.
    assert rows["PLUGG smart plug"]["action"] == "skipped"
    assert rows["PLUGG smart plug"]["reason"] == "no_ha_name"
    # Ambiguous and missing devices are skipped with a reason.
    assert rows["Reading lamp"]["action"] == "skipped"
    assert rows["Reading lamp"]["reason"] == "not_matched"
    assert rows["Globe lamp"]["reason"] == "not_matched"
    # A dry run sends nothing.
    assert fake_unifi.name_calls == []
    assert "set_name" not in fake_unifi.calls


async def test_real_run_renames_every_differing_device_in_order_and_reads_back(
    hass: HomeAssistant,
    name_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen = events(hass)
    with caplog.at_level(logging.WARNING):
        response = await write(hass)
    assert fake_unifi.name_calls == [(2000000, "Hall lamp"), (2000001, "Desk lamp")]
    assert response["result"] == "renamed"
    assert [(c["device"], c["result"]) for c in response["changes"]] == [
        ("Hall lamp", "renamed"),
        ("Desk lamp", "renamed"),
    ]
    assert response["changes"][0]["old"] == "LAMPA G95 806lm"
    # The old names are in the log, for a revert by hand.
    assert caplog.text.count("'LAMPA G95 806lm'") >= 2
    await hass.async_block_till_done()
    # The listener runs in the executor, so arrival order is not guaranteed.
    assert sorted((e.data for e in seen), key=lambda d: d["node_id"]) == [
        {
            "entry_id": name_entry.entry_id,
            "node_id": 2000000 + i,
            "old": "LAMPA G95 806lm",
            "new": new,
            "result": "renamed",
        }
        for i, new in enumerate(("Hall lamp", "Desk lamp"))
    ]
    # Nothing is left to do, and a second run sends nothing.
    fake_unifi.name_calls.clear()
    response = await write(hass)
    assert response["result"] == "nothing_to_do"
    assert fake_unifi.name_calls == []


async def test_a_name_set_in_unifi_is_overwritten(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.matter_nodes = [
        replace(n, name="Kitchen") if n.node_id == 2000000 else n
        for n in fake_unifi.matter_nodes
    ]
    preview = await names(hass)
    assert by_name(preview)["Hall lamp"]["action"] == "would_rename"
    assert by_name(preview)["Hall lamp"]["unifi_name"] == "Kitchen"
    seen = events(hass)
    await write(hass)
    assert (2000000, "Hall lamp") in fake_unifi.name_calls
    await hass.async_block_till_done()
    kitchen = next(e for e in seen if e.data["node_id"] == 2000000)
    assert kitchen.data["old"] == "Kitchen"


async def test_a_named_device_is_the_only_one_renamed(
    hass: HomeAssistant,
    name_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> None:
    await write(hass, device_id=ha_nodes[2])
    assert fake_unifi.name_calls == [(2000001, "Desk lamp")]


async def test_a_child_device_renames_its_node_with_the_node_name(
    hass: HomeAssistant,
    name_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
    fake_children: dict[str, FakeChildDevice],
) -> None:
    """Issue 159: a child device (2026.12) targets its node; its own name
    ("Socket 1") is never written to UniFi."""
    child = add_child(fake_children, ha_nodes[2], 2, name="Socket 1")
    preview = await names(hass, device_id=child)
    assert [d["name"] for d in preview["devices"]] == ["Desk lamp"]
    assert "Socket 1" not in repr(preview)
    await write(hass, device_id=child)
    assert fake_unifi.name_calls == [(2000001, "Desk lamp")]


async def test_post_check_mismatch_is_reported_per_node_and_not_retried(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.name_applies = False
    seen = events(hass)
    response = await write(hass)
    assert response["result"] == "not_changed"
    assert "nothing was retried" in response["message"]
    assert [c["result"] for c in response["changes"]] == ["not_changed"] * 2
    # Each node got exactly one PUT.
    assert fake_unifi.name_calls == [(2000000, "Hall lamp"), (2000001, "Desk lamp")]
    await hass.async_block_till_done()
    assert {e.data["result"] for e in seen} == {"not_changed"}


async def test_unexpected_answer_stops_the_run_and_reports_after_reading_back(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.name_exc = UnifiNameOutcomeUnknown("http_500")
    fake_unifi.name_applies = False
    response = await write(hass)
    assert response["result"] == "not_changed"
    first, second = response["changes"]
    assert (first["result"], first["error"]) == ("not_changed", "http_500")
    assert second["result"] == "not_attempted"
    # The run stopped at the first node: one PUT, no retry.
    assert fake_unifi.name_calls == [(2000000, "Hall lamp")]


async def test_a_later_unexpected_answer_keeps_what_was_renamed(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    original = fake_unifi.async_set_matter_node_name

    async def second_fails(node_id: int, name: str) -> None:
        if node_id == 2000001:
            fake_unifi.name_calls.append((node_id, name))
            raise UnifiNameOutcomeUnknown("http_502")
        await original(node_id, name)

    fake_unifi.async_set_matter_node_name = second_fails  # type: ignore[method-assign]
    response = await write(hass)
    assert [(c["device"], c["result"]) for c in response["changes"]] == [
        ("Hall lamp", "renamed"),
        ("Desk lamp", "not_changed"),
    ]
    assert response["result"] == "not_changed"
    assert len(fake_unifi.name_calls) == 2


async def test_unreadable_node_list_afterwards_is_unknown(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    original = fake_unifi.async_list_matter_nodes

    async def fail_after_puts() -> list[MatterNode]:
        if len(fake_unifi.name_calls) == 2:
            raise RuntimeError("closed")
        return await original()

    fake_unifi.async_list_matter_nodes = fail_after_puts  # type: ignore[method-assign]
    response = await write(hass)
    assert response["result"] == "unknown"
    assert len(fake_unifi.name_calls) == 2


@pytest.mark.parametrize("reason", ["http_403", "http_404", "http_405"])
async def test_refusal_gives_a_clear_error_and_latches_the_feature(
    hass: HomeAssistant,
    name_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    reason: str,
) -> None:
    fake_unifi.name_exc = UnifiNameRefused(reason)
    seen = events(hass)
    with pytest.raises(ServiceValidationError) as err:
        await write(hass)
    assert err.value.translation_key == "name_sync_refused"
    assert err.value.translation_placeholders == {"reason": reason}
    await hass.async_block_till_done()
    assert seen[0].data["result"] == "refused"
    # No retry, also not by calling again: the feature stays off until reload.
    with pytest.raises(ServiceValidationError) as again:
        await write(hass)
    assert again.value.translation_key == "name_sync_refused"
    # The run stopped at the first node: one PUT in total.
    assert len(fake_unifi.name_calls) == 1
    # A preview still works.
    assert (await names(hass))["result"] == "would_rename"


async def test_node_changed_since_the_preview_is_skipped_not_sent(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    original = fake_unifi.async_list_matter_nodes
    calls = 0

    async def changing() -> list[MatterNode]:
        nonlocal calls
        calls += 1
        nodes = await original()
        if calls < 2:
            return nodes
        # Someone gave the node the Home Assistant name after the plan was read.
        return [
            replace(n, name="Hall lamp") if n.node_id == 2000000 else n for n in nodes
        ]

    fake_unifi.async_list_matter_nodes = changing  # type: ignore[method-assign]
    response = await write(hass)
    assert [(c["device"], c["result"]) for c in response["changes"]] == [
        ("Hall lamp", "changed_since_preview"),
        ("Desk lamp", "renamed"),
    ]
    assert fake_unifi.name_calls == [(2000001, "Desk lamp")]


async def test_option_off_refuses_everything(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    hass.config_entries.async_update_entry(
        name_entry, options={**name_entry.options, OPT_NAME_SYNC: False}
    )
    await hass.async_block_till_done()
    for data in ({}, {"dry_run": False, "confirm": True}):
        with pytest.raises(ServiceValidationError) as err:
            await names(hass, **data)
        assert err.value.translation_key == "name_sync_disabled"
    assert fake_unifi.name_calls == []


async def test_a_real_run_needs_confirm(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await names(hass, dry_run=False)
    assert err.value.translation_key == "name_sync_confirm_required"
    assert fake_unifi.name_calls == []


async def test_a_real_run_needs_write_mode_api(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    hass.config_entries.async_update_entry(
        name_entry, options={**name_entry.options, CONF_WRITE_MODE: "report_only"}
    )
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await write(hass)
    assert err.value.translation_key == "write_mode_not_enabled"
    assert fake_unifi.name_calls == []
    # A preview needs no write mode.
    assert (await names(hass))["result"] == "would_rename"


async def test_a_latched_write_mode_blocks_the_rename(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await name_entry.runtime_data.sync_manager.async_latch("http_403", "11.0.104")
    with pytest.raises(ServiceValidationError) as err:
        await write(hass)
    assert err.value.translation_key == "write_latched"
    assert fake_unifi.name_calls == []


async def test_the_process_wide_write_lock_is_respected(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    from custom_components.unifi_matter_sync.sync import write_lock

    async with write_lock(hass):
        with pytest.raises(ServiceValidationError) as err:
            await write(hass)
    assert err.value.translation_key == "write_running_elsewhere"
    assert fake_unifi.name_calls == []


async def test_untested_version_write_block_applies(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    from custom_components.unifi_matter_sync.const import OPT_ALLOW_UNTESTED_VERSION

    fake_unifi.version = "99.0.1"
    hass.config_entries.async_update_entry(
        name_entry, options={**name_entry.options, OPT_ALLOW_UNTESTED_VERSION: True}
    )
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await write(hass)
    assert err.value.translation_key == "name_sync_blocked"
    assert fake_unifi.name_calls == []


async def test_without_the_node_list_nothing_can_be_compared(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.nodes_exc = RuntimeError("no list")
    with pytest.raises(ServiceValidationError) as err:
        await write(hass)
    assert err.value.translation_key == "name_sync_node_list_unavailable"
    assert fake_unifi.name_calls == []


async def test_report_notification_shows_the_preview_only_with_the_option(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    report = name_entry.runtime_data.coordinator.data
    assert report.name_rows is not None
    assert "Name sync preview" in render_report(report)
    assert fake_unifi.name_calls == []
    hass.config_entries.async_update_entry(
        name_entry, options={**name_entry.options, OPT_NAME_SYNC: False}
    )
    await hass.async_block_till_done()
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    assert name_entry.runtime_data.coordinator.data.name_rows is None


async def test_sync_and_reports_never_send_a_name(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    await hass.services.async_call(
        DOMAIN,
        "sync",
        {"dry_run": False, "confirm": True},
        blocking=True,
        return_response=True,
    )
    assert fake_unifi.name_calls == []


# ------------------------------------------------------------- hygiene


def test_service_and_strings_exist() -> None:
    strings = json.loads((COMPONENT / "strings.json").read_text())
    assert "sync_names" in strings["services"]
    for key in (
        "name_sync_disabled",
        "name_sync_confirm_required",
        "name_sync_refused",
        "name_sync_blocked",
        "name_sync_node_list_unavailable",
        "name_sync_invalid_name",
        "name_sync_failed",
    ):
        assert key in strings["exceptions"]
    advanced = strings["options"]["step"]["settings"]["sections"]["advanced"]
    assert "name_sync" in advanced["data"]
    assert "name_sync" in advanced["data_description"]
    assert "name_sync_overwrite" not in advanced["data"]


def test_only_sync_manager_sends_a_name() -> None:
    callers = [
        p.name
        for p in COMPONENT.rglob("*.py")
        if "async_set_matter_node_name(" in p.read_text() and p.parent.name != "unifi"
    ]
    assert callers == ["sync.py"]


# --------------------------------------------------------------- automatic


async def auto_run(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.auto_sync.async_run()
    await hass.async_block_till_done()


async def test_automatic_run_renames_when_the_option_is_on(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    await auto_run(hass, name_entry)
    assert len(fake_unifi.name_calls) == 2
    # Nothing differs any more: the next run sends nothing.
    await auto_run(hass, name_entry)
    assert len(fake_unifi.name_calls) == 2


@pytest.mark.parametrize(
    "change", [{OPT_NAME_SYNC: False}, {CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY}]
)
async def test_automatic_run_renames_nothing_when_not_allowed(
    hass: HomeAssistant,
    name_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    change: dict[str, Any],
) -> None:
    hass.config_entries.async_update_entry(
        name_entry, options={**name_entry.options, **change}
    )
    await hass.async_block_till_done()
    await auto_run(hass, name_entry)
    assert fake_unifi.name_calls == []


async def test_automatic_renaming_pauses_when_the_name_does_not_change(
    hass: HomeAssistant, name_entry: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    async def ignored(node_id: int, name: str) -> None:
        fake_unifi.name_calls.append((node_id, name))

    with patch.object(fake_unifi, "async_set_matter_node_name", ignored):
        await auto_run(hass, name_entry)
        sent = len(fake_unifi.name_calls)
        assert sent
        await auto_run(hass, name_entry)
    assert len(fake_unifi.name_calls) == sent
    assert any(
        "auto_names" in key
        for key in persistent_notification._async_get_or_create_notifications(hass)
    )
