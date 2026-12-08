"""UniFi client tests against recorded SYNTHETIC aiohttp responses."""

from __future__ import annotations

import base64
import json
import logging
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import aiohttp
import pytest

from custom_components.unifi_matter_sync.unifi import client as client_mod, endpoints
from custom_components.unifi_matter_sync.unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
    UnifiError,
    UnifiRateLimited,
    UnifiWriteUnsupported,
)
from custom_components.unifi_matter_sync.unifi.client import (
    UnifiClient,
    async_fetch_fingerprint,
    format_fingerprint,
    normalize_fingerprint,
    parse_matter_node,
    parse_thread_client,
)

from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_PASSWORD,
    FakeResponse,
    FakeSession,
    load_fixture,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(session: FakeSession, clock: Clock | None = None) -> UnifiClient:
    return UnifiClient(
        session,  # type: ignore[arg-type]
        host="192.0.2.1",
        port=443,
        username="ha-matter-sync",
        password=FAKE_PASSWORD,
        site="default",
        fingerprint=FAKE_FINGERPRINT,
        clock=clock or Clock(),
    )


def login_ok(
    csrf: str | None = "csrf-1", cookies: dict[str, str] | None = None
) -> FakeResponse:
    headers = {"x-csrf-token": csrf} if csrf else {}
    return FakeResponse(200, headers=headers, cookies=cookies)


def fake_jwt(claims: dict[str, Any]) -> str:
    def enc(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


def pairs(session: FakeSession) -> list[tuple[str, str]]:
    result = []
    for req in session.requests:
        parts = urlsplit(req["url"])
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        result.append((req["method"], path))
    return result


def templates_for(path: str) -> str:
    return path.replace("/default/", "/{site}/")


async def test_login_uses_csrf_header_and_pinned_fingerprint() -> None:
    session = FakeSession(
        [login_ok(), FakeResponse(200, load_fixture("unifi_sysinfo.json"))]
    )
    client = make(session)
    await client.async_login()
    info = await client.async_get_controller_info()
    assert info.version == "11.0.104"
    assert info.controller_id == "00000000-0000-4000-8000-000000000001"
    login = session.requests[0]
    assert login["method"] == "POST"
    assert login["json"] == {
        "username": "ha-matter-sync",
        "password": FAKE_PASSWORD,
        "rememberMe": False,
    }
    for req in session.requests:
        assert isinstance(req["ssl"], aiohttp.Fingerprint)
        assert req["url"].startswith("https://192.0.2.1:443/")
    assert client._csrf == "csrf-1"


async def test_csrf_fallback_from_jwt_and_rotation() -> None:
    token = fake_jwt({"csrfToken": "csrf-from-jwt"})
    session = FakeSession(
        [
            login_ok(csrf=None, cookies={"TOKEN": token}),
            FakeResponse(
                200,
                load_fixture("unifi_sysinfo.json"),
                headers={"x-updated-csrf-token": "csrf-rotated"},
            ),
        ]
    )
    client = make(session)
    await client.async_login()
    assert client._csrf == "csrf-from-jwt"
    await client.async_get_controller_info()
    assert client._csrf == "csrf-rotated"


async def test_csrf_sent_on_non_get_only() -> None:
    clock = Clock()
    session = FakeSession(
        [login_ok(), FakeResponse(401), login_ok("csrf-2"), FakeResponse(200, [])]
    )
    client = make(session, clock)
    await client.async_login()
    clock.now += 61
    await client.async_list_thread_clients()
    get_req = session.requests[1]
    relogin = session.requests[2]
    assert "x-csrf-token" not in get_req["headers"]
    assert relogin["headers"]["x-csrf-token"] == "csrf-1"


async def test_bad_jwt_is_ignored() -> None:
    session = FakeSession([login_ok(csrf=None, cookies={"TOKEN": "not-a-jwt"})])
    client = make(session)
    await client.async_login()
    assert client._csrf is None


async def test_401_relogin_once_then_auth_error() -> None:
    clock = Clock()
    session = FakeSession(
        [login_ok(), FakeResponse(401), login_ok(), FakeResponse(401)]
    )
    client = make(session, clock)
    await client.async_login()
    clock.now += 61
    with pytest.raises(UnifiAuthError):
        await client.async_list_thread_clients()
    assert [m for m, _ in pairs(session)] == ["POST", "GET", "POST", "GET"]


async def test_401_relogin_success() -> None:
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            FakeResponse(401),
            login_ok(),
            FakeResponse(200, load_fixture("unifi_active_clients.json")),
        ]
    )
    client = make(session, clock)
    await client.async_login()
    clock.now += 61
    clients = await client.async_list_thread_clients()
    assert len(clients) == 5


async def test_relogin_throttled_within_60_seconds() -> None:
    session = FakeSession([login_ok(), FakeResponse(401)])
    client = make(session)
    await client.async_login()
    with pytest.raises(UnifiRateLimited):
        await client.async_list_thread_clients()
    assert len(session.requests) == 2


