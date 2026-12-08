"""UniFi Matter add flow against SYNTHETIC aiohttp responses.

The request shape follows a captured browser request (values replaced).
Codes used here are obviously fake 11 digit strings.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime, timedelta
import logging
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import pytest

from custom_components.unifi_matter_sync.unifi import client as client_mod, endpoints
from custom_components.unifi_matter_sync.unifi.api import (
    AddAttempt,
    AddStatus,
    MatterShareCode,
    UnifiAddInProgress,
    UnifiAddOutcomeUnknown,
    UnifiAuthError,
    UnifiCommissioningFailed,
    UnifiConnectionError,
    UnifiError,
    UnifiInvalidSetupCode,
    UnifiRateLimited,
    UnifiSessionExpired,
    UnifiWriteUnsupported,
)
from custom_components.unifi_matter_sync.unifi.client import (
    UnifiClient,
    normalize_manual_code,
    parse_matter_node,
)

from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_MANUAL_CODE,
    FAKE_PASSWORD,
    FAKE_QR_CODE,
    OUR_MASKED_CODE,
    FakeResponse,
    FakeSession,
    Hang,
    code_leaks,
    load_fixture,
)

NODES = "/proxy/network/v2/api/site/default/matter/nodes"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make(session: FakeSession, clock: Clock) -> UnifiClient:
    return UnifiClient(
        session,  # type: ignore[arg-type]
        host="192.0.2.1",
        port=443,
        username="ha-matter-sync",
        password=FAKE_PASSWORD,
        site="default",
        fingerprint=FAKE_FINGERPRINT,
        clock=clock,
        sleep=clock.sleep,
    )


def share(manual: str = FAKE_MANUAL_CODE, seconds: int = 180) -> MatterShareCode:
    return MatterShareCode(
        manual_code=manual,
        qr_code=FAKE_QR_CODE,
        setup_pin_code=None,
        discriminator=None,
        vendor_id=None,
        product_id=None,
        expires_at=datetime.now(UTC) + timedelta(seconds=seconds),
    )


def login_ok() -> FakeResponse:
    return FakeResponse(200, headers={"x-csrf-token": "csrf-1"})


def node(status: str = "QUEUED", **changes: Any) -> dict[str, Any]:
    record = load_fixture("unifi_matter_node_queued.json")
    record["status"] = status
    # Our add: UniFi masks the code that was sent (issue 57).
    record["setup_code"] = OUR_MASKED_CODE
    record.update(changes)
    return record


def history(*extra: dict[str, Any]) -> FakeResponse:
    return FakeResponse(200, [*load_fixture("unifi_matter_nodes.json"), *extra])


def pairs(session: FakeSession) -> list[tuple[str, str]]:
    result = []
    for req in session.requests:
        parts = urlsplit(req["url"])
        result.append(
            (req["method"], parts.path + (f"?{parts.query}" if parts.query else ""))
        )
    return result


def posts(session: FakeSession) -> list[dict[str, Any]]:
    return [
        r
        for r in session.requests
        if r["method"] == "POST" and urlsplit(r["url"]).path == NODES
    ]


def assert_only_allowlisted(session: FakeSession) -> None:
    for method, path in pairs(session):
        assert method in {"GET", "POST"}
        assert (method, path.replace("/default/", "/{site}/")) in (
            endpoints.ALLOWED_REQUESTS
        )


async def test_add_happy_path_queued_commissioning_commissioned() -> None:
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node("QUEUED")),
            history(node("QUEUED")),
            history(node("COMMISSIONING")),
            history(node("COMMISSIONED", finished_at=1700000210000)),
        ]
    )
    result = await make(session, clock).async_add_matter_device(share(), "Name")
    assert result.success is True
    assert result.status is AddStatus.COMMISSIONED
    assert result.thread_client_id == "1000099"
    assert result.node_id == 1000099
    sent = posts(session)
    assert len(sent) == 1
    assert sent[0]["json"] == {"setup_code": FAKE_MANUAL_CODE}
    assert sent[0]["headers"]["x-csrf-token"] == "csrf-1"
    assert clock.sleeps == [5.0, 5.0, 5.0]
    assert_only_allowlisted(session)


async def test_add_strips_spaces_and_dashes() -> None:
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node()),
            history(node("COMMISSIONED")),
        ]
    )
    await make(session, clock).async_add_matter_device(share("7391-582 6041"), "n")
    assert posts(session)[0]["json"] == {"setup_code": FAKE_MANUAL_CODE}


@pytest.mark.parametrize(
    "bad",
    [
        "MT:FAKEQRPAYLOAD0000",
        "1234",
        "1111111111a",
        "111111111111",
        "",
        "１" * 11,
        "1111.111.1111",
    ],
)
async def test_invalid_code_refused_before_any_request(bad: str) -> None:
    session = FakeSession()
    with pytest.raises(UnifiInvalidSetupCode) as err:
        await make(session, Clock()).async_add_matter_device(share(bad), "n")
    assert session.requests == []
    if bad:
        assert bad not in str(err.value)


def test_normalize_manual_code_non_string() -> None:
    with pytest.raises(UnifiInvalidSetupCode):
        normalize_manual_code(73915826041)
    assert normalize_manual_code(" 7391 5826 041 ") == FAKE_MANUAL_CODE


async def test_failed_raises_with_error_code_and_deletes_nothing() -> None:
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node()),
            history(node("COMMISSIONING")),
            history(
                node(
                    "FAILED",
                    client_id=None,
                    error_code="COMMISSIONING_REJECTED",
                    finished_at=1700000201000,
                )
            ),
        ]
    )
    with pytest.raises(UnifiCommissioningFailed) as err:
        await make(session, clock).async_add_matter_device(share(), "n")
    assert err.value.error_code == "COMMISSIONING_REJECTED"
    assert err.value.node_id == 1000099
    assert len(posts(session)) == 1
    assert {m for m, _ in pairs(session)} <= {"GET", "POST"}
    assert_only_allowlisted(session)


async def test_timeout_returns_timeout_result_with_node_id() -> None:
    clock = Clock()
    session = FakeSession(
        [login_ok(), history(), FakeResponse(202, node())]
        + [history(node("COMMISSIONING")) for _ in range(20)]
    )
    # Window already expired: budget is the 30 s grace only.
    result = await make(session, clock).async_add_matter_device(share(seconds=0), "n")
    assert result.success is False
    assert result.status is AddStatus.TIMEOUT
    assert result.node_id == 1000099
    assert len(clock.sleeps) == 6
    assert len(posts(session)) == 1


async def test_timeout_budget_is_window_plus_grace() -> None:
    clock = Clock()
    session = FakeSession(
        [login_ok(), history(), FakeResponse(202, node())]
        + [history(node("COMMISSIONING")) for _ in range(80)]
    )
    result = await make(session, clock).async_add_matter_device(share(seconds=120), "n")
    assert result.status is AddStatus.TIMEOUT
    # 120 s window plus 30 s grace, polled every 3 s.
    assert 29 <= len(clock.sleeps) <= 30


@pytest.mark.parametrize(
    "exc", [TimeoutError(), aiohttp.ServerDisconnectedError(), aiohttp.ClientOSError()]
)
async def test_post_lost_response_reconciles_by_diff_without_second_post(
    exc: BaseException,
) -> None:
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            history(),
            exc,
            history(),  # not visible yet
            history(node("COMMISSIONING")),
            history(node("COMMISSIONED")),
        ]
    )
    result = await make(session, clock).async_add_matter_device(share(), "n")
    assert result.status is AddStatus.COMMISSIONED
    assert result.thread_client_id == "1000099"
    assert len(posts(session)) == 1


async def test_post_lost_response_and_nothing_appears_times_out() -> None:
    clock = Clock()
    session = FakeSession(
        [login_ok(), history(), TimeoutError()] + [history() for _ in range(20)]
    )
    result = await make(session, clock).async_add_matter_device(share(seconds=0), "n")
    assert result.status is AddStatus.TIMEOUT
    assert result.node_id is None
    assert len(posts(session)) == 1


async def test_reconcile_with_two_new_nodes_is_outcome_unknown() -> None:
    clock = Clock()
    other = node("QUEUED", node_id=1000098, client_id="1000098")
    session = FakeSession(
        [login_ok(), history(), TimeoutError(), history(node("QUEUED"), other)]
    )
    attempt = AddAttempt()
    with pytest.raises(UnifiAddOutcomeUnknown) as err:
        await make(session, clock).async_add_matter_device(share(), "n", attempt)
    assert err.value.reason == "reconcile_ambiguous"
    assert err.value.post_sent is True
    assert attempt.post_sent is True and attempt.node_id is None
    assert len(posts(session)) == 1


async def test_post_connect_error_means_not_sent_and_no_poll() -> None:
    clock = Clock()
    conn = SimpleNamespace(host="192.0.2.1", port=443, ssl=True)
    exc = aiohttp.ClientConnectorError(conn, OSError("refused"))  # type: ignore[arg-type]
    session = FakeSession([login_ok(), history(), exc])
    with pytest.raises(UnifiConnectionError):
        await make(session, clock).async_add_matter_device(share(), "n")
    assert clock.sleeps == []


async def test_post_5xx_reconciles_without_retry() -> None:
    clock = Clock()
    session = FakeSession(
        [login_ok(), history(), FakeResponse(502), history(node("COMMISSIONED"))]
    )
    result = await make(session, clock).async_add_matter_device(share(), "n")
    assert result.status is AddStatus.COMMISSIONED
    assert len(posts(session)) == 1


async def test_post_4xx_is_a_failure() -> None:
    session = FakeSession([login_ok(), history(), FakeResponse(400)])
    with pytest.raises(UnifiCommissioningFailed) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert err.value.error_code == "HTTP_400"


async def test_post_429_is_rate_limited_without_retry() -> None:
    session = FakeSession([login_ok(), history(), FakeResponse(429)])
    with pytest.raises(UnifiRateLimited):
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert len(posts(session)) == 1


@pytest.mark.parametrize("status", ["QUEUED", "COMMISSIONING"])
async def test_refuses_when_another_add_is_in_progress(status: str) -> None:
    session = FakeSession([login_ok(), history(node(status, node_id=1000050))])
    with pytest.raises(UnifiAddInProgress):
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert posts(session) == []


async def test_single_flight_lock_refuses_second_add() -> None:
    session = FakeSession()
    client = make(session, Clock())
    async with client_mod._ADD_LOCK:
        with pytest.raises(UnifiAddInProgress):
            await client.async_add_matter_device(share(), "n")
    assert session.requests == []
    assert not client_mod._ADD_LOCK.locked()


async def test_lock_released_after_error() -> None:
    session = FakeSession([login_ok(), FakeResponse(404)])
    with pytest.raises(UnifiWriteUnsupported):
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert not client_mod._ADD_LOCK.locked()


async def test_401_on_post_relogin_then_success() -> None:
    clock = Clock()
    session = FakeSession([login_ok()])
    client = make(session, clock)
    await client.async_login()
    clock.now += 61
    session.queue(
        history(),
        FakeResponse(401),
        login_ok(),
        FakeResponse(202, node()),
        history(node("COMMISSIONED")),
    )
    result = await client.async_add_matter_device(share(), "n")
    assert result.status is AddStatus.COMMISSIONED
    methods = [m for m, _ in pairs(session)]
    assert methods == ["POST", "GET", "POST", "POST", "POST", "GET"]
    # Two add POSTs: the first was rejected with 401 and not processed.
    assert len(posts(session)) == 2


async def test_second_401_on_post_raises_auth_error() -> None:
    clock = Clock()
    session = FakeSession([login_ok()])
    client = make(session, clock)
    await client.async_login()
    clock.now += 61
    session.queue(history(), FakeResponse(401), login_ok(), FakeResponse(401))
    with pytest.raises(UnifiAuthError):
        await client.async_add_matter_device(share(), "n")
    assert len(posts(session)) == 2


@pytest.mark.parametrize("status", [403, 404, 405])
async def test_post_403_404_405_is_write_unsupported(status: int) -> None:
    session = FakeSession([login_ok(), history(), FakeResponse(status)])
    with pytest.raises(UnifiWriteUnsupported) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert err.value.reason == f"http_{status}"
    assert len(posts(session)) == 1


@pytest.mark.parametrize("status", [403, 404, 405])
async def test_node_list_unsupported_before_any_post(status: int) -> None:
    session = FakeSession([login_ok(), FakeResponse(status)])
    with pytest.raises(UnifiWriteUnsupported) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert err.value.reason == f"http_{status}"
    assert posts(session) == []


async def test_unknown_status_in_snapshot_latches_before_post() -> None:
    session = FakeSession([login_ok(), history(node("REMOVING", node_id=1000050))])
    with pytest.raises(UnifiWriteUnsupported) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n")
    # F9: the sanitized status is part of the latch reason.
    assert err.value.reason == "unknown_status:REMOVING"
    assert posts(session) == []


@pytest.mark.parametrize(
    ("status", "reason"),
    [("PAUSED", "unknown_status:PAUSED"), ("odd-status 1", "unknown_status:OTHER")],
)
async def test_unknown_status_while_polling_is_outcome_unknown(
    status: str, reason: str
) -> None:
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node()),
            history(node("COMMISSIONING")),
            history(node(status)),
        ]
    )
    attempt = AddAttempt()
    with pytest.raises(UnifiAddOutcomeUnknown) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n", attempt)
    assert err.value.latch_reason == reason
    assert err.value.node_id == 1000099
    assert attempt.last_status == "COMMISSIONING"
    assert len(posts(session)) == 1


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(202, None),
        FakeResponse(202, {"unexpected": True}),
        FakeResponse(202, [1, 2]),
        FakeResponse(202, ValueError("not json")),
        FakeResponse(202, node(node_id="1000099")),
    ],
    ids=["empty", "dict", "list", "not_json", "string_id"],
)
async def test_unusable_2xx_body_waits_for_outcome_then_latches(
    response: FakeResponse,
) -> None:
    # F3: a 2xx means UniFi took it. Reconcile by diff, latch only afterwards.
    clock = Clock()
    session = FakeSession(
        [login_ok(), history(), response, history(node("COMMISSIONED"))]
    )
    attempt = AddAttempt()
    result = await make(session, clock).async_add_matter_device(share(), "n", attempt)
    assert result.status is AddStatus.COMMISSIONED
    assert result.node_id == 1000099
    assert result.latch_reason == "unexpected_response"
    assert attempt.post_sent is True
    assert len(posts(session)) == 1


async def test_unusable_2xx_body_then_failed_carries_latch_reason() -> None:
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, None),
            history(node("FAILED", error_code="COMMISSIONING_REJECTED")),
        ]
    )
    with pytest.raises(UnifiCommissioningFailed) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert err.value.latch_reason == "unexpected_response"
    assert err.value.node_id == 1000099


async def test_auth_error_during_poll_keeps_node_id() -> None:
    # F2: an error after the POST never loses the node id.
    clock = Clock()
    session = FakeSession([login_ok()])
    client = make(session, clock)
    await client.async_login()
    clock.now += 61
    session.queue(
        history(), FakeResponse(202, node()), FakeResponse(401), FakeResponse(401)
    )
    attempt = AddAttempt()
    with pytest.raises(UnifiAddOutcomeUnknown) as err:
        await client.async_add_matter_device(share(), "n", attempt)
    assert isinstance(err.value.cause, UnifiAuthError)
    assert err.value.node_id == 1000099
    assert attempt.post_sent is True and attempt.node_id == 1000099


async def test_session_expiry_with_throttled_login_is_explicit() -> None:
    # F12: a 401 that needs a login inside the 60 s throttle is reported as
    # an expired session, not as a generic rate limit.
    clock = Clock()
    session = FakeSession(
        [login_ok(), history(), FakeResponse(202, node()), FakeResponse(401)]
    )
    with pytest.raises(UnifiAddOutcomeUnknown) as err:
        await make(session, clock).async_add_matter_device(share(), "n")
    assert isinstance(err.value.cause, UnifiSessionExpired)
    session = FakeSession([login_ok(), FakeResponse(401)])
    with pytest.raises(UnifiSessionExpired):
        await make(session, Clock()).async_list_thread_clients()


async def test_cancel_after_post_keeps_attempt_state() -> None:
    clock = Clock()

    async def cancel(seconds: float) -> None:
        raise asyncio.CancelledError

    session = FakeSession([login_ok(), history(), FakeResponse(202, node())])
    client = make(session, clock)
    client._sleep = cancel
    attempt = AddAttempt()
    with pytest.raises(asyncio.CancelledError):
        await client.async_add_matter_device(share(), "n", attempt)
    assert attempt.post_sent is True and attempt.node_id == 1000099
    assert not client_mod._ADD_LOCK.locked()


async def test_error_codes_are_sanitized() -> None:
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node()),
            history(node("FAILED", error_code="bad code; 7391 drop")),
        ]
    )
    with pytest.raises(UnifiCommissioningFailed) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert err.value.error_code == "OTHER"


async def test_wrapped_payloads_are_accepted() -> None:
    session = FakeSession(
        [
            login_ok(),
            FakeResponse(200, {"data": load_fixture("unifi_matter_nodes.json")}),
            FakeResponse(202, {"data": node()}),
            FakeResponse(200, {"data": [node("COMMISSIONED", client_id=None)]}),
        ]
    )
    result = await make(session, Clock()).async_add_matter_device(share(), "n")
    # F1: no fallback to the node id when UniFi gives no client_id.
    assert result.status is AddStatus.COMMISSIONED
    assert result.thread_client_id is None
    assert result.node_id == 1000099


async def test_poll_errors_are_tolerated_until_outcome() -> None:
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node()),
            TimeoutError(),
            FakeResponse(500),
            history(node("COMMISSIONED")),
        ]
    )
    result = await make(session, clock).async_add_matter_device(share(), "n")
    assert result.status is AddStatus.COMMISSIONED
    assert len(posts(session)) == 1


async def test_naive_expiry_is_treated_as_utc() -> None:
    clock = Clock()
    code = MatterShareCode(
        FAKE_MANUAL_CODE,
        FAKE_QR_CODE,
        None,
        None,
        None,
        None,
        datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=10),
    )
    session = FakeSession(
        [login_ok(), history(), FakeResponse(202, node())]
        + [history(node("QUEUED")) for _ in range(20)]
    )
    result = await make(session, clock).async_add_matter_device(code, "n")
    assert result.status is AddStatus.TIMEOUT


async def test_list_matter_nodes_parses_and_drops_setup_code() -> None:
    session = FakeSession([login_ok(), history()])
    nodes = await make(session, Clock()).async_list_matter_nodes()
    assert [(n.node_id, n.status, n.client_id, n.error_code) for n in nodes] == [
        (1000007, "COMMISSIONED", "1000007", None),
        (1000008, "FAILED", None, "COMMISSIONING_REJECTED"),
    ]
    for item in nodes:
        assert not hasattr(item, "setup_code")
        assert "setup" not in repr(item)
        assert "*" not in repr(item)


@pytest.mark.parametrize(
    "body", [{"data": "nope"}, "nope", [1], [{"status": "QUEUED"}]]
)
async def test_list_matter_nodes_unexpected_shapes(body: Any) -> None:
    session = FakeSession([login_ok(), FakeResponse(200, body)])
    with pytest.raises(UnifiWriteUnsupported) as err:
        await make(session, Clock()).async_list_matter_nodes()
    assert err.value.reason == "unexpected_response"


async def test_list_matter_nodes_server_error() -> None:
    session = FakeSession([login_ok(), FakeResponse(500)])
    with pytest.raises(UnifiConnectionError):
        await make(session, Clock()).async_list_matter_nodes()


def test_parse_matter_node_variants() -> None:
    record = copy.deepcopy(node("COMMISSIONED", client_id=1000099))
    record["setup_code"] = FAKE_MANUAL_CODE
    parsed = parse_matter_node(record)
    assert parsed.client_id == "1000099"
    assert FAKE_MANUAL_CODE not in repr(parsed)
    with pytest.raises(UnifiWriteUnsupported):
        parse_matter_node({"node_id": True, "status": "QUEUED"})
    with pytest.raises(UnifiWriteUnsupported):
        parse_matter_node({"node_id": 1, "status": None})


async def test_probe_write_support_is_get_only() -> None:
    session = FakeSession([login_ok(), history(), FakeResponse(404)])
    client = make(session, Clock())
    assert await client.async_probe_write_support() is True
    assert await client.async_probe_write_support() is False
    assert [m for m, _ in pairs(session)] == ["POST", "GET", "GET"]
    assert posts(session) == []


async def test_disallowed_methods_impossible_even_on_allowed_path() -> None:
    session = FakeSession()
    client = make(session, Clock())
    for method in ("DELETE", "PUT", "PATCH", "OPTIONS", "delete"):
        with pytest.raises(UnifiError):
            await client._send(method, endpoints.MATTER_NODES)
    with pytest.raises(UnifiError):
        await client._send("POST", endpoints.ACTIVE_CLIENTS)
    assert session.requests == []


async def test_codes_never_logged_or_in_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node()),
            history(node("COMMISSIONED")),
            history(),
            TimeoutError(),
            history(node("FAILED", error_code="COMMISSIONING_REJECTED")),
            history(),
            FakeResponse(403),
        ]
    )
    client = make(session, clock)
    errors: list[str] = []
    await client.async_add_matter_device(share(), "n")
    with pytest.raises(UnifiCommissioningFailed) as failed:
        await client.async_add_matter_device(share(), "n")
    errors.append(repr(failed.value) + str(failed.value))
    with pytest.raises(UnifiWriteUnsupported) as unsupported:
        await client.async_add_matter_device(share(), "n")
    errors.append(repr(unsupported.value) + str(unsupported.value))
    with pytest.raises(UnifiInvalidSetupCode) as invalid:
        await client.async_add_matter_device(share("MT:FAKEQRPAYLOAD0000"), "n")
    errors.append(repr(invalid.value) + str(invalid.value))
    text = caplog.text + "".join(errors)
    for secret in (FAKE_QR_CODE, "*******", "MT:FAKE", FAKE_PASSWORD):
        assert secret not in text
    assert code_leaks(text) == []
    assert "setup_code" not in caplog.text


# ------------------------------------------------- N1: post_sent semantics


async def test_n1_cancel_while_post_in_flight_counts_as_sent() -> None:
    session = FakeSession([login_ok(), history(), Hang()])
    client = make(session, Clock())
    attempt = AddAttempt()
    task = asyncio.ensure_future(client.async_add_matter_device(share(), "n", attempt))
    while not posts(session):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert attempt.post_sent is True
    assert not client_mod._ADD_LOCK.locked()


def _connector_error() -> aiohttp.ClientConnectorError:
    conn = SimpleNamespace(host="192.0.2.1", port=443, ssl=True)
    return aiohttp.ClientConnectorError(conn, OSError("refused"))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("post_response", "exc"),
    [
        (_connector_error(), UnifiConnectionError),
        (FakeResponse(403), UnifiWriteUnsupported),
        (FakeResponse(404), UnifiWriteUnsupported),
        (FakeResponse(405), UnifiWriteUnsupported),
        (FakeResponse(429), UnifiRateLimited),
        (FakeResponse(400), UnifiCommissioningFailed),
        (FakeResponse(409), UnifiCommissioningFailed),
    ],
    ids=["connect", "403", "404", "405", "429", "400", "409"],
)
async def test_n1_proven_not_processed_resets_post_sent(
    post_response: Any, exc: type[Exception]
) -> None:
    session = FakeSession([login_ok(), history(), post_response])
    attempt = AddAttempt()
    with pytest.raises(exc):
        await make(session, Clock()).async_add_matter_device(share(), "n", attempt)
    assert attempt.post_sent is False


async def test_n1_401_then_session_expired_resets_post_sent() -> None:
    # Login just happened, so the re-login after the 401 is throttled.
    session = FakeSession([login_ok(), history(), FakeResponse(401)])
    attempt = AddAttempt()
    with pytest.raises(UnifiSessionExpired):
        await make(session, Clock()).async_add_matter_device(share(), "n", attempt)
    assert attempt.post_sent is False


async def test_n1_401_twice_resets_post_sent() -> None:
    clock = Clock()
    session = FakeSession([login_ok()])
    client = make(session, clock)
    await client.async_login()
    clock.now += 61
    session.queue(history(), FakeResponse(401), login_ok(), FakeResponse(401))
    attempt = AddAttempt()
    with pytest.raises(UnifiAuthError):
        await client.async_add_matter_device(share(), "n", attempt)
    assert attempt.post_sent is False


@pytest.mark.parametrize(
    "post_response",
    [TimeoutError(), aiohttp.ServerDisconnectedError(), FakeResponse(502)],
    ids=["timeout", "reset", "5xx"],
)
async def test_n1_uncertain_outcomes_keep_post_sent(post_response: Any) -> None:
    session = FakeSession(
        [login_ok(), history(), post_response] + [history() for _ in range(10)]
    )
    attempt = AddAttempt()
    result = await make(session, Clock()).async_add_matter_device(
        share(seconds=0), "n", attempt
    )
    assert result.status is AddStatus.TIMEOUT
    assert attempt.post_sent is True


# ------------------------------------------------- Network 11.1 node statuses


@pytest.mark.parametrize("status", ["PROVISIONING", "UNVERIFIED"])
async def test_unfinished_node_blocks_a_new_add(status: str) -> None:
    session = FakeSession([login_ok(), history(node(status))])
    with pytest.raises(UnifiAddInProgress):
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert posts(session) == []


async def test_poll_through_provisioning_succeeds() -> None:
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node("QUEUED")),
            history(node("QUEUED")),
            history(node("PROVISIONING")),
            history(node("COMMISSIONED")),
        ]
    )
    result = await make(session, Clock()).async_add_matter_device(share(), "n")
    assert result.status is AddStatus.COMMISSIONED


async def test_unverified_until_the_deadline_is_a_timeout() -> None:
    session = FakeSession(
        [login_ok(), history(), FakeResponse(202, node())]
        + [history(node("UNVERIFIED")) for _ in range(20)]
    )
    result = await make(session, Clock()).async_add_matter_device(share(seconds=0), "n")
    assert result.status is AddStatus.TIMEOUT
    assert result.node_id == 1000099


@pytest.mark.parametrize(
    ("status", "sent_code", "code", "latch"),
    [
        ("REMOVED", None, "NODE_REMOVED", None),
        ("FAILED", "NO_SETUP_CODE", "NO_SETUP_CODE", "no_setup_code"),
        (
            "FAILED",
            "MATTER_CONTROLLER_UNREACHABLE",
            "MATTER_CONTROLLER_UNREACHABLE",
            None,
        ),
    ],
)
async def test_ended_node_error_code_and_latch(
    status: str, sent_code: str | None, code: str, latch: str | None
) -> None:
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node()),
            history(node(status, client_id=None, error_code=sent_code)),
        ]
    )
    with pytest.raises(UnifiCommissioningFailed) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n")
    assert err.value.error_code == code
    assert err.value.latch_reason == latch
    assert len(posts(session)) == 1
