"""Two config entries side by side (issue 16). Everything runs against fakes.

Entry A is the existing style entry (no label: original global ids) scoped
to HOME; entry B was created next to it (label: ids carry its entry id) and
is scoped to BARN. Matter nodes 1 to 10 report HOME, except node 6 (the one
missing in entry A's fake console) which reports BARN.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, contextmanager
import json
from typing import Any
from unittest.mock import patch

from homeassistant.components import persistent_notification as pn
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import services, sync as sync_module
from custom_components.unifi_matter_sync.autosync import ADDS_OFF_SCOPE
from custom_components.unifi_matter_sync.const import (
    CONF_ENTRY_LABEL,
    CONF_THREAD_NETWORK,
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_CERTIFICATE_CHANGED,
    ISSUE_MATTER_UNAVAILABLE,
    ISSUE_UNKNOWN_FABRIC,
    NOTIFICATION_ID,
    OPT_ALLOW_FABRIC_REMOVAL,
    OPT_AUTO_SYNC,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.issues import (
    async_create_certificate_issue,
    async_sync_unknown_fabric_issue,
)
from custom_components.unifi_matter_sync.models import MatchState, SkipReason
from custom_components.unifi_matter_sync.scope import EntryIds, entry_ids

from .conftest import ENTRY_DATA
from .fakes import (
    FAKE_FABRIC,
    FakeMatterClient,
    FakeUnifiClient,
    fixture_thread_networks,
)

HOME = "ExampleThread"
BARN = "ExampleGuest"
CONTROLLER_B = "00000000-0000-4000-8000-0000000000bb"
HOST_B = "192.0.2.2"
TITLE_B = "UniFi Matter Sync Barn"
NETWORK_ATTRIBUTE = "0/53/2"


def _set_network(client: FakeMatterClient, node_id: int, name: str | None) -> None:
    for node in client.nodes:
        if node.node_id == node_id:
            attributes = node.node_data.attributes
            if name is None:
                attributes.pop(NETWORK_ATTRIBUTE, None)
            else:
                attributes[NETWORK_ATTRIBUTE] = name


@pytest.fixture
def unifi_b() -> FakeUnifiClient:
    """Entry B's console: lists no Thread client at all."""
    return FakeUnifiClient([], controller_id=CONTROLLER_B)


@pytest.fixture
def scope_b() -> str | None:
    """Entry B's Thread network scope; tests override it."""
    return BARN


@pytest.fixture
def entry_b(scope_b: str | None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=TITLE_B,
        unique_id=CONTROLLER_B,
        data={
            **ENTRY_DATA,
            CONF_HOST: HOST_B,
            CONF_THREAD_NETWORK: scope_b,
            CONF_ENTRY_LABEL: "Barn",
        },
        options={},
    )


@pytest.fixture
async def two_entries(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    entry_b: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    unifi_b: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    ha_nodes: dict[int, str],
) -> AsyncIterator[tuple[MockConfigEntry, MockConfigEntry]]:
    """Set up entry A (scoped to HOME) and entry B, each with its console."""
    for node in fake_matter_client.nodes:
        _set_network(fake_matter_client, node.node_id, HOME)
    _set_network(fake_matter_client, 6, BARN)
    clients = {ENTRY_DATA[CONF_HOST]: fake_unifi, HOST_B: unifi_b}
    config_entry.add_to_hass(hass)
    entry_b.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_THREAD_NETWORK: HOME}
    )
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        side_effect=lambda _hass, data: clients[data[CONF_HOST]],
    ):
        for entry in (config_entry, entry_b):
            if entry.state is not ConfigEntryState.LOADED:
                assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield config_entry, entry_b


async def _sync(
    hass: HomeAssistant, entry: MockConfigEntry | None = None, **data: Any
) -> dict[str, Any]:
    if entry is not None:
        data["config_entry_id"] = entry.entry_id
    response = await hass.services.async_call(
        DOMAIN, "sync", data, blocking=True, return_response=True
    )
    assert response is not None
    return dict(response)


def _issues(hass: HomeAssistant) -> set[str]:
    return {i for d, i in ir.async_get(hass).issues if d == DOMAIN}


def _notifications(hass: HomeAssistant) -> dict[str, Any]:
    return dict(pn._async_get_or_create_notifications(hass))


