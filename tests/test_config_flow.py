"""Config flow, reauth and options flow tests."""

from __future__ import annotations

from collections.abc import Iterator
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
)

from custom_components.unifi_matter_sync.const import (
    CONF_FINGERPRINT,
    CONF_SITE,
    CONF_THREAD_NETWORK,
    CONF_WRITE_MODE,
    DOMAIN,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_HEALTH_INTERVAL,
    OPT_HEALTH_POLLING,
    OPT_IGNORED_DEVICES,
    OPT_MANUAL_MAPPINGS,
    OPT_NOTIFY_SERVICE,
    OPT_SLEEPY_MODELS,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from custom_components.unifi_matter_sync.unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
)

from .conftest import CONTROLLER_ID
from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_PASSWORD,
    OTHER_FINGERPRINT,
    FakeMatterClient,
    FakeUnifiClient,
    configure_confirming,
    fixture_thread_clients,
    flat_schema,
)

USER_INPUT = {
    CONF_HOST: "192.0.2.1",
    CONF_PORT: 443,
    CONF_USERNAME: "ha-matter-sync",
    CONF_PASSWORD: FAKE_PASSWORD,
    CONF_SITE: "default",
}
FLOW = "custom_components.unifi_matter_sync.config_flow"


@pytest.fixture
def flow_unifi() -> Iterator[FakeUnifiClient]:
    client = FakeUnifiClient(fixture_thread_clients())
    with patch(f"{FLOW}.async_create_unifi_client", return_value=client):
        yield client


@pytest.fixture
def fetch_fp() -> Iterator[AsyncMock]:
    with patch(
        f"{FLOW}.async_fetch_fingerprint", AsyncMock(return_value=FAKE_FINGERPRINT)
    ) as mock:
        yield mock


async def _start(hass: HomeAssistant) -> dict:  # type: ignore[type-arg]
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_matter_not_loaded_aborts(hass: HomeAssistant) -> None:
    mock_integration(hass, MockModule("matter"))
    result = await _start(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "matter_not_loaded"


async def test_full_success(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["description_placeholders"] is None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["step_id"] == "fingerprint"
    assert result["description_placeholders"]["fingerprint"].startswith("AB:AB:")
    # Not confirming keeps the form open and never logs in.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"confirm_fingerprint": False}
    )
    assert result["errors"] == {"base": "fingerprint_not_confirmed"}
    assert flow_unifi.calls == []
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=FakeUnifiClient(),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"confirm_fingerprint": True}
        )
        # Issue 16: the Thread network scope step follows the login. UniFi
        # lists no network here, so "all Thread networks" is the default.
        assert result["step_id"] == "scope"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == CONTROLLER_ID
    # A first entry keeps the original title, ids and names (no label).
    assert result["title"] == "UniFi Matter Sync"
    assert result["data"] == {
        **USER_INPUT,
        CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY,
        CONF_FINGERPRINT: FAKE_FINGERPRINT,
        CONF_THREAD_NETWORK: None,
    }
    # The Thread network list is read in the same session as the login.
    assert flow_unifi.calls == ["login", "info", "list", "networks", "close"]


async def test_same_console_and_site_aborts(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    # Issue 16 replaced the single entry rule of #35: more than one entry is
    # allowed, but the same console and site never twice (unique id).
    config_entry.add_to_hass(hass)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"confirm_fingerprint": True}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_manifest_allows_several_entries() -> None:
    # Issue 16: single_config_entry (#35) is gone again.
    from custom_components.unifi_matter_sync.const import DOMAIN as D

    manifest = json.loads(
        (
            Path(__file__).parents[1] / "custom_components" / D / "manifest.json"
        ).read_text()
    )
    assert "single_config_entry" not in manifest


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (UnifiAuthError(), "invalid_auth"),
        (UnifiConnectionError(), "cannot_connect"),
        (UnifiCertificateChanged(), "certificate_mismatch"),
        (RuntimeError(), "unknown"),
    ],
)
async def test_validation_errors(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
    exc: Exception,
    error: str,
) -> None:
    flow_unifi.login_exc = exc
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"confirm_fingerprint": True}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}
    assert flow_unifi.closed


