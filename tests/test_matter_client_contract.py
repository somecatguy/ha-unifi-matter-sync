"""Contract tests against the REAL Matter client and the real HA matter component.

The rest of the suite uses hand written fakes, so a rename or a signature
change in `matter-python-client` or in Home Assistant's matter component would
not fail anything. These tests import the real packages (the version pinned by
the Home Assistant core of the test harness, see requirements_test.txt) and
assert every name, signature and constant that `matter_source.py` relies on.

They skip cleanly when the client package is not installed. CI installs it, so
there they must run (the CI log shows them as passed, not skipped).
"""

from __future__ import annotations

import annotationlib
import dataclasses
import importlib
import inspect
import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from homeassistant.core import HomeAssistant
import pytest

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.matter_source import (
    _build_revoke_command,
    parse_fabric_data,
)

from .fakes import FabricMatterClient

_REASON = (
    "matter-python-client is not installed: the Matter client contract tests "
    "need the real package (pip install -r requirements_test.txt)"
)


def _require(name: str, reason: str) -> Any:
    """Import a module, skip when absent, or fail when CI demands the package.

    CI sets UNIFI_MATTER_REQUIRE_CLIENT=1 so a missing package can never turn
    these tests into silent skips there.
    """
    if os.environ.get("UNIFI_MATTER_REQUIRE_CLIENT") == "1":
        return importlib.import_module(name)
    return pytest.importorskip(name, reason=reason)


client_module = _require("matter_server.client.client", _REASON)
node_module = _require("matter_server.client.models.node", _REASON)
common_models = _require("matter_server.common.models", _REASON)
chip_objects = _require("chip.clusters.Objects", _REASON)
ha_helpers = _require(
    "homeassistant.components.matter.helpers",
    "the Home Assistant matter component is not importable",
)
ha_adapter = _require(
    "homeassistant.components.matter.adapter",
    "the Home Assistant matter adapter needs matter-python-client",
)

MatterClient: Any = client_module.MatterClient
MatterNode: Any = node_module.MatterNode
MatterFabricData: Any = node_module.MatterFabricData
MatterNodeData: Any = common_models.MatterNodeData
CommissioningParameters: Any = common_models.CommissioningParameters
Clusters: Any = chip_objects


def _params(func: Any) -> list[inspect.Parameter]:
    """Return the parameters of an unbound method without self."""
    return [p for p in inspect.signature(func).parameters.values() if p.name != "self"]


def _can_call(func: Any, *args: Any, **kwargs: Any) -> None:
    """Raise TypeError when func cannot be called like this."""
    inspect.signature(func).bind(None, *args, **kwargs)


# ---------------------------------------------------------------- HA component


def test_ha_entry_data_exposes_adapter() -> None:
    """runtime_data.adapter is the field matter_source reads."""
    fields = {f.name for f in dataclasses.fields(ha_helpers.MatterEntryData)}
    assert "adapter" in fields


def test_ha_adapter_sets_matter_client() -> None:
    """MatterAdapter(...).matter_client is the attribute matter_source reads."""
    client = MagicMock()
    adapter = ha_adapter.MatterAdapter(MagicMock(), client, MagicMock())
    assert adapter.matter_client is client


async def test_get_matter_client_reads_real_entry_data(hass: HomeAssistant) -> None:
    """get_matter_client works on a real MatterEntryData holding a real adapter."""
    client = MagicMock()
    adapter = ha_adapter.MatterAdapter(hass, client, MagicMock())
    entry = SimpleNamespace(
        runtime_data=ha_helpers.MatterEntryData(adapter, MagicMock())
    )
    with patch.object(
        hass.config_entries, "async_loaded_entries", return_value=[entry]
    ) as loaded:
        assert matter_source.get_matter_client(hass) is client
    loaded.assert_called_once_with("matter")


async def test_get_matter_not_loaded_is_guarded(hass: HomeAssistant) -> None:
    """get_matter raises IndexError without a loaded entry; we return None."""
    with patch.object(hass.config_entries, "async_loaded_entries", return_value=[]):
        with pytest.raises(IndexError):
            ha_helpers.get_matter(hass)
        assert matter_source.peek_matter_client(hass) is None


def test_ha_matter_domain_constant() -> None:
    """The domain we look up is the domain of the real component."""
    from homeassistant.components.matter import const

    assert const.DOMAIN == matter_source.MATTER_DOMAIN