def _devices(response: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {d["name"]: d for d in response["devices"]}


# ----------------------------------------------------------------- reports


async def test_each_entry_judges_only_its_own_network(
    hass: HomeAssistant, two_entries: tuple[MockConfigEntry, MockConfigEntry]
) -> None:
    entry_a, entry_b = two_entries
    report_a = await _sync(hass, entry_a)
    # Node 6 is on BARN: entry A neither reports it missing nor shows it.
    assert report_a["missing"] == 0
    assert "Globe lamp" not in _devices(report_a)
    assert report_a["out_of_scope"] == 1
    report_b = await _sync(hass, entry_b)
    # Entry B's console lists nothing: only its own node is missing. The
    # nine other nodes report HOME and are not compared; seven of them are
    # Thread nodes (the count leaves Wi-Fi and bridge nodes out).
    assert report_b["missing"] == 1
    assert set(_devices(report_b)) == {"Globe lamp"}
    assert report_b["out_of_scope"] == 7
    missing = {i for i in _issues(hass) if i.startswith("missing_device_")}
    assert missing == {entry_ids(entry_b).missing_issue("6")}
    # Each entry has its own report notification; A keeps the original id.
    notes = _notifications(hass)
    assert NOTIFICATION_ID in notes
    note_b = notes[f"{NOTIFICATION_ID}_{entry_b.entry_id}"]
    assert note_b["title"] == f"UniFi Matter Sync report ({TITLE_B})"
    assert "another Thread network, not compared: 7" in note_b["message"]
    assert notes[NOTIFICATION_ID]["title"] == "UniFi Matter Sync report"


async def test_reports_never_delete_the_other_entrys_issues(
    hass: HomeAssistant, two_entries: tuple[MockConfigEntry, MockConfigEntry]
) -> None:
    entry_a, entry_b = two_entries
    ids_a, ids_b = entry_ids(entry_a), entry_ids(entry_b)
    stale_a = ids_a.missing_issue("99")
    stale_b = ids_b.missing_issue("98")
    for issue_id in (stale_a, stale_b):
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="missing_device",
        )
    await _sync(hass, entry_b)
    issues = _issues(hass)
    # B dropped its own outdated issue and kept A's.
    assert stale_a in issues and stale_b not in issues
    assert ids_b.missing_issue("6") in issues
    await _sync(hass, entry_a)
    issues = _issues(hass)
    assert stale_a not in issues
    assert ids_b.missing_issue("6") in issues


async def test_reload_of_one_entry_keeps_the_other_entrys_issues(
    hass: HomeAssistant, two_entries: tuple[MockConfigEntry, MockConfigEntry]
) -> None:
    # #35: entry B's setup deleted entry A's certificate issue.
    entry_a, entry_b = two_entries
    async_create_certificate_issue(hass, entry_ids(entry_a))
    async_create_certificate_issue(hass, entry_ids(entry_b))
    assert await hass.config_entries.async_reload(entry_b.entry_id)
    await hass.async_block_till_done()
    issues = _issues(hass)
    assert ISSUE_CERTIFICATE_CHANGED in issues
    # B's own setup succeeded, so only its own certificate issue went.
    assert f"{ISSUE_CERTIFICATE_CHANGED}_{entry_b.entry_id}" not in issues


async def test_remove_entry_cleans_only_its_own(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
) -> None:
    entry_a, entry_b = two_entries
    await _sync(hass, entry_a)
    await _sync(hass, entry_b)
    for entry in (entry_a, entry_b):
        async_create_certificate_issue(hass, entry_ids(entry))
        async_sync_unknown_fabric_issue(
            hass, ["Example Guest Fabric"], [], entry_ids(entry)
        )
        await entry.runtime_data.store.async_set_last_missing(["1"])
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_MATTER_UNAVAILABLE,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_MATTER_UNAVAILABLE,
    )
    await hass.async_block_till_done()
    key_a, key_b = (f"{DOMAIN}.{e.entry_id}" for e in (entry_a, entry_b))
    assert key_a in hass_storage and key_b in hass_storage

    assert await hass.config_entries.async_remove(entry_b.entry_id)
    await hass.async_block_till_done()
    issues = _issues(hass)
    assert not any(i.endswith(entry_b.entry_id) for i in issues)
    assert {ISSUE_CERTIFICATE_CHANGED, ISSUE_MATTER_UNAVAILABLE} <= issues
    assert f"{ISSUE_UNKNOWN_FABRIC}_{entry_b.entry_id}" not in issues
    assert ISSUE_UNKNOWN_FABRIC in issues
    notes = _notifications(hass)
    assert NOTIFICATION_ID in notes
    assert not any(n.endswith(entry_b.entry_id) for n in notes)
    assert key_b not in hass_storage and key_a in hass_storage

    # The last entry also takes the Matter issue (it belongs to no entry).
    assert await hass.config_entries.async_remove(entry_a.entry_id)
    await hass.async_block_till_done()
    assert _issues(hass) == set()
    assert NOTIFICATION_ID not in _notifications(hass)