@pytest.mark.parametrize(
    ("exc", "error"),
    [(UnifiConnectionError(), "cannot_connect"), (RuntimeError(), "unknown")],
)
async def test_fingerprint_fetch_errors(
    hass: HomeAssistant, matter_entry: MockConfigEntry, exc: Exception, error: str
) -> None:
    with patch(f"{FLOW}.async_fetch_fingerprint", AsyncMock(side_effect=exc)):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )
    assert result["errors"] == {"base": error}


async def _start_reauth(hass: HomeAssistant, entry: MockConfigEntry) -> dict:  # type: ignore[type-arg]
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    return result


async def test_reauth_same_fingerprint(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    config_entry.add_to_hass(hass)
    result = await _start_reauth(hass, config_entry)
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=FakeUnifiClient(),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "ha-matter-sync", CONF_PASSWORD: "new-fake"},
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_PASSWORD] == "new-fake"


async def test_reauth_fingerprint_changed_requires_confirmation(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
) -> None:
    config_entry.add_to_hass(hass)
    result = await _start_reauth(hass, config_entry)
    with patch(
        f"{FLOW}.async_fetch_fingerprint", AsyncMock(return_value=OTHER_FINGERPRINT)
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "ha-matter-sync", CONF_PASSWORD: FAKE_PASSWORD},
        )
    assert result["step_id"] == "reauth_fingerprint"
    assert result["description_placeholders"]["old_fingerprint"].startswith("AB:")
    assert result["description_placeholders"]["fingerprint"].startswith("CD:")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"confirm_fingerprint": False}
    )
    assert result["errors"] == {"base": "fingerprint_not_confirmed"}
    assert config_entry.data[CONF_FINGERPRINT] == FAKE_FINGERPRINT
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=FakeUnifiClient(),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"confirm_fingerprint": True}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_FINGERPRINT] == OTHER_FINGERPRINT


async def test_reauth_invalid_auth_and_cannot_connect(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
) -> None:
    config_entry.add_to_hass(hass)
    result = await _start_reauth(hass, config_entry)
    with patch(
        f"{FLOW}.async_fetch_fingerprint", AsyncMock(side_effect=UnifiConnectionError())
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: "u", CONF_PASSWORD: "p"}
        )
    assert result["errors"] == {"base": "cannot_connect"}
    flow_unifi.login_exc = UnifiAuthError()
    with patch(
        f"{FLOW}.async_fetch_fingerprint", AsyncMock(return_value=FAKE_FINGERPRINT)
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: "u", CONF_PASSWORD: "p"}
        )
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}


async def test_reauth_wrong_controller(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    config_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    config_entry.add_to_hass(hass)
    flow_unifi.controller_id = "00000000-0000-4000-8000-0000000000ff"
    result = await _start_reauth(hass, config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "u", CONF_PASSWORD: "p"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_controller"


async def test_options_settings(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["step_id"] == "settings"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            OPT_IGNORED_DEVICES: ["6"],
            OPT_SLEEPY_MODELS: ["BILRESA"],
            OPT_ALLOW_UNTESTED_VERSION: True,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options == {
        CONF_WRITE_MODE: WRITE_MODE_REPORT_ONLY,
        OPT_IGNORED_DEVICES: ["6"],
        OPT_SLEEPY_MODELS: ["BILRESA"],
        OPT_ALLOW_UNTESTED_VERSION: True,
        OPT_NOTIFY_SERVICE: "",
        OPT_ALLOW_UNTESTED_VERSION_WRITE: False,
        # Issue 15: removing a stale UniFi fabric, off by default.
        "allow_fabric_removal": False,
        "fabric_removal_only_console": False,
        # Issue 12: name sync, off by default.
        "name_sync": False,
        # Re-adding devices that disappeared from UniFi, off by default.
        "readd_disappeared": False,
        # v0.4.0: automatic sync, off by default.
        "auto_sync": False,
        "auto_sync_interval": "60",
        OPT_HEALTH_POLLING: True,
        OPT_HEALTH_INTERVAL: 5,
        # Drift and fabric alerts, off by default and written explicitly.
        "health_read_nodes": False,
        "fabric_alerts": False,
        # Link alerts, off by default and written explicitly.
        "link_alerts": False,
        "weak_signal_dbm": -90,
        "weak_signal_polls": 3,
        "parent_flap_changes": 3,
        "parent_flap_window_minutes": 60,
    }


async def test_options_manual_mapping_then_clear(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "map_node"}
    )
    assert result["step_id"] == "map_node"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"node": "3"}
    )
    assert result["step_id"] == "map_client"
    assert "list" in fake_unifi.calls
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"thread_client": "1000002"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options[OPT_MANUAL_MAPPINGS] == {"3": "1000002"}

    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "map_node"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"node": "3"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"thread_client": "unmapped_choice"}
    )
    assert setup_integration.options[OPT_MANUAL_MAPPINGS] == {}