def test_ha_device_identifier_format() -> None:
    """Our identifier pattern parses what the real component builds."""
    server_info = SimpleNamespace(compressed_fabric_id=0xABCDEF0123456789)
    endpoint = SimpleNamespace(
        node=SimpleNamespace(node_id=0x2A, get_compose_parent=lambda _ep: None),
        endpoint_id=0,
        is_bridged_device=False,
    )
    device_id = ha_helpers.get_device_id(server_info, endpoint)
    assert device_id == "ABCDEF0123456789-000000000000002A-MatterNodeDevice"
    identifier = f"deviceid_{device_id}"
    match = matter_source._NODE_IDENTIFIER.match(identifier)
    assert match is not None
    assert int(match.group("node"), 16) == 0x2A


@pytest.mark.parametrize(
    ("fabric", "node_id"),
    [(0xABCDEF0123456789, 0x2A), (1, 1), (2**64 - 1, 2**64 - 1)],
)
def test_identifier_pattern_matches_get_node_device_identifier(
    fabric: int, node_id: int
) -> None:
    """Our pattern parses exactly what HA's public helper builds for a node."""
    server_info = SimpleNamespace(compressed_fabric_id=fabric)
    domain, identifier = ha_helpers.get_node_device_identifier(server_info, node_id)
    assert domain == matter_source.MATTER_DOMAIN
    match = matter_source._NODE_IDENTIFIER.match(identifier)
    assert match is not None
    # The fabric as _server_fabric formats it, so stored scopes keep matching.
    client = SimpleNamespace(server_info=server_info)
    assert match.group("fabric").upper() == matter_source._server_fabric(client)
    assert int(match.group("node"), 16) == node_id


def test_identifier_pattern_skips_bridged_endpoint_devices() -> None:
    """A bridged endpoint's device id is not a node identifier for us."""
    server_info = SimpleNamespace(compressed_fabric_id=0xABCDEF0123456789)
    endpoint = SimpleNamespace(
        node=SimpleNamespace(node_id=0x2A, get_compose_parent=lambda _ep: None),
        endpoint_id=3,
        is_bridged_device=True,
    )
    device_id = ha_helpers.get_device_id(server_info, endpoint)
    assert device_id.endswith("-3")
    assert matter_source._NODE_IDENTIFIER.match(f"deviceid_{device_id}") is None
    # Nor a child device identifier (issue 159): a bridged device stays refused.
    assert matter_source._CHILD_IDENTIFIER.match(f"deviceid_{device_id}") is None


@pytest.mark.parametrize("endpoint_id", [1, 2, 13, 65534])
def test_child_identifier_pattern_matches_ha_helper(endpoint_id: int) -> None:
    """Issue 159: our child pattern parses what HA 2026.12+ builds for a child.

    get_child_device_identifier only exists from Home Assistant 2026.12 on;
    on older harness versions this skips (there are no child devices there).
    """
    if not hasattr(ha_helpers, "get_child_device_identifier"):
        pytest.skip("Home Assistant before 2026.12 has no Matter child devices")
    server_info = SimpleNamespace(compressed_fabric_id=0xABCDEF0123456789)
    endpoint = SimpleNamespace(
        node=SimpleNamespace(node_id=0x2A, get_compose_parent=lambda _ep: None),
        endpoint_id=endpoint_id,
        is_bridged_device=False,
    )
    domain, identifier = ha_helpers.get_child_device_identifier(server_info, endpoint)
    assert domain == matter_source.MATTER_DOMAIN
    assert matter_source._NODE_IDENTIFIER.match(identifier) is None
    match = matter_source._CHILD_IDENTIFIER.match(identifier)
    assert match is not None
    assert int(match.group("node"), 16) == 0x2A
    assert int(match.group("endpoint")) == endpoint_id
    # The child's node part is exactly its parent node device's identifier.
    _, node_identifier = ha_helpers.get_node_device_identifier(server_info, 0x2A)
    assert identifier == f"{node_identifier}-{endpoint_id}"


def test_ha_helper_signatures() -> None:
    """get_matter(hass) and get_node_device_identifier(server_info, node_id)."""
    fmt = annotationlib.Format.STRING
    get_matter = inspect.signature(ha_helpers.get_matter, annotation_format=fmt)
    assert list(get_matter.parameters) == ["hass"]
    identifier = inspect.signature(
        ha_helpers.get_node_device_identifier, annotation_format=fmt
    )
    assert list(identifier.parameters) == ["server_info", "node_id"]