async def test_bad_credentials_raise_immediately_no_loop() -> None:
    session = FakeSession([FakeResponse(401)])
    client = make(session)
    with pytest.raises(UnifiAuthError):
        await client.async_login()
    assert len(session.requests) == 1
    with pytest.raises(UnifiRateLimited):
        await client.async_login()
    assert len(session.requests) == 1


async def test_login_429_opens_15_minute_circuit() -> None:
    clock = Clock()
    session = FakeSession([FakeResponse(429), login_ok()])
    client = make(session, clock)
    with pytest.raises(UnifiRateLimited):
        await client.async_login()
    clock.now += 14 * 60
    with pytest.raises(UnifiRateLimited):
        await client.async_login()
    assert len(session.requests) == 1
    clock.now += 61
    await client.async_login()
    assert len(session.requests) == 2


async def test_login_other_error_status() -> None:
    session = FakeSession([FakeResponse(500)])
    with pytest.raises(UnifiConnectionError):
        await make(session).async_login()


async def test_thread_filter_and_mapping() -> None:
    session = FakeSession(
        [login_ok(), FakeResponse(200, load_fixture("unifi_active_clients.json"))]
    )
    client = make(session)
    clients = await client.async_list_thread_clients()  # logs in implicitly
    ids = [c.thread_client_id for c in clients]
    assert ids == ["1000001", "1000002", "1000003", "1000004", "1000005"]
    first = clients[0]
    assert first.vendor == "IKEA of Sweden"
    assert first.model == "LAMPA G95 806lm"
    assert first.matter_status == "COMMISSIONED"
    assert first.border_router == "Example Border Router"
    assert first.parent_chain == ("Example Border Router",)
    assert len(first.ipv6_addresses) == 4
    mcp_style = clients[3]
    assert mcp_style.vendor == "IKEA"
    assert mcp_style.model == "LAMPA G60 470lm"
    assert mcp_style.matter_status == "COMMISSIONED"
    assert mcp_style.ipv6_addresses == ("fd00:db8::4:1", "fd00:db8::4:2")
    # setup code style keys are never read or stored, MACs are not kept
    for c in clients:
        blob = json.dumps(dict(c.raw)) + repr(c)
        assert "setup" not in blob.lower()
        assert "02:00:5e" not in blob
        assert "matter" not in c.raw


async def test_clients_payload_wrapped_in_data() -> None:
    session = FakeSession(
        [
            login_ok(),
            FakeResponse(200, {"data": load_fixture("unifi_active_clients.json")}),
        ]
    )
    assert len(await make(session).async_list_thread_clients()) == 5


async def test_clients_payload_unexpected() -> None:
    session = FakeSession([login_ok(), FakeResponse(200, {"data": "nope"})])
    with pytest.raises(UnifiConnectionError):
        await make(session).async_list_thread_clients()


async def test_invalid_json_body() -> None:
    session = FakeSession([login_ok(), FakeResponse(200, ValueError("bad"))])
    with pytest.raises(UnifiConnectionError):
        await make(session).async_list_thread_clients()


@pytest.mark.parametrize(
    ("status", "exc"), [(403, UnifiAuthError), (500, UnifiConnectionError)]
)
async def test_get_error_statuses(status: int, exc: type[Exception]) -> None:
    session = FakeSession([login_ok(), FakeResponse(status)])
    with pytest.raises(exc):
        await make(session).async_list_thread_clients()


@pytest.mark.parametrize(
    "body",
    [{}, {"data": []}, {"data": [{"name": "x"}]}],
)
async def test_sysinfo_missing_fields(body: dict[str, Any]) -> None:
    session = FakeSession([login_ok(), FakeResponse(200, body)])
    with pytest.raises(UnifiConnectionError):
        await make(session).async_get_controller_info()


async def test_sysinfo_without_controller_id_uses_host_hash() -> None:
    session = FakeSession(
        [login_ok(), FakeResponse(200, {"data": [{"version": "11.0.104"}]})]
    )
    info = await make(session).async_get_controller_info()
    assert info.controller_id.startswith("host-")
    assert "192.0.2.1" not in info.controller_id


async def test_fingerprint_mismatch_raises_certificate_changed() -> None:
    exc = aiohttp.ServerFingerprintMismatch(b"a", b"b", "192.0.2.1", 443)
    session = FakeSession([exc])
    with pytest.raises(UnifiCertificateChanged):
        await make(session).async_login()


@pytest.mark.parametrize("exc", [aiohttp.ClientConnectionError("x"), TimeoutError()])
async def test_connection_errors(exc: Exception) -> None:
    session = FakeSession([exc])
    with pytest.raises(UnifiConnectionError):
        await make(session).async_login()


