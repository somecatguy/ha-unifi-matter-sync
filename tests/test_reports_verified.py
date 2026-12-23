"""Reports verified tier: reports run, writes need the exact version binding.

A reports verified version (endpoints._READ_CHECKED) is injected by patching
the module globals, because the shipped tuple is empty until a version comes
with its sanitized raw capture fixtures.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync import doctor, sync
from custom_components.unifi_matter_sync.const import (
    AUTO_NOTIFICATION_ID,
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_UNTESTED_VERSION,
    ISSUE_UNTESTED_VERSION_WRITE,
    ISSUE_UNTESTED_VERSION_WRITE_REPORTS_VERIFIED,
    NOTIFICATION_ID,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    OPT_HEALTH_POLLING,
    OPT_MANUAL_MAPPINGS,
    OPT_NAME_SYNC,
    OPT_UNTESTED_WRITE_CONFIRMED,
    OPT_UNTESTED_WRITE_VERSION,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.sync import SyncManager
from custom_components.unifi_matter_sync.unifi.api import UnifiConnectionError

from .fakes import FakeMatterClient, FakeUnifiClient, commissioned_nodes
from .test_options_prefill import initial_data, serialize

VERIFIED = "11.9.999"
FIVE = timedelta(minutes=5)
HOUR = timedelta(hours=1)

pytestmark = pytest.mark.usefixtures("single_auto_observation")


@pytest.fixture
def reports_verified(
    monkeypatch: pytest.MonkeyPatch, fake_unifi: FakeUnifiClient
) -> None:
    """Make VERIFIED a reports verified version and the console run it."""
    monkeypatch.setattr(sync, "READ_CHECKED_NETWORK_VERSIONS", frozenset({VERIFIED}))
    monkeypatch.setattr(doctor, "READ_CHECKED_NETWORK_VERSIONS", frozenset({VERIFIED}))
    fake_unifi.version = VERIFIED


async def _set(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _auto_writes(
    hass: HomeAssistant, entry: MockConfigEntry, **options: Any
) -> None:
    """Write mode api, automatic sync and name sync on, two name renames due."""
    await _set(
        hass,
        entry,
        **{
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_AUTO_SYNC: True,
            OPT_NAME_SYNC: True,
            OPT_HEALTH_POLLING: False,
            OPT_MANUAL_MAPPINGS: {"1": "1000001", "2": "1000002"},
            **options,
        },
    )


def _note(hass: HomeAssistant, notification_id: str) -> dict[str, Any] | None:
    return pn._async_get_or_create_notifications(hass).get(notification_id)


@pytest.mark.usefixtures("reports_verified")
async def test_unbound_write_toggle_never_writes_on_an_automatic_run(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # The owner case: write toggle on but never bound, report toggle off.
    await _auto_writes(
        hass,
        setup_integration,
        **{
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_ALLOW_UNTESTED_VERSION: False,
        },
    )
    await _advance(hass, freezer, FIVE)
    auto = setup_integration.runtime_data.auto_sync
    assert auto.state.result == "blocked"
    report = setup_integration.runtime_data.coordinator.data
    assert report.controller_version == VERIFIED
    assert "exactly this version" in report.blocked_reason
    # No add, no commissioning window, no name PUT.
    assert "add" not in fake_unifi.calls
    assert "set_name" not in fake_unifi.calls
    assert fake_unifi.name_calls == []
    assert fake_matter_client.open_calls == []
    # Never bound automatically, and the toggle is left as the user set it.
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options
    assert setup_integration.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is True
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION) is None
    issue = registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE)
    assert issue is not None
    assert issue.translation_key == ISSUE_UNTESTED_VERSION_WRITE_REPORTS_VERIFIED

    # Later intervals stay blocked, never bind, and do not notify again.
    assert _note(hass, NOTIFICATION_ID) is not None
    pn.async_dismiss(hass, NOTIFICATION_ID)
    for _ in range(3):
        await _advance(hass, freezer, HOUR)
        assert auto.state.result == "blocked"
        assert _note(hass, NOTIFICATION_ID) is None
        assert _note(hass, AUTO_NOTIFICATION_ID) is None
    assert "add" not in fake_unifi.calls
    assert fake_unifi.name_calls == []
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options


@pytest.mark.usefixtures("reports_verified")
async def test_write_toggle_off_never_writes(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _auto_writes(hass, setup_integration)
    await _advance(hass, freezer, FIVE)
    assert setup_integration.runtime_data.auto_sync.state.result == "blocked"
    assert "add" not in fake_unifi.calls
    assert fake_unifi.name_calls == []
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options


@pytest.mark.usefixtures("reports_verified")
async def test_write_toggle_bound_to_exactly_this_version_writes(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _auto_writes(
        hass,
        setup_integration,
        **{
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_UNTESTED_WRITE_VERSION: VERIFIED,
            OPT_UNTESTED_WRITE_CONFIRMED: VERIFIED,
        },
    )
    await _advance(hass, freezer, FIVE)
    assert setup_integration.runtime_data.auto_sync.state.result == "added"
    assert len(fake_unifi.add_names) == 1
    assert len(fake_unifi.name_calls) == 2
    assert setup_integration.options[OPT_UNTESTED_WRITE_VERSION] == VERIFIED
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE) is None
    )


@pytest.mark.usefixtures("reports_verified")
async def test_write_toggle_bound_to_another_version_switches_off(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _auto_writes(
        hass,
        setup_integration,
        **{
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_UNTESTED_WRITE_VERSION: "11.9.1",
            OPT_UNTESTED_WRITE_CONFIRMED: "11.9.1",
        },
    )
    await _advance(hass, freezer, FIVE)
    assert "add" not in fake_unifi.calls
    assert fake_unifi.name_calls == []
    assert setup_integration.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is False
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options
    assert OPT_UNTESTED_WRITE_CONFIRMED not in setup_integration.options


@pytest.mark.usefixtures("reports_verified")
async def test_sync_bound_but_unconfirmed_toggle_never_writes(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # A binding from before the confirm marker existed does not count.
    await _auto_writes(
        hass,
        setup_integration,
        **{
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_UNTESTED_WRITE_VERSION: VERIFIED,
        },
    )
    await _advance(hass, freezer, FIVE)
    assert setup_integration.runtime_data.auto_sync.state.result == "blocked"
    assert "add" not in fake_unifi.calls
    assert fake_unifi.name_calls == []
    assert fake_matter_client.open_calls == []
    assert OPT_UNTESTED_WRITE_CONFIRMED not in setup_integration.options
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE)
    assert issue is not None
    assert issue.translation_key == ISSUE_UNTESTED_VERSION_WRITE_REPORTS_VERIFIED


async def test_write_block_without_a_version_blocks(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    # A report without a controller version never counts as bound.
    await _set(hass, setup_integration, **{OPT_ALLOW_UNTESTED_VERSION_WRITE: True})
    manager = setup_integration.runtime_data.sync_manager
    assert manager._untested_write_block(None) is not None
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options
    assert OPT_UNTESTED_WRITE_CONFIRMED not in setup_integration.options


@pytest.mark.usefixtures("reports_verified")
async def test_manual_report_runs_without_the_untested_toggle(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    registry = ir.async_get(hass)
    # An issue left from before the version moved into this tier is cleaned.
    fake_unifi.version = "11.9.998"
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION)
    fake_unifi.version = VERIFIED
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    report = setup_integration.runtime_data.coordinator.data
    assert not report.blocked_reason
    assert report.missing_count == 1
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION) is None
    assert "add" not in fake_unifi.calls


async def test_untested_issue_lists_the_reports_verified_versions(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync, "READ_CHECKED_NETWORK_VERSIONS", frozenset({VERIFIED}))
    fake_unifi.version = "12.0.1"
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION)
    assert issue is not None
    assert issue.translation_placeholders is not None
    tested = issue.translation_placeholders["tested"]
    assert VERIFIED in tested
    assert "11.0.104" in tested


async def _doctor(hass: HomeAssistant) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "doctor", {}, blocking=True, return_response=True
    )
    assert response is not None
    checks = {c["key"]: c for c in response["checks"]}
    return dict(checks["network_version"])


@pytest.mark.usefixtures("reports_verified")
@pytest.mark.parametrize("bound", [False, True])
async def test_doctor_reports_verified_branch(
    hass: HomeAssistant, setup_integration: MockConfigEntry, bound: bool
) -> None:
    options: dict[str, Any] = {OPT_ALLOW_UNTESTED_VERSION_WRITE: True}
    if bound:
        options[OPT_UNTESTED_WRITE_VERSION] = VERIFIED
        options[OPT_UNTESTED_WRITE_CONFIRMED] = VERIFIED
    await _set(hass, setup_integration, **options)
    check = await _doctor(hass)
    assert check["status"] == "warning"
    assert "reports verified" in check["detail"]
    assert ("bound to it" in check["detail"]) is bound
    assert ("blocked" in check["detail"]) is not bound


async def _open(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(  # type: ignore[no-any-return]
        result["flow_id"], {"next_step_id": "settings"}
    )


def _toggle_on() -> dict[str, Any]:
    return {"advanced": {OPT_ALLOW_UNTESTED_VERSION_WRITE: True}}


@pytest.mark.usefixtures("reports_verified")
async def test_options_bind_the_write_toggle_to_the_confirmed_version(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = setup_integration
    await _auto_writes(hass, entry)
    await _advance(hass, freezer, FIVE)
    auto = entry.runtime_data.auto_sync
    assert auto.state.result == "blocked"
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE)

    form = await _open(hass, entry)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], _toggle_on()
    )
    assert result["step_id"] == "confirm_risky"
    risks = result["description_placeholders"]["risks"]
    assert f"UniFi Network {VERIFIED}" in risks
    assert "{version}" not in risks
    # Nothing is bound before the user confirms.
    assert OPT_UNTESTED_WRITE_VERSION not in entry.options
    assert OPT_UNTESTED_WRITE_CONFIRMED not in entry.options
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"confirm_risky": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is True
    assert entry.options[OPT_UNTESTED_WRITE_VERSION] == VERIFIED
    assert entry.options[OPT_UNTESTED_WRITE_CONFIRMED] == VERIFIED

    await _advance(hass, freezer, HOUR)
    assert auto.state.result == "added"
    assert len(fake_unifi.add_names) == 1
    assert registry.async_get_issue(DOMAIN, ISSUE_UNTESTED_VERSION_WRITE) is None


@pytest.mark.usefixtures("reports_verified")
@pytest.mark.parametrize(
    "case", ["read_error", "bad_version", "unloaded", "busy", "timeout"]
)
async def test_options_refuse_the_write_toggle_without_a_readable_version(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    entry = setup_integration
    await _set(hass, entry, **{OPT_AUTO_SYNC: True, OPT_HEALTH_POLLING: False})
    if case == "read_error":
        fake_unifi.info_exc = UnifiConnectionError("down")
    elif case == "bad_version":
        fake_unifi.version = "11.x"
    elif case == "unloaded":
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    elif case == "busy":
        monkeypatch.setattr(SyncManager, "busy", property(lambda self: True))
    else:
        monkeypatch.setattr(
            fake_unifi,
            "async_get_controller_info",
            AsyncMock(side_effect=TimeoutError),
        )
    form = await _open(hass, entry)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {"sync": {OPT_AUTO_SYNC: False}, **_toggle_on()},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "settings"
    assert result["errors"] == {"base": "untested_write_version_unknown"}
    assert entry.options.get(OPT_ALLOW_UNTESTED_VERSION_WRITE) is not True
    assert OPT_UNTESTED_WRITE_VERSION not in entry.options
    assert OPT_UNTESTED_WRITE_CONFIRMED not in entry.options
    # The form keeps what was typed.
    shown = initial_data(serialize(result))
    assert shown["advanced"][OPT_ALLOW_UNTESTED_VERSION_WRITE] is True
    assert shown["sync"][OPT_AUTO_SYNC] is False
    assert entry.options[OPT_AUTO_SYNC] is True


@pytest.mark.usefixtures("reports_verified")
async def test_unconfirmed_toggle_shows_off_and_saving_it_on_binds(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    entry = setup_integration
    # A binding from before the confirm marker: on, bound, never confirmed.
    await _set(
        hass,
        entry,
        **{
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_UNTESTED_WRITE_VERSION: VERIFIED,
        },
    )
    form = await _open(hass, entry)
    submitted = initial_data(serialize(form))
    assert submitted["advanced"][OPT_ALLOW_UNTESTED_VERSION_WRITE] is False
    # Saving it unchanged leaves it off, fail safe.
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], submitted
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is False
    assert OPT_UNTESTED_WRITE_VERSION not in entry.options
    # Switching it on asks, reads the version and binds it once confirmed.
    form = await _open(hass, entry)
    submitted = initial_data(serialize(form))
    submitted["advanced"][OPT_ALLOW_UNTESTED_VERSION_WRITE] = True
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], submitted
    )
    assert result["step_id"] == "confirm_risky"
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"confirm_risky": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is True
    assert entry.options[OPT_UNTESTED_WRITE_VERSION] == VERIFIED
    assert entry.options[OPT_UNTESTED_WRITE_CONFIRMED] == VERIFIED


@pytest.mark.usefixtures("reports_verified")
async def test_version_changed_before_confirm_switches_off(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = setup_integration
    # The report toggle lets the run reach the write gate on 11.9.998.
    await _auto_writes(hass, entry, **{OPT_ALLOW_UNTESTED_VERSION: True})
    form = await _open(hass, entry)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], _toggle_on()
    )
    assert result["step_id"] == "confirm_risky"
    # The console moves to another version before the user confirms.
    fake_unifi.version = "11.9.998"
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"confirm_risky": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[OPT_UNTESTED_WRITE_CONFIRMED] == VERIFIED
    await _advance(hass, freezer, FIVE)
    assert entry.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is False
    assert OPT_UNTESTED_WRITE_VERSION not in entry.options
    assert OPT_UNTESTED_WRITE_CONFIRMED not in entry.options
    assert "add" not in fake_unifi.calls
    assert fake_unifi.name_calls == []


# Manual writes on a reports verified version: the toggle on but unbound (the
# owner case), or bound without the confirm marker (a binding from before),
# never lets a manual call write.
UNCONFIRMED = [
    pytest.param({}, id="unbound"),
    pytest.param({OPT_UNTESTED_WRITE_VERSION: VERIFIED}, id="bound_unconfirmed"),
]


@pytest.mark.usefixtures("reports_verified")
@pytest.mark.parametrize("binding", UNCONFIRMED)
async def test_manual_sync_names_is_refused_with_the_toggle_on_and_unbound(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    binding: dict[str, Any],
) -> None:
    entry = setup_integration
    fake_unifi.matter_nodes = commissioned_nodes(fake_unifi.clients)
    await _set(
        hass,
        entry,
        **{
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_NAME_SYNC: True,
            OPT_MANUAL_MAPPINGS: {"1": "1000001", "2": "1000002"},
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            **binding,
        },
    )
    preview = await hass.services.async_call(
        DOMAIN, "sync_names", {}, blocking=True, return_response=True
    )
    assert preview is not None
    assert preview["result"] == "would_rename"
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "sync_names",
            {"dry_run": False, "confirm": True},
            blocking=True,
            return_response=True,
        )
    assert err.value.translation_key == "name_sync_blocked"
    assert fake_unifi.name_calls == []
    assert "set_name" not in fake_unifi.calls
    assert entry.options.get(OPT_UNTESTED_WRITE_VERSION) == binding.get(
        OPT_UNTESTED_WRITE_VERSION
    )
    assert OPT_UNTESTED_WRITE_CONFIRMED not in entry.options
    assert entry.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is True


@pytest.mark.usefixtures("reports_verified")
@pytest.mark.parametrize("binding", UNCONFIRMED)
async def test_manual_apply_is_refused_with_the_toggle_on_and_unbound(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    binding: dict[str, Any],
) -> None:
    entry = setup_integration
    await _set(
        hass,
        entry,
        **{
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            **binding,
        },
    )
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"dry_run": False, "confirm": True},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    assert "exactly this version" in str(response["blocked_reason"])
    assert response["results"] == []
    assert "add" not in fake_unifi.calls
    assert fake_unifi.add_names == []
    assert fake_matter_client.open_calls == []
    assert entry.options.get(OPT_UNTESTED_WRITE_VERSION) == binding.get(
        OPT_UNTESTED_WRITE_VERSION
    )
    assert OPT_UNTESTED_WRITE_CONFIRMED not in entry.options