def test_ha_open_window_call_matches_ours() -> None:
    """HA's own share path calls open_commissioning_window with the node id only."""
    from homeassistant.components.matter import api

    source = inspect.getsource(api.websocket_open_commissioning_window)
    assert "matter_client.open_commissioning_window(node_id=node.node_id)" in source


# ---------------------------------------------------------------- client API


def test_get_nodes_is_a_plain_method() -> None:
    """matter_source calls list(client.get_nodes()) without awaiting."""
    assert not inspect.iscoroutinefunction(MatterClient.get_nodes)
    assert _params(MatterClient.get_nodes) == []


def test_get_matter_fabrics_signature() -> None:
    """get_matter_fabrics(node_id) is awaitable (we await it when awaitable)."""
    assert inspect.iscoroutinefunction(MatterClient.get_matter_fabrics)
    params = _params(MatterClient.get_matter_fabrics)
    assert [p.name for p in params] == ["node_id"]
    _can_call(MatterClient.get_matter_fabrics, 1)


def test_open_commissioning_window_signature() -> None:
    """Callable with the node id alone: every other parameter has a default."""
    assert inspect.iscoroutinefunction(MatterClient.open_commissioning_window)
    params = _params(MatterClient.open_commissioning_window)
    assert params[0].name == "node_id"
    assert params[0].default is inspect.Parameter.empty
    assert all(p.default is not inspect.Parameter.empty for p in params[1:])
    _can_call(MatterClient.open_commissioning_window, 1)


def test_send_device_command_signature() -> None:
    """The revoke fallback sends (node_id, 0, command, timed_request_timeout_ms=...)."""
    assert inspect.iscoroutinefunction(MatterClient.send_device_command)
    names = [p.name for p in _params(MatterClient.send_device_command)]
    assert names[:3] == ["node_id", "endpoint_id", "command"]
    assert "timed_request_timeout_ms" in names
    _can_call(
        MatterClient.send_device_command, 1, 0, object(), timed_request_timeout_ms=5000
    )


def test_revoke_path_is_consistent_with_client() -> None:
    """Either the client has revoke_commissioning(node_id) or we use the fallback.

    matter-python-client 1.4.0 has no revoke_commissioning, so the fallback
    (send_device_command with a RevokeCommissioning command) is the live path.
    If a later client adds the method, it must accept the node id alone.
    """
    revoke = getattr(MatterClient, "revoke_commissioning", None)
    if revoke is None:
        assert hasattr(MatterClient, "send_device_command")
    else:
        assert inspect.iscoroutinefunction(revoke)
        _can_call(revoke, 1)


def test_fake_client_matches_real_signatures() -> None:
    """The test fakes keep the real parameter names for the calls we make."""
    fake = FabricMatterClient(yields=0)
    for name in ("get_nodes", "get_matter_fabrics"):
        real_names = [p.name for p in _params(getattr(MatterClient, name))]
        fake_names = [p.name for p in _params(getattr(type(fake), name))]
        assert fake_names == real_names, name
        assert inspect.iscoroutinefunction(
            getattr(MatterClient, name)
        ) == inspect.iscoroutinefunction(getattr(type(fake), name))
    assert inspect.iscoroutinefunction(type(fake).open_commissioning_window)


# ---------------------------------------------------------------- data classes


def test_commissioning_parameters_fields() -> None:
    """The three fields we require exist; the optional ones are tolerated."""
    fields = {f.name for f in dataclasses.fields(CommissioningParameters)}
    assert {"setup_pin_code", "setup_manual_code", "setup_qr_code"} <= fields
    manual = next(
        f for f in dataclasses.fields(CommissioningParameters) if "manual" in f.name
    )
    assert manual.type in (str, "str")


def test_fabric_data_fields_are_the_ones_we_parse() -> None:
    """MatterFabricData has the fields parse_fabric_data reads, with the same names."""
    fields = {f.name for f in dataclasses.fields(MatterFabricData)}
    assert {"vendor_id", "fabric_label", "vendor_name", "fabric_index"} <= fields
    assert set(matter_source._DATA_VENDOR_NAMES) & fields == {"vendor_id"}
    assert set(matter_source._DATA_LABEL_NAMES) & fields == {"fabric_label"}
    assert set(matter_source._DATA_VENDOR_NAME_NAMES) & fields == {"vendor_name"}