async def test_disallowed_request_is_refused_before_sending() -> None:
    session = FakeSession()
    client = make(session)
    for method in ("DELETE", "PUT", "PATCH"):
        with pytest.raises(UnifiError):
            await client._send(method, endpoints.ACTIVE_CLIENTS)
    with pytest.raises(UnifiError):
        await client._send("GET", "/proxy/network/api/s/{site}/cmd/stamgr")
    assert session.requests == []


async def test_close_detaches_dedicated_session_never_closes() -> None:
    # FakeSession.close() raises, so this also proves close() is never called.
    session = FakeSession()
    client = make(session)
    await client.async_close()
    assert session.detached
    assert session.closed
    await client.async_close()  # second call is a no-op


async def test_full_flow_only_uses_allowlisted_requests() -> None:
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            FakeResponse(200, load_fixture("unifi_sysinfo.json")),
            FakeResponse(401),
            login_ok(),
            FakeResponse(200, load_fixture("unifi_active_clients.json")),
        ]
    )
    client = make(session, clock)
    await client.async_login()
    await client.async_get_controller_info()
    clock.now += 61
    await client.async_list_thread_clients()
    for method, path in pairs(session):
        assert (method, templates_for(path)) in endpoints.ALLOWED_REQUESTS


async def test_no_secrets_or_bodies_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            FakeResponse(200, load_fixture("unifi_active_clients.json")),
            FakeResponse(401),
            FakeResponse(401),
            aiohttp.ServerFingerprintMismatch(b"a", b"b", "192.0.2.1", 443),
        ]
    )
    client = make(session, clock)
    await client.async_list_thread_clients()
    clock.now += 61
    with pytest.raises(UnifiError):
        await client.async_list_thread_clients()
    clock.now += 61
    with pytest.raises(UnifiCertificateChanged):
        await client.async_login()
    text = caplog.text
    for secret in (
        FAKE_PASSWORD,
        FAKE_FINGERPRINT,
        "fd00:db8",
        "02:00:5e",
        "csrf-1",
        "LAMPA",
    ):
        assert secret not in text


def test_fingerprint_helpers() -> None:
    assert (
        normalize_fingerprint(format_fingerprint(FAKE_FINGERPRINT)) == FAKE_FINGERPRINT
    )
    assert format_fingerprint(FAKE_FINGERPRINT).startswith("AB:AB:")
    with pytest.raises(ValueError):
        normalize_fingerprint("zz")


def test_parse_ignores_non_thread_and_missing_id() -> None:
    assert parse_thread_client({"type": "WIRED", "id": "1"}) is None
    assert parse_thread_client({"type": "MATTER_THREAD"}) is None
    minimal = parse_thread_client(
        {"type": "MATTER_THREAD", "id": "1", "first_seen": True, "matter": "x"}
    )
    assert minimal is not None
    assert minimal.name == "" and minimal.first_seen is None


class _Writer:
    def __init__(self, der: bytes | None) -> None:
        self._der = der
        self.closed = False

    def get_extra_info(self, name: str) -> Any:
        assert name == "ssl_object"

        class _Ssl:
            def getpeercert(inner, binary_form: bool = False) -> bytes | None:
                return self._der

        return _Ssl()

    def close(self) -> None:
        self.closed = True


async def test_fetch_fingerprint() -> None:
    writer = _Writer(b"synthetic-der-bytes")

    async def fake_open(*args: Any, **kwargs: Any) -> tuple[None, _Writer]:
        assert kwargs["ssl"].verify_mode.name == "CERT_NONE"
        return None, writer

    with patch.object(client_mod.asyncio, "open_connection", fake_open):
        fp = await async_fetch_fingerprint("192.0.2.1", 443)
    assert len(fp) == 64 and writer.closed


async def test_fetch_fingerprint_errors() -> None:
    async def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("refused")

    with (
        patch.object(client_mod.asyncio, "open_connection", fail),
        pytest.raises(UnifiConnectionError),
    ):
        await async_fetch_fingerprint("192.0.2.1", 443)

    async def no_cert(*args: Any, **kwargs: Any) -> tuple[None, _Writer]:
        return None, _Writer(None)

    with (
        patch.object(client_mod.asyncio, "open_connection", no_cert),
        pytest.raises(UnifiConnectionError),
    ):
        await async_fetch_fingerprint("192.0.2.1", 443)


def test_parse_matter_node_accepts_every_11_1_status() -> None:
    records = load_fixture("unifi_matter_nodes_11_1.json")
    parsed = {parse_matter_node(r).status for r in records}
    assert parsed == endpoints.KNOWN_NODE_STATUSES
    assert {"PROVISIONING", "UNVERIFIED", "REMOVED"} <= parsed
    with pytest.raises(UnifiWriteUnsupported) as err:
        parse_matter_node({**records[0], "status": "ARCHIVED"})
    assert err.value.reason == "unknown_status:ARCHIVED"
