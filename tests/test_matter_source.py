"""matter_source: fail closed, node mapping, heuristics. Fakes only."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import DOMAIN, ISSUE_MATTER_UNAVAILABLE

from .conftest import add_ha_nodes
from .fakes import FAKE_MANUAL_CODE, FakeMatterClient, make_matter_node


async def test_no_matter_entry_fails_closed(hass: HomeAssistant) -> None:
    with pytest.raises(HomeAssistantError) as err:
        matter_source.get_matter_client(hass)
    assert err.value.translation_key == "matter_unavailable"
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_MATTER_UNAVAILABLE)


@pytest.mark.parametrize(
    "runtime_data",
    [
        SimpleNamespace(),
        SimpleNamespace(adapter=SimpleNamespace()),
        SimpleNamespace(adapter=SimpleNamespace(matter_client=None)),
        SimpleNamespace(adapter=SimpleNamespace(matter_client=object())),
    ],
)
async def test_missing_runtime_pieces_fail_closed(
    hass: HomeAssistant, matter_entry: MockConfigEntry, runtime_data: object
) -> None:
    matter_entry.runtime_data = runtime_data
    with pytest.raises(HomeAssistantError):
        matter_source.get_matter_client(hass)


async def test_nodes_mapping_and_heuristics(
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
                "name": "Smoke",
                "vendor": "HEIMAN",
                "model": "Smoke Sensor",
            },
            {"node_id": 3, "vendor": "V", "model": "Wifi", "feature_map": 1},
            {"node_id": 4, "vendor": "V", "model": "Unknown", "feature_map": None},
            {"node_id": 5, "vendor": "V", "model": "Bat", "battery": True},
        ],
    )
    # A node without an HA device and a test node.
    fake_matter_client.nodes.append(
        make_matter_node(0xFFFFFFFE00000001, vendor="T", model="Test", label="Lbl")
    )
    fake_matter_client.nodes.append(SimpleNamespace(node_id="bad"))
    icd = make_matter_node(6, vendor="V", model="Icd")
    icd.node_data.attributes["0/70/0"] = 1
    icd.node_data.attributes["bogus"] = 1
    icd.node_data.attributes["0/x/1"] = 1
    fake_matter_client.nodes.append(icd)
    nodes = {n.node_id: n for n in await matter_source.async_get_nodes(hass)}
    assert nodes[1].name == "A" and nodes[1].ha_device_id
    assert nodes[1].is_thread and not nodes[1].is_sleepy
    assert nodes[2].is_sleepy
    assert not nodes[3].is_thread
    assert nodes[4].is_thread
    assert nodes[5].is_sleepy
    assert nodes[6].is_sleepy and nodes[6].ha_device_id is None
    test_node = nodes[0xFFFFFFFE00000001]
    assert test_node.is_test_node and test_node.name == "Lbl"
    assert "bad" not in nodes


def test_model_is_sleepy() -> None:
    assert matter_source.model_is_sleepy(
        "IKEA of Sweden", "BILRESA remote", ["BILRESA"]
    )
    assert matter_source.model_is_sleepy("HEIMAN", "Smoke Sensor", ["HEIMAN Smoke"])
    assert not matter_source.model_is_sleepy("HEIMAN", "Plug", ["HEIMAN Smoke"])
    assert not matter_source.model_is_sleepy("X", "Y", ["", "  "])


async def test_open_window_maps_share_code(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    code = await matter_source.async_open_commissioning_window(hass, 1)
    # Always the default arguments: no timeout is ever passed.
    assert fake_matter_client.open_call_args == [((1,), {})]
    assert code.manual_code == FAKE_MANUAL_CODE
    assert code.discriminator is None
    assert FAKE_MANUAL_CODE not in repr(code)


async def test_revoke_paths(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    assert await matter_source.async_revoke_commissioning(hass, 1) is True
    assert "revoked" in caplog.text

    class NoRevoke:
        def get_nodes(self) -> list[object]:
            return []

    matter_entry.runtime_data = SimpleNamespace(
        adapter=SimpleNamespace(matter_client=NoRevoke())
    )
    assert await matter_source.async_revoke_commissioning(hass, 1) is False
    assert "revoke unsupported" in caplog.text

    sent: list[tuple[object, ...]] = []

    class SendOnly(NoRevoke):
        async def send_device_command(self, *args: object, **kwargs: object) -> None:
            sent.append(args)

    matter_entry.runtime_data = SimpleNamespace(
        adapter=SimpleNamespace(matter_client=SendOnly())
    )
    with patch.object(matter_source, "_build_revoke_command", return_value="cmd"):
        assert await matter_source.async_revoke_commissioning(hass, 7) is True
    assert sent == [(7, 0, "cmd")]

    class Broken(NoRevoke):
        async def revoke_commissioning(self, node_id: int) -> None:
            raise RuntimeError("x")

    matter_entry.runtime_data = SimpleNamespace(
        adapter=SimpleNamespace(matter_client=Broken())
    )
    assert await matter_source.async_revoke_commissioning(hass, 1) is False


def test_build_revoke_command_without_chip() -> None:
    # The real chip package may be installed (contract tests); hide it.
    with patch.dict(sys.modules, {"chip": None, "chip.clusters": None}):
        assert matter_source._build_revoke_command() is None


async def test_node_id_for_device_unknown(hass: HomeAssistant) -> None:
    with pytest.raises(HomeAssistantError):
        matter_source.node_id_for_device(hass, "missing")


async def test_hanging_revoke_times_out(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # F7: a revoke that never answers is cut off. Issue 59: it is reported as
    # a failure with its class name, not as unsupported.
    caplog.set_level("INFO")
    fake_matter_client.revoke_wait = asyncio.Event()  # never set
    with patch.object(matter_source, "REVOKE_TIMEOUT", 0.05):
        assert await matter_source.async_revoke_commissioning(hass, 1) is False
    assert fake_matter_client.revoke_calls == [1]
    assert "revoke failed: TimeoutError" in caplog.text
    assert "revoke unsupported" not in caplog.text
    assert "revoked" not in caplog.text


async def test_fabric_and_thread_confirmation_attributes(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {"node_id": 1, "name": "a", "feature_map": 2, "fabrics": (5, 5)},
            {"node_id": 2, "name": "b", "feature_map": None},
            {"node_id": 3, "name": "c", "feature_map": 1},
        ],
    )
    nodes = {n.node_id: n for n in await matter_source.async_get_nodes(hass)}
    assert nodes[1].thread_confirmed and nodes[1].fabrics_full
    # Unknown transport: still Thread for the report, never confirmed.
    assert nodes[2].is_thread and not nodes[2].thread_confirmed
    assert not nodes[2].fabrics_full
    assert not nodes[3].is_thread and not nodes[3].thread_confirmed


async def test_incomplete_window_payload_is_revoked(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.open_result = SimpleNamespace(
        setup_manual_code=FAKE_MANUAL_CODE, setup_qr_code=None
    )
    with pytest.raises(HomeAssistantError):
        await matter_source.async_open_commissioning_window(hass, 1)
    assert fake_matter_client.revoke_calls == [1]


class _StatusError(Exception):
    def __init__(self, text: str, **attrs: object) -> None:
        super().__init__(text)
        for key, value in attrs.items():
            setattr(self, key, value)


@pytest.mark.parametrize(
    ("err", "expected"),
    [
        (_StatusError("x", cluster_status=2), "busy"),
        (_StatusError("x", clusterStatus=3), "pake"),
        (_StatusError("x", cluster_status=4), "not_open"),
        (_StatusError("x", cluster_status=True), None),
        (_StatusError("x", cluster_status=9), None),
        (_StatusError("Command failed: Busy"), "busy"),
        (_StatusError("PAKEParameterError"), "pake"),
        (_StatusError("WindowNotOpen"), "not_open"),
        (_StatusError("something else"), None),
    ],
)
def test_window_status_is_recognised(err: Exception, expected: str | None) -> None:
    assert matter_source.window_status(err) == expected


def test_window_status_survives_a_hostile_str() -> None:
    class Hostile(Exception):
        def __str__(self) -> str:
            raise RuntimeError

    assert matter_source.window_status(Hostile()) is None


@pytest.mark.parametrize(
    ("status", "key"),
    [
        ("busy", "commissioning_window_busy"),
        ("pake", "commissioning_window_pake"),
        ("not_open", "commissioning_window_not_open"),
        ("other", "commissioning_window_open_failed"),
        (None, "commissioning_window_open_failed"),
    ],
)
def test_window_errors_have_distinct_messages(status: str | None, key: str) -> None:
    err = matter_source.CommissioningWindowError("Boom", None, status)
    assert err.translation_key == key
    assert (err.hint != "") == (key != "commissioning_window_open_failed")
