"""Malformed console responses stay inside the UniFi error contract (issue 51).

All inputs are synthetic. Hostile values: non ASCII digits, deep nesting, an
oversize body, too many records. Every one must raise a UnifiError subclass on
reads, never a raw ValueError or RecursionError, and an accepted add must end in
an outcome that keeps the device blocked.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.unifi_matter_sync.matter_source import (
    _INTERFACE_TYPE_OTHER,
    _interface_type,
    _vendor_id,
)
from custom_components.unifi_matter_sync.unifi import client as client_mod
from custom_components.unifi_matter_sync.unifi.api import (
    AddStatus,
    MatterShareCode,
    UnifiAddOutcomeUnknown,
    UnifiConnectionError,
    UnifiError,
    UnifiWriteUnsupported,
)
from custom_components.unifi_matter_sync.unifi.client import (
    MAX_LIST_RECORDS,
    MAX_RESPONSE_BYTES,
    UnifiClient,
    parse_thread_network,
)

from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_MANUAL_CODE,
    FAKE_PASSWORD,
    FAKE_QR_CODE,
    FakeResponse,
    FakeSession,
    load_fixture,
)

DEEP = b"[" * 200_000 + b"]" * 200_000
BIG = b'{"data": [' + b"0," * (MAX_RESPONSE_BYTES // 2 + 10) + b"0]}"
# Digit characters that str.isdigit() accepts but are not ASCII.
NON_ASCII_DIGITS = ["²", "٣٣", "１５", "①", "1²"]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


def make(session: FakeSession, clock: Clock | None = None) -> UnifiClient:
    clock = clock or Clock()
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


def login_ok() -> FakeResponse:
    return FakeResponse(200, headers={"x-csrf-token": "csrf-1"})


def posts(session: FakeSession) -> list[dict[str, Any]]:
    return [
        r
        for r in session.requests
        if r["method"] == "POST" and r["url"].endswith("/matter/nodes")
    ]


def share(seconds: int = 180) -> MatterShareCode:
    return MatterShareCode(
        manual_code=FAKE_MANUAL_CODE,
        qr_code=FAKE_QR_CODE,
        setup_pin_code=None,
        discriminator=None,
        vendor_id=None,
        product_id=None,
        expires_at=datetime.now(UTC) + timedelta(seconds=seconds),
    )


def hostile_responses() -> dict[str, FakeResponse]:
    return {
        "deep": FakeResponse(200, raw=DEEP),
        "oversize": FakeResponse(200, raw=BIG),
        "content_length": FakeResponse(
            200, raw=b"[]", headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)}
        ),
        "garbage": FakeResponse(200, raw=b"\xff\xfe not json"),
    }


# ----------------------------------------------------------- digit parsing


@pytest.mark.parametrize("value", NON_ASCII_DIGITS)
def test_non_ascii_channel_is_none_not_an_exception(value: str) -> None:
    network = parse_thread_network({"name": "t", "channel": value})
    assert network is not None
    assert network.channel is None


def test_ascii_channel_still_parses() -> None:
    network = parse_thread_network({"name": "t", "channel": " 15 "})
    assert network is not None and network.channel == 15


@pytest.mark.parametrize("value", NON_ASCII_DIGITS)
def test_matter_source_interface_type_rejects_non_ascii_digits(value: str) -> None:
    assert _interface_type(value) == _INTERFACE_TYPE_OTHER
    assert _vendor_id(value) is None


# ------------------------------------------------------------------ reads


@pytest.mark.parametrize("kind", list(hostile_responses()))
@pytest.mark.parametrize(
    "method", ["async_list_thread_clients", "async_list_thread_networks"]
)
async def test_hostile_body_raises_unifi_error_on_reads(kind: str, method: str) -> None:
    session = FakeSession([login_ok(), hostile_responses()[kind]] * 1)
    client = make(session)
    with pytest.raises(UnifiConnectionError):
        await getattr(client, method)()


@pytest.mark.parametrize("kind", list(hostile_responses()))
async def test_hostile_body_on_matter_nodes_is_a_unifi_error(kind: str) -> None:
    session = FakeSession([login_ok(), hostile_responses()[kind]])
    with pytest.raises(UnifiError):
        await make(session).async_list_matter_nodes()


async def test_body_just_under_the_cap_is_accepted() -> None:
    pad = b" " * (MAX_RESPONSE_BYTES - 2)
    session = FakeSession([login_ok(), FakeResponse(200, raw=b"[]" + pad)])
    assert await make(session).async_list_thread_clients() == []


async def test_too_many_records_is_an_unexpected_payload() -> None:
    records = [{"type": "OTHER"}] * (MAX_LIST_RECORDS + 1)
    session = FakeSession(
        [login_ok(), FakeResponse(200, records), FakeResponse(200, records)]
    )
    client = make(session)
    with pytest.raises(UnifiConnectionError):
        await client.async_list_thread_clients()
    with pytest.raises(UnifiConnectionError):
        await client.async_list_thread_networks()


async def test_matter_node_list_over_the_cap_is_unsupported() -> None:
    records = [load_fixture("unifi_matter_node_queued.json")] * (MAX_LIST_RECORDS + 1)
    session = FakeSession([login_ok(), FakeResponse(200, records)])
    with pytest.raises(UnifiWriteUnsupported):
        await make(session).async_list_matter_nodes()


@pytest.mark.parametrize("exc", [ValueError, OverflowError, RecursionError, TypeError])
async def test_parser_exceptions_are_mapped_at_the_client_boundary(
    exc: type[Exception],
) -> None:
    record = {"type": "MATTER_THREAD", "id": "c1"}
    session = FakeSession([login_ok(), FakeResponse(200, [record])])
    with (
        patch.object(client_mod, "parse_thread_client", side_effect=exc("x")),
        pytest.raises(UnifiConnectionError),
    ):
        await make(session).async_list_thread_clients()
    session = FakeSession([login_ok(), FakeResponse(200, [{"name": "n"}])])
    with (
        patch.object(client_mod, "parse_thread_network", side_effect=exc("x")),
        pytest.raises(UnifiConnectionError),
    ):
        await make(session).async_list_thread_networks()
    session = FakeSession([login_ok(), FakeResponse(200, [{"node_id": 1}])])
    with (
        patch.object(client_mod, "parse_matter_node", side_effect=exc("x")),
        pytest.raises(UnifiWriteUnsupported),
    ):
        await make(session).async_list_matter_nodes()


# ------------------------------------------------------------------- add


def history(*extra: dict[str, Any]) -> FakeResponse:
    return FakeResponse(200, [*load_fixture("unifi_matter_nodes.json"), *extra])


def queued(status: str) -> dict[str, Any]:
    record = load_fixture("unifi_matter_node_queued.json")
    record["status"] = status
    # Our add: UniFi masks the code that was sent (issue 57).
    record["setup_code"] = "*******" + FAKE_MANUAL_CODE[-4:]
    return record


@pytest.mark.parametrize("kind", ["deep", "oversize"])
async def test_accepted_post_with_hostile_body_waits_and_latches(kind: str) -> None:
    session = FakeSession(
        [
            login_ok(),
            history(),
            hostile_responses()[kind],
            history(queued("COMMISSIONED")),
        ]
    )
    result = await make(session).async_add_matter_device(share(), "n")
    assert result.status is AddStatus.COMMISSIONED
    assert result.latch_reason == "unexpected_response"
    assert len(posts(session)) == 1


async def test_hostile_poll_after_accepted_post_keeps_the_device_blocked() -> None:
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, queued("QUEUED")),
            FakeResponse(200, [queued("QUEUED")] * (MAX_LIST_RECORDS + 1)),
        ]
    )
    with pytest.raises(UnifiAddOutcomeUnknown) as err:
        await make(session).async_add_matter_device(share(), "n")
    assert err.value.post_sent is True


async def test_deep_poll_body_after_accepted_post_ends_in_timeout() -> None:
    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, queued("QUEUED")),
            *[FakeResponse(200, raw=DEEP) for _ in range(60)],
        ]
    )
    result = await make(session).async_add_matter_device(share(seconds=0), "n")
    assert result.status is AddStatus.TIMEOUT
    assert result.node_id is not None


async def test_post_count_is_one_for_hostile_body() -> None:
    session = FakeSession(
        [login_ok(), history(), FakeResponse(200, raw=DEEP), history(queued("FAILED"))]
    )
    with pytest.raises(UnifiError):
        await make(session).async_add_matter_device(share(), "n")
    assert len(posts(session)) == 1
