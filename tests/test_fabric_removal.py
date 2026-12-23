"""Issue 15: guarded removal of a stale UniFi fabric, one device per call.

The one feature that changes a device. Every guard has a test here; the
real Matter client contract is in tests/test_matter_client_contract.py.
Fakes and synthetic data only: fake node ids, fabric ids, indexes, labels.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
import inspect
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.auth.models import User
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync import (
    autosync,
    fabric_removal,
    matter_source,
    services,
    sync,
)
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    EVENT_FABRIC_REMOVED,
    OPT_ALLOW_FABRIC_REMOVAL,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    OPT_ONLY_UNIFI_CONSOLE,
    OPT_UNTESTED_WRITE_CONFIRMED,
    OPT_UNTESTED_WRITE_VERSION,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.fabric_removal import (
    RemovalResult,
    select_unifi_fabric,
    verify_removed,
)
from custom_components.unifi_matter_sync.matter_source import (
    FabricEntry,
    FabricTable,
    parse_fabric_entries,
)
from custom_components.unifi_matter_sync.scope import Ownership
from custom_components.unifi_matter_sync.store import PendingAttempt
from custom_components.unifi_matter_sync.unifi import endpoints
from custom_components.unifi_matter_sync.unifi.api import (
    MatterNode,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
    UnifiSessionExpired,
    UnifiThreadClient,
)

from .conftest import FakeChildDevice, add_child, add_ha_nodes
from .fakes import (
    FAKE_FABRIC,
    FAKE_LABEL,
    HA_VENDOR,
    OTHER_VENDOR,
    UNIFI_VENDOR,
    FabricMatterClient,
    FakeFabricData,
    FakeUnifiClient,
    configure_confirming,
    flat_schema,
)

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / "unifi_matter_sync"

# Distinctive synthetic values, searched for in every output.
STALE = 0x7AB1E001
HA_FABRIC_ID = 0x4A55E7F1D0000001
UNIFI_FABRIC_ID = 0x0B1CAFE000000002
OTHER_FABRIC_ID = 0x0E7E7E7E00000003
HA_INDEX, OTHER_INDEX, UNIFI_INDEX = 3, 5, 7
SECRETS = (
    str(STALE),
    f"{STALE:X}",
    f"{STALE:x}",
    f"{STALE:016X}",
    str(HA_FABRIC_ID),
    f"{HA_FABRIC_ID:X}",
    str(UNIFI_FABRIC_ID),
    f"{UNIFI_FABRIC_ID:X}",
    str(OTHER_FABRIC_ID),
    FAKE_LABEL,
    "SyntheticVendorName",
)
GLOBE = 6  # fixture node missing in UniFi
PLUGG = 4  # fixture node UniFi lists


def ha_entry(index: int = HA_INDEX, fabric_id: int = HA_FABRIC_ID) -> Any:
    return FakeFabricData(fabric_id, HA_VENDOR, index, None, "SyntheticVendorName")


def unifi_entry(index: int = UNIFI_INDEX, **kw: Any) -> Any:
    return FakeFabricData(
        kw.get("fabric_id", UNIFI_FABRIC_ID),
        kw.get("vendor", UNIFI_VENDOR),
        index,
        FAKE_LABEL,
        "Ubiquiti SyntheticVendorName",
    )


def other_entry(index: int = OTHER_INDEX) -> Any:
    return FakeFabricData(OTHER_FABRIC_ID, OTHER_VENDOR, index, "Home", None)


def stale_table() -> list[Any]:
    return [ha_entry(), other_entry(), unifi_entry()]


class RemovalMatterClient(FabricMatterClient):
    """A fake Matter client that can also send device commands.

    A RemoveFabric removes the entry with that index from the node's table,
    unless `apply_remove` is False. `send_exc` makes the command raise.
    """

    def __init__(self) -> None:
        super().__init__(yields=0)
        self.server_info = SimpleNamespace(
            fabric_id=HA_FABRIC_ID, compressed_fabric_id=int(FAKE_FABRIC, 16)
        )
        self.sent: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.send_exc: BaseException | None = None
        self.send_result: Any = None
        self.apply_remove = True
        self.after_read: Any = None
        self.send_wait: asyncio.Event | None = None

    async def send_device_command(
        self,
        node_id: int,
        endpoint_id: int,
        command: Any,
        response_type: Any | None = None,
        timed_request_timeout_ms: int | None = None,
        interaction_timeout_ms: int | None = None,
    ) -> Any:
        kwargs = {
            k: v
            for k, v in (
                ("response_type", response_type),
                ("timed_request_timeout_ms", timed_request_timeout_ms),
                ("interaction_timeout_ms", interaction_timeout_ms),
            )
            if v is not None
        }
        self.sent.append(((node_id, endpoint_id, command), kwargs))
        if self.send_wait is not None:
            await self.send_wait.wait()
        if self.apply_remove:
            table = self.fabric_tables.get(node_id, [])
            self.fabric_tables[node_id] = [
                e for e in table if e.fabric_index != command.fabricIndex
            ]
        if self.after_read is not None:
            self.fabric_tables[node_id] = self.after_read
        if self.send_exc is not None:
            raise self.send_exc
        return self.send_result if self.send_result is not None else {"statusCode": 0}


@pytest.fixture
def fake_matter_client() -> RemovalMatterClient:
    """Override: a Matter client that can read tables and send commands."""
    return RemovalMatterClient()


def _raw(client: RemovalMatterClient, node_id: int) -> Any:
    return next(n for n in client.nodes if n.node_id == node_id)


@pytest.fixture
async def stale_device(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: RemovalMatterClient,
    ha_nodes: dict[int, str],
    freezer: FrozenDateTimeFactory,
) -> str:
    """One device of its own model that still holds UniFi's fabric."""
    ids = add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [
            {
                "node_id": STALE,
                "name": "Stale [plug](x)",
                "vendor": "Example Removal Co",
                "model": "REMOVAL PLUG MODEL",
            }
        ],
    )
    fake_matter_client.fabric_tables[STALE] = stale_table()
    # Home Assistant's own index, as the fabric scoped cache shows it.
    for node in fake_matter_client.nodes:
        node.node_data.attributes["0/62/5"] = HA_INDEX
    freezer.tick(timedelta(hours=1))
    return ids[STALE]


