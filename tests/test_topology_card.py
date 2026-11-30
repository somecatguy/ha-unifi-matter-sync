"""#76: the Thread topology Lovelace card (registration, safety, JS logic)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.card import (
    CARD_PATH,
    CARD_URL,
    DATA_CARD_URL,
    async_register_card,
)
from custom_components.unifi_matter_sync.topology import (
    BorderRouter,
    TopologyNode,
    build_forest,
    render_nodes,
)

from .fakes import FakeUnifiClient

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / "unifi_matter_sync"
NODE_TEST = Path(__file__).parent / "js" / "topology_card.test.mjs"
VERSION = json.loads((COMPONENT / "manifest.json").read_text())["version"]
ADD_JS = "custom_components.unifi_matter_sync.card.add_extra_js_url"


@pytest.fixture
def fake_frontend(hass: HomeAssistant) -> Iterator[tuple[MagicMock, MagicMock]]:
    """Pretend the frontend and the HTTP server are loaded."""
    http = MagicMock()
    http.async_register_static_paths = AsyncMock()
    hass.http = http
    hass.config.components.add("frontend")
    with patch(ADD_JS) as add_js:
        yield http, add_js


async def test_card_is_registered_once(
    hass: HomeAssistant, fake_frontend: tuple[MagicMock, MagicMock]
) -> None:
    http, add_js = fake_frontend
    url = await async_register_card(hass)
    assert url == f"/unifi_matter_sync/topology-card.js?v={VERSION}"
    assert await async_register_card(hass) == url
    http.async_register_static_paths.assert_awaited_once_with(
        [StaticPathConfig(CARD_URL, str(CARD_PATH), True)]
    )
    add_js.assert_called_once_with(hass, url)
    assert CARD_PATH.is_file()


async def test_concurrent_registration_happens_once(
    hass: HomeAssistant, fake_frontend: tuple[MagicMock, MagicMock]
) -> None:
    http, add_js = fake_frontend
    first, second = await asyncio.gather(
        async_register_card(hass), async_register_card(hass)
    )
    assert first == second is not None
    assert http.async_register_static_paths.await_count == 1
    assert add_js.call_count == 1


async def test_card_skipped_without_frontend(hass: HomeAssistant) -> None:
    hass.http = None
    with patch(ADD_JS) as add_js:
        assert await async_register_card(hass) is None
    add_js.assert_not_called()
    assert DATA_CARD_URL not in hass.data


async def test_card_skipped_without_http(hass: HomeAssistant) -> None:
    hass.http = None
    hass.config.components.add("frontend")
    with patch(ADD_JS) as add_js:
        assert await async_register_card(hass) is None
    add_js.assert_not_called()


async def test_setup_and_reload_register_the_card_once(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_frontend: tuple[MagicMock, MagicMock],
) -> None:
    http, add_js = fake_frontend
    config_entry.add_to_hass(hass)
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        assert config_entry.state is ConfigEntryState.LOADED
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()
        assert config_entry.state is ConfigEntryState.LOADED
    assert http.async_register_static_paths.await_count == 1
    assert add_js.call_count == 1


async def test_card_file_is_served(hass: HomeAssistant, hass_client: object) -> None:
    # Real HTTP server: the static path answers with the card module.
    assert await async_setup_component(hass, "http", {})
    hass.config.components.add("frontend")
    with patch(ADD_JS):
        url = await async_register_card(hass)
    assert url is not None
    client = await hass_client()  # type: ignore[operator]
    resp = await client.get(url)
    assert resp.status == 200
    body = await resp.text()
    assert "customElements.define" in body
    assert "unifi-matter-sync-topology-card" in body


def test_manifest_loads_after_frontend_and_http() -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    assert manifest["after_dependencies"] == ["frontend", "http"]


# Static safety checks on the card source.

CARD_SOURCE = CARD_PATH.read_text(encoding="utf-8")
FORBIDDEN = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "document.write",
    "eval(",
    "new Function",
    "setTimeout(",
    "setInterval(",
    "fetch(",
    "XMLHttpRequest",
    "WebSocket",
    "EventSource",
    "sendBeacon",
    "import(",
    "unsafeHTML",
    "srcdoc",
    "javascript:",
    "<",
)


@pytest.mark.parametrize("token", FORBIDDEN)
def test_card_source_avoids_unsafe_apis(token: str) -> None:
    # The only angle brackets allowed are in comparisons (" < ", " <= ").
    source = re.sub(r" <=? ", " ", CARD_SOURCE) if token == "<" else CARD_SOURCE
    assert token not in source


def test_card_source_makes_no_external_references() -> None:
    urls = re.findall(r"https?://[^\s\"'`]+", CARD_SOURCE)
    assert sorted(set(urls)) == [
        "http://www.w3.org/2000/svg",
        "https://github.com/somecatguy/ha-unifi-matter-sync/blob/main/docs/thread-topology.md",
    ]
    assert "@import" not in CARD_SOURCE and "url(" not in CARD_SOURCE
    assert "createElementNS" in CARD_SOURCE and "textContent" in CARD_SOURCE
    assert CARD_SOURCE.isascii()


# JS logic, run with node. CI sets UNIFI_MATTER_REQUIRE_NODE so it never skips.


def _contract_nodes() -> list[dict[str, object]]:
    routers = [BorderRouter("br1", "Hub", "NetA"), BorderRouter("br2", "Den", "NetB")]
    nodes = [
        TopologyNode("p", "Plug", "online", -58, "br1", "NetA"),
        TopologyNode("b", "Bulb", "online", -72, "p", "NetA"),
        TopologyNode("s", "Sensor", "offline", -88, "br1", "NetA"),
        TopologyNode("o", "Orphan", "online", None, "ghost", "NetA"),
        TopologyNode("x", "Den lamp", "online", -61, "br2", "NetB"),
        TopologyNode("l1", "Loop one", None, None, "l2", "NetB"),
        TopologyNode("l2", "Loop two", None, None, "l1", "NetB"),
        TopologyNode("h", 'Evil "name" [x](y)', None, None, "br2", "NetB"),
    ]
    out, hidden = render_nodes(build_forest(nodes, routers))
    assert hidden == 0
    return out


def test_card_logic_with_node(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        if os.environ.get("UNIFI_MATTER_REQUIRE_NODE"):
            pytest.fail("node is required but not installed")
        pytest.skip("node is not installed")
    contract = tmp_path / "nodes.json"
    contract.write_text(json.dumps(_contract_nodes()))
    result = subprocess.run(
        [node, "--test-reporter=tap", str(NODE_TEST), str(contract)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output[-4000:]
    assert re.search(r"# fail 0\b", output), output[-2000:]
    passed = re.search(r"# pass (\d+)", output)
    assert passed is not None and int(passed.group(1)) >= 15
