"""Read only retry and failure logging of the UniFi client (issue 29).

All responses are SYNTHETIC. The rules proven here:
- a GET is retried exactly once after READ_RETRY_PAUSE on a connection class
  error, through the injected sleep;
- the add POST and the login POST are never retried, also not on a timeout;
- a fingerprint mismatch, an auth error and any HTTP status are not retried;
- the retry never logs in, so the login throttle and the circuit breaker are
  untouched;
- a failure is logged as a warning once per episode, with the stage and the
  exception class name only.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest

from custom_components.unifi_matter_sync.unifi import client as client_mod, endpoints
from custom_components.unifi_matter_sync.unifi.api import (
    AddStatus,
    MatterShareCode,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
    UnifiRateLimited,
)
from custom_components.unifi_matter_sync.unifi.client import (
    READ_RETRY_PAUSE,
    UnifiClient,
    failure_stage,
)

from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_MANUAL_CODE,
    FAKE_PASSWORD,
    FAKE_QR_CODE,
    FakeResponse,
    FakeSession,
    code_leaks,
    load_fixture,
)

HOST = "192.0.2.1"
# A distinctive message that must never reach a log line.
SECRET_MESSAGE = "synthetic-error-message-must-not-be-logged"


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
        host=HOST,
        port=443,
        username="ha-matter-sync",
        password=FAKE_PASSWORD,
        site="default",
        fingerprint=FAKE_FINGERPRINT,
        clock=clock,
        sleep=clock.sleep,
    )


def login_ok() -> FakeResponse:
    return FakeResponse(200, headers={"x-csrf-token": "csrf-1"})


def clients_ok() -> FakeResponse:
    return FakeResponse(200, load_fixture("unifi_active_clients.json"))


def methods(session: FakeSession) -> list[str]:
    return [r["method"] for r in session.requests]


def _conn_key() -> Any:
    return SimpleNamespace(host=HOST, port=443, ssl=True)


def connector_error() -> aiohttp.ClientConnectorError:
    return aiohttp.ClientConnectorError(_conn_key(), OSError(111, SECRET_MESSAGE))


def tls_error() -> aiohttp.ClientConnectorSSLError:
    return aiohttp.ClientConnectorSSLError(_conn_key(), OSError(1, SECRET_MESSAGE))


def mismatch() -> aiohttp.ServerFingerprintMismatch:
    return aiohttp.ServerFingerprintMismatch(b"a", b"b", HOST, 443)


# Factories, so every test gets fresh exception instances.
CONNECTION_ERRORS = {
    "connect": connector_error,
    "tls": tls_error,
    "connect_timeout": lambda: aiohttp.ConnectionTimeoutError(SECRET_MESSAGE),
    "reset": lambda: aiohttp.ClientOSError(104, SECRET_MESSAGE),
    "disconnected": lambda: aiohttp.ServerDisconnectedError(SECRET_MESSAGE),
    "read_timeout": lambda: aiohttp.SocketTimeoutError(SECRET_MESSAGE),
    "timeout": TimeoutError,
}


async def logged_in(session: FakeSession, clock: Clock) -> UnifiClient:
    session.queue(login_ok())
    client = make(session, clock)
    await client.async_login()
    return client


# ------------------------------------------------------------- GET retried


@pytest.mark.parametrize("kind", list(CONNECTION_ERRORS))
async def test_get_retried_once_and_succeeds(kind: str) -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(CONNECTION_ERRORS[kind](), clients_ok())
    clients = await client.async_list_thread_clients()
    assert len(clients) == 5
    assert methods(session) == ["POST", "GET", "GET"]
    assert session.requests[1]["url"] == session.requests[2]["url"]
    assert clock.sleeps == [READ_RETRY_PAUSE]


async def test_retry_pause_is_about_two_seconds_and_uses_injected_sleep() -> None:
    assert 1.0 <= READ_RETRY_PAUSE <= 3.0
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(aiohttp.ServerDisconnectedError(), clients_ok())

    async def real_sleep_forbidden(*_args: Any) -> None:
        raise AssertionError("the retry must use the injected sleep")

    with patch.object(client_mod.asyncio, "sleep", real_sleep_forbidden):
        await client.async_list_thread_clients()
    assert clock.sleeps == [READ_RETRY_PAUSE]


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("connect", UnifiConnectionError),
        ("tls", UnifiConnectionError),
        ("connect_timeout", client_mod._DeliveryUncertain),
        ("reset", client_mod._DeliveryUncertain),
        ("disconnected", client_mod._DeliveryUncertain),
        ("read_timeout", client_mod._DeliveryUncertain),
        ("timeout", client_mod._DeliveryUncertain),
    ],
)
async def test_get_failing_twice_raises_the_same_error_type_as_before(
    kind: str, expected: type[Exception]
) -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(CONNECTION_ERRORS[kind](), CONNECTION_ERRORS[kind]())
    with pytest.raises(UnifiConnectionError) as err:
        await client.async_list_thread_clients()
    assert type(err.value) is expected
    assert methods(session) == ["POST", "GET", "GET"]
    assert clock.sleeps == [READ_RETRY_PAUSE]
    # The session is kept: the next read needs no login.
    session.queue(clients_ok())
    await client.async_list_thread_clients()
    assert methods(session) == ["POST", "GET", "GET", "GET"]


@pytest.mark.parametrize(
    "call",
    [
        "async_get_controller_info",
        "async_list_thread_networks",
        "async_list_matter_nodes",
    ],
)
async def test_every_read_shares_the_retry(call: str) -> None:
    bodies = {
        "async_get_controller_info": load_fixture("unifi_sysinfo.json"),
        "async_list_thread_networks": load_fixture("unifi_thread_networks.json"),
        "async_list_matter_nodes": load_fixture("unifi_matter_nodes.json"),
    }
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(aiohttp.ServerDisconnectedError(), FakeResponse(200, bodies[call]))
    await getattr(client, call)()
    assert methods(session) == ["POST", "GET", "GET"]


# ------------------------------------------------------- never retried


@pytest.mark.parametrize("kind", list(CONNECTION_ERRORS))
async def test_login_post_never_retried(kind: str) -> None:
    clock = Clock()
    session = FakeSession([CONNECTION_ERRORS[kind]()])
    client = make(session, clock)
    with pytest.raises(UnifiConnectionError):
        await client.async_login()
    assert methods(session) == ["POST"]
    assert clock.sleeps == []


@pytest.mark.parametrize("kind", list(CONNECTION_ERRORS))
async def test_add_post_never_retried_at_the_send_level(kind: str) -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(CONNECTION_ERRORS[kind]())
    with pytest.raises(UnifiConnectionError):
        await client._send(
            "POST", endpoints.MATTER_NODES, {"setup_code": FAKE_MANUAL_CODE}
        )
    assert methods(session) == ["POST", "POST"]
    assert clock.sleeps == []


def _share() -> MatterShareCode:
    return MatterShareCode(
        manual_code=FAKE_MANUAL_CODE,
        qr_code=FAKE_QR_CODE,
        setup_pin_code=None,
        discriminator=None,
        vendor_id=None,
        product_id=None,
        expires_at=datetime.now(UTC) - timedelta(seconds=40),
    )


@pytest.mark.parametrize("kind", ["timeout", "read_timeout", "disconnected", "reset"])
async def test_add_post_timeout_is_one_post_then_reconciled(kind: str) -> None:
    clock = Clock()
    history = FakeResponse(200, load_fixture("unifi_matter_nodes.json"))
    session = FakeSession([login_ok(), history, CONNECTION_ERRORS[kind]()])
    session.queue(
        *(FakeResponse(200, load_fixture("unifi_matter_nodes.json")) for _ in range(12))
    )
    result = await make(session, clock).async_add_matter_device(_share(), "n")
    assert result.status is AddStatus.TIMEOUT
    posts = [
        r for r in session.requests if r["method"] == "POST" and "matter" in r["url"]
    ]
    assert len(posts) == 1
    # Only the reconcile poll interval was slept, never the retry pause.
    assert READ_RETRY_PAUSE not in clock.sleeps


async def test_add_post_connect_error_is_one_post() -> None:
    clock = Clock()
    history = FakeResponse(200, load_fixture("unifi_matter_nodes.json"))
    session = FakeSession([login_ok(), history, connector_error()])
    with pytest.raises(UnifiConnectionError):
        await make(session, clock).async_add_matter_device(_share(), "n")
    assert methods(session) == ["POST", "GET", "POST"]
    assert clock.sleeps == []


async def test_fingerprint_mismatch_on_get_not_retried() -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(mismatch())
    with pytest.raises(UnifiCertificateChanged):
        await client.async_list_thread_clients()
    assert methods(session) == ["POST", "GET"]
    assert clock.sleeps == []


async def test_fingerprint_mismatch_after_a_failed_first_attempt_not_retried() -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(aiohttp.ServerDisconnectedError(), mismatch())
    with pytest.raises(UnifiCertificateChanged):
        await client.async_list_thread_clients()
    assert methods(session) == ["POST", "GET", "GET"]


@pytest.mark.parametrize(
    ("status", "exc"),
    [
        (403, UnifiAuthError),
        (400, UnifiConnectionError),
        (404, UnifiConnectionError),
        (429, UnifiConnectionError),
        (500, UnifiConnectionError),
        (502, UnifiConnectionError),
    ],
)
async def test_http_statuses_not_retried(status: int, exc: type[Exception]) -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(FakeResponse(status))
    with pytest.raises(exc):
        await client.async_list_thread_clients()
    assert methods(session) == ["POST", "GET"]
    assert clock.sleeps == []


async def test_invalid_body_not_retried() -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(FakeResponse(200, ValueError(SECRET_MESSAGE)))
    with pytest.raises(UnifiConnectionError):
        await client.async_list_thread_clients()
    assert methods(session) == ["POST", "GET"]


async def test_other_client_errors_not_retried(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=client_mod.__name__)
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(aiohttp.ClientPayloadError(SECRET_MESSAGE))
    with pytest.raises(UnifiConnectionError):
        await client.async_list_thread_clients()
    assert methods(session) == ["POST", "GET"]
    assert clock.sleeps == []
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "UniFi read failed at stage request: ClientPayloadError"
    ]


async def test_auth_errors_not_retried() -> None:
    # Bad credentials at login: one POST, no retry, then the throttle holds.
    clock = Clock()
    session = FakeSession([FakeResponse(401)])
    client = make(session, clock)
    with pytest.raises(UnifiAuthError):
        await client.async_list_thread_clients()
    assert methods(session) == ["POST"]
    assert clock.sleeps == []
    # 401 on the read after re-login: the existing single re-login only.
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    clock.now += 61
    session.queue(FakeResponse(401), login_ok(), FakeResponse(401))
    with pytest.raises(UnifiAuthError):
        await client.async_list_thread_clients()
    assert methods(session) == ["POST", "GET", "POST", "GET"]
    assert clock.sleeps == []


# --------------------------------------- throttle and circuit unaffected


async def test_retry_never_logs_in_or_touches_the_throttle() -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    last_login = client._last_login
    session.queue(aiohttp.ServerDisconnectedError(), aiohttp.ServerDisconnectedError())
    with pytest.raises(UnifiConnectionError):
        await client.async_list_thread_clients()
    session.queue(aiohttp.ServerDisconnectedError(), clients_ok())
    await client.async_list_thread_clients()
    assert methods(session).count("POST") == 1
    assert client._last_login == last_login
    assert client._circuit_until is None
    # 4 s after the login a new login would still be throttled, as before.
    client._logged_in = False
    with pytest.raises(UnifiRateLimited):
        await client.async_login()


async def test_retry_after_a_relogin_keeps_one_login() -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    clock.now += 61
    session.queue(
        FakeResponse(401), login_ok(), aiohttp.ServerDisconnectedError(), clients_ok()
    )
    await client.async_list_thread_clients()
    assert methods(session) == ["POST", "GET", "POST", "GET", "GET"]


async def test_relogin_throttled_during_retry_window_is_session_expired() -> None:
    # A 401 on the retried GET right after a login: the re-login is throttled
    # exactly as before; the retry adds no login attempt of its own.
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(aiohttp.ServerDisconnectedError(), FakeResponse(401))
    with pytest.raises(UnifiRateLimited):
        await client.async_list_thread_clients()
    assert methods(session) == ["POST", "GET", "GET"]


async def test_open_circuit_blocks_before_any_request() -> None:
    clock = Clock()
    session = FakeSession([FakeResponse(429)])
    client = make(session, clock)
    with pytest.raises(UnifiRateLimited):
        await client.async_login()
    circuit = client._circuit_until
    clock.now += 61
    with pytest.raises(UnifiRateLimited):
        await client.async_list_thread_clients()
    assert methods(session) == ["POST"]
    assert client._circuit_until == circuit
    assert clock.sleeps == []


# --------------------------------------------------------------- logging


def _client_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == client_mod.__name__]


async def test_warning_once_per_failure_episode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=client_mod.__name__)
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    for _ in range(3):
        session.queue(connector_error(), connector_error())
        with pytest.raises(UnifiConnectionError):
            await client.async_list_thread_clients()
    warnings = [r for r in _client_records(caplog) if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "UniFi read failed at stage connect: ClientConnectorError"
    )
    session.queue(clients_ok())
    await client.async_list_thread_clients()
    assert any(
        r.getMessage() == "UniFi connection recovered" for r in _client_records(caplog)
    )
    caplog.clear()
    session.queue(TimeoutError(), TimeoutError())
    with pytest.raises(UnifiConnectionError):
        await client.async_list_thread_clients()
    warnings = [r for r in _client_records(caplog) if r.levelno == logging.WARNING]
    assert [w.getMessage() for w in warnings] == [
        "UniFi read failed at stage request: TimeoutError"
    ]


async def test_recovered_retry_is_not_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=client_mod.__name__)
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    session.queue(tls_error(), clients_ok())
    await client.async_list_thread_clients()
    records = _client_records(caplog)
    assert not [r for r in records if r.levelno >= logging.WARNING]
    assert any(
        r.levelno == logging.INFO
        and "stage tls: ClientConnectorSSLError" in r.getMessage()
        for r in records
    )


@pytest.mark.parametrize(
    ("factory", "template", "stage"),
    [
        (connector_error, endpoints.ACTIVE_CLIENTS, "connect"),
        (connector_error, endpoints.LOGIN, "connect"),
        (tls_error, endpoints.ACTIVE_CLIENTS, "tls"),
        (CONNECTION_ERRORS["connect_timeout"], endpoints.ACTIVE_CLIENTS, "connect"),
        (TimeoutError, endpoints.LOGIN, "login"),
        (aiohttp.ServerDisconnectedError, endpoints.LOGIN, "login"),
        (TimeoutError, endpoints.ACTIVE_CLIENTS, "request"),
        (CONNECTION_ERRORS["reset"], endpoints.MATTER_NODES, "request"),
    ],
)
def test_failure_stage(factory: Any, template: str, stage: str) -> None:
    assert failure_stage(template, factory()) == stage


async def test_login_failure_is_logged_with_login_stage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=client_mod.__name__)
    session = FakeSession([TimeoutError()])
    with pytest.raises(UnifiConnectionError):
        await make(session, Clock()).async_login()
    warnings = [r for r in _client_records(caplog) if r.levelno == logging.WARNING]
    assert [w.getMessage() for w in warnings] == [
        "UniFi login failed at stage login: TimeoutError"
    ]


async def test_failure_logs_hold_no_address_message_or_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = Clock()
    session = FakeSession([connector_error()])
    client = make(session, clock)
    with pytest.raises(UnifiConnectionError):
        await client.async_login()
    clock.now += 61
    session.queue(login_ok())
    await client.async_login()
    for kind in CONNECTION_ERRORS:
        session.queue(CONNECTION_ERRORS[kind](), CONNECTION_ERRORS[kind]())
        with pytest.raises(UnifiConnectionError) as err:
            await client.async_list_thread_clients()
        assert SECRET_MESSAGE not in str(err.value)
        assert HOST not in str(err.value)
        session.queue(CONNECTION_ERRORS[kind](), clients_ok())
        await client.async_list_thread_clients()
    session.queue(mismatch())
    with pytest.raises(UnifiCertificateChanged):
        await client.async_list_thread_clients()
    text = caplog.text
    for leak in (
        HOST,
        "192.0.2",
        ":443",
        SECRET_MESSAGE,
        FAKE_PASSWORD,
        FAKE_FINGERPRINT,
        "csrf-1",
        "fd00:db8",
        "LAMPA",
        "/proxy/network",
    ):
        assert leak not in text, leak
    assert code_leaks(text) == []


async def test_cancel_during_retry_pause_propagates() -> None:
    clock = Clock()
    session = FakeSession()
    client = await logged_in(session, clock)
    gate = asyncio.Event()

    async def blocking_sleep(_seconds: float) -> None:
        await gate.wait()

    client._sleep = blocking_sleep
    session.queue(aiohttp.ServerDisconnectedError())
    task = asyncio.ensure_future(client.async_list_thread_clients())
    while len(session.requests) < 2:
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert methods(session) == ["POST", "GET"]
