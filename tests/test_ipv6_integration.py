"""IPv6 matching through matter_source, the services, notification and
diagnostics, plus the commissioning window error and call arguments.

Fakes and synthetic data only. Addresses use fd00:db8::/32 style ULAs.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
from typing import Any

from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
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
from custom_components.unifi_matter_sync.models import MatchState, MatchStrength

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
    assert by_id[3].state is MatchState.MISSING
    # Learned exactly like name matches.
    store = setup_integration.runtime_data.store
    assert store.mappings["1"] == "1000001"
    assert store.mappings["2"] == "1000002"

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
    assert "| matched | via ipv6 |" in message

    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert diag["report"]["ipv6_evidence"]["matter_nodes"] == 3

    texts = (message, json.dumps(response), json.dumps(diag, default=str), caplog.text)
    for text in texts:
        for form in _all_address_forms():
            assert form not in text, form

    # Second run: the learned mappings give the same pairs.
    await _report(hass)
    again = {
        r.node.node_id: r
        for r in setup_integration.runtime_data.coordinator.data.results
    }
    assert again[1].strength is MatchStrength.STORED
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
        await matter_source.async_open_commissioning_window(hass, 1, 200)
    assert isinstance(err.value, matter_source.CommissioningWindowError)
    assert err.value.error_code == "OTHER"
    assert err.value.__cause__ is None
    assert err.value.__suppress_context__ is True
    assert "secret parameter text" not in str(err.value)
    assert fake_matter_client.open_call_args == [((1,), {"timeout": 200})]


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


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({}, ((6,), {})),
        ({"timeout": 300}, ((6,), {})),
        ({"timeout": 200}, ((6,), {"timeout": 200})),
        ({"timeout": 10}, ((6,), {"timeout": 180})),
    ],
)
async def test_write_run_window_call_arguments(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    data: dict[str, Any],
    expected: tuple[tuple[Any, ...], dict[str, Any]],
) -> None:
    response = await _apply(hass, **data)
    assert response["results"][0]["outcome"] == "added"
    assert fake_matter_client.open_call_args == [expected]