# ------------------------------------------------------------ write refusals


@pytest.mark.parametrize("scope_b", [None])
async def test_unscoped_entry_next_to_another_is_report_only(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    unifi_b: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    entry_a, entry_b = two_entries
    hass.config_entries.async_update_entry(
        entry_b, options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True}
    )
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"thread_scope_{entry_b.entry_id}"
    )
    assert issue is not None
    assert issue.translation_key == "thread_scope_required"
    assert issue.translation_placeholders == {"entry": TITLE_B}
    # Entry A has its own scope and stays write capable.
    assert ir.async_get(hass).async_get_issue(DOMAIN, "thread_scope") is None

    report = await _sync(hass, entry_b)
    # Node 6 reports BARN, which no entry claims: its owner is unknown.
    globe = _devices(report)["Globe lamp"]
    assert globe["state"] == MatchState.SKIPPED.value
    assert globe["reason"] == SkipReason.SCOPE_UNKNOWN.value
    assert report["missing"] == 0
    assert not any(i.startswith("missing_device_") for i in _issues(hass))

    with pytest.raises(ServiceValidationError) as err:
        await _sync(hass, entry_b, dry_run=False, confirm=True)
    assert err.value.translation_key == "thread_scope_required"
    auto = entry_b.runtime_data.auto_sync
    await auto.async_run()
    assert auto.state.adds_off_reason == ADDS_OFF_SCOPE
    assert auto.state.result == "report"
    assert "add" not in unifi_b.calls
    assert fake_matter_client.open_calls == []


@pytest.mark.parametrize("scope_b", [HOME])
async def test_shared_scope_refuses_writes_for_both(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    fake_matter_client: FakeMatterClient,
) -> None:
    entry_a, entry_b = two_entries
    _set_network(fake_matter_client, 6, HOME)
    for entry in (entry_a, entry_b):
        hass.config_entries.async_update_entry(
            entry, options={CONF_WRITE_MODE: WRITE_MODE_API}
        )
        with pytest.raises(ServiceValidationError) as err:
            await _sync(hass, entry, dry_run=False, confirm=True)
        assert err.value.translation_key == "thread_scope_shared"
    report = await _sync(hass, entry_a)
    globe = _devices(report)["Globe lamp"]
    assert globe["reason"] == SkipReason.SCOPE_SHARED.value
    assert fake_matter_client.open_calls == []


