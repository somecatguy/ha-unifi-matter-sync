"""Config flow with more than one entry (issue 16): unique id per console and
site, the Thread network scope step and the scope in reconfigure."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.config_flow import UnifiMatterSyncConfigFlow
from custom_components.unifi_matter_sync.const import (
    CONF_ENTRY_LABEL,
    CONF_SITE,
    CONF_THREAD_NETWORK,
    DOMAIN,
    THREAD_NETWORK_ALL,
)
from custom_components.unifi_matter_sync.unifi.api import (
    UnifiCertificateChanged,
    UnifiWriteUnsupported,
)

from .conftest import CONTROLLER_ID, ENTRY_DATA
from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_PASSWORD,
    FakeUnifiClient,
    fixture_thread_clients,
    fixture_thread_networks,
)

FLOW = "custom_components.unifi_matter_sync.config_flow"
SETUP = "custom_components.unifi_matter_sync.async_create_unifi_client"
HOME = "ExampleThread"
BARN = "ExampleGuestThread"
CONTROLLER_B = "00000000-0000-4000-8000-0000000000bb"
USER_INPUT = {
    CONF_HOST: "192.0.2.2",
    CONF_PORT: 443,
    CONF_USERNAME: "ha-matter-sync",
    CONF_PASSWORD: FAKE_PASSWORD,
    CONF_SITE: "default",
}


@pytest.fixture(autouse=True)
def setup_unifi() -> Iterator[FakeUnifiClient]:
    """The client a created or reloaded entry sets up with."""
    client = FakeUnifiClient(fixture_thread_clients())
    with patch(SETUP, return_value=client):
        yield client


@pytest.fixture
def flow_unifi() -> Iterator[FakeUnifiClient]:
    client = FakeUnifiClient(fixture_thread_clients(), controller_id=CONTROLLER_B)
    client.thread_networks = fixture_thread_networks()
    with patch(f"{FLOW}.async_create_unifi_client", return_value=client):
        yield client


@pytest.fixture(autouse=True)
def fetch_fp() -> Iterator[AsyncMock]:
    with patch(
        f"{FLOW}.async_fetch_fingerprint", AsyncMock(return_value=FAKE_FINGERPRINT)
    ) as mock:
        yield mock


def _existing(hass: HomeAssistant, **data: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="UniFi Matter Sync",
        unique_id=data.pop("unique_id", CONTROLLER_ID),
        data={**ENTRY_DATA, **data},
    )
    entry.add_to_hass(hass)
    return entry


async def _to_scope(hass: HomeAssistant, **user: Any) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, **user}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"confirm_fingerprint": True}
    )
    return dict(result)


def _default(result: dict[str, Any], key: str = CONF_THREAD_NETWORK) -> Any:
    marker = next(k for k in result["data_schema"].schema if k == key)
    return marker.default() if callable(marker.default) else None


async def test_second_console_gets_its_own_scope_ids_and_title(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    first = _existing(hass, **{CONF_THREAD_NETWORK: HOME})
    result = await _to_scope(hass)
    assert result["step_id"] == "scope"
    assert result["description_placeholders"] == {"count": "3"}
    # Several networks: no preselection, the user has to choose.
    assert _default(result) is None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_THREAD_NETWORK: BARN}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"UniFi Matter Sync {BARN}"
    assert result["result"].unique_id == CONTROLLER_B
    assert result["data"][CONF_THREAD_NETWORK] == BARN
    # Created next to another entry: its ids and names carry its label.
    assert result["data"][CONF_ENTRY_LABEL] == BARN
    assert CONF_ENTRY_LABEL not in first.data
    assert len(hass.config_entries.async_entries(DOMAIN)) == 2


async def test_single_network_is_preselected(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    flow_unifi.thread_networks = fixture_thread_networks()[:1]
    result = await _to_scope(hass)
    assert _default(result) == HOME
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["data"][CONF_THREAD_NETWORK] == HOME
    # The first entry keeps the original title, ids and names.
    assert result["title"] == "UniFi Matter Sync"
    assert CONF_ENTRY_LABEL not in result["data"]


@pytest.mark.parametrize(
    "exc", [UnifiWriteUnsupported("http_403"), UnifiWriteUnsupported("http_404")]
)
async def test_unreadable_networks_leave_no_scope(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    exc: Exception,
) -> None:
    flow_unifi.networks_exc = exc
    result = await _to_scope(hass)
    assert result["step_id"] == "scope"
    assert result["description_placeholders"] == {"count": "0"}
    assert _default(result) == THREAD_NETWORK_ALL
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["data"][CONF_THREAD_NETWORK] is None


async def test_certificate_change_while_reading_networks_is_an_error(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    flow_unifi.networks_exc = UnifiCertificateChanged()
    result = await _to_scope(hass)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "certificate_mismatch"}


async def test_scope_of_another_entry_is_refused(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    _existing(hass, **{CONF_THREAD_NETWORK: HOME})
    result = await _to_scope(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_THREAD_NETWORK: HOME}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_THREAD_NETWORK: "thread_network_in_use"}


async def test_scope_not_listed_by_unifi_is_refused(hass: HomeAssistant) -> None:
    flow = UnifiMatterSyncConfigFlow()
    flow.hass = hass
    flow._networks = [HOME]
    result = await flow.async_step_scope({CONF_THREAD_NETWORK: BARN})
    assert result["errors"] == {CONF_THREAD_NETWORK: "thread_network_unknown"}


@pytest.mark.parametrize(
    ("existing", "site", "outcome", "unique_id"),
    [
        # Same console, same site: never twice.
        ({}, "default", "already_configured", None),
        # Same console, other site: a new entry.
        ({}, "lab", "created", f"{CONTROLLER_ID}|lab"),
        # An entry from before issue 16 on site lab holds the bare console id.
        ({CONF_SITE: "lab"}, "lab", "already_configured", None),
        ({CONF_SITE: "lab"}, "default", "created", f"{CONTROLLER_ID}|default"),
    ],
)
async def test_unique_id_per_console_and_site(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    flow_unifi: FakeUnifiClient,
    existing: dict[str, Any],
    site: str,
    outcome: str,
    unique_id: str | None,
) -> None:
    _existing(hass, **existing)
    flow_unifi.controller_id = CONTROLLER_ID
    result = await _to_scope(hass, **{CONF_SITE: site})
    if outcome == "already_configured":
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"
        assert len(hass.config_entries.async_entries(DOMAIN)) == 1
        return
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_THREAD_NETWORK: BARN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == unique_id


# ---------------------------------------------------------------- reconfigure


async def _reconfigure(
    hass: HomeAssistant, entry: MockConfigEntry, **data: Any
) -> dict[str, Any]:
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: entry.data[CONF_HOST],
            CONF_PORT: entry.data[CONF_PORT],
            CONF_USERNAME: entry.data[CONF_USERNAME],
            CONF_PASSWORD: FAKE_PASSWORD,
            CONF_SITE: entry.data[CONF_SITE],
            **data,
        },
    )
    await hass.async_block_till_done()
    return dict(result)


async def test_reconfigure_sets_a_listed_scope(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    entry = _existing(hass)
    flow_unifi.controller_id = CONTROLLER_ID
    result = await _reconfigure(hass, entry, **{CONF_THREAD_NETWORK: HOME})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_THREAD_NETWORK] == HOME
    assert entry.unique_id == CONTROLLER_ID
    # Back to no scope.
    result = await _reconfigure(
        hass, entry, **{CONF_THREAD_NETWORK: THREAD_NETWORK_ALL}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_THREAD_NETWORK] is None


async def test_reconfigure_refuses_unknown_and_used_scopes(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    entry = _existing(hass)
    _existing(hass, unique_id=CONTROLLER_B, **{CONF_THREAD_NETWORK: BARN})
    flow_unifi.controller_id = CONTROLLER_ID
    result = await _reconfigure(hass, entry, **{CONF_THREAD_NETWORK: "Typed"})
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {CONF_THREAD_NETWORK: "thread_network_unknown"}
    result = await _reconfigure(hass, entry, **{CONF_THREAD_NETWORK: BARN})
    assert result["errors"] == {CONF_THREAD_NETWORK: "thread_network_in_use"}
    assert entry.data.get(CONF_THREAD_NETWORK) is None


async def test_reconfigure_keeps_an_unchanged_scope_without_the_list(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    entry = _existing(hass, **{CONF_THREAD_NETWORK: HOME})
    flow_unifi.controller_id = CONTROLLER_ID
    flow_unifi.networks_exc = UnifiWriteUnsupported("http_403")
    result = await _reconfigure(hass, entry)
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_THREAD_NETWORK] == HOME


async def test_reconfigure_site_keeps_the_unique_id_and_refuses_duplicates(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    entry = _existing(hass)
    _existing(hass, unique_id=f"{CONTROLLER_ID}|lab", **{CONF_SITE: "lab"})
    flow_unifi.controller_id = CONTROLLER_ID
    result = await _reconfigure(hass, entry, **{CONF_SITE: "lab"})
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_SITE] == "default"
    result = await _reconfigure(hass, entry, **{CONF_SITE: "shed"})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_SITE] == "shed"
    assert entry.unique_id == CONTROLLER_ID


async def test_reconfigure_form_lists_the_last_polled_networks(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    fake_unifi.thread_networks = fixture_thread_networks()
    await setup_integration.runtime_data.health.async_refresh()
    result = await setup_integration.start_reconfigure_flow(hass)
    selector = next(
        v for k, v in result["data_schema"].schema.items() if k == CONF_THREAD_NETWORK
    )
    values = [o["value"] for o in selector.config["options"]]
    # No scope first, then the polled names in order.
    assert values == [THREAD_NETWORK_ALL, "ExampleBrokenThread", BARN, HOME]
    assert selector.config["custom_value"] is True
    assert _default(dict(result)) == THREAD_NETWORK_ALL


async def test_reconfigure_error_redisplay_does_not_show_the_sentinel_as_a_network(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    entry = _existing(hass, **{CONF_THREAD_NETWORK: HOME})
    result = await entry.start_reconfigure_flow(hass)
    with patch(
        f"{FLOW}.async_fetch_fingerprint", AsyncMock(side_effect=OSError("down"))
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: entry.data[CONF_HOST],
                CONF_PORT: entry.data[CONF_PORT],
                CONF_USERNAME: entry.data[CONF_USERNAME],
                CONF_PASSWORD: FAKE_PASSWORD,
                CONF_SITE: entry.data[CONF_SITE],
                CONF_THREAD_NETWORK: THREAD_NETWORK_ALL,
            },
        )
    assert result["errors"]
    key = next(k for k in result["data_schema"].schema if k == CONF_THREAD_NETWORK)
    assert key.default() == THREAD_NETWORK_ALL
    values = [
        o["value"] if isinstance(o, dict) else o
        for o in result["data_schema"].schema[key].config["options"]
    ]
    assert values.count(THREAD_NETWORK_ALL) == 1


async def test_reconfigure_scope_refreshes_a_derived_label_and_title(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    entry = _existing(hass, **{CONF_THREAD_NETWORK: HOME, CONF_ENTRY_LABEL: HOME})
    hass.config_entries.async_update_entry(entry, title=f"UniFi Matter Sync {HOME}")
    flow_unifi.controller_id = CONTROLLER_ID
    result = await _reconfigure(hass, entry, **{CONF_THREAD_NETWORK: BARN})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_ENTRY_LABEL] == BARN
    assert entry.title == f"UniFi Matter Sync {BARN}"


async def test_reconfigure_keeps_a_custom_or_missing_label(
    hass: HomeAssistant, matter_entry: MockConfigEntry, flow_unifi: FakeUnifiClient
) -> None:
    flow_unifi.controller_id = CONTROLLER_ID
    custom = _existing(hass, **{CONF_THREAD_NETWORK: HOME, CONF_ENTRY_LABEL: "Mine"})
    result = await _reconfigure(hass, custom, **{CONF_THREAD_NETWORK: BARN})
    assert result["reason"] == "reconfigure_successful"
    assert custom.data[CONF_ENTRY_LABEL] == "Mine"
    assert custom.title == "UniFi Matter Sync"
    # A legacy entry has no label and never gets one.
    legacy = _existing(hass, unique_id=CONTROLLER_B)
    flow_unifi.controller_id = CONTROLLER_B
    result = await _reconfigure(hass, legacy, **{CONF_THREAD_NETWORK: HOME})
    assert result["reason"] == "reconfigure_successful"
    assert CONF_ENTRY_LABEL not in legacy.data
