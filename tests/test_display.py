"""Untrusted names: Markdown safety in every user visible sink, MAC suppression."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import re
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.unifi_matter_sync.const import DOMAIN, OPT_NOTIFY_SERVICE
from custom_components.unifi_matter_sync.display import (
    UNNAMED_DEVICE,
    display_name,
    looks_like_hardware_address,
    plain_text,
    sanitise_label,
)
from custom_components.unifi_matter_sync.health import build_health_data
from custom_components.unifi_matter_sync.models import (
    HaMatterNode,
    MatchOutcome,
    MatchResult,
    MatchState,
    SyncReport,
)
from custom_components.unifi_matter_sync.notify import render_report
from custom_components.unifi_matter_sync.topology import (
    TopologyNode,
    build_forest,
    render_markdown_tree,
    render_mermaid,
)
from custom_components.unifi_matter_sync.unifi.api import UnifiThreadClient
from custom_components.unifi_matter_sync.unifi.client import parse_thread_client

from .conftest import add_ha_nodes
from .fakes import FakeMatterClient
from .test_events import _report, _set_options

HOSTILE = (
    "![x](https://attacker.example/p.png) [Fix UniFi](https://attacker.example/l) "
    "<img src=x onerror=alert(1)> `tick` <https://attacker.example> www.attacker.example"
)
MACS = [
    "02:00:5e:00:10:01",
    "02-00-5e-00-10-01",
    "0200.5e00.1001",
    "02005e001001",
    "02:00:5e:ff:fe:00:10:01",
    "02005efffe001001",
]


def _assert_inert(text: str) -> None:
    assert not re.search(r"\]\(", text)
    assert "![" not in text
    assert not re.search(r"<[A-Za-z/!]", text)
    assert "`" not in text
    assert "://" not in text
    assert "www." not in text.lower()
    assert "[" not in text
    assert "<" not in text


def _node(name: str, vendor: str = "V", model: str = "M") -> HaMatterNode:
    return HaMatterNode(
        node_id=7,
        name=name,
        vendor=vendor,
        model=model,
        available=True,
        is_sleepy=False,
        is_bridge=False,
        is_thread=True,
        is_test_node=False,
        ha_device_id="dev",
    )


def _unifi_client(name: str, **extra: Any) -> UnifiThreadClient:
    client = parse_thread_client(
        {"type": "MATTER_THREAD", "id": "c1", "display_name": name, **extra}
    )
    assert client is not None
    return client


def test_display_name_neutralises_markup() -> None:
    out = display_name(HOSTILE)
    _assert_inert(out)
    assert len(out) <= 64
    _assert_inert(display_name("a" * 5 + HOSTILE))


@pytest.mark.parametrize("ch", [*"[]()!<>`|*_\\", "\x00", "\x1b", "‮"])
def test_display_name_strips_each_character(ch: str) -> None:
    assert ch not in display_name(f"a{ch}b")


def test_display_name_length_and_empty() -> None:
    assert len(display_name("x" * 500)) <= 64
    assert display_name("   ") == "unnamed"
    assert display_name("a\nb\tc") == "a b c"


def test_www_not_autolinked() -> None:
    assert "www." not in sanitise_label("www.example.org").lower()


def test_plain_text_keeps_reasons_readable() -> None:
    assert plain_text("present; offline (x)") == "present; offline (x)"
    _assert_inert(plain_text(HOSTILE))
    assert len(plain_text("y" * 900, limit=50)) <= 50


@pytest.mark.parametrize("mac", MACS)
def test_mac_and_eui64_detected(mac: str) -> None:
    assert looks_like_hardware_address(mac)
    assert sanitise_label(mac) == UNNAMED_DEVICE
    assert display_name(mac) == UNNAMED_DEVICE


@pytest.mark.parametrize("name", ["Kitchen lamp", "abcdef", "0123456789a", "Lamp 1"])
def test_normal_names_not_mac(name: str) -> None:
    assert not looks_like_hardware_address(name)


def _report_with(**kwargs: Any) -> SyncReport:
    return SyncReport(
        created_at=datetime(2026, 1, 1, tzinfo=UTC), controller_version="x", **kwargs
    )


def test_report_has_no_markdown_injection() -> None:
    report = _report_with(
        results=(
            MatchResult(
                node=_node(HOSTILE, vendor=HOSTILE, model=HOSTILE),
                state=MatchState.MISSING,
                message=HOSTILE,
            ),
        ),
        only_in_unifi=(_unifi_client(HOSTILE),),
        warnings=(HOSTILE,),
        apply_lines=(f"{display_name(HOSTILE)}: failed",),
    )
    text = render_report(report)
    # The only remaining "://" or "www." could come from free text reasons.
    for line in text.splitlines():
        assert not re.search(r"\]\(", line)
        assert "![" not in line
        assert not re.search(r"<[A-Za-z/!]", line)
        assert "`" not in line
    _assert_inert(render_report(_report_with(blocked_reason=HOSTILE)))


def test_report_names_cells_fully_inert() -> None:
    report = _report_with(
        results=(MatchResult(node=_node(HOSTILE), state=MatchState.MISSING),),
        only_in_unifi=(_unifi_client(HOSTILE),),
    )
    _assert_inert(render_report(report))


def test_report_hides_mac_names() -> None:
    report = _report_with(
        results=(MatchResult(node=_node(MACS[0]), state=MatchState.MISSING),),
        only_in_unifi=(_unifi_client(MACS[3]),),
    )
    text = render_report(report)
    assert UNNAMED_DEVICE in text
    for mac in (MACS[0], MACS[3], "02005e"):
        assert mac not in text


@pytest.mark.parametrize("mac", MACS)
def test_topology_hides_mac_names(mac: str) -> None:
    forest = build_forest((TopologyNode("a", mac), TopologyNode("b", HOSTILE)), ())
    for text in (render_mermaid(forest), render_markdown_tree(forest)):
        assert "02005e" not in text.replace(" ", "").lower()
        assert UNNAMED_DEVICE in text


@pytest.mark.parametrize("mac", MACS)
def test_parent_sensor_value_hides_mac(mac: str) -> None:
    outcome = MatchOutcome(
        results=(
            MatchResult(
                node=_node("Lamp"), state=MatchState.MATCHED, thread_client_id="c1"
            ),
        ),
        only_in_unifi=(),
    )
    data = build_health_data(outcome, [_unifi_client("Lamp", uplink_name=mac)], None)
    assert data.devices["7"].parent_name == UNNAMED_DEVICE
    hostile = build_health_data(
        outcome, [_unifi_client("Lamp", uplink_name=HOSTILE)], None
    )
    _assert_inert(hostile.devices["7"].parent_name or "")


async def test_repairs_notify_sensor_use_safe_names(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {"node_id": 90, "name": HOSTILE, "vendor": "E", "model": HOSTILE},
            {"node_id": 91, "name": MACS[0], "vendor": "E", "model": MACS[4]},
        ],
    )
    freezer.tick(timedelta(hours=1))
    _set_options(
        hass, setup_integration, **{OPT_NOTIFY_SERVICE: "notify.mobile_app_phone"}
    )
    await hass.async_block_till_done()
    await _report(hass, setup_integration)

    message = str(calls[0].data["message"])
    _assert_inert(message)
    assert "02005e" not in message.replace(":", "")
    assert UNNAMED_DEVICE in message

    issues = [
        i
        for (d, _), i in ir.async_get(hass).issues.items()
        if d == DOMAIN and i.translation_placeholders
    ]
    assert len(issues) >= 2
    for issue in issues:
        for value in (issue.translation_placeholders or {}).values():
            _assert_inert(value)
            assert "02005e" not in value.replace(":", "")

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{setup_integration.entry_id}_missing_in_unifi"
    )
    assert entity_id
    state = hass.states.get(entity_id)
    assert state is not None
    for value in state.attributes["missing_devices"]:
        _assert_inert(value)
        assert "02005e" not in value.replace(":", "")
