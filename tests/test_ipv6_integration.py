"""IPv6 matching through matter_source, the services, notification and
diagnostics, plus the commissioning window error and call arguments.

Fakes and synthetic data only. Addresses use fd00:db8::/32 style ULAs.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
import ipaddress
import json
import logging
from pathlib import Path
from typing import Any

from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    NOTIFICATION_ID,
    SHARE_TIMEOUT_DEFAULT,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.matching import MISSING_UNCONFIRMED_MESSAGE
from custom_components.unifi_matter_sync.models import (
    HaMatterNode,
    MatchResult,
    MatchState,
    MatchStrength,
)
from custom_components.unifi_matter_sync.sync import _WINDOW_FAILED_MESSAGE
from custom_components.unifi_matter_sync.unifi.api import UnifiThreadClient

from .conftest import add_ha_nodes
from .fakes import FakeMatterClient, FakeUnifiClient

# These are addresses of the fixture clients 1000001 and 1000002.
CLIENT_1_STABLE = "fd00:db8::1:3"
CLIENT_2_STABLE = "fd00:db8::2:4"
NODE_ONLY = "fd00:db8:c:3:aaaa:bbbb:cccc:dddd"
SYNTHETIC_RLOC = "fd00:db8:a:1:0:ff:fe00:2400"


def _packed(text: str) -> bytes:
    return ipaddress.IPv6Address(text).packed


def _attrs(fake: FakeMatterClient, node_id: int) -> dict[str, Any]:
    node = next(n for n in fake.nodes if n.node_id == node_id)
    attributes: dict[str, Any] = node.node_data.attributes
    return attributes


def _give_trio_addresses(fake: FakeMatterClient) -> None:
    """Nodes 1 and 2 report the addresses UniFi lists; node 3 its own."""
    _attrs(fake, 1)["0/51/0"] = [
        {"0": "synthetic0", "6": [_packed(CLIENT_1_STABLE).hex()], "7": 4}
    ]
    _attrs(fake, 2)["0/51/0"] = [
        {
            "IPv6Addresses": [
                base64.b64encode(_packed(CLIENT_2_STABLE)).decode(),
                base64.b64encode(_packed(SYNTHETIC_RLOC)).decode(),
            ],
            "Type": 4,
        }
    ]
    _attrs(fake, 3)["0/51/0"] = [{6: [list(_packed(NODE_ONLY))], 7: 4}]


async def _report(hass: HomeAssistant) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert response is not None
    return dict(response)


def _all_address_forms() -> list[str]:
    forms = []
    for text in (CLIENT_1_STABLE, CLIENT_2_STABLE, NODE_ONLY, SYNTHETIC_RLOC):
        address = ipaddress.IPv6Address(text)
        forms += [address.compressed, address.exploded, address.packed.hex()]
    return [*forms, "fd00:db8"]


async def test_matter_source_reads_network_interfaces(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {"node_id": 1, "name": "A", "vendor": "V", "model": "M"},
            {
                "node_id": 2,
                "name": "B",
                "vendor": "V",
                "model": "M",
                "feature_map": None,
            },
            {"node_id": 3, "name": "C", "vendor": "V", "model": "M"},
        ],
    )
    untyped = [{"6": [_packed(NODE_ONLY).hex(), _packed(SYNTHETIC_RLOC).hex()]}]
    _attrs(fake_matter_client, 1)["0/51/0"] = untyped
    _attrs(fake_matter_client, 2)["0/51/0"] = untyped
    _attrs(fake_matter_client, 3)["0/51/0"] = "garbage"
    nodes = {n.node_id: n for n in await matter_source.async_get_nodes(hass)}
    # Thread confirmed: an interface without a type counts. RLOC dropped.
    assert nodes[1].ipv6_addresses == (NODE_ONLY,)
    # Not Thread confirmed (feature map unknown): an untyped interface does not.
    assert nodes[2].ipv6_addresses == ()
    assert nodes[3].ipv6_addresses == ()


async def test_identical_trio_resolved_by_ipv6_end_to_end(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _give_trio_addresses(fake_matter_client)
    response = await _report(hass)
    report = setup_integration.runtime_data.coordinator.data
    by_id = {r.node.node_id: r for r in report.results}
    assert (by_id[1].strength, by_id[1].thread_client_id) == (
        MatchStrength.IPV6,
        "1000001",
    )
    assert (by_id[2].strength, by_id[2].thread_client_id) == (
        MatchStrength.IPV6,
        "1000002",
    )
    # Node 3 has own evidence that overlaps nothing: a confirmed, addable miss.
    assert by_id[3].state is MatchState.MISSING
    assert by_id[3].unconfirmed is False
    # IPv6 matches are never persisted; they are derived again every run.
    store = setup_integration.runtime_data.store
    assert "1" not in store.mappings
    assert "2" not in store.mappings

    assert response["ipv6_evidence"] == {
        "matter_nodes": 3,
        "matter_nodes_total": 10,
        "unifi_clients": 4,
        "unifi_clients_total": 5,
        "summary": ("IPv6 evidence for 3 of 10 Matter nodes and 4 of 5 UniFi clients"),
    }
    strengths = {d["name"]: d["strength"] for d in response["devices"]}
    assert strengths["Hall lamp"] == "ipv6"
    message = pn._async_get_or_create_notifications(hass)[NOTIFICATION_ID]["message"]
    assert "IPv6 evidence for 3 of 10 Matter nodes and 4 of 5 UniFi clients." in message
    assert "matched by IPv6 address (matched)" in message

    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert diag["report"]["ipv6_evidence"]["matter_nodes"] == 3

    texts = (message, json.dumps(response), json.dumps(diag, default=str), caplog.text)
    for text in texts:
        for form in _all_address_forms():
            assert form not in text, form

    # Second run: the same pairs are derived again from the evidence.
    await _report(hass)
    again = {
        r.node.node_id: r
        for r in setup_integration.runtime_data.coordinator.data.results
    }
    assert again[1].strength is MatchStrength.IPV6
    assert again[1].thread_client_id == "1000001"
    assert again[2].thread_client_id == "1000002"
    assert again[3].state is MatchState.MISSING


async def test_write_run_adds_the_remaining_identical_node(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    _give_trio_addresses(fake_matter_client)
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"dry_run": False, "confirm": True},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    assert [(r["name"], r["outcome"]) for r in response["results"]][0] == (
        "Reading lamp",
        "added",
    )
    assert fake_matter_client.open_call_args == [((3,), {})]
    assert response["ipv6_evidence"]["matter_nodes"] == 3


# ---------------------------------------------------------------- window


class SyntheticMatterError(Exception):
    """Shaped like a Matter server client error with an error code."""

    def __init__(self, message: str, error_code: object) -> None:
        super().__init__(message)
        self.error_code = error_code


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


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


@pytest.mark.parametrize(
    ("error_code", "expected_code"),
    [
        (5, "5"),
        ("UNKNOWN_ERROR", "UNKNOWN_ERROR"),
        ("bad code with params 1234", "OTHER"),
        (None, None),
    ],
)
async def test_window_failure_is_window_failed(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
    error_code: object,
    expected_code: str | None,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_matter_client.open_exc = SyntheticMatterError(
        "secret parameter text", error_code
    )
    response = await _apply(hass)
    result = response["results"][0]
    assert (result["name"], result["outcome"]) == ("Globe lamp", "window_failed")
    assert result["message"] == (
        "Home Assistant's Matter server could not open a commissioning window "
        "(SyntheticMatterError). Nothing was sent to UniFi."
    )
    assert result["error_code"] == expected_code
    assert response["aborted"] is True
    assert response["latched_reason"] is None
    store = api_entry.runtime_data.store
    assert store.pending_count == 0
    assert store.write_latch is None
    assert "add" not in fake_unifi.calls
    assert fake_matter_client.revoke_calls == []
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and r.name.endswith("matter_source")
    ]
    suffix = f" ({expected_code})" if expected_code else ""
    assert warnings == [
        f"Matter server could not open a commissioning window: SyntheticMatterError{suffix}"
    ]
    assert "secret parameter text" not in caplog.text
    assert "secret parameter text" not in json.dumps(response)


async def test_window_error_drops_message_and_cause(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.open_exc = SyntheticMatterError("secret parameter text", True)
    with pytest.raises(HomeAssistantError) as err:
        await matter_source.async_open_commissioning_window(hass, 1)
    assert isinstance(err.value, matter_source.CommissioningWindowError)
    assert err.value.error_code == "OTHER"
    assert err.value.__cause__ is None
    assert err.value.__suppress_context__ is True
    assert "secret parameter text" not in str(err.value)
    assert fake_matter_client.open_call_args == [((1,), {})]


async def test_cancel_during_window_open_still_propagates(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.open_exc = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await matter_source.async_open_commissioning_window(hass, 1)


def test_default_window_is_300() -> None:
    assert SHARE_TIMEOUT_DEFAULT == 300


async def test_write_run_window_uses_default_arguments_and_300_s(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    before = dt_util.utcnow()
    response = await _apply(hass)
    assert response["results"][0]["outcome"] == "added"
    # Never a timeout argument: the call that failed live is not made.
    assert fake_matter_client.open_call_args == [((6,), {})]
    assert fake_unifi.add_expiries[0] - before == timedelta(seconds=300)


# ---------------------------------------------------------- review findings


async def test_v1_unconfirmed_missing_is_never_added(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    # Nodes 1 and 2 pair by evidence; node 3 has no readable addresses.
    _give_trio_addresses(fake_matter_client)
    del _attrs(fake_matter_client, 3)["0/51/0"]
    response = await _apply(hass, max_devices=10)
    outcomes = {r["name"]: r for r in response["results"]}
    assert outcomes["Reading lamp"]["outcome"] == "missing_unconfirmed"
    assert outcomes["Reading lamp"]["message"] == MISSING_UNCONFIRMED_MESSAGE
    # Only the confirmed miss (Globe lamp) got a window.
    assert fake_matter_client.open_call_args == [((6,), {})]
    assert fake_unifi.add_names == ["Globe lamp"]
    assert response["missing_unconfirmed"] == 1
    row = next(d for d in response["devices"] if d["name"] == "Reading lamp")
    assert row["unconfirmed"] is True


async def test_v1_targeted_unconfirmed_missing_opens_no_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    _give_trio_addresses(fake_matter_client)
    del _attrs(fake_matter_client, 3)["0/51/0"]
    response = await _apply(hass, device_id=ha_nodes[3])
    assert [r["outcome"] for r in response["results"]] == ["missing_unconfirmed"]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


def test_messages_match_their_translation_strings() -> None:
    strings = json.loads(
        (
            Path(__file__).parents[1]
            / "custom_components"
            / "unifi_matter_sync"
            / "strings.json"
        ).read_text()
    )["exceptions"]
    assert strings["missing_unconfirmed"]["message"] == MISSING_UNCONFIRMED_MESSAGE
    assert (
        strings["commissioning_window_open_failed"]["message"] == _WINDOW_FAILED_MESSAGE
    )


def test_v6_repr_never_contains_an_address() -> None:
    node = HaMatterNode(
        node_id=1,
        name="Lamp",
        vendor="V",
        model="M",
        available=True,
        is_sleepy=False,
        is_bridge=False,
        is_thread=True,
        is_test_node=False,
        ha_device_id=None,
        ipv6_addresses=(NODE_ONLY,),
    )
    client = UnifiThreadClient(
        "1000001", "Lamp", "V", "M", None, None, None, ipv6_addresses=(NODE_ONLY,)
    )
    result = MatchResult(node, MatchState.MATCHED)
    for text in (repr(node), repr(client), repr(result), str(node)):
        assert "fd00" not in text
        assert "db8" not in text