@pytest.fixture
async def enabled(
    hass: HomeAssistant,
    stale_device: str,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> MockConfigEntry:
    """The integration with the option on and one report run (fabric bound)."""
    # A healthy console lists a node per Thread client.
    fake_unifi.matter_nodes = [
        MatterNode(
            node_id=2000000,
            client_id=None,
            status="FAILED",
            error_code=None,
            created_at=1700000000000,
            finished_at=None,
        )
    ]
    hass.config_entries.async_update_entry(
        setup_integration,
        options={
            OPT_ALLOW_FABRIC_REMOVAL: True,
            OPT_ONLY_UNIFI_CONSOLE: True,
            CONF_WRITE_MODE: WRITE_MODE_API,
        },
    )
    await hass.async_block_till_done()
    await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    return setup_integration


async def _remove(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "remove_stale_fabric", data, blocking=True, return_response=True
    )
    assert response is not None
    return dict(response)


async def _refused(hass: HomeAssistant, key: str, **data: Any) -> HomeAssistantError:
    with pytest.raises(HomeAssistantError) as err:
        await _remove(hass, **data)
    assert err.value.translation_key == key, err.value.translation_key
    return err.value


def _leaks(text: str) -> list[str]:
    return [secret for secret in SECRETS if secret in text]


def _nothing_sent(client: RemovalMatterClient) -> None:
    assert client.sent == []
    assert client.fabric_tables[STALE] == stale_table()


# ------------------------------------------------------------ pure selection


def _table(
    entries: list[tuple[int | None, int | None, bool | None]],
    own: int | None = HA_INDEX,
) -> FabricTable:
    return FabricTable(
        tuple(FabricEntry(i, v, s) for i, v, s in entries), own, True, len(entries)
    )


GOOD = [(HA_INDEX, HA_VENDOR, True), (OTHER_INDEX, OTHER_VENDOR, False)]


def test_selects_the_one_unifi_fabric() -> None:
    table = _table([*GOOD, (UNIFI_INDEX, UNIFI_VENDOR, False)])
    assert select_unifi_fabric(table) == (UNIFI_INDEX, HA_INDEX)


def test_unifi_fabric_with_the_same_fabric_id_as_ha_is_still_selected() -> None:
    # Fabric ids are per root: UniFi may use the same number. The index decides.
    table = _table([*GOOD, (UNIFI_INDEX, UNIFI_VENDOR, True)])
    assert select_unifi_fabric(table) == (UNIFI_INDEX, HA_INDEX)


def _refuse(table: FabricTable | None, key: str) -> None:
    with pytest.raises(ServiceValidationError) as err:
        select_unifi_fabric(table)
    assert err.value.translation_key == f"remove_fabric_{key}"


@pytest.mark.parametrize(
    ("entries", "own", "key"),
    [
        # No UniFi vendor id at all (labels never count here).
        (GOOD, HA_INDEX, "none"),
        # Two UniFi fabrics: unclear which one is stale.
        (
            [*GOOD, (UNIFI_INDEX, UNIFI_VENDOR, False), (9, UNIFI_VENDOR, False)],
            HA_INDEX,
            "several",
        ),
        # Home Assistant's index unknown.
        ([*GOOD, (UNIFI_INDEX, UNIFI_VENDOR, False)], None, "own_unknown"),
        # Home Assistant's index names no entry.
        ([*GOOD, (UNIFI_INDEX, UNIFI_VENDOR, False)], 11, "own_unknown"),
        # Home Assistant's entry does not carry the server's fabric id.
        (
            [(HA_INDEX, HA_VENDOR, False), (UNIFI_INDEX, UNIFI_VENDOR, False)],
            HA_INDEX,
            "own_unknown",
        ),
        # The server's fabric id is unknown.
        (
            [(HA_INDEX, HA_VENDOR, None), (UNIFI_INDEX, UNIFI_VENDOR, False)],
            HA_INDEX,
            "own_unknown",
        ),
        # The "own" index points at UniFi's entry: never remove it.
        (
            [(HA_INDEX, HA_VENDOR, False), (UNIFI_INDEX, UNIFI_VENDOR, True)],
            UNIFI_INDEX,
            "own_unknown",
        ),
        # Home Assistant's own entry carries UniFi's vendor id: refused as
        # unidentified, not taken as one of "several" UniFi fabrics.
        (
            [(HA_INDEX, UNIFI_VENDOR, True), (UNIFI_INDEX, UNIFI_VENDOR, False)],
            HA_INDEX,
            "own_unknown",
        ),
        # An entry without a readable index or vendor id.
        ([*GOOD, (None, UNIFI_VENDOR, False)], HA_INDEX, "table_unknown"),
        ([*GOOD, (UNIFI_INDEX, None, False)], HA_INDEX, "table_unknown"),
        # Duplicate indexes.
        (
            [*GOOD, (OTHER_INDEX, UNIFI_VENDOR, False)],
            HA_INDEX,
            "table_unknown",
        ),
        ([], HA_INDEX, "table_unknown"),
    ],
)
def test_selection_refuses(
    entries: list[tuple[int | None, int | None, bool | None]],
    own: int | None,
    key: str,
) -> None:
    _refuse(_table(entries, own), key)


def test_selection_refuses_unknown_table() -> None:
    _refuse(None, "table_unknown")


def test_never_selects_ha_or_another_vendor() -> None:
    """For every placement, the selected fabric has UniFi's vendor id only."""
    for unifi_index in (1, 2, 4, 254):
        table = _table([*GOOD, (unifi_index, UNIFI_VENDOR, False)])
        target, own = select_unifi_fabric(table)
        assert target == unifi_index
        assert target != own
        chosen = next(e for e in table.entries if e.index == target)
        assert chosen.vendor_id == UNIFI_VENDOR


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        (_table(GOOD), RemovalResult.REMOVED),
        (
            _table([*GOOD, (UNIFI_INDEX, UNIFI_VENDOR, False)]),
            RemovalResult.NOT_REMOVED,
        ),
        # A new UniFi entry under another index still counts as not removed.
        (_table([*GOOD, (9, UNIFI_VENDOR, False)]), RemovalResult.NOT_REMOVED),
        (None, RemovalResult.UNKNOWN),
        (_table([]), RemovalResult.UNKNOWN),
        (_table([*GOOD, (None, OTHER_VENDOR, False)]), RemovalResult.UNKNOWN),
        (_table([*GOOD, (9, None, False)]), RemovalResult.UNKNOWN),
        # Home Assistant's own entry gone: never reported as done.
        (_table([(OTHER_INDEX, OTHER_VENDOR, False)]), RemovalResult.UNKNOWN),
    ],
)
def test_verify_never_assumes(
    after: FabricTable | None, expected: RemovalResult
) -> None:
    assert verify_removed(after, HA_INDEX) is expected