async def test_options_mapping_unifi_error(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.list_exc = UnifiConnectionError()
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "map_node"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"node": "1"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


async def test_options_map_node_matter_unavailable(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    # Mapping needs the device list, so it still aborts. The settings step
    # degrades instead (#40, tests/test_options_settings.py).
    fake_matter_client.get_nodes_exc = RuntimeError("down")
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "map_node"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "matter_unavailable"


async def test_options_no_nodes(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.nodes = []
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "map_node"}
    )
    assert result["reason"] == "no_nodes"


async def test_user_step_has_no_write_mode(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    """Issue 129: the first screen is connection data only."""
    result = await _start(hass)
    assert CONF_WRITE_MODE not in {str(k) for k in result["data_schema"].schema}
    assert result["type"] is FlowResultType.FORM


async def test_user_step_write_mode_defaults_to_report_only(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    fetch_fp: AsyncMock,
) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=FakeUnifiClient(),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"confirm_fingerprint": True}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["data"][CONF_WRITE_MODE] == WRITE_MODE_REPORT_ONLY


async def test_options_write_mode(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    default = next(
        k for k in flat_schema(result["data_schema"]) if k == CONF_WRITE_MODE
    ).default()
    assert default == WRITE_MODE_REPORT_ONLY
    result = await configure_confirming(
        hass, result["flow_id"], {CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    assert setup_integration.options[CONF_WRITE_MODE] == WRITE_MODE_API
    manager = setup_integration.runtime_data.sync_manager
    assert manager.write_mode == WRITE_MODE_API
    assert manager.write_enabled is True

    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    default = next(
        k for k in flat_schema(result["data_schema"]) if k == CONF_WRITE_MODE
    ).default()
    assert default == WRITE_MODE_API
    # The selector refuses anything but the two modes.
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_WRITE_MODE: "bogus"}
        )


async def test_options_untested_write_toggle_rebinds(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    from custom_components.unifi_matter_sync.const import OPT_UNTESTED_WRITE_VERSION

    async def save(**data: object) -> None:
        result = await hass.config_entries.options.async_init(
            setup_integration.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "settings"}
        )
        await configure_confirming(
            hass, result["flow_id"], {CONF_WRITE_MODE: WRITE_MODE_API, **data}
        )
        await hass.async_block_till_done()

    hass.config_entries.async_update_entry(
        setup_integration,
        options={
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_UNTESTED_WRITE_VERSION: "11.9.999",
        },
    )
    # Kept on: the binding stays.
    await save(**{OPT_ALLOW_UNTESTED_VERSION_WRITE: True})
    assert setup_integration.options[OPT_UNTESTED_WRITE_VERSION] == "11.9.999"
    # Switched off, then on again: bound afresh to the next detected version.
    await save(**{OPT_ALLOW_UNTESTED_VERSION_WRITE: False})
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options
    await save(**{OPT_ALLOW_UNTESTED_VERSION_WRITE: True})
    assert OPT_UNTESTED_WRITE_VERSION not in setup_integration.options
    assert setup_integration.options[OPT_ALLOW_UNTESTED_VERSION_WRITE] is True


async def test_options_settings_save_link_alerts(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "link_alerts": True,
            "weak_signal_dbm": -85.0,
            "weak_signal_polls": 4.0,
            "parent_flap_changes": 5.0,
            "parent_flap_window_minutes": 30.0,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    options = setup_integration.options
    assert options["link_alerts"] is True
    # Whole numbers, not floats from the number box.
    assert options["weak_signal_dbm"] == -85
    assert isinstance(options["weak_signal_dbm"], int)
    assert options["weak_signal_polls"] == 4
    assert options["parent_flap_changes"] == 5
    assert options["parent_flap_window_minutes"] == 30


async def test_options_settings_reject_out_of_range_link_values(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"link_alerts": True, "weak_signal_dbm": -20}
        )
