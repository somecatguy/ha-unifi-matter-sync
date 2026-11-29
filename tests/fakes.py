"""Fakes for UniFi and the HA Matter client. All data is synthetic."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from multidict import CIMultiDict

from custom_components.unifi_matter_sync.unifi.api import (
    AddResult,
    MatterShareCode,
    UnifiControllerInfo,
    UnifiThreadClient,
    UnifiWriteUnsupported,
)
from custom_components.unifi_matter_sync.unifi.client import parse_thread_client

FIXTURES = Path(__file__).parent / "fixtures"

# Synthetic secrets used to prove they never leak.
FAKE_PASSWORD = "fake-password-not-real"
FAKE_FINGERPRINT = "ab" * 32
OTHER_FINGERPRINT = "cd" * 32
FAKE_MANUAL_CODE = "FAKE-MANUAL-CODE-0001"
FAKE_QR_CODE = "FAKEQR-SYNTHETIC-PAYLOAD-0001"
FAKE_PIN = 4242
FAKE_FABRIC = "00000000000000AA"


def load_fixture(name: str) -> Any:
    """Load a JSON fixture."""
    return json.loads((FIXTURES / name).read_text())


def fixture_thread_clients() -> list[UnifiThreadClient]:
    """Return Thread clients parsed from the synthetic V2 fixture."""
    result = []
    for record in load_fixture("unifi_active_clients.json"):
        if (client := parse_thread_client(record)) is not None:
            result.append(client)
    return result


class FakeUnifiClient:
    """In-memory UnifiClientProtocol implementation."""

    def __init__(
        self,
        clients: Iterable[UnifiThreadClient] | None = None,
        *,
        version: str = "11.0.104",
        controller_id: str = "00000000-0000-4000-8000-000000000001",
    ) -> None:
        self.clients = list(clients) if clients is not None else []
        self.version = version
        self.controller_id = controller_id
        self.calls: list[str] = []
        self.login_exc: Exception | None = None
        self.info_exc: Exception | None = None
        self.list_exc: Exception | None = None
        self.closed = False

    async def async_login(self) -> None:
        self.calls.append("login")
        if self.login_exc:
            raise self.login_exc

    async def async_get_controller_info(self) -> UnifiControllerInfo:
        self.calls.append("info")
        if self.info_exc:
            raise self.info_exc
        return UnifiControllerInfo(self.controller_id, self.version, "default")

    async def async_list_thread_clients(self) -> list[UnifiThreadClient]:
        self.calls.append("list")
        if self.list_exc:
            raise self.list_exc
        return list(self.clients)

    async def async_probe_write_support(self) -> bool:
        self.calls.append("probe")
        return False

    async def async_add_matter_device(
        self, share_code: MatterShareCode, name: str
    ) -> AddResult:
        self.calls.append("add")
        raise UnifiWriteUnsupported

    async def async_close(self) -> None:
        self.calls.append("close")
        self.closed = True


def make_matter_node(
    node_id: int,
    *,
    available: bool = True,
    feature_map: int | None = 2,
    battery: bool = False,
    bridge: bool = False,
    vendor: str = "",
    model: str = "",
    label: str = "",
) -> SimpleNamespace:
    """Build an object shaped like matter_server MatterNode."""
    attributes: dict[str, Any] = {}
    if feature_map is not None:
        attributes["0/49/65532"] = feature_map
    attributes["0/47/65532"] = 2 if battery else 1
    return SimpleNamespace(
        node_id=node_id,
        available=available,
        is_bridge_device=bridge,
        device_info=SimpleNamespace(
            vendorName=vendor, productName=model, nodeLabel=label
        ),
        node_data=SimpleNamespace(attributes=attributes),
    )


@dataclass
class FakeMatterClient:
    """Object shaped like matter_server MatterClient (only what we use)."""

    nodes: list[SimpleNamespace] = field(default_factory=list)
    open_calls: list[tuple[int, int]] = field(default_factory=list)
    revoke_calls: list[int] = field(default_factory=list)
    open_exc: Exception | None = None
    open_result: Any = None
    get_nodes_exc: Exception | None = None

    def get_nodes(self) -> list[SimpleNamespace]:
        if self.get_nodes_exc:
            raise self.get_nodes_exc
        return list(self.nodes)

    async def open_commissioning_window(self, node_id: int, timeout: int = 300) -> Any:
        self.open_calls.append((node_id, timeout))
        if self.open_exc:
            raise self.open_exc
        if self.open_result is not None:
            return self.open_result
        return SimpleNamespace(
            setup_pin_code=FAKE_PIN,
            setup_manual_code=FAKE_MANUAL_CODE,
            setup_qr_code=FAKE_QR_CODE,
        )

    async def revoke_commissioning(self, node_id: int) -> None:
        self.revoke_calls.append(node_id)


# ---------------------------------------------------------------- aiohttp fakes


class FakeResponse:
    """Minimal aiohttp response stand-in."""

    def __init__(
        self,
        status: int = 200,
        body: Any = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self.headers = CIMultiDict(headers or {})
        self.cookies: SimpleCookie = SimpleCookie()
        for key, value in (cookies or {}).items():
            self.cookies[key] = value

    async def json(self, content_type: str | None = None) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class _Raiser:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def __aenter__(self) -> None:
        raise self._exc

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeSession:
    """Replays queued responses and records every request."""

    def __init__(self, responses: Iterable[FakeResponse | BaseException] = ()) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.closed = False
        self.detached = False

    def queue(self, *responses: FakeResponse | BaseException) -> None:
        self.responses.extend(responses)

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self.requests.append({"method": method, "url": url, **kwargs})
        if not self.responses:
            raise AssertionError(f"unexpected request {method} {url}")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            return _Raiser(response)
        return response

    async def close(self) -> None:
        raise AssertionError("Home Assistant sessions must be detached, not closed")

    def detach(self) -> None:
        self.detached = True
        self.closed = True