def test_parse_fabric_data_on_real_dataclass() -> None:
    """Real MatterFabricData objects parse to the right verdict."""
    unifi = MatterFabricData(
        fabric_id=1,
        vendor_id=matter_source.UNIFI_VENDOR_ID,
        fabric_index=2,
        fabric_label="UniFi",
        vendor_name="Ubiquiti",
    )
    ha = MatterFabricData(fabric_id=3, vendor_id=4939, fabric_index=1)
    assert parse_fabric_data([ha, unifi]) == (True, 2)
    assert parse_fabric_data([ha]) == (False, 1)


# ---------------------------------------------------------------- node model


def _real_node(attributes: dict[str, Any] | None = None) -> Any:
    from datetime import UTC, datetime

    now = datetime(2026, 1, 1, tzinfo=UTC)
    return MatterNode(
        MatterNodeData(
            node_id=7,
            date_commissioned=now,
            last_interview=now,
            interview_version=1,
            available=True,
            is_bridge=False,
            attributes=attributes or {},
        )
    )


def test_matter_node_attributes_we_read() -> None:
    """node_id, available, is_bridge_device, device_info and node_data.attributes."""
    for name in ("node_id", "available", "is_bridge_device", "device_info"):
        assert isinstance(inspect.getattr_static(MatterNode, name), property), name
    node = _real_node({"0/49/65532": 2})
    assert node.node_id == 7
    assert node.available is True
    assert node.is_bridge_device is False
    assert node.node_data.attributes == {"0/49/65532": 2}
    # The matter_source helper reads exactly that mapping.
    assert matter_source._node_attributes(node) == {"0/49/65532": 2}
    assert matter_source._thread_confirmed(matter_source._node_attributes(node))


def test_basic_information_fields_we_read() -> None:
    """device_info is a BasicInformation cluster: nodeLabel, productName, vendorName."""
    fields = {f.name for f in dataclasses.fields(Clusters.BasicInformation)}
    assert {"nodeLabel", "productName", "vendorName"} <= fields
    info = Clusters.BasicInformation(
        nodeLabel="Lamp", productName="Bulb", vendorName="Acme"
    )
    holder = SimpleNamespace(device_info=info)
    assert matter_source._info(holder, "nodeLabel") == "Lamp"
    assert matter_source._info(holder, "productName") == "Bulb"
    assert matter_source._info(holder, "vendorName") == "Acme"


async def test_async_get_nodes_with_real_node_objects(hass: HomeAssistant) -> None:
    """Real MatterNode objects flow through async_get_nodes."""
    node = _real_node({"0/49/65532": 2, "0/62/2": 5, "0/62/3": 2})
    client = SimpleNamespace(get_nodes=lambda: [node])
    with patch.object(matter_source, "get_matter_client", return_value=client):
        nodes = await matter_source.async_get_nodes(hass)
    assert [n.node_id for n in nodes] == [7]
    assert nodes[0].is_thread is True
    assert nodes[0].supported_fabrics == 5
    assert nodes[0].commissioned_fabrics == 2


# ---------------------------------------------------------------- constants


def test_attribute_paths_and_ids_match_the_cluster_definitions() -> None:
    """Every "<endpoint>/<cluster>/<attribute>" constant and id we use is right."""
    creds = Clusters.OperationalCredentials
    assert (
        f"0/{creds.id}/{creds.Attributes.Fabrics.attribute_id}"
        == matter_source._FABRICS
    )
    assert (
        f"0/{creds.id}/{creds.Attributes.SupportedFabrics.attribute_id}"
        == matter_source._SUPPORTED_FABRICS
    )
    assert (
        f"0/{creds.id}/{creds.Attributes.CommissionedFabrics.attribute_id}"
        == matter_source._COMMISSIONED_FABRICS
    )
    diag = Clusters.GeneralDiagnostics
    assert (
        f"0/{diag.id}/{diag.Attributes.NetworkInterfaces.attribute_id}"
        == matter_source._NETWORK_INTERFACES
    )
    netcom = Clusters.NetworkCommissioning
    assert (
        f"0/{netcom.id}/{netcom.Attributes.FeatureMap.attribute_id}"
        == matter_source._NETWORK_COMMISSIONING_FEATURE_MAP
    )
    assert (
        netcom.Attributes.FeatureMap.attribute_id
        == matter_source._FEATURE_MAP_ATTRIBUTE
    )
    assert Clusters.PowerSource.id == matter_source._POWER_SOURCE_CLUSTER
    assert Clusters.IcdManagement.id == matter_source._ICD_MANAGEMENT_CLUSTER


