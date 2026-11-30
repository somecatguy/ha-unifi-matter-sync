"""v0.3.1: UniFi Matter nodes without a live Thread client count as presence.

Fakes and synthetic data only: fake names, fake ids, no real addresses.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_WRITE_UNSUPPORTED,
    NOTIFICATION_ID,
    OPT_IGNORED_DEVICES,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.matching import (
    ORPHAN_SURPLUS_MESSAGE,
    PRESENT_OFFLINE_MESSAGE,
    orphan_models,
)
from custom_components.unifi_matter_sync.models import (
    MatchState,
    MatchStrength,
    SkipReason,
)
from custom_components.unifi_matter_sync.sync import NODE_LIST_UNAVAILABLE_MESSAGE
from custom_components.unifi_matter_sync.unifi.api import (
    MatterNode,
    UnifiConnectionError,
    UnifiWriteUnsupported,
)
from custom_components.unifi_matter_sync.unifi.client import (
    UnifiClient,
    parse_matter_node,
)

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_PASSWORD,
    FabricMatterClient,
    FakeMatterClient,
    FakeResponse,
    FakeSession,
    FakeUnifiClient,
    fabric_data,
    load_fixture,
)
from .test_matching import client, node, run

PLUG = "PLUG MODEL X"
GLOBE = "LAMPA Globe 1521lm"  # the model of fixture node 6, "Globe lamp"
NODES_PATH = "/proxy/network/v2/api/site/default/matter/nodes"


@pytest.fixture
def fake_matter_client() -> FabricMatterClient:
    """Override: fabric tables read as unknown unless a test sets one.

    These scenarios are about UniFi's node list, written for an unknown
    fabric table. A known clean table changes the orphan rule (a device
    without UniFi's fabric cannot be one of UniFi's orphans).
    """
    return FabricMatterClient(yields=0, default_table=None)


def un(
    node_id: int,
    device_name: str | None = PLUG,
    status: str = "COMMISSIONED",
    client_id: str | None = None,
) -> MatterNode:
    """A synthetic UniFi matter/nodes entry."""
    cid = str(node_id) if client_id is None else client_id
    return MatterNode(
        node_id,
        cid or None,
        status,
        None,
        1700000000000,
        1700000008000,
        device_name=device_name,
    )


def plug(node_id: int, name: str = "Desk plug", **kw: Any):  # type: ignore[no-untyped-def]
    return node(node_id, name, vendor="Example Plug Co", model=PLUG, **kw)


# ---------------------------------------------------------- parsing and rule 2


def test_parser_reads_device_name_and_drops_setup_code() -> None:
    parsed = parse_matter_node(
        {
            "node_id": 1000001,
            "client_id": "1000001",
            "display_name": PLUG,
            "device_name": PLUG,
            "status": "COMMISSIONED",
            "controller": "HOME_ASSISTANT",
            "channel": 26,
            "created_at": 1700000000000,
            "finished_at": 1700000008000,
            "error_code": None,
            "setup_code": "*******0000",
        }
    )
    assert parsed.device_name == PLUG
    assert parsed.client_id == "1000001"
    assert "0000" not in repr(parsed).replace("1000001", "").replace(
        "1700000000000", ""
    ).replace("1700000008000", "")


def test_orphan_definition() -> None:
    live = [client("1000002")]
    nodes = [
        un(1000001),  # commissioned, no live client: orphan
        un(1000002),  # client 1000002 is live: not an orphan (rule f)
        un(1000003, client_id=""),  # no client id at all: orphan
        un(1000004, status="FAILED"),  # not presence
        un(1000005, status="QUEUED"),
        un(1000006, status="COMMISSIONING"),
        un(1000007, device_name=None),  # ignored
        un(1000008, device_name="  plug   model x "),  # normalized
    ]
    assert orphan_models(nodes, live) == {"plug model x": 3}


def test_live_client_id_is_compared_as_string() -> None:
    live = [replace(client("x"), thread_client_id=1000001)]  # type: ignore[arg-type]
    assert orphan_models([un(1000001)], live) == {}


# ---------------------------------------------------------------- rule 3


def test_a_one_unmatched_one_orphan_is_present_offline_and_stable() -> None:
    first, res = run([plug(1)], [], unifi_nodes=[un(1000001)])
    assert res[1].state is MatchState.PRESENT_OFFLINE
    assert res[1].message == PRESENT_OFFLINE_MESSAGE
    assert res[1].thread_client_id is None
    assert first.orphan_nodes == 1
    second, _ = run([plug(1)], [], unifi_nodes=[un(1000001)])
    assert first == second


def test_b_failed_node_only_is_still_missing() -> None:
    _, res = run([plug(1)], [], unifi_nodes=[un(1000001, status="FAILED")])
    assert res[1].state is MatchState.MISSING
    assert res[1].unconfirmed is False


def test_c_two_unmatched_one_orphan_is_never_plain_missing() -> None:
    _, res = run([plug(1), plug(2, "Hall plug")], [], unifi_nodes=[un(1000001)])
    for node_id in (1, 2):
        assert res[node_id].state is MatchState.MISSING
        assert res[node_id].unconfirmed is True
        assert res[node_id].message == ORPHAN_SURPLUS_MESSAGE.format(count=1)


def test_c_surplus_keeps_ambiguous_when_live_clients_remain() -> None:
    nodes = [plug(1), plug(2, "Hall plug"), plug(3, "Bed plug")]
    clients = [client("1000009", name="Other", vendor="Example Plug Co", model=PLUG)]
    _, res = run(nodes, clients, unifi_nodes=[un(1000001)])
    assert {r.state for r in res.values()} == {MatchState.AMBIGUOUS}


def test_e_orphan_of_another_model_has_no_effect() -> None:
    _, res = run([plug(1)], [], unifi_nodes=[un(1000001, device_name="OTHER MODEL")])
    assert res[1].state is MatchState.MISSING
    assert res[1].unconfirmed is False


def test_model_is_compared_never_the_user_given_name() -> None:
    renamed = node(1, PLUG, vendor="Example Plug Co", model="PLUG MODEL Y")
    _, res = run([renamed], [], unifi_nodes=[un(1000001)])
    assert res[1].state is MatchState.MISSING


def test_f_orphan_with_a_live_client_is_not_an_orphan() -> None:
    other = client("1000001", name="Unrelated", vendor="V", model="Other")
    _, res = run([plug(1)], [other], unifi_nodes=[un(1000001)])
    assert res[1].state is MatchState.MISSING


def test_matched_nodes_are_not_counted() -> None:
    live = [client("1000002", name="Desk plug", vendor="Example Plug Co", model=PLUG)]
    _, res = run([plug(1), plug(2, "Hall plug")], live, unifi_nodes=[un(1000001)])
    assert res[1].strength is MatchStrength.NAME
    assert res[2].state is MatchState.PRESENT_OFFLINE


def test_zero_orphans_is_unchanged() -> None:
    nodes = [plug(1), plug(2, "Hall plug")]
    assert run(nodes, [], unifi_nodes=[])[0] == run(nodes, [])[0]


def test_skip_rules_keep_precedence() -> None:
    nodes = [
        plug(1, available=False),
        plug(2, "Hall plug", is_sleepy=True),
        plug(3, "Bed plug", is_thread=False),
        plug(4, "Spare plug"),
    ]
    _, res = run(
        nodes,
        [],
        unifi_nodes=[un(1000001), un(1000002), un(1000003)],
        ignored=frozenset({"4"}),
    )
    assert [res[i].reason for i in (1, 2, 3, 4)] == [
        SkipReason.UNAVAILABLE,
        SkipReason.SLEEPY,
        SkipReason.NOT_THREAD,
        SkipReason.IGNORED,
    ]


def test_orphans_are_shared_once_between_buckets_of_one_model() -> None:
    a = node(1, "A", vendor="Vendor A", model=PLUG)
    b = node(2, "B", vendor="Vendor B", model=PLUG)
    _, res = run([a, b], [], unifi_nodes=[un(1000001)])
    assert res[1].state is MatchState.PRESENT_OFFLINE
    assert res[2].state is MatchState.MISSING


# ------------------------------------------------------ integration helpers


def _globe_orphan(node_id: int = 1000300) -> MatterNode:
    return un(node_id, device_name=GLOBE)


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


async def _call(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "sync", data, blocking=True, return_response=True
    )
    assert response is not None
    return dict(response)


def _states(response: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {d["name"]: (d["state"], d["message"]) for d in response["devices"]}


# ------------------------------------------------------- rules 4 and 5, (a)


async def test_a_report_shows_present_offline_everywhere(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.matter_nodes = [_globe_orphan()]
    response = await _call(hass)
    assert _states(response)["Globe lamp"] == (
        "present_offline",
        PRESENT_OFFLINE_MESSAGE,
    )
    assert response["missing"] == 0
    assert response["present_offline"] == 1
    assert response["orphan_nodes"] == 1
    assert response["node_list_available"] is True
    message = pn._async_get_or_create_notifications(hass)[NOTIFICATION_ID]["message"]
    assert (
        "| Globe lamp | IKEA of Sweden / LAMPA Globe 1521lm | present_offline |"
        in message
    )
    assert "present offline: 1" in message
    assert "UniFi nodes without a live Thread client: 1." in message
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert diag["report"]["present_offline"] == 1
    assert diag["report"]["orphan_nodes"] == 1
    assert diag["report"]["node_list_available"] is True
    # Second run: the same.
    assert _states(await _call(hass)) == _states(response)


async def test_a_write_run_never_adds_present_offline(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.matter_nodes = [_globe_orphan()]
    response = await _call(hass, dry_run=False, confirm=True, max_devices=10)
    assert response["results"] == []
    assert response["orphan_nodes"] == 1
    assert response["node_list_available"] is True
    targeted = await _call(hass, dry_run=False, confirm=True, device_id=ha_nodes[6])
    assert [(r["outcome"], r["message"]) for r in targeted["results"]] == [
        ("already_present", PRESENT_OFFLINE_MESSAGE)
    ]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls
    store = api_entry.runtime_data.store
    assert store.pending_count == 0
    assert "6" not in store.added


async def test_a_fresh_rematch_sees_a_new_orphan_before_the_window(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    original = fake_unifi.async_list_matter_nodes
    reads = 0

    async def nodes() -> list[MatterNode]:
        nonlocal reads
        reads += 1
        if reads == 2:
            # UniFi commissioned it between the plan and the re-match.
            fake_unifi.matter_nodes = [_globe_orphan()]
        return await original()

    fake_unifi.async_list_matter_nodes = nodes  # type: ignore[method-assign]
    response = await _call(hass, dry_run=False, confirm=True)
    assert [(r["name"], r["outcome"]) for r in response["results"]] == [
        ("Globe lamp", "already_present")
    ]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_b_failed_node_only_is_added(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FabricMatterClient,
) -> None:
    fake_unifi.matter_nodes = [un(1000300, device_name=GLOBE, status="FAILED")]
    # An add needs a known clean table (issue 54/46).
    fake_matter_client.fabric_tables = {6: [fabric_data()]}
    response = await _call(hass, dry_run=False, confirm=True)
    assert [(r["name"], r["outcome"]) for r in response["results"]] == [
        ("Globe lamp", "added")
    ]
    assert len(fake_matter_client.open_calls) == 1


async def test_c_two_globes_one_orphan_never_added(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": 11,
                "name": "Second globe",
                "vendor": "IKEA of Sweden",
                "model": GLOBE,
            }
        ],
    )
    freezer.tick(timedelta(hours=1))  # past the pending window
    fake_unifi.matter_nodes = [_globe_orphan()]
    response = await _call(hass, dry_run=False, confirm=True, max_devices=10)
    outcomes = {r["name"]: (r["outcome"], r["message"]) for r in response["results"]}
    surplus = ORPHAN_SURPLUS_MESSAGE.format(count=1)
    assert outcomes == {
        "Globe lamp": ("missing_unconfirmed", surplus),
        "Second globe": ("missing_unconfirmed", surplus),
    }
    states = _states(response)
    assert states["Globe lamp"] == ("missing", surplus)
    assert states["Second globe"] == ("missing", surplus)
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


@pytest.mark.parametrize(
    "error",
    [
        UnifiWriteUnsupported("http_403"),
        UnifiWriteUnsupported("http_404"),
        UnifiWriteUnsupported("http_405"),
        UnifiWriteUnsupported("unexpected_response"),
        UnifiWriteUnsupported("unknown_status:OTHER"),
        UnifiConnectionError("TimeoutError"),
        RuntimeError("synthetic secret text"),
    ],
)
async def test_d_unreadable_node_list_degrades_to_v030(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    baseline = _states(await _call(hass))
    fake_unifi.matter_nodes = [_globe_orphan()]
    fake_unifi.nodes_exc = error
    response = await _call(hass)
    # The result without any node list (the v0.3.0 behaviour), except that a
    # missing row is not confirmed without the node list (issue 54).
    assert baseline["Globe lamp"] == ("missing", "")
    assert _states(response) == {
        **baseline,
        "Globe lamp": ("missing", NODE_LIST_UNAVAILABLE_MESSAGE),
    }
    assert response["missing_unconfirmed"] == 1
    assert response["node_list_available"] is False
    assert response["orphan_nodes"] == 0
    assert response["present_offline"] == 0
    assert api_entry.runtime_data.store.write_latch is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED) is None
    message = pn._async_get_or_create_notifications(hass)[NOTIFICATION_ID]["message"]
    assert "UniFi Matter node list not available." in message
    assert "synthetic secret text" not in caplog.text
    assert "synthetic secret text" not in json.dumps(response)


async def test_d_write_path_stays_strict(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.nodes_exc = UnifiWriteUnsupported("http_403")
    response = await _call(hass, dry_run=False, confirm=True)
    # The plan degrades; the strict pre-check right before a window latches.
    assert [r["outcome"] for r in response["results"]] == ["write_unsupported"]
    assert api_entry.runtime_data.store.write_latch is not None
    assert fake_matter_client.open_calls == []


async def test_ignored_device_is_not_present_offline(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_IGNORED_DEVICES: ["6"]}
    )
    await hass.async_block_till_done()
    fake_unifi.matter_nodes = [_globe_orphan()]
    assert _states(await _call(hass))["Globe lamp"][0] == "skipped"


def test_messages_match_their_translation_strings() -> None:
    root = Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync"
    for name in ("strings.json", "translations/en.json"):
        exceptions = json.loads((root / name).read_text())["exceptions"]
        assert exceptions["present_offline"]["message"] == PRESENT_OFFLINE_MESSAGE
        assert exceptions["orphan_surplus"]["message"] == ORPHAN_SURPLUS_MESSAGE
        assert (
            exceptions["node_list_unavailable"]["message"]
            == "UniFi Matter node list not available."
        )


# ---------------------------------------------------------------- (g)


async def test_g_end_to_end_real_client_no_window_no_post(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    clients = load_fixture("unifi_active_clients.json")
    sysinfo = load_fixture("unifi_sysinfo.json")
    nodes = [
        {
            "node_id": 1000300,
            "client_id": "1000300",
            "display_name": GLOBE,
            "device_name": GLOBE,
            "status": "COMMISSIONED",
            "controller": "HOME_ASSISTANT",
            "channel": 26,
            "created_at": 1700000000000,
            "finished_at": 1700000008000,
            "error_code": None,
            "setup_code": "*******0000",
        }
    ]
    session = FakeSession(
        [
            FakeResponse(200, headers={"x-csrf-token": "csrf-1"}),  # setup login
            FakeResponse(200, sysinfo),  # plan
            FakeResponse(200, clients),
            FakeResponse(200, nodes),  # plan: node list
            FakeResponse(200, sysinfo),  # targeted run: plan
            FakeResponse(200, clients),
            FakeResponse(200, nodes),
            FakeResponse(200, sysinfo),  # final report after already_present
            FakeResponse(200, clients),
            FakeResponse(200, nodes),
        ]
    )
    unifi = UnifiClient(
        session,  # type: ignore[arg-type]
        host="192.0.2.1",
        port=443,
        username="ha-matter-sync",
        password=FAKE_PASSWORD,
        site="default",
        fingerprint=FAKE_FINGERPRINT,
    )
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=unifi,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    untargeted = await _call(hass, dry_run=False, confirm=True, max_devices=10)
    assert untargeted["present_offline"] == 1
    targeted = await _call(hass, dry_run=False, confirm=True, device_id=ha_nodes[6])
    assert [r["outcome"] for r in targeted["results"]] == ["already_present"]
    posts = [
        r
        for r in session.requests
        if r["method"] == "POST" and urlsplit(r["url"]).path == NODES_PATH
    ]
    assert posts == []
    assert fake_matter_client.open_calls == []
    assert session.responses == []