async def test_node_without_network_name_is_never_added(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    single_auto_observation: None,
) -> None:
    entry_a, _ = two_entries
    _set_network(fake_matter_client, 6, None)
    hass.config_entries.async_update_entry(
        entry_a, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    response = await _sync(hass, entry_a, dry_run=False, confirm=True)
    assert response["results"] == []
    assert _devices(response)["Globe lamp"]["reason"] == "thread_scope_unknown"
    assert "add" not in fake_unifi.calls
    assert fake_matter_client.open_calls == []


async def test_targeted_device_of_another_network_is_not_added(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    ha_nodes: dict[int, str],
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    entry_a, _ = two_entries
    hass.config_entries.async_update_entry(
        entry_a, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    response = await _sync(
        hass, entry_a, dry_run=False, confirm=True, device_id=ha_nodes[6]
    )
    assert [r["outcome"] for r in response["results"]] == ["not_missing"]
    assert "Thread network scope" in response["results"][0]["message"]
    assert fake_matter_client.open_calls == []
    dry = await _sync(hass, entry_a, device_id=ha_nodes[6])
    assert dry["devices"] == []
    assert dry["out_of_scope"] == 1


async def test_owned_node_is_still_added_with_two_entries(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    unifi_b: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    # The scope must not block the normal case: entry B owns node 6.
    _, entry_b = two_entries
    hass.config_entries.async_update_entry(
        entry_b, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    response = await _sync(hass, entry_b, dry_run=False, confirm=True)
    assert [r["outcome"] for r in response["results"]] == ["added"]
    assert [c[0] for c in fake_matter_client.open_calls] == [6]


# ---------------------------------------------------------- the global lock


async def test_one_write_at_a_time_across_entries(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    entry_a, entry_b = two_entries
    hass.config_entries.async_update_entry(
        entry_b,
        options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_ALLOW_FABRIC_REMOVAL: True},
    )
    manager_b = entry_b.runtime_data.sync_manager
    async with entry_a.runtime_data.sync_manager.async_exclusive():
        with pytest.raises(ServiceValidationError) as err:
            await manager_b.async_apply(None, confirm=True)
        assert err.value.translation_key == "write_running_elsewhere"
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "generate_share_code",
                {"device_id": ha_nodes[6], "confirm": True},
                blocking=True,
                return_response=True,
            )
        assert err.value.translation_key == "write_running_elsewhere"
        with pytest.raises(ServiceValidationError) as err:
            await manager_b.async_remove_stale_fabric(
                ha_nodes[6], confirm=True, dry_run=False
            )
        assert err.value.translation_key == "write_running_elsewhere"
        # Reports of the other entry keep running.
        assert (await _sync(hass, entry_b))["missing"] == 1
    assert fake_matter_client.open_calls == []
    # Free again afterwards.
    async with manager_b.async_exclusive():
        pass


# ------------------------------------------------------------- the actions


async def test_actions_refuse_an_ambiguous_entry(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    ha_nodes: dict[int, str],
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    entry_a, entry_b = two_entries
    for service, data in (
        ("sync", {}),
        ("doctor", {}),
    ):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN, service, data, blocking=True, return_response=True
            )
        assert err.value.translation_key == "entry_ambiguous"
    # A device on exactly one entry's network names that entry.
    report = await _sync(hass, device_id=ha_nodes[6])
    assert set(_devices(report)) == {"Globe lamp"}
    assert entry_b.runtime_data.coordinator.data is None
    # A device without a network name belongs to no entry for sure.
    _set_network(fake_matter_client, 1, None)
    with pytest.raises(ServiceValidationError) as err:
        await _sync(hass, device_id=ha_nodes[1])
    assert err.value.translation_key == "entry_ambiguous"
    with pytest.raises(ServiceValidationError) as err:
        await _sync(hass, device_id="not-a-device")
    assert err.value.translation_key == "device_not_matter"
    with pytest.raises(ServiceValidationError) as err:
        await _sync(hass, matter_entry)
    assert err.value.translation_key == "entry_not_found"
    response = await hass.services.async_call(
        DOMAIN,
        "doctor",
        {"config_entry_id": entry_b.entry_id},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    assert f"unifi_matter_sync_doctor_{entry_b.entry_id}" in _notifications(hass)
    await hass.config_entries.async_unload(entry_b.entry_id)
    with pytest.raises(ServiceValidationError) as err:
        await _sync(hass, entry_b)
    assert err.value.translation_key == "not_loaded"
    assert entry_a.state is ConfigEntryState.LOADED


async def test_guide_and_fabric_removal_respect_the_scope(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    ha_nodes: dict[int, str],
) -> None:
    entry_a, _ = two_entries
    hass.config_entries.async_update_entry(
        entry_a, options={OPT_ALLOW_FABRIC_REMOVAL: True}
    )
    # A report binds the store to the Matter fabric, as removal requires.
    await _sync(hass, entry_a)
    guide = await hass.services.async_call(
        DOMAIN,
        "guide_sleepy_device",
        {"config_entry_id": entry_a.entry_id, "device_id": ha_nodes[6]},
        blocking=True,
        return_response=True,
    )
    assert guide is not None
    assert guide["eligible"] is False
    assert guide["reason"] == "thread_scope"
    with (
        patch.object(
            sync_module.matter_source, "fabric_removal_supported", return_value=True
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await hass.services.async_call(
            DOMAIN,
            "remove_stale_fabric",
            {
                "config_entry_id": entry_a.entry_id,
                "device_id": ha_nodes[6],
                "confirm": True,
                "dry_run": True,
            },
            blocking=True,
            return_response=True,
        )
    assert err.value.translation_key == "remove_fabric_out_of_scope"


# ------------------------------------------- entities, health, diagnostics


async def test_entities_and_health_show_the_right_entry(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    fake_unifi: FakeUnifiClient,
) -> None:
    entry_a, entry_b = two_entries
    registry = er.async_get(hass)

    def entity_id(entry: MockConfigEntry, key: str) -> str | None:
        return registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}")

    # Entry A keeps the original entity ids; entry B's carry its label.
    assert (
        entity_id(entry_a, "missing_in_unifi")
        == "sensor.unifi_matter_sync_missing_in_unifi"
    )
    assert entity_id(entry_a, "thread_channel") == "sensor.thread_network_channel"
    assert entity_id(entry_b, "missing_in_unifi") == (
        "sensor.unifi_matter_sync_barn_missing_in_unifi"
    )
    assert entity_id(entry_b, "thread_channel") == "sensor.thread_network_barn_channel"
    # Entry A is scoped to HOME: its network sensors leave BARN out.
    fake_unifi.thread_networks = fixture_thread_networks()
    await entry_a.runtime_data.health.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get("sensor.thread_network_channel")
    assert state is not None
    assert [n["name"] for n in state.attributes["networks"]] == [HOME]
    assert state.attributes["network_name"] == HOME


async def test_diagnostics_per_entry_without_names(
    hass: HomeAssistant, two_entries: tuple[MockConfigEntry, MockConfigEntry]
) -> None:
    entry_a, entry_b = two_entries
    await _sync(hass, entry_b)
    diag = await async_get_config_entry_diagnostics(hass, entry_b)
    assert diag["scope"] == {
        "thread_network_set": True,
        "other_entries": 1,
        "ids_carry_entry": True,
        "write_block": None,
        "out_of_scope_last_report": 7,
    }
    text = json.dumps(diag)
    assert BARN not in text and HOME not in text and "Barn" not in text
    diag_a = await async_get_config_entry_diagnostics(hass, entry_a)
    assert diag_a["scope"]["ids_carry_entry"] is False


@pytest.mark.parametrize("scope_b", [None])
async def test_doctor_reports_the_scope(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    fake_unifi: FakeUnifiClient,
) -> None:
    entry_a, entry_b = two_entries
    fake_unifi.thread_networks = fixture_thread_networks()

    async def check(entry: MockConfigEntry) -> dict[str, Any]:
        response = await hass.services.async_call(
            DOMAIN,
            "doctor",
            {"config_entry_id": entry.entry_id},
            blocking=True,
            return_response=True,
        )
        assert response is not None
        return next(c for c in response["checks"] if c["key"] == "thread_scope")

    assert (await check(entry_b))["status"] == "problem"
    result = await check(entry_a)
    assert result["status"] == "ok"
    assert "7 Matter Thread node(s) report it" in result["detail"]
    assert HOME not in result["detail"]
    # UniFi no longer lists the chosen network: a warning.
    fake_unifi.thread_networks = []
    assert (await check(entry_a))["status"] == "warning"


# ------------------------------------------------------------- mutations

MUTANTS: dict[str, Callable[[], Any]] = {
    # Scope ignore: every node of the fabric is compared again.
    "scope_not_applied": lambda: patch.object(
        sync_module, "split_nodes", lambda nodes, view: (list(nodes), [])
    ),
    # Ambiguity refusal: the first entry is guessed, as before issue 16.
    "first_entry_guessed": lambda: patch.object(
        services,
        "other_entries",
        lambda hass, entry_id: hass.config_entries.async_entries(DOMAIN)[:1],
    ),
    # Per entry cleanup: an entry claims every issue of the domain.
    "cleanup_not_scoped": lambda: patch.object(
        EntryIds, "owns_issue", lambda self, issue_id: True
    ),
    # Global add lock: every entry gets a lock of its own.
    "lock_per_entry": lambda: patch.object(
        sync_module, "write_lock", lambda hass: __import__("asyncio").Lock()
    ),
}


@contextmanager
def _mutant(name: str | None) -> Iterator[None]:
    with ExitStack() as stack:
        if name is not None:
            stack.enter_context(MUTANTS[name]())
        yield


async def _guards_hold(
    hass: HomeAssistant, entry_a: MockConfigEntry, entry_b: MockConfigEntry
) -> dict[str, bool]:
    """Return per guard whether it held."""
    held: dict[str, bool] = {}
    held["scope"] = (await _sync(hass, entry_a))["missing"] == 0
    try:
        await _sync(hass)
    except ServiceValidationError as err:
        held["ambiguity"] = err.translation_key == "entry_ambiguous"
    else:
        held["ambiguity"] = False
    try:
        async with (
            entry_a.runtime_data.sync_manager.async_exclusive(),
            entry_b.runtime_data.sync_manager.async_exclusive(),
        ):
            held["lock"] = False
    except ServiceValidationError:
        held["lock"] = True
    async_create_certificate_issue(hass, entry_ids(entry_a))
    assert await hass.config_entries.async_remove(entry_b.entry_id)
    await hass.async_block_till_done()
    held["cleanup"] = ISSUE_CERTIFICATE_CHANGED in _issues(hass)
    return held


@pytest.mark.parametrize("mutant", [None, *MUTANTS])
async def test_mutants_break_a_guard(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    mutant: str | None,
) -> None:
    entry_a, entry_b = two_entries
    with _mutant(mutant):
        held = await _guards_hold(hass, entry_a, entry_b)
    broken = {name for name, ok in held.items() if not ok}
    expected = {
        None: set(),
        "scope_not_applied": {"scope"},
        "first_entry_guessed": {"ambiguity"},
        "cleanup_not_scoped": {"cleanup"},
        "lock_per_entry": {"lock"},
    }[mutant]
    assert broken == expected


# ----------------------------------------------------------- late changes


@pytest.mark.parametrize(
    ("blocks", "opened"),
    [
        # Another entry appeared after the write check, before the plan.
        ([None, "thread_scope_required"], False),
        # ... or after the plan, right before the window.
        ([None, None, "thread_scope_required"], False),
        ([None, None, None], True),
    ],
)
async def test_scope_is_checked_again_before_the_window(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    blocks: list[str | None],
    opened: bool,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    manager = setup_integration.runtime_data.sync_manager
    with patch.object(
        type(manager), "scope_write_block", side_effect=[*blocks, None, None, None]
    ):
        applied = await manager.async_apply(None, confirm=True)
    assert bool(fake_matter_client.open_calls) is opened
    if not opened and len(blocks) == 2:
        assert "Thread network" in (applied.report.blocked_reason or "")


async def test_share_without_any_entry_uses_the_global_lock(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    call = {"device_id": ha_nodes[1], "confirm": True}
    async with sync_module.async_global_exclusive(hass):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN, "generate_share_code", call, blocking=True, return_response=True
            )
        assert err.value.translation_key == "write_running_elsewhere"
    response = await hass.services.async_call(
        DOMAIN, "generate_share_code", call, blocking=True, return_response=True
    )
    assert response is not None and response["manual_code"]
    assert [c[0] for c in fake_matter_client.open_calls] == [1]


@pytest.mark.parametrize("scope_b", [HOME])
async def test_doctor_reports_a_shared_scope(
    hass: HomeAssistant, two_entries: tuple[MockConfigEntry, MockConfigEntry]
) -> None:
    _, entry_b = two_entries
    response = await hass.services.async_call(
        DOMAIN,
        "doctor",
        {"config_entry_id": entry_b.entry_id},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    check = next(c for c in response["checks"] if c["key"] == "thread_scope")
    assert check["status"] == "problem"
    assert "same Thread network" in check["detail"]


async def test_device_without_a_matter_node_is_refused(
    hass: HomeAssistant,
    two_entries: tuple[MockConfigEntry, MockConfigEntry],
    matter_entry: MockConfigEntry,
) -> None:
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=matter_entry.entry_id,
        identifiers={("matter", f"deviceid_{FAKE_FABRIC}-{77:016X}-MatterNodeDevice")},
    )
    with pytest.raises(ServiceValidationError) as err:
        await _sync(hass, device_id=device.id)
    assert err.value.translation_key == "device_not_matter"