# ------------------------------------------------------------ hostile tables


@pytest.mark.parametrize(
    "value",
    [None, "x", 5587, {"fabric_index": 2}, object(), b"\x00"],
)
def test_parse_entries_garbage_result(value: Any) -> None:
    assert parse_fabric_entries(value, HA_FABRIC_ID) is None


@pytest.mark.parametrize(
    "entry",
    [
        None,
        "garbage",
        42,
        {"fabric_index": True, "vendor_id": UNIFI_VENDOR, "fabric_id": 1},
        {"fabric_index": "7", "vendor_id": UNIFI_VENDOR, "fabric_id": 1},
        {"fabric_index": 0, "vendor_id": UNIFI_VENDOR, "fabric_id": 1},
        {"fabric_index": 255, "vendor_id": UNIFI_VENDOR, "fabric_id": 1},
        {"fabric_index": -1, "vendor_id": UNIFI_VENDOR, "fabric_id": 1},
        {"fabric_index": 7.0, "vendor_id": UNIFI_VENDOR, "fabric_id": 1},
        {"fabric_index": 7, "vendor_id": "5587", "fabric_id": 1},
        {"fabric_index": 7, "vendor_id": 0x10000, "fabric_id": 1},
        {"fabric_index": 7, "vendor_id": True, "fabric_id": 1},
        {"fabric_index": 7},
    ],
)
def test_hostile_entry_is_unreadable_and_refused(entry: Any) -> None:
    entries = parse_fabric_entries([ha_entry(), entry], HA_FABRIC_ID)
    assert entries is not None
    assert entries[1].index is None or entries[1].vendor_id is None
    table = FabricTable(entries, HA_INDEX, True, 2)
    _refuse(table, "table_unknown")


def test_hostile_struct_that_raises_is_unknown() -> None:
    class Hostile:
        def __getattr__(self, name: str) -> Any:
            raise RuntimeError("boom")

    assert parse_fabric_entries([Hostile()], HA_FABRIC_ID) is None


def test_parse_entries_camel_and_snake_dicts() -> None:
    entries = parse_fabric_entries(
        [
            {"fabricIndex": HA_INDEX, "vendorId": HA_VENDOR, "fabricId": HA_FABRIC_ID},
            {
                "fabric_index": UNIFI_INDEX,
                "vendor_id": UNIFI_VENDOR,
                "fabric_id": UNIFI_FABRIC_ID,
            },
        ],
        HA_FABRIC_ID,
    )
    assert entries == (
        FabricEntry(HA_INDEX, HA_VENDOR, True),
        FabricEntry(UNIFI_INDEX, UNIFI_VENDOR, False),
    )
    assert parse_fabric_entries([ha_entry()], None) == (
        FabricEntry(HA_INDEX, HA_VENDOR, None),
    )


def test_entry_repr_hides_index() -> None:
    text = repr(
        FabricTable((FabricEntry(UNIFI_INDEX, UNIFI_VENDOR, False),), 123, True, 1)
    )
    assert "123" not in text
    assert "index" not in text


# ------------------------------------------------------------ service guards


async def test_option_is_off_by_default_and_refuses(
    hass: HomeAssistant,
    stale_device: str,
    setup_integration: MockConfigEntry,
    fake_matter_client: RemovalMatterClient,
    fake_unifi: FakeUnifiClient,
) -> None:
    assert OPT_ALLOW_FABRIC_REMOVAL not in setup_integration.options
    calls = list(fake_unifi.calls)
    reads = list(fake_matter_client.fabric_calls)
    for data in ({"confirm": False}, {"dry_run": False, "confirm": True}):
        await _refused(hass, "remove_fabric_disabled", device_id=stale_device, **data)
    _nothing_sent(fake_matter_client)
    # Refused before any read, of UniFi or of the device.
    assert fake_unifi.calls == calls
    assert fake_matter_client.fabric_calls == reads