def test_feature_bits_and_enum_values() -> None:
    """Thread, battery, interface type and status code values."""
    assert (
        Clusters.NetworkCommissioning.Bitmaps.Feature.kThreadNetworkInterface.value
        == matter_source._THREAD_FEATURE_BIT
    )
    assert (
        Clusters.PowerSource.Bitmaps.Feature.kBattery.value
        == matter_source._POWER_SOURCE_BATTERY_BIT
    )
    assert (
        Clusters.GeneralDiagnostics.Enums.InterfaceTypeEnum.kThread.value
        == matter_source._INTERFACE_TYPE_THREAD
    )
    assert (
        Clusters.AdministratorCommissioning.Enums.StatusCode.kWindowNotOpen.value
        == matter_source._STATUS_WINDOW_NOT_OPEN
    )


def test_struct_field_ids() -> None:
    """Struct field tags used when a node reports raw field ids."""

    def tags(struct: Any) -> dict[str, int]:
        return {d.Label: d.Tag for d in struct.descriptor.Fields}

    iface = tags(Clusters.GeneralDiagnostics.Structs.NetworkInterface)
    assert iface["IPv6Addresses"] == matter_source._FIELD_IPV6_ADDRESSES
    assert iface["type"] == matter_source._FIELD_TYPE
    fabric = tags(Clusters.OperationalCredentials.Structs.FabricDescriptorStruct)
    assert fabric["vendorID"] == matter_source._FIELD_VENDOR_ID
    assert fabric["label"] == matter_source._FIELD_LABEL
    # The tolerant name lists contain the real field names.
    assert "IPv6Addresses" in matter_source._IPV6_FIELD_NAMES
    assert "type" in matter_source._TYPE_FIELD_NAMES
    assert "vendorID" in matter_source._VENDOR_FIELD_NAMES
    assert "label" in matter_source._LABEL_FIELD_NAMES


# ---------------------------------------------------------------- revoke command


def test_revoke_command_is_the_real_cluster_command() -> None:
    """_build_revoke_command returns AdministratorCommissioning.RevokeCommissioning."""
    command = _build_revoke_command()
    real = Clusters.AdministratorCommissioning.Commands.RevokeCommissioning
    assert isinstance(command, real)
    assert real.cluster_id == Clusters.AdministratorCommissioning.id
    # It is a timed command, which is why the call passes timed_request_timeout_ms.
    assert real.must_use_timed_invoke is True


async def test_revoke_sends_the_real_command(hass: HomeAssistant) -> None:
    """async_revoke_commissioning calls send_device_command the way the real API binds."""
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def send(*args: Any, **kwargs: Any) -> None:
        inspect.signature(MatterClient.send_device_command).bind(None, *args, **kwargs)
        calls.append((args, kwargs))

    client = SimpleNamespace(send_device_command=send)
    with patch.object(matter_source, "get_matter_client", return_value=client):
        assert await matter_source.async_revoke_commissioning(hass, 9) is True
    ((args, kwargs),) = calls
    assert args[:2] == (9, 0)
    assert isinstance(
        args[2], Clusters.AdministratorCommissioning.Commands.RevokeCommissioning
    )
    assert kwargs == {"timed_request_timeout_ms": 5000}


# ---------------------------------------------------------------- errors


def test_error_classes_have_error_codes() -> None:
    """CommissioningWindowError reads error_code from MatterError subclasses."""
    from matter_server.common import errors

    assert errors.UnknownError.error_code == 0
    err = errors.NodeNotReady("x")
    assert matter_source._error_code(err) == str(err.error_code)


def test_cluster_status_attribute_is_not_provided_by_the_client() -> None:
    """Record that the window-not-open check relies on the message text.

    matter-python-client raises MatterError subclasses that carry error_code
    and no cluster_status attribute, so _window_not_open falls back to text.
    If a later client adds the attribute, this test fails and the check can be
    simplified.
    """
    from matter_server.common import errors

    for cls in (errors.MatterError, errors.SDKStackError, errors.UnknownError):
        assert not hasattr(cls("x"), "cluster_status")


# ---------------------------------------------------------------- remove fabric (issue 15)


