"""Issue 1: a device that still holds UniFi's fabric is never added.

Fakes and synthetic data only: fake ids, fake keys, fake labels.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
import logging
from pathlib import Path
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    NOTIFICATION_ID,
    OPT_MANUAL_MAPPINGS,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.matching import (
    MISSING_UNCONFIRMED_MESSAGE,
    ORPHAN_SURPLUS_MESSAGE,
    PRESENT_OFFLINE_MESSAGE,
    STALE_UNIFI_FABRIC_MESSAGE,
    UNIFI_FABRIC_UNCONFIRMED_MESSAGE,
)
from custom_components.unifi_matter_sync.models import (
    ApplyOutcome,
    FabricEvidence,
    MatchState,
    MatchStrength,
    SkipReason,
    SyncReport,
)
from custom_components.unifi_matter_sync.notify import render_report
from custom_components.unifi_matter_sync.sync import _Plan

from .conftest import add_ha_nodes
from .fakes import (
    FAKE_FABRIC_ID,
    FAKE_FABRIC_NODE_ID,
    FAKE_LABEL,
    FAKE_ROOT_KEY,
    HA_VENDOR,
    UNIFI_VENDOR,
    FakeMatterClient,
    FakeUnifiClient,
    fabric,
)
from .test_matching import NOW, client, node, run
from .test_present_offline import un

STALE = MatchState.STALE_UNIFI_FABRIC
PLUG_MODEL = "STALE PLUG EXAMPLE"
# Distinctive synthetic node ids, searched for in every output.
STALE_NODE = 0x5A1E5A1E
CLEAN_NODE = 0x5A1E5A1F
LABEL_NODE = 0x5A1E5A20
SECRETS = (
    FAKE_ROOT_KEY,
    str(FAKE_FABRIC_ID),
    f"{FAKE_FABRIC_ID:X}",
    f"{FAKE_FABRIC_ID:x}",
    str(FAKE_FABRIC_NODE_ID),
    f"{FAKE_FABRIC_NODE_ID:X}",
    f"{FAKE_FABRIC_NODE_ID:x}",
    FAKE_LABEL,
    str(STALE_NODE),
    f"{STALE_NODE:016X}",
    str(LABEL_NODE),
    f"{LABEL_NODE:016X}",
)


@pytest.fixture
def fake_matter_client() -> FakeMatterClient:
    """Override: a Matter client without get_matter_fabrics (cache fallback)."""
    return FakeMatterClient()


def _leaks(text: str) -> list[str]:
    return [secret for secret in SECRETS if secret in text]


# ------------------------------------------------------------ pure matching


def stale(node_id: int, **kw: Any):  # type: ignore[no-untyped-def]
    kw = {"unifi_fabric": True, "fabric_count": 2, **kw}
    return node(
        node_id, f"Plug {node_id}", vendor="Example Plug Co", model=PLUG_MODEL, **kw
    )


def test_missing_with_unifi_fabric_is_stale() -> None:
    _, res = run([stale(1)], [])
    assert res[1].state is STALE
    assert res[1].message == STALE_UNIFI_FABRIC_MESSAGE
    assert res[1].unconfirmed is False


def test_missing_without_unifi_fabric_stays_missing() -> None:
    _, res = run([stale(1, unifi_fabric=False)], [])
    assert res[1].state is MatchState.MISSING
    assert res[1].message == ""


def test_unreadable_fabric_table_is_exactly_todays_behaviour() -> None:
    nodes = [
        stale(1, unifi_fabric=None, fabric_count=None),
        node(2, "Hall", unifi_fabric=None),
        node(3, "Desk", unifi_fabric=None),
    ]
    clients = [client("c1", "Hall")]
    baseline = [replace(n, unifi_fabric=None, fabric_count=None) for n in nodes]
    assert run(nodes, clients)[0].results == run(baseline, clients)[0].results
    assert run(nodes, clients)[1][1].state is MatchState.MISSING


def test_matched_device_with_unifi_fabric_is_unaffected() -> None:
    # The normal case: UniFi lists the device and the device holds its fabric.
    _, res = run([node(1, "Hall", unifi_fabric=True)], [client("c1", "Hall")])
    assert res[1].state is MatchState.MATCHED


def test_present_offline_is_unaffected() -> None:
    _, res = run([stale(1)], [], unifi_nodes=[un(1000001, device_name=PLUG_MODEL)])
    assert res[1].state is MatchState.PRESENT_OFFLINE
    assert res[1].message == PRESENT_OFFLINE_MESSAGE


def test_orphan_goes_to_the_device_that_holds_unifis_fabric() -> None:
    # Issue 60: a device whose fabric table is readable without UniFi's
    # fabric cannot be UniFi's orphan; the one that holds it is present
    # offline, never stale (an orphan means UniFi still lists a node).
    orphans = [un(1000001, device_name=PLUG_MODEL)]
    _, res = run([stale(1), stale(2, unifi_fabric=False)], [], unifi_nodes=orphans)
    assert res[1].state is MatchState.PRESENT_OFFLINE
    # The one orphan is explained by node 1: node 2 is plainly missing.
    assert (res[2].state, res[2].unconfirmed) == (MatchState.MISSING, False)
    # A second orphan that nobody explains keeps node 2 unconfirmed.
    orphans.append(un(1000002, device_name=PLUG_MODEL))
    _, res = run([stale(1), stale(2, unifi_fabric=False)], [], unifi_nodes=orphans)
    assert res[1].state is MatchState.PRESENT_OFFLINE
    assert (res[2].state, res[2].unconfirmed) == (MatchState.MISSING, True)
    assert res[2].message == ORPHAN_SURPLUS_MESSAGE.format(count=1)


def test_ipv6_unconfirmed_is_never_stale() -> None:
    # Issue 52: an unconfirmed absence is no proof that UniFi lost it.
    a1, a2 = "fd00:0:0:1::1", "fd00:0:0:1::2"
    nodes = [
        node(1, "One", ipv6_addresses=(a1,)),
        node(2, "Two", unifi_fabric=True),
        node(3, "Three", unifi_fabric=False),
    ]
    clients = [replace(client("c1", "Other name"), ipv6_addresses=(a1, a2))]
    _, res = run(nodes, clients)
    assert res[1].state is MatchState.MATCHED
    assert (res[2].state, res[2].unconfirmed) == (MatchState.MISSING, True)
    assert res[2].message == UNIFI_FABRIC_UNCONFIRMED_MESSAGE
    assert res[3].state is MatchState.MISSING
    assert res[3].message == MISSING_UNCONFIRMED_MESSAGE


def test_ambiguous_is_unaffected() -> None:
    nodes = [node(1, "A", unifi_fabric=True), node(2, "B", unifi_fabric=True)]
    _, res = run(nodes, [client("c1", "X"), client("c2", "Y")])
    assert {r.state for r in res.values()} == {MatchState.AMBIGUOUS}


def test_sleepy_untargeted_stays_skipped_targeted_is_stale() -> None:
    sleepy = stale(1, is_sleepy=True)
    _, res = run([sleepy], [])
    assert (res[1].state, res[1].reason) == (MatchState.SKIPPED, SkipReason.SLEEPY)
    _, res = run([sleepy], [], targeted_node_ids=frozenset({1}))
    assert res[1].state is STALE


def test_unavailable_and_pending_stay_skipped() -> None:
    _, res = run([stale(1, available=False)], [])
    assert res[1].reason is SkipReason.UNAVAILABLE
    _, res = run([stale(2, added_at=NOW - timedelta(minutes=5))], [])
    assert res[2].reason is SkipReason.PENDING


def test_manual_mapping_to_absent_client_is_stale() -> None:
    _, res = run([stale(1)], [], manual_mappings={"1": "gone"})
    assert res[1].state is STALE
    assert res[1].strength is MatchStrength.MANUAL


def test_fabric_evidence_counts() -> None:
    nodes = [
        stale(1),
        stale(2, unifi_fabric=False),
        stale(3, unifi_fabric=None),
        node(4, "Hall", unifi_fabric=True),
    ]
    outcome, _ = run(nodes, [client("c1", "Hall")])
    assert outcome.fabric_evidence == FabricEvidence(
        readable=3, nodes_total=4, unifi_present=2, stale=1
    )
    assert outcome.fabric_evidence.summary() == (
        "Fabric table readable on 3 of 4 Matter nodes, UniFi fabric present "
        "on 2, stale UniFi fabric on 1"
    )


def test_message_matches_translation_strings() -> None:
    root = Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync"
    for name in ("strings.json", "translations/en.json"):
        exceptions = json.loads((root / name).read_text())["exceptions"]
        assert exceptions["stale_unifi_fabric"]["message"] == STALE_UNIFI_FABRIC_MESSAGE
    assert "<" not in STALE_UNIFI_FABRIC_MESSAGE
    assert ">" not in STALE_UNIFI_FABRIC_MESSAGE


# ------------------------------------------------------------- integration


@pytest.fixture
def stale_nodes(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> dict[int, str]:
    """Add a stale, a clean and a label-only device, each of its own model."""
    ids = add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": STALE_NODE,
                "name": "Stale plug",
                "vendor": "Example Plug Co",
                "model": PLUG_MODEL,
                "fabric_table": [
                    fabric(HA_VENDOR),
                    fabric(UNIFI_VENDOR, FAKE_LABEL, index=2),
                ],
            },
            {
                "node_id": CLEAN_NODE,
                "name": "Clean plug",
                "vendor": "Example Plug Co",
                "model": "CLEAN PLUG EXAMPLE",
                "fabric_table": [fabric(HA_VENDOR)],
            },
            {
                "node_id": LABEL_NODE,
                "name": "Label plug",
                "vendor": "Example Plug Co",
                "model": "LABEL PLUG EXAMPLE",
                "fabric_table": [fabric(HA_VENDOR), fabric(None, FAKE_LABEL)],
            },
        ],
    )
    # A device UniFi already has holds UniFi's fabric: stays matched.
    matched = next(n for n in fake_matter_client.nodes if n.node_id == 4)
    matched.node_data.attributes["0/62/1"] = [
        fabric(HA_VENDOR, keys="int"),
        fabric("5587", keys="camel", index=2),
    ]
    freezer.tick(timedelta(hours=1))  # past the pending window
    return {**ha_nodes, **ids}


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


def _notification(hass: HomeAssistant) -> str:
    return str(pn._async_get_or_create_notifications(hass)[NOTIFICATION_ID]["message"])


# The clean plug's cached table (HA's fabric only) is fabric filtered and so
# does not count as readable (issue 54/46): 3, not 4.
EXPECTED_EVIDENCE = {
    "readable": 3,
    "matter_nodes_total": 13,
    "unifi_fabric_present": 3,
    "stale_unifi_fabric": 2,
    "summary": "Fabric table readable on 3 of 13 Matter nodes, UniFi fabric "
    "present on 3, stale UniFi fabric on 2",
}


async def test_report_shows_stale_everywhere_counts_only(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    setup_integration: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    response = await _call(hass)
    states = _states(response)
    assert states["Stale plug"] == ("stale_unifi_fabric", STALE_UNIFI_FABRIC_MESSAGE)
    assert states["Label plug"] == ("stale_unifi_fabric", STALE_UNIFI_FABRIC_MESSAGE)
    assert states["Clean plug"] == ("missing", "")
    assert states["PLUGG smart plug"][0] == "matched"
    assert response["stale_unifi_fabric"] == 2
    assert response["fabric_evidence"] == EXPECTED_EVIDENCE
    message = _notification(hass)
    assert "Missing, but UniFi still has an old entry on the device (2)" in message
    assert f"{EXPECTED_EVIDENCE['summary']}." in message
    assert (
        "- Stale plug (Example Plug Co / STALE PLUG EXAMPLE): "
        f"{STALE_UNIFI_FABRIC_MESSAGE} (stale_unifi_fabric)" in message
    )
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert diag["report"]["fabric_evidence"] == EXPECTED_EVIDENCE
    for text in (json.dumps(response), message, json.dumps(diag), caplog.text):
        assert _leaks(text) == []
    # Second run: the same.
    again = await _call(hass)
    assert _states(again) == states
    assert again["fabric_evidence"] == EXPECTED_EVIDENCE


async def test_write_run_never_adds_or_opens_a_window_for_stale(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    response = await _call(hass, dry_run=False, confirm=True, max_devices=10)
    outcomes = {r["name"]: (r["outcome"], r["message"]) for r in response["results"]}
    assert outcomes["Stale plug"] == ("stale_unifi_fabric", STALE_UNIFI_FABRIC_MESSAGE)
    assert outcomes["Label plug"] == ("stale_unifi_fabric", STALE_UNIFI_FABRIC_MESSAGE)
    # Issue 54/46: this client has no get_matter_fabrics, so the clean plug's
    # table comes from the fabric filtered cache: unknown, never a window.
    assert outcomes["Clean plug"][0] == "fabric_unknown"
    opened = {node_id for node_id, _ in fake_matter_client.open_calls}
    assert opened == set()
    store = api_entry.runtime_data.store
    assert str(STALE_NODE) not in store.added
    assert str(STALE_NODE) not in store.pending
    assert str(LABEL_NODE) not in store.pending
    assert fake_unifi.add_names.count("Stale plug") == 0
    assert fake_unifi.add_names.count("Label plug") == 0
    message = _notification(hass)
    assert "- Stale plug: stale_unifi_fabric" in message
    for text in (json.dumps(response), message, caplog.text):
        assert _leaks(text) == []

    # Second run: still stale, still no window for it.
    opens_before = len(fake_matter_client.open_calls)
    again = await _call(hass, dry_run=False, confirm=True, max_devices=10)
    outcomes = {r["name"]: r["outcome"] for r in again["results"]}
    assert outcomes["Stale plug"] == "stale_unifi_fabric"
    assert outcomes["Label plug"] == "stale_unifi_fabric"
    assert all(
        node_id not in (STALE_NODE, LABEL_NODE)
        for node_id, _ in fake_matter_client.open_calls[opens_before:]
    )
    assert _states(again)["Stale plug"][0] == "stale_unifi_fabric"


async def test_targeted_write_run_never_opens_a_window(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    for _ in range(2):
        response = await _call(
            hass, dry_run=False, confirm=True, device_id=stale_nodes[STALE_NODE]
        )
        assert [(r["name"], r["outcome"]) for r in response["results"]] == [
            ("Stale plug", "stale_unifi_fabric")
        ]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls
    assert api_entry.runtime_data.store.pending_count == 0


async def test_targeted_sleepy_stale_is_never_added(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    ids = add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": STALE_NODE,
                "name": "Sleepy sensor",
                "vendor": "Example Sensor Co",
                "model": "SLEEPY SENSOR EXAMPLE",
                "battery": True,
                "fabric_table": [fabric(HA_VENDOR), fabric(UNIFI_VENDOR, index=2)],
            }
        ],
    )
    freezer.tick(timedelta(hours=1))
    untargeted = await _call(hass)
    assert _states(untargeted)["Sleepy sensor"][0] == "skipped"
    response = await _call(hass, dry_run=False, confirm=True, device_id=ids[STALE_NODE])
    assert [r["outcome"] for r in response["results"]] == ["stale_unifi_fabric"]
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


async def test_manual_mapping_absent_and_stale_is_never_added(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    hass.config_entries.async_update_entry(
        api_entry,
        options={
            **api_entry.options,
            OPT_MANUAL_MAPPINGS: {str(STALE_NODE): "absent-client"},
        },
    )
    await hass.async_block_till_done()
    response = await _call(
        hass, dry_run=False, confirm=True, device_id=stale_nodes[STALE_NODE]
    )
    assert [r["outcome"] for r in response["results"]] == ["stale_unifi_fabric"]
    assert fake_matter_client.open_calls == []


async def test_fresh_rematch_stops_a_stale_node_before_the_window(
    hass: HomeAssistant,
    stale_nodes: dict[int, str],
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    """The per device re-match right before the window has its own check."""
    manager = api_entry.runtime_data.sync_manager
    nodes = await manager._async_build(None)
    target = next(n for n in nodes.nodes if n.node_id == STALE_NODE)
    report = SyncReport(created_at=NOW, controller_version=fake_unifi.version)
    plan = _Plan(report, nodes=(target,))
    result = await manager._async_apply_one(target, plan, report, 300)
    assert result.outcome is ApplyOutcome.STALE_UNIFI_FABRIC
    assert result.message == STALE_UNIFI_FABRIC_MESSAGE
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls
    assert manager._store.pending_count == 0


async def test_unreadable_fabric_table_never_adds(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    api_entry: MockConfigEntry,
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
                "node_id": STALE_NODE,
                "name": "Garbled plug",
                "vendor": "Example Plug Co",
                "model": PLUG_MODEL,
                "fabric_table": [fabric(HA_VENDOR), "garbage"],
            }
        ],
    )
    freezer.tick(timedelta(hours=1))
    response = await _call(hass, dry_run=False, confirm=True, max_devices=10)
    outcomes = {r["name"]: r["outcome"] for r in response["results"]}
    # Issue 46: unknown is never proof that UniFi's fabric is absent.
    assert outcomes["Garbled plug"] == "fabric_unknown"
    assert response["fabric_evidence"]["readable"] == 0
    assert fake_matter_client.open_calls == []
    assert "add" not in fake_unifi.calls


def test_render_without_fabric_evidence_has_no_fabric_line() -> None:
    text = render_report(SyncReport(created_at=NOW, controller_version="x"))
    assert "Fabric table" not in text
    assert "Missing, but" not in text


def test_removed_record_does_not_block_stale_but_unverified_does() -> None:
    removed = un(1000001, device_name=PLUG_MODEL, status="REMOVED", client_id="")
    _, res = run([stale(1)], [], unifi_nodes=[removed])
    assert res[1].state is STALE

    # Not presence (the orphan rule ignores it), but the absence is unproven.
    unverified = un(1000001, device_name=PLUG_MODEL, status="UNVERIFIED", client_id="")
    outcome, res = run([stale(1)], [], unifi_nodes=[unverified])
    assert outcome.orphan_nodes == 0
    assert (res[1].state, res[1].unconfirmed) == (MatchState.MISSING, True)
