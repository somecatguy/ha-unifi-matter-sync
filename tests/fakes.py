"""Fakes for UniFi and the HA Matter client. All data is synthetic."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
import dataclasses
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
import json
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

from homeassistant.util import dt as dt_util
from multidict import CIMultiDict

from custom_components.unifi_matter_sync.unifi.api import (
    AddAttempt,
    AddResult,
    AddStatus,
    MatterNode,
    MatterShareCode,
    ThreadNetwork,
    UnifiAddOutcomeUnknown,
    UnifiCommissioningFailed,
    UnifiControllerInfo,
    UnifiThreadClient,
    manual_code_tag,
    masked_code_tag,
)
from custom_components.unifi_matter_sync.unifi.client import (
    parse_matter_node,
    parse_thread_client,
    parse_thread_network,
)

FIXTURES = Path(__file__).parent / "fixtures"

# Synthetic secrets used to prove they never leak.
FAKE_PASSWORD = "fake-password-not-real"
FAKE_FINGERPRINT = "ab" * 32
OTHER_FINGERPRINT = "cd" * 32
# Synthetic 11 digit manual pairing code: valid shape, distinctive digits so
# any leak of a 4 digit run is detectable. Not the code of any real device.
FAKE_MANUAL_CODE = "73915826041"
FAKE_QR_CODE = "FAKEQR-SYNTHETIC-PAYLOAD-0001"
FAKE_PIN = 4242
FAKE_FABRIC = "00000000000000AA"
# How UniFi shows the code above in matter/nodes (masked, last four digits),
# and the in memory tag the integration compares it by.
OUR_MASKED_CODE = "*******" + FAKE_MANUAL_CODE[-4:]
OUR_CODE_TAG = manual_code_tag(FAKE_MANUAL_CODE)
FOREIGN_MASKED_CODE = "*******0000"


def masked_tag_foreign() -> str | None:
    """Return the tag of a masked code that is not ours."""
    return masked_code_tag(FOREIGN_MASKED_CODE)


_SCRUB = (
    # Timestamps, 32 hex ids and ULIDs contain random digits that could match
    # a 4 digit run of the fake code by chance.
    re.compile(r"\d{4}-\d{2}-\d{2}[T ][0-9:.+]+"),
    re.compile(r"[0-9a-fA-F]{32}"),
    re.compile(r"[0-9A-HJKMNP-TV-Z]{26}"),
    # Decimals, such as elapsed seconds: the fraction digits are random.
    re.compile(r"\d*\.\d+"),
    # Dashed UUIDs: a four digit group can equal a run of the code.
    re.compile(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    ),
)
# A leaked fragment of the code (the last four digits, a segment) shows up as a
# short digit token. Longer tokens (epoch milliseconds, node ids) and digits
# inside hex ids are random, so only a long shared run counts there.
_SHORT_TOKEN = 8
_LONG_RUN = 8


def code_leaks(text: str, code: str = FAKE_MANUAL_CODE) -> list[str]:
    """Return every form of the fake code found in text.

    Checks the code itself, common formatted variants (4-3-4 with dashes or
    spaces) and, after scrubbing random ids and timestamps, every run of 4
    digits of the code that stands alone as a short digit token and every run
    of 8 digits anywhere.
    """
    found = []
    for form in (
        code,
        f"{code[:4]}-{code[4:7]}-{code[7:]}",
        f"{code[:4]} {code[4:7]} {code[7:]}",
    ):
        if form in text:
            found.append(form)
    scrubbed = text
    for pattern in _SCRUB:
        scrubbed = pattern.sub(" ", scrubbed)
    short = [
        token
        for token in re.findall(r"[0-9A-Za-z]+", scrubbed)
        if token.isdigit() and len(token) <= _SHORT_TOKEN
    ]
    runs = re.findall(r"\d+", scrubbed)
    for i in range(len(code) - 3):
        gram = code[i : i + 4]
        if any(gram in token for token in short):
            found.append(gram)
    for i in range(len(code) - _LONG_RUN + 1):
        gram = code[i : i + _LONG_RUN]
        if any(gram in run for run in runs):
            found.append(gram)
    return found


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


def fixture_thread_networks() -> list[ThreadNetwork]:
    """Return Thread networks parsed from the synthetic thread-networks fixture."""
    records = load_fixture("unifi_thread_networks.json")["data"]
    return [n for r in records if (n := parse_thread_network(r)) is not None]


def fixture_matter_nodes() -> list[MatterNode]:
    """Return Matter nodes parsed from the synthetic matter/nodes fixture."""
    return [parse_matter_node(r) for r in load_fixture("unifi_matter_nodes.json")]


def commissioned_nodes(clients: Iterable[UnifiThreadClient]) -> list[MatterNode]:
    """Return one COMMISSIONED node record per Thread client, as a healthy
    console lists them (each names its active client)."""
    return [
        MatterNode(
            node_id=2000000 + index,
            client_id=client.thread_client_id,
            status="COMMISSIONED",
            error_code=None,
            created_at=1700000000000 + index,
            finished_at=1700000015000 + index,
        )
        for index, client in enumerate(clients)
    ]


@dataclass
class FakeAdd:
    """One scripted add outcome plus what the client knew when it ended."""

    outcome: AddResult | BaseException | None = None
    post_sent: bool = False
    node_id: int | None = None
    last_status: str | None = None


class FakeUnifiClient:
    """In-memory UnifiClientProtocol implementation.

    A successful add appends a new Thread client, the way UniFi lists a
    commissioned device: by default named "Node <id>" with no vendor or model.
    `active_id_offset` makes the active client id differ from the matter/nodes
    client_id, and `commission_without_client_id` returns no client id at all.
    """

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
        self.nodes_exc: Exception | None = None
        self.matter_nodes: list[MatterNode] = []
        # Ids of active clients that are not Thread clients (Wi-Fi Matter).
        self.non_thread_ids: set[str] = set()
        self.thread_networks: list[ThreadNetwork] = []
        self.networks_exc: Exception | None = None
        # Queue of AddResult or exceptions; empty means "commission it".
        self.add_outcomes: list[AddResult | BaseException | FakeAdd] = []
        self.add_codes: list[str] = []
        self.add_names: list[str] = []
        self.add_expiries: list[Any] = []
        self.new_client_vendor = ""
        self.new_client_model = ""
        self.new_client_name: str | None = None
        self.active_id_offset = 0
        self.commission_without_client_id = False
        self.next_client_id = 1000100
        self.on_add: Any = None
        # Name PUTs: (node_id, name) of every call, an exception to raise
        # (after recording), and whether UniFi takes the name (the node list
        # then shows it as `name`). Nothing is retried by the integration.
        self.name_calls: list[tuple[int, str]] = []
        self.name_exc: BaseException | None = None
        self.name_applies = True
        self.closed = False
        # When the Network application started; the sysinfo uptime follows
        # the (frozen) clock. None means sysinfo has no uptime.
        self.started_at: datetime | None = dt_util.utcnow() - timedelta(days=30)

    async def async_login(self) -> None:
        self.calls.append("login")
        if self.login_exc:
            raise self.login_exc

    async def async_get_controller_info(self) -> UnifiControllerInfo:
        self.calls.append("info")
        if self.info_exc:
            raise self.info_exc
        uptime = (
            int((dt_util.utcnow() - self.started_at).total_seconds())
            if self.started_at is not None
            else None
        )
        return UnifiControllerInfo(
            self.controller_id, self.version, "default", uptime=uptime
        )

    async def async_list_thread_clients(self) -> list[UnifiThreadClient]:
        self.calls.append("list")
        if self.list_exc:
            raise self.list_exc
        return list(self.clients)

    def non_thread_client_ids(self) -> frozenset[str]:
        return frozenset(self.non_thread_ids)

    async def async_list_matter_nodes(self) -> list[MatterNode]:
        self.calls.append("nodes")
        if self.nodes_exc:
            raise self.nodes_exc
        return list(self.matter_nodes)

    async def async_list_thread_networks(self) -> list[ThreadNetwork]:
        self.calls.append("networks")
        if self.networks_exc:
            raise self.networks_exc
        return list(self.thread_networks)

    async def async_set_matter_node_name(self, node_id: int, name: str) -> None:
        self.calls.append("set_name")
        self.name_calls.append((node_id, name))
        if self.name_exc is not None:
            raise self.name_exc
        if self.name_applies:
            self.matter_nodes = [
                dataclasses.replace(n, name=name) if n.node_id == node_id else n
                for n in self.matter_nodes
            ]

    async def async_probe_write_support(self) -> bool:
        self.calls.append("probe")
        return self.nodes_exc is None

    async def async_add_matter_device(
        self,
        share_code: MatterShareCode,
        name: str,
        attempt: AddAttempt | None = None,
    ) -> AddResult:
        self.calls.append("add")
        self.add_codes.append(share_code.manual_code)
        self.add_names.append(name)
        self.add_expiries.append(share_code.expires_at)
        attempt = attempt if attempt is not None else AddAttempt()
        if self.on_add is not None:
            await self.on_add()
        if self.add_outcomes:
            scripted = self.add_outcomes.pop(0)
            if not isinstance(scripted, FakeAdd):
                scripted = _default_fake_add(scripted)
            attempt.post_sent = scripted.post_sent
            attempt.node_id = scripted.node_id
            attempt.last_status = scripted.last_status
            if isinstance(scripted.outcome, BaseException):
                raise scripted.outcome
            if scripted.outcome is not None:
                return scripted.outcome
        node_id = self.next_client_id
        self.next_client_id += 1
        attempt.post_sent = True
        attempt.node_id = node_id
        attempt.last_status = "COMMISSIONED"
        self.clients.append(
            UnifiThreadClient(
                str(node_id + self.active_id_offset),
                self.new_client_name or f"Node {node_id}",
                self.new_client_vendor,
                self.new_client_model,
                "COMMISSIONED",
                "online",
                None,
            )
        )
        return AddResult(
            success=True,
            thread_client_id=None
            if self.commission_without_client_id
            else str(node_id),
            message="commissioned",
            node_id=node_id,
            status=AddStatus.COMMISSIONED,
        )

    async def async_close(self) -> None:
        self.calls.append("close")
        self.closed = True


def _default_fake_add(outcome: AddResult | BaseException) -> FakeAdd:
    """Derive what the client would have known for a plain scripted outcome."""
    if isinstance(outcome, UnifiAddOutcomeUnknown):
        return FakeAdd(outcome, post_sent=True, node_id=outcome.node_id)
    if isinstance(outcome, UnifiCommissioningFailed):
        # Like the client: an HTTP 4xx answer means not processed.
        refused = (outcome.error_code or "").startswith("HTTP_")
        return FakeAdd(outcome, post_sent=not refused, node_id=outcome.node_id)
    if isinstance(outcome, AddResult):
        return FakeAdd(outcome, post_sent=True, node_id=outcome.node_id)
    return FakeAdd(outcome)


UNIFI_VENDOR = 5587
HA_VENDOR = 0xFFF1  # a test vendor id standing in for Home Assistant
OTHER_VENDOR = 0xFFF2
# Synthetic, distinctive values that tests search for to prove no leak.
FAKE_ROOT_KEY = "BFAKEROOTPUBLICKEYNOTREAL0000000000000000"
FAKE_FABRIC_ID = 0x5EED5EED5EED5EED
FAKE_FABRIC_NODE_ID = 0x0DDBA11C0FFEE001
FAKE_LABEL = "SyntheticUniFiLabelXYZ"


def fabric(
    vendor: Any = HA_VENDOR,
    label: Any = "",
    *,
    index: int = 1,
    keys: str = "numeric",
) -> dict[Any, Any]:
    """Build one synthetic FabricDescriptorStruct in the chosen key style."""
    fields: dict[int, Any] = {
        1: FAKE_ROOT_KEY,
        2: vendor,
        3: FAKE_FABRIC_ID,
        4: FAKE_FABRIC_NODE_ID,
        5: label,
        254: index,
    }
    if vendor is None:
        del fields[2]
    if keys == "int":
        return dict(fields)
    if keys == "numeric":
        return {str(k): v for k, v in fields.items()}
    names = {
        1: "rootPublicKey",
        2: "vendorId" if keys == "camel" else "VendorID",
        3: "fabricId",
        4: "nodeId",
        5: "label" if keys == "camel" else "Label",
        254: "fabricIndex",
    }
    return {names[k]: v for k, v in fields.items()}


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
    fabrics: tuple[int, int] | None = None,
    interfaces: Any = None,
    fabric_table: Any = None,
    thread_network: Any = None,
) -> SimpleNamespace:
    """Build an object shaped like matter_server MatterNode."""
    attributes: dict[str, Any] = {}
    if feature_map is not None:
        attributes["0/49/65532"] = feature_map
    attributes["0/47/65532"] = 2 if battery else 1
    if fabrics is not None:
        attributes["0/62/2"], attributes["0/62/3"] = fabrics
    if interfaces is not None:
        # GeneralDiagnostics NetworkInterfaces, synthetic addresses only.
        attributes["0/51/0"] = interfaces
    if fabric_table is not None:
        # OperationalCredentials Fabrics, synthetic ids, keys and labels only.
        attributes["0/62/1"] = fabric_table
    if thread_network is not None:
        # Thread Network Diagnostics NetworkName, a synthetic name.
        attributes["0/53/2"] = thread_network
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
    # (node_id, timeout) per call; timeout is None when it was not passed.
    open_calls: list[tuple[int, int | None]] = field(default_factory=list)
    # The exact positional and keyword arguments of every call.
    open_call_args: list[tuple[tuple[Any, ...], dict[str, Any]]] = field(
        default_factory=list
    )
    revoke_calls: list[int] = field(default_factory=list)
    open_exc: BaseException | None = None
    open_result: Any = None
    get_nodes_exc: Exception | None = None
    open_wait: asyncio.Event | None = None
    revoke_wait: asyncio.Event | None = None

    def get_nodes(self) -> list[SimpleNamespace]:
        if self.get_nodes_exc:
            raise self.get_nodes_exc
        return list(self.nodes)

    async def open_commissioning_window(self, *args: Any, **kwargs: Any) -> Any:
        self.open_call_args.append((args, dict(kwargs)))
        self.open_calls.append((args[0], kwargs.get("timeout")))
        if self.open_wait is not None:
            await self.open_wait.wait()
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
        if self.revoke_wait is not None:
            await self.revoke_wait.wait()


@dataclass
class FakeFabricData:
    """Shaped like matter_server MatterFabricData. Synthetic values only."""

    fabric_id: int
    vendor_id: Any
    fabric_index: int
    fabric_label: str | None = None
    vendor_name: str | None = None


def fabric_data(
    vendor_id: Any = HA_VENDOR,
    vendor_name: str | None = None,
    label: str | None = None,
    *,
    index: int = 1,
    shape: str = "dataclass",
) -> Any:
    """Build one get_matter_fabrics entry as a dataclass or a dict."""
    entry = FakeFabricData(FAKE_FABRIC_ID, vendor_id, index, label, vendor_name)
    if shape == "dataclass":
        return entry
    if shape == "snake":
        return {
            "fabric_id": entry.fabric_id,
            "vendor_id": vendor_id,
            "fabric_index": index,
            "fabric_label": label,
            "vendor_name": vendor_name,
        }
    return {
        "fabricId": entry.fabric_id,
        "vendorId": vendor_id,
        "fabricIndex": index,
        "label": label,
        "vendorName": vendor_name,
    }


@dataclass
class FabricMatterClient(FakeMatterClient):
    """A FakeMatterClient that also has get_matter_fabrics.

    `fabric_tables` maps a node id to a list of entries, an exception to
    raise, or anything else to return as is. Unlisted nodes return Home
    Assistant's fabric only. `fabric_wait` makes every call hang.
    """

    fabric_tables: dict[int, Any] = field(default_factory=dict)
    # What an unlisted node returns; None reads as an unknown table.
    default_table: Any = field(default_factory=lambda: [fabric_data()])
    fabric_calls: list[int] = field(default_factory=list)
    fabric_wait: asyncio.Event | None = None
    in_flight: int = 0
    max_in_flight: int = 0
    # How often a call yields to the loop (concurrency tests need some).
    yields: int = 5

    async def get_matter_fabrics(self, node_id: int) -> Any:
        self.fabric_calls.append(node_id)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            for _ in range(self.yields):
                await asyncio.sleep(0)
            if self.fabric_wait is not None:
                await self.fabric_wait.wait()
            table = self.fabric_tables.get(node_id, self.default_table)
            if isinstance(table, BaseException):
                raise table
            return table
        finally:
            self.in_flight -= 1


# ---------------------------------------------------------------- aiohttp fakes


class FakeContent:
    """Streams a body in chunks like aiohttp's StreamReader.iter_chunked."""

    def __init__(self, body: Any, raw: bytes | None) -> None:
        self._body = body
        self._raw = raw

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        if isinstance(self._body, Exception):
            raise self._body
        data = (
            self._raw
            if self._raw is not None
            else (b"" if self._body is None else json.dumps(self._body).encode())
        )
        for i in range(0, len(data), size):
            yield data[i : i + size]