async def test_confirm_is_required_to_remove(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    await _refused(
        hass,
        "remove_fabric_confirm_required",
        device_id=stale_device,
        dry_run=False,
        confirm=False,
    )
    with pytest.raises(Exception, match="required key not provided"):
        await _remove(hass, device_id=stale_device, dry_run=False)
    _nothing_sent(fake_matter_client)


@pytest.mark.parametrize(
    "device_id", ["", "*", "all", ["a", "b"], {"a": 1}, "deviceid_*"]
)
async def test_no_wildcard_or_list(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    fake_matter_client: RemovalMatterClient,
    device_id: Any,
) -> None:
    with pytest.raises((HomeAssistantError, ValueError, Exception)):
        await _remove(hass, device_id=device_id, dry_run=False, confirm=True)
    _nothing_sent(fake_matter_client)


async def test_device_id_is_required(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    fake_matter_client: RemovalMatterClient,
) -> None:
    with pytest.raises(Exception, match="required key not provided"):
        await _remove(hass, dry_run=False, confirm=True)
    _nothing_sent(fake_matter_client)


async def test_manager_refuses_empty_device_id(
    hass: HomeAssistant, enabled: MockConfigEntry
) -> None:
    manager = enabled.runtime_data.sync_manager
    with pytest.raises(ServiceValidationError) as err:
        await manager.async_remove_stale_fabric(" ", confirm=True, dry_run=False)
    assert err.value.translation_key == "remove_fabric_device_required"


async def test_refuses_non_admin(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    hass_read_only_user: User,
    fake_matter_client: RemovalMatterClient,
) -> None:
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "remove_stale_fabric",
            {"device_id": stale_device, "dry_run": False, "confirm": True},
            blocking=True,
            return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    _nothing_sent(fake_matter_client)


async def test_dry_run_is_the_default_and_sends_nothing(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    reads = fake_matter_client.fabric_calls.count(STALE)
    response = await _remove(hass, device_id=stale_device, confirm=False)
    assert response == {
        "name": "Stale plug x",
        "result": "would_remove",
        "dry_run": True,
        "error": None,
        "message": fabric_removal.RESULT_MESSAGES[RemovalResult.WOULD_REMOVE],
    }
    _nothing_sent(fake_matter_client)
    # Exactly one fresh read in this call.
    assert fake_matter_client.fabric_calls.count(STALE) == reads + 1


async def test_success_removes_only_unifis_fabric_and_verifies(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    fake_unifi: FakeUnifiClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from chip.clusters import Objects as Clusters

    calls = len(fake_unifi.calls)
    reads = fake_matter_client.fabric_calls.count(STALE)
    caplog.set_level(logging.DEBUG)
    response = await _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    assert response["result"] == "removed"
    assert response["dry_run"] is False
    assert response["error"] is None
    assert set(response) == {"name", "result", "dry_run", "error", "message"}
    # One RemoveFabric, to endpoint 0, with UniFi's index, not timed.
    ((args, kwargs),) = fake_matter_client.sent
    assert args[0] == STALE
    assert args[1] == 0
    command = args[2]
    assert isinstance(command, Clusters.OperationalCredentials.Commands.RemoveFabric)
    assert command.fabricIndex == UNIFI_INDEX
    assert kwargs == {}
    # Home Assistant's and the other vendor's fabrics are still there.
    assert fake_matter_client.fabric_tables[STALE] == [ha_entry(), other_entry()]
    # One read before and one after; no retry.
    assert fake_matter_client.fabric_calls.count(STALE) == reads + 2
    # Only the reads that prove the absence reached UniFi; nothing else.
    assert fake_unifi.calls[calls:] == ["info", "list", "nodes"]
    # No identifier in the response or the log.
    assert _leaks(str(response)) == []
    assert _leaks(caplog.text) == []
    for record in caplog.records:
        assert UNIFI_INDEX not in (record.args or ()), record.getMessage()
        assert HA_INDEX not in (record.args or ()), record.getMessage()
    assert "Stale UniFi fabric removal on device Stale plug x" in caplog.text
    # The next manual report sees the device as missing (cache forgotten).
    report = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert report is not None
    state = next(d for d in report["devices"] if d["name"] == "Stale [plug](x)")
    assert state["state"] == "missing"


async def test_not_removed_is_reported_and_not_retried(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    fake_matter_client.apply_remove = False
    response = await _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    assert response["result"] == "not_removed"
    assert len(fake_matter_client.sent) == 1


async def test_command_error_is_reported_by_class_and_verified(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_matter_client.apply_remove = False
    fake_matter_client.send_exc = RuntimeError(
        f"node {STALE} index {UNIFI_INDEX} fabric {UNIFI_FABRIC_ID}"
    )
    response = await _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    assert response["result"] == "not_removed"
    assert response["error"] == "RuntimeError"
    assert len(fake_matter_client.sent) == 1
    assert _leaks(str(response) + caplog.text) == []


async def test_command_error_but_fabric_gone_is_removed(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    # The answer was lost, the device removed it anyway: verified, not assumed.
    fake_matter_client.send_exc = TimeoutError()
    response = await _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    assert response["result"] == "removed"
    assert response["error"] == "TimeoutError"


async def test_noc_status_error_is_reported(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    fake_matter_client.apply_remove = False
    fake_matter_client.send_result = SimpleNamespace(statusCode=11)
    response = await _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    assert response["result"] == "not_removed"
    assert response["error"] == "NOCResponse status 11"


async def test_unreadable_table_after_is_unknown(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    fake_matter_client.after_read = RuntimeError("gone")
    response = await _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    assert response["result"] == "unknown"
    assert len(fake_matter_client.sent) == 1


async def _spin_and_tick(freezer: FrozenDateTimeFactory, seconds: float) -> None:
    for _ in range(50):
        await asyncio.sleep(0)
    freezer.tick(timedelta(seconds=seconds))
    for _ in range(50):
        await asyncio.sleep(0)


async def test_send_timeout_is_bounded(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    assert matter_source.REMOVE_FABRIC_TIMEOUT == 15.0
    fake_matter_client.send_wait = asyncio.Event()
    fake_matter_client.apply_remove = False
    task = hass.async_create_task(
        _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    )
    await _spin_and_tick(freezer, matter_source.REMOVE_FABRIC_TIMEOUT + 1)
    response = await asyncio.wait_for(task, 5)
    assert response["error"] == "TimeoutError"
    assert response["result"] == "not_removed"
    assert len(fake_matter_client.sent) == 1


async def test_refuses_when_unsupported(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    with patch.object(matter_source, "_build_remove_fabric_command", return_value=None):
        await _refused(
            hass,
            "remove_fabric_unsupported",
            device_id=stale_device,
            dry_run=False,
            confirm=True,
        )
    _nothing_sent(fake_matter_client)


async def test_direct_send_without_command_or_bad_index(
    hass: HomeAssistant, enabled: MockConfigEntry, fake_matter_client: Any
) -> None:
    assert (
        await matter_source.async_remove_fabric(hass, STALE, 0) == "InvalidFabricIndex"
    )
    assert (
        await matter_source.async_remove_fabric(hass, STALE, True)
        == "InvalidFabricIndex"
    )
    with patch.object(matter_source, "_build_remove_fabric_command", return_value=None):
        assert (
            await matter_source.async_remove_fabric(hass, STALE, UNIFI_INDEX)
            == "RemoveFabricUnsupported"
        )
    assert fake_matter_client.sent == []


# ------------------------------------------------------------ eligibility


async def test_refuses_when_not_stale_matched(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: RemovalMatterClient,
) -> None:
    # UniFi lists the device: holding UniFi's fabric is expected.
    fake_matter_client.fabric_tables[PLUGG] = stale_table()
    err = await _refused(
        hass,
        "remove_fabric_not_stale",
        device_id=ha_nodes[PLUGG],
        dry_run=False,
        confirm=True,
    )
    assert err.translation_placeholders == {"state": "matched"}
    assert fake_matter_client.sent == []


async def test_refuses_when_missing_without_unifi_fabric(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: RemovalMatterClient,
) -> None:
    fake_matter_client.fabric_tables[GLOBE] = [ha_entry()]
    err = await _refused(
        hass,
        "remove_fabric_not_stale",
        device_id=ha_nodes[GLOBE],
        dry_run=False,
        confirm=True,
    )
    assert err.translation_placeholders == {"state": "missing"}
    assert fake_matter_client.sent == []


async def test_refuses_missing_unconfirmed(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: RemovalMatterClient,
) -> None:
    # An unmatched UniFi client of the same model could be this device.
    fake_unifi.clients.append(
        UnifiThreadClient(
            "1009999",
            "Someone else's name",
            "Example Removal Co",
            "REMOVAL PLUG MODEL",
            "COMMISSIONED",
            "online",
            None,
        )
    )
    err = await _refused(
        hass,
        "remove_fabric_not_stale",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    assert err.translation_placeholders is not None
    _nothing_sent(fake_matter_client)


async def test_refuses_a_stale_result_marked_unconfirmed(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    """Defence in depth: an unconfirmed stale row never qualifies."""
    original = sync.match_nodes

    def unconfirmed(*args: Any, **kwargs: Any) -> Any:
        outcome = original(*args, **kwargs)
        results = tuple(
            replace(r, unconfirmed=True) if r.node.node_id == STALE else r
            for r in outcome.results
        )
        assert any(
            r.state.value == "stale_unifi_fabric" for r in results if r.unconfirmed
        )
        return replace(outcome, results=results)

    with patch.object(sync, "match_nodes", unconfirmed):
        await _refused(
            hass,
            "remove_fabric_not_stale",
            device_id=stale_device,
            dry_run=False,
            confirm=True,
        )
    _nothing_sent(fake_matter_client)


async def test_refuses_when_node_list_unreadable(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: RemovalMatterClient,
) -> None:
    fake_unifi.nodes_exc = UnifiConnectionError("synthetic")
    await _refused(
        hass,
        "remove_fabric_unifi_unreadable",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


@pytest.mark.parametrize(
    ("exc", "key"),
    [
        (UnifiCertificateChanged("synthetic"), "certificate_changed"),
        (UnifiAuthError("synthetic"), "invalid_auth"),
        (UnifiSessionExpired("synthetic"), "session_throttled"),
    ],
)
async def test_unifi_auth_errors_refuse(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: RemovalMatterClient,
    exc: Exception,
    key: str,
) -> None:
    fake_unifi.list_exc = exc
    await _refused(hass, key, device_id=stale_device, dry_run=False, confirm=True)
    _nothing_sent(fake_matter_client)


async def test_refuses_on_untested_version_unless_allowed(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: RemovalMatterClient,
) -> None:
    fake_unifi.version = "99.0.1"
    err = await _refused(
        hass,
        "remove_fabric_untested_version",
        device_id=stale_device,
        dry_run=True,
        confirm=False,
    )
    assert err.translation_placeholders == {"version": "99.0.1"}
    _nothing_sent(fake_matter_client)
    hass.config_entries.async_update_entry(
        enabled,
        options={
            OPT_ALLOW_FABRIC_REMOVAL: True,
            OPT_ONLY_UNIFI_CONSOLE: True,
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_ALLOW_UNTESTED_VERSION: True,
        },
    )
    await hass.async_block_till_done()
    # The read tier flag lets the dry run through ...
    response = await _remove(hass, device_id=stale_device, confirm=False)
    assert response["result"] == "would_remove"
    # ... but not a real removal (issue 98): that needs the write toggle.
    await _refused(
        hass,
        "remove_fabric_untested_version_write",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)
    hass.config_entries.async_update_entry(
        enabled,
        options={
            **enabled.options,
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_UNTESTED_WRITE_VERSION: "99.0.1",
            OPT_UNTESTED_WRITE_CONFIRMED: "99.0.1",
        },
    )
    await hass.async_block_till_done()
    response = await _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    assert response["result"] == "removed"


@pytest.mark.parametrize("dry_run", [True, False])
async def test_refuses_without_the_only_console_confirmation(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    dry_run: bool,
) -> None:
    """Issue 115: a second, non entry UniFi console looks the same."""
    hass.config_entries.async_update_entry(
        enabled,
        options={OPT_ALLOW_FABRIC_REMOVAL: True, CONF_WRITE_MODE: WRITE_MODE_API},
    )
    await hass.async_block_till_done()
    await _refused(
        hass,
        "remove_fabric_only_console_unconfirmed",
        device_id=stale_device,
        dry_run=dry_run,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_refuses_when_another_entry_exists(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = MockConfigEntry(domain=DOMAIN, data={}, entry_id="other-entry")
    other.add_to_hass(hass)
    # Scope alone would refuse first; force the device in scope.
    manager = enabled.runtime_data.sync_manager
    monkeypatch.setattr(manager, "ownership", lambda node: Ownership.IN)
    await _refused(
        hass,
        "remove_fabric_several_entries",
        config_entry_id=enabled.entry_id,
        device_id=stale_device,
        dry_run=True,
        confirm=False,
    )
    _nothing_sent(fake_matter_client)


async def test_reports_verified_version_removes_only_with_the_exact_binding(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: RemovalMatterClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync, "READ_CHECKED_NETWORK_VERSIONS", frozenset({"99.0.1"}))
    fake_unifi.version = "99.0.1"
    # Reads are verified: the dry run needs no untested toggle.
    response = await _remove(hass, device_id=stale_device, confirm=False)
    assert response["result"] == "would_remove"
    # The real removal stays behind the write gate: toggle off, then on but
    # unbound, both refuse and neither binds it.
    for allow in (False, True):
        hass.config_entries.async_update_entry(
            enabled,
            options={**enabled.options, OPT_ALLOW_UNTESTED_VERSION_WRITE: allow},
        )
        await hass.async_block_till_done()
        await _refused(
            hass,
            "remove_fabric_untested_version_write",
            device_id=stale_device,
            dry_run=False,
            confirm=True,
        )
        assert OPT_UNTESTED_WRITE_VERSION not in enabled.options
    _nothing_sent(fake_matter_client)
    hass.config_entries.async_update_entry(
        enabled,
        options={
            **enabled.options,
            OPT_UNTESTED_WRITE_VERSION: "99.0.1",
            OPT_UNTESTED_WRITE_CONFIRMED: "99.0.1",
        },
    )
    await hass.async_block_till_done()
    response = await _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    assert response["result"] == "removed"


async def test_untested_write_toggle_bound_to_another_version_refuses(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: RemovalMatterClient,
) -> None:
    fake_unifi.version = "99.0.2"
    hass.config_entries.async_update_entry(
        enabled,
        options={
            **enabled.options,
            OPT_ALLOW_UNTESTED_VERSION: True,
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
            OPT_UNTESTED_WRITE_VERSION: "99.0.1",
            OPT_UNTESTED_WRITE_CONFIRMED: "99.0.1",
        },
    )
    await hass.async_block_till_done()
    await _refused(
        hass,
        "remove_fabric_untested_version_write",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_real_removal_needs_the_read_tier_gate(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: RemovalMatterClient,
) -> None:
    """A real removal on an untested version needs the report toggle too."""
    fake_unifi.version = "99.0.1"
    hass.config_entries.async_update_entry(
        enabled,
        options={
            **enabled.options,
            OPT_ALLOW_UNTESTED_VERSION: False,
            OPT_ALLOW_UNTESTED_VERSION_WRITE: True,
        },
    )
    await hass.async_block_till_done()
    await _refused(
        hass,
        "remove_fabric_untested_version",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)
    assert OPT_UNTESTED_WRITE_VERSION not in enabled.options
    assert OPT_UNTESTED_WRITE_CONFIRMED not in enabled.options


async def test_removal_refused_when_write_mode_is_not_api(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    hass.config_entries.async_update_entry(
        enabled,
        options={OPT_ALLOW_FABRIC_REMOVAL: True, OPT_ONLY_UNIFI_CONSOLE: True},
    )
    await hass.async_block_till_done()
    await _refused(
        hass,
        "write_mode_not_enabled",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)
    # A dry run changes nothing and stays allowed.
    response = await _remove(hass, device_id=stale_device, confirm=False)
    assert response["result"] == "would_remove"


async def test_removal_refused_when_write_is_latched(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    await enabled.runtime_data.store.async_latch_write("fabric_changed", "11.0.104")
    await _refused(
        hass,
        "write_latched",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)
    response = await _remove(hass, device_id=stale_device, confirm=False)
    assert response["result"] == "would_remove"


@pytest.mark.parametrize("uptime", ["restarted", "unknown"])
@pytest.mark.parametrize("dry_run", [True, False])
async def test_refuses_when_console_just_restarted_or_uptime_unknown(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: RemovalMatterClient,
    uptime: str,
    dry_run: bool,
) -> None:
    fake_unifi.started_at = sync.dt_util.utcnow() if uptime == "restarted" else None
    await _refused(
        hass,
        "remove_fabric_console_unsettled",
        device_id=stale_device,
        dry_run=dry_run,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_removal_allowed_once_console_has_settled(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_unifi.started_at = sync.dt_util.utcnow()
    await _refused(
        hass, "remove_fabric_console_unsettled", device_id=stale_device, confirm=False
    )
    freezer.tick(timedelta(minutes=16))
    response = await _remove(hass, device_id=stale_device, confirm=False)
    assert response["result"] == "would_remove"


@pytest.mark.parametrize("dry_run", [True, False])
async def test_refuses_empty_node_list_while_clients_are_listed(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: RemovalMatterClient,
    dry_run: bool,
) -> None:
    assert fake_unifi.clients
    fake_unifi.matter_nodes = []
    await _refused(
        hass,
        "remove_fabric_node_list_empty",
        device_id=stale_device,
        dry_run=dry_run,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_removal_leaves_a_durable_record_without_ids(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    events: list[Any] = []
    hass.bus.async_listen(EVENT_FABRIC_REMOVED, events.append)
    await _remove(hass, device_id=stale_device, confirm=False)
    await hass.async_block_till_done()
    assert events == []  # a dry run changes nothing and records nothing
    caplog.set_level(logging.DEBUG)
    await _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    await hass.async_block_till_done()
    (event,) = events
    assert event.data == {
        "entry_id": enabled.entry_id,
        "device": "Stale plug x",
        "result": "removed",
        "error": None,
    }
    assert _leaks(str(event.data)) == []
    assert "Stale plug x" in caplog.text
    assert enabled.entry_id in caplog.text
    assert _leaks(caplog.text) == []


async def test_refuses_with_pending_attempt(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    store = enabled.runtime_data.store
    # Long expired: any pending entry refuses, not only a blocking one.
    await store.async_set_pending(
        str(STALE), PendingAttempt(sync.dt_util.utcnow() - timedelta(days=3))
    )
    await _refused(
        hass,
        "remove_fabric_pending",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_refuses_with_add_record(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    store = enabled.runtime_data.store
    await store.async_record_added(
        str(STALE), sync.dt_util.utcnow(), 1000777, "11.0.104", None
    )
    await _refused(
        hass,
        "remove_fabric_add_record",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_refuses_sleepy(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    _raw(fake_matter_client, STALE).node_data.attributes["0/47/65532"] = 2
    await _refused(
        hass,
        "remove_fabric_sleepy",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_refuses_unavailable(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    _raw(fake_matter_client, STALE).available = False
    await _refused(
        hass,
        "remove_fabric_unavailable",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_refuses_when_device_turns_unavailable_before_the_read(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    original = matter_source.async_get_nodes

    async def then_unavailable(*args: Any, **kwargs: Any) -> Any:
        nodes = await original(*args, **kwargs)
        _raw(fake_matter_client, STALE).available = False
        return nodes

    with patch.object(matter_source, "async_get_nodes", then_unavailable):
        await _refused(
            hass,
            "remove_fabric_table_unknown",
            device_id=stale_device,
            dry_run=False,
            confirm=True,
        )
    _nothing_sent(fake_matter_client)


@pytest.mark.parametrize(
    "table",
    [
        RuntimeError("read failed"),
        None,
        "garbage",
        # Vendor id unreadable everywhere, UniFi only by label: the report
        # verdict is True, but the strict selection refuses.
        [
            FakeFabricData(HA_FABRIC_ID, HA_VENDOR, HA_INDEX),
            FakeFabricData(UNIFI_FABRIC_ID, None, UNIFI_INDEX, "UniFi"),
        ],
    ],
)
async def test_refuses_unknown_table(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    table: Any,
) -> None:
    fake_matter_client.fabric_tables[STALE] = table
    await _refused(
        hass,
        "remove_fabric_table_unknown",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    assert fake_matter_client.sent == []


async def test_refuses_read_timeout(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    fake_matter_client.fabric_wait = asyncio.Event()
    task = hass.async_create_task(
        _remove(hass, device_id=stale_device, dry_run=False, confirm=True)
    )
    await _spin_and_tick(freezer, matter_source.FABRIC_READ_TIMEOUT + 1)
    with pytest.raises(ServiceValidationError) as err:
        await asyncio.wait_for(task, 5)
    assert err.value.translation_key == "remove_fabric_table_unknown"
    assert fake_matter_client.sent == []


async def test_refuses_several_unifi_fabrics(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    fake_matter_client.fabric_tables[STALE] = [*stale_table(), unifi_entry(9)]
    await _refused(
        hass,
        "remove_fabric_several",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    assert fake_matter_client.sent == []


@pytest.mark.parametrize("how", ["no_attribute", "wrong_fabric_id", "no_server_id"])
async def test_refuses_when_ha_fabric_index_not_positively_known(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    how: str,
) -> None:
    if how == "no_attribute":
        del _raw(fake_matter_client, STALE).node_data.attributes["0/62/5"]
    elif how == "wrong_fabric_id":
        fake_matter_client.server_info.fabric_id = OTHER_FABRIC_ID + 1
    else:
        fake_matter_client.server_info = SimpleNamespace(
            compressed_fabric_id=int(FAKE_FABRIC, 16)
        )
    await _refused(
        hass,
        "remove_fabric_own_unknown",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_own_index_pointing_at_unifi_refuses(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    # A hostile cache that claims UniFi's entry is Home Assistant's.
    _raw(fake_matter_client, STALE).node_data.attributes["0/62/5"] = UNIFI_INDEX
    fake_matter_client.fabric_tables[STALE] = [
        ha_entry(),
        unifi_entry(fabric_id=HA_FABRIC_ID),
    ]
    await _refused(
        hass,
        "remove_fabric_own_unknown",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    assert fake_matter_client.sent == []


async def test_refuses_when_ha_fabric_unknown_or_unbound(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    with patch.object(matter_source, "current_fabric", return_value=None):
        await _refused(
            hass,
            "remove_fabric_ha_fabric_unknown",
            device_id=stale_device,
            dry_run=False,
            confirm=True,
        )
    store = enabled.runtime_data.store
    store._fabric = None
    await _refused(
        hass,
        "remove_fabric_ha_fabric_unknown",
        device_id=stale_device,
        dry_run=False,
        confirm=True,
    )
    _nothing_sent(fake_matter_client)


async def test_refuses_device_of_another_fabric_or_not_matter(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    matter_entry: MockConfigEntry,
    fake_matter_client: RemovalMatterClient,
) -> None:
    registry = dr.async_get(hass)
    other = registry.async_get_or_create(
        config_entry_id=matter_entry.entry_id,
        identifiers={
            ("matter", f"deviceid_00000000000000BB-{STALE:016X}-MatterNodeDevice")
        },
        name="Old fabric twin",
    )
    await _refused(
        hass, "device_not_matter", device_id=other.id, dry_run=False, confirm=True
    )
    await _refused(hass, "device_not_matter", device_id="no-such-device", confirm=False)
    _nothing_sent(fake_matter_client)


async def test_refuses_child_device_and_bridged_device(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    matter_entry: MockConfigEntry,
    stale_device: str,
    fake_children: dict[str, FakeChildDevice],
    fake_matter_client: RemovalMatterClient,
) -> None:
    """Issue 159: a child device (2026.12) is refused, never resolved to its
    node, because the removal is irreversible and acts on the whole node."""
    child = add_child(fake_children, stale_device, STALE)
    assert matter_source.node_id_for_device(hass, child) == STALE
    for data in ({"dry_run": False, "confirm": True}, {"confirm": False}):
        err = await _refused(
            hass, "remove_fabric_child_device", device_id=child, **data
        )
        assert not _leaks(str(err))
    bridged = dr.async_get(hass).async_get_or_create(
        config_entry_id=matter_entry.entry_id,
        identifiers={("matter", f"deviceid_{FAKE_FABRIC}-{STALE:016X}-2")},
        name="Bridged twin",
    )
    await _refused(
        hass, "device_not_matter", device_id=bridged.id, dry_run=False, confirm=True
    )
    _nothing_sent(fake_matter_client)
    # The node device itself is still accepted.
    response = await _remove(hass, device_id=stale_device, confirm=False)
    assert response["result"] == "would_remove"


async def test_refuses_device_not_in_node_list(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    with patch.object(matter_source, "async_get_nodes", return_value=[]):
        await _refused(
            hass,
            "device_not_matter",
            device_id=stale_device,
            dry_run=False,
            confirm=True,
        )
    _nothing_sent(fake_matter_client)


async def test_refuses_while_busy(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
) -> None:
    manager = enabled.runtime_data.sync_manager
    async with manager.async_exclusive():
        await _refused(
            hass,
            "sync_in_progress",
            device_id=stale_device,
            dry_run=False,
            confirm=True,
        )
    _nothing_sent(fake_matter_client)


async def test_refuses_when_not_loaded(hass: HomeAssistant) -> None:
    services.async_setup_services(hass)
    await _refused(hass, "not_loaded", device_id="x", confirm=True, dry_run=False)


# ------------------------------------------------------------ never automatic


async def test_reports_write_runs_and_autosync_never_remove(
    hass: HomeAssistant,
    enabled: MockConfigEntry,
    stale_device: str,
    fake_matter_client: RemovalMatterClient,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        enabled,
        options={
            OPT_ALLOW_FABRIC_REMOVAL: True,
            OPT_ONLY_UNIFI_CONSOLE: True,
            CONF_WRITE_MODE: WRITE_MODE_API,
            OPT_AUTO_SYNC: True,
        },
    )
    await hass.async_block_till_done()
    manager = enabled.runtime_data.sync_manager
    await manager.async_plan()
    await manager.async_plan(automatic=True)
    await manager.async_apply(confirm=True)
    await manager.async_apply(confirm=True, automatic=True)
    await hass.services.async_call(
        DOMAIN,
        "sync",
        {"dry_run": False, "confirm": True, "device_id": stale_device},
        blocking=True,
        return_response=True,
    )
    before = len(fake_unifi.calls)
    for _ in range(4):
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    # The automatic sync did run (it read UniFi), and still removed nothing.
    assert len(fake_unifi.calls) > before
    _nothing_sent(fake_matter_client)


def test_only_the_service_path_can_remove() -> None:
    """async_remove_fabric has exactly one caller, inside the guarded method."""
    package = COMPONENT
    callers = {
        path.name: path.read_text(encoding="utf-8").count("async_remove_fabric(")
        for path in package.rglob("*.py")
    }
    assert {k: v for k, v in callers.items() if v} == {
        "matter_source.py": 1,  # the definition
        "sync.py": 1,
    }
    source = inspect.getsource(sync.SyncManager._async_remove_stale_fabric_locked)
    assert "async_remove_fabric(" in source
    # The guarded method is reached only from the service.
    for path in package.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "async_remove_stale_fabric(" in text:
            assert path.name in {"sync.py", "services.py"}, path.name
    assert "remove_stale_fabric" not in inspect.getsource(autosync)
    assert "fabric_removal" not in inspect.getsource(autosync)


def test_unifi_allowlist_is_unchanged() -> None:
    """The fabric removal added no UniFi request of any kind."""
    assert (
        frozenset(
            {
                ("GET", endpoints.SYSINFO),
                ("GET", endpoints.ACTIVE_CLIENTS),
                ("GET", endpoints.MATTER_NODES),
                ("GET", endpoints.THREAD_NETWORKS),
                ("POST", endpoints.LOGIN),
                ("POST", endpoints.MATTER_NODES),
                # Issue 12: the one name PUT of one node.
                ("PUT", endpoints.MATTER_NODE),
            }
        )
        == endpoints.ALLOWED_REQUESTS
    )
    assert frozenset({"GET", "POST", "PUT"}) == endpoints.ALLOWED_METHODS
    assert (
        "fabric"
        not in (COMPONENT / "unifi" / "endpoints.py")
        .read_text(encoding="utf-8")
        .casefold()
    )


# ------------------------------------------------------------ strings and docs


def test_option_in_settings_form_off_by_default() -> None:
    import json

    for path in (COMPONENT / "strings.json", COMPONENT / "translations" / "en.json"):
        strings = json.loads(path.read_text(encoding="utf-8"))
        step = strings["options"]["step"]["settings"]["sections"]["advanced"]
        assert step["data"]["allow_fabric_removal"] == (
            "Allow stale fabric removal (cannot be undone)"
        )
        assert "Off by default" in step["data_description"]["allow_fabric_removal"]
        for key in (
            "disabled",
            "confirm_required",
            "device_required",
            "ha_fabric_unknown",
            "unsupported",
            "untested_version",
            "unifi_unreadable",
            "unavailable",
            "sleepy",
            "pending",
            "add_record",
            "table_unknown",
            "not_stale",
            "own_unknown",
            "none",
            "several",
        ):
            message = strings["exceptions"][f"remove_fabric_{key}"]["message"]
            assert message.endswith("Nothing was changed."), key


async def test_options_form_offers_the_toggle_off(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    schema = flat_schema(result["data_schema"])
    key = next(k for k in schema if k == OPT_ALLOW_FABRIC_REMOVAL)
    assert key.default() is False
    result = await configure_confirming(
        hass, result["flow_id"], {OPT_ALLOW_FABRIC_REMOVAL: True}
    )
    assert setup_integration.options[OPT_ALLOW_FABRIC_REMOVAL] is True


def test_docs_say_this_is_the_one_change_to_a_device() -> None:
    for name in ("stale-fabric.md", "write-mode.md", "safety-model.md"):
        text = (ROOT / "docs" / name).read_text(encoding="utf-8")
        assert "remove_stale_fabric" in text, name
        assert "cannot be" in text and ("undone" in text or "restored" in text), name
    stale = (ROOT / "docs" / "stale-fabric.md").read_text(encoding="utf-8")
    assert "one feature of the integration that changes a device" in stale


# ------------------------------------------------------------ matter_source edges


async def test_read_table_unknown_without_reader_or_node(
    hass: HomeAssistant, enabled: MockConfigEntry, stale_device: str
) -> None:
    plain = SimpleNamespace(get_nodes=lambda: [])
    with patch.object(matter_source, "get_matter_client", return_value=plain):
        assert await matter_source.async_read_fabric_table(hass, STALE) is None
        assert matter_source.fabric_removal_supported(hass) is False

    def broken() -> list[Any]:
        raise RuntimeError("boom")

    reader = SimpleNamespace(get_nodes=broken, get_matter_fabrics=lambda n: [])
    with patch.object(matter_source, "get_matter_client", return_value=reader):
        assert await matter_source.async_read_fabric_table(hass, STALE) is None
    absent = SimpleNamespace(get_nodes=lambda: [], get_matter_fabrics=lambda n: [])
    with patch.object(matter_source, "get_matter_client", return_value=absent):
        assert await matter_source.async_read_fabric_table(hass, STALE) is None


def test_server_fabric_id_is_strict() -> None:
    class Raising:
        @property
        def server_info(self) -> Any:
            raise RuntimeError("boom")

    assert matter_source._server_fabric_id(Raising()) is None
    for value in (None, True, 0, -1, 2**64, "1", 1.0):
        client = SimpleNamespace(server_info=SimpleNamespace(fabric_id=value))
        assert matter_source._server_fabric_id(client) is None
    ok = SimpleNamespace(server_info=SimpleNamespace(fabric_id=HA_FABRIC_ID))
    assert matter_source._server_fabric_id(ok) == HA_FABRIC_ID


@pytest.mark.parametrize(
    ("response", "status"),
    [
        (None, None),
        ({"statusCode": 0}, 0),
        ({"status_code": 3}, 3),
        (SimpleNamespace(StatusCode=9), 9),
        ({"statusCode": True}, None),
        ("text", None),
    ],
)
def test_noc_status(response: Any, status: int | None) -> None:
    assert matter_source._noc_status(response) == status


def test_command_builder_without_chip() -> None:
    with patch.dict("sys.modules", {"chip.clusters": None}):
        assert matter_source._build_remove_fabric_command(1) is None