def test_remove_fabric_command_is_the_real_cluster_command() -> None:
    """RemoveFabric: OperationalCredentials (0x003E), command 0x0A, fabricIndex."""
    real = Clusters.OperationalCredentials.Commands.RemoveFabric
    command = matter_source._build_remove_fabric_command(7)
    assert isinstance(command, real)
    assert command.fabricIndex == 7
    assert real.cluster_id == Clusters.OperationalCredentials.id == 0x003E
    assert real.command_id == 0x0A
    fields = {d.Label: d.Tag for d in real.descriptor.Fields}
    assert fields == {"fabricIndex": 0}
    # Not a timed command, so the integration passes no timed request timeout.
    assert real.must_use_timed_invoke is False
    assert real.response_type == "NOCResponse"


def test_real_client_removes_fabrics_the_same_way() -> None:
    """The client's own remove_matter_fabric sends the same command, untimed."""
    source = inspect.getsource(MatterClient.remove_matter_fabric)
    assert "send_device_command" in source
    assert "Clusters.OperationalCredentials.Commands.RemoveFabric(" in source
    assert "fabricIndex=fabric_index" in source
    assert "timed_request_timeout_ms" not in source


def test_current_fabric_index_is_the_active_fabric() -> None:
    """0/62/5 is CurrentFabricIndex, which the client itself reports as active."""
    creds = Clusters.OperationalCredentials
    assert (
        f"0/{creds.id}/{creds.Attributes.CurrentFabricIndex.attribute_id}"
        == matter_source._CURRENT_FABRIC_INDEX
    )
    source = inspect.getsource(MatterClient.node_diagnostics)
    assert "CurrentFabricIndex" in source
    assert "active_fabric_index=fabric_index" in source


def test_fabric_data_and_server_info_fields_for_removal() -> None:
    """fabric_index and fabric_id on MatterFabricData, fabric_id on server_info."""
    fields = {f.name for f in dataclasses.fields(MatterFabricData)}
    assert {"fabric_index", "fabric_id", "vendor_id"} <= fields
    assert set(matter_source._DATA_INDEX_NAMES) & fields == {"fabric_index"}
    assert set(matter_source._DATA_FABRIC_ID_NAMES) & fields == {"fabric_id"}
    server = {f.name for f in dataclasses.fields(common_models.ServerInfoMessage)}
    assert {"fabric_id", "compressed_fabric_id"} <= server
    struct = Clusters.OperationalCredentials.Structs.FabricDescriptorStruct
    assert {d.Label: d.Tag for d in struct.descriptor.Fields}["fabricIndex"] == 254


def test_parse_fabric_entries_on_real_dataclass() -> None:
    ha = MatterFabricData(fabric_id=11, vendor_id=4939, fabric_index=1)
    unifi = MatterFabricData(
        fabric_id=22, vendor_id=matter_source.UNIFI_VENDOR_ID, fabric_index=2
    )
    assert matter_source.parse_fabric_entries([ha, unifi], 11) == (
        matter_source.FabricEntry(1, 4939, True),
        matter_source.FabricEntry(2, matter_source.UNIFI_VENDOR_ID, False),
    )


async def test_remove_fabric_sends_the_real_command(hass: HomeAssistant) -> None:
    """async_remove_fabric calls send_device_command the way the real API binds."""
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def send(*args: Any, **kwargs: Any) -> Any:
        inspect.signature(MatterClient.send_device_command).bind(None, *args, **kwargs)
        calls.append((args, kwargs))
        return Clusters.OperationalCredentials.Commands.NOCResponse(statusCode=0)

    client = SimpleNamespace(send_device_command=send)
    with patch.object(matter_source, "get_matter_client", return_value=client):
        assert await matter_source.async_remove_fabric(hass, 9, 4) is None
    ((args, kwargs),) = calls
    assert args[:2] == (9, 0)
    assert isinstance(args[2], Clusters.OperationalCredentials.Commands.RemoveFabric)
    assert args[2].fabricIndex == 4
    assert kwargs == {}


async def test_noc_response_error_status_is_reported(hass: HomeAssistant) -> None:
    """A real NOCResponse with an error status is reported by its number."""
    status = Clusters.OperationalCredentials.Enums.NodeOperationalCertStatusEnum
    response = Clusters.OperationalCredentials.Commands.NOCResponse(
        statusCode=status.kInvalidFabricIndex
    )

    async def send(*args: Any, **kwargs: Any) -> Any:
        return response

    client = SimpleNamespace(send_device_command=send)
    with patch.object(matter_source, "get_matter_client", return_value=client):
        result = await matter_source.async_remove_fabric(hass, 9, 4)
    assert result == f"NOCResponse status {int(status.kInvalidFabricIndex)}"