class FakeResponse:
    """Minimal aiohttp response stand-in.

    `raw` supplies exact body bytes (hostile or malformed bodies); otherwise the
    body object is serialised as JSON.
    """

    def __init__(
        self,
        status: int = 200,
        body: Any = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        raw: bytes | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._raw = raw
        self.headers = CIMultiDict(headers or {})
        self.cookies: SimpleCookie = SimpleCookie()
        for key, value in (cookies or {}).items():
            self.cookies[key] = value

    async def json(self, content_type: str | None = None) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    @property
    def content(self) -> FakeContent:
        return FakeContent(self._body, self._raw)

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


class Hang:
    """A response that never arrives (the request stays in flight)."""

    async def __aenter__(self) -> None:
        await asyncio.Event().wait()

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeSession:
    """Replays queued responses and records every request."""

    def __init__(
        self, responses: Iterable[FakeResponse | BaseException | Hang] = ()
    ) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.closed = False
        self.detached = False

    def queue(self, *responses: FakeResponse | BaseException | Hang) -> None:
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


def flat_schema(data_schema: Any) -> dict[Any, Any]:
    """Return the Settings form fields as one dict, sections flattened (#130)."""
    out: dict[Any, Any] = {}
    for key, value in data_schema.schema.items():
        inner = getattr(value, "schema", None)
        if hasattr(value, "options") and inner is not None:
            out.update(inner.schema)
        else:
            out[key] = value
    return out


async def configure_confirming(hass: Any, flow_id: str, values: dict[str, Any]) -> Any:
    """Submit the Settings form and accept the risky-setting confirmation (#131)."""
    result = await hass.config_entries.options.async_configure(flow_id, values)
    if result.get("step_id") == "confirm_risky":
        result = await hass.config_entries.options.async_configure(
            flow_id, {"confirm_risky": True}
        )
    return result
