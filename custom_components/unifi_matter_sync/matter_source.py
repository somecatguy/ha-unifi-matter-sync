"""The ONLY module that touches Home Assistant Matter internals.

Everything here fails closed: when the Matter integration, its runtime data or
its client is missing, a translated HomeAssistantError is raised and a repair
issue is created, so the integration stays in report-only mode.

Accessed internals (unverified on the target HA version, see README):
- homeassistant.components.matter.helpers.get_matter(hass).matter_client
- MatterClient.get_nodes(), MatterClient.open_commissioning_window(node_id),
  always with default arguments (believed, not verified, to be what Home
  Assistant's own share button uses; live-sensitive, not yet verified live)
- MatterNode.node_id, .available, .is_bridge_device, .device_info, .node_data.attributes
- GeneralDiagnostics NetworkInterfaces (0/51/0), parsed tolerantly; anything
  that cannot be parsed is skipped and nothing here ever raises
- MatterClient.get_matter_fabrics(node_id) (the call behind Home Assistant's
  Manage fabrics dialog): it re-reads OperationalCredentials Fabrics from the
  device without fabric filtering, but only while the node is available;
  otherwise it returns the cached, fabric filtered list. Entries are
  MatterFabricData (vendor_id, vendor_name, fabric_index, fabric_label,
  fabric_id), parsed tolerantly. A failed or timed out call is unknown.
- OperationalCredentials Fabrics (0/62/1) from the cached node data, only when
  get_matter_fabrics does not exist. The cache comes from a fabric filtered
  subscription, so it normally shows Home Assistant's own fabric only: it
  counts as evidence only when it shows UniFi's fabric, otherwise unknown.
- For the guarded stale fabric removal only (issue 15): the fabric_index and
  fabric_id of each MatterFabricData from a fresh get_matter_fabrics read,
  MatterClient.server_info.fabric_id, the cached OperationalCredentials
  CurrentFabricIndex (0/62/5, fabric scoped, so it is Home Assistant's own
  index), and MatterClient.send_device_command with an OperationalCredentials
  RemoveFabric command. These values live in memory for one service call;
  they are never stored, logged or returned.
- Device registry identifiers ("matter", "deviceid_<fabric>-<node>-MatterNodeDevice")
- From Home Assistant 2026.12 on, child device identifiers ("matter",
  "deviceid_<fabric>-<node>-MatterNodeDevice-<endpoint>") and
  ChildDeviceEntry.parent_device_id, only to resolve a service target that is
  a child device to its node device (issue 159). Read from source, not live.
- MatterClient.server_info.compressed_fabric_id (the value Home Assistant puts
  in those identifiers), read tolerantly. When it is missing, the fabric is
  taken from the identifiers of the current nodes only when they all agree.
  The fabric id scopes stored state; it is never logged or shown.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import inspect
import logging
import re
from typing import Any, Final, NoReturn

from homeassistant.components.matter.helpers import get_matter
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util

from . import ipv6
from .const import (
    DEFAULT_SLEEPY_MODELS,
    DOMAIN,
    FABRIC_CACHE_TTL,
    ISSUE_MATTER_UNAVAILABLE,
    MATTER_DOMAIN,
    SHARE_TIMEOUT_DEFAULT,
    TEST_NODE_ID_MIN,
)
from .drift import HaThreadReport
from .models import HaMatterNode
from .scope import clean_network
from .unifi.api import MatterShareCode, clean_ext_pan_id, sanitize_error_code

_LOGGER = logging.getLogger(__name__)

_NODE_IDENTIFIER = re.compile(
    r"^deviceid_(?P<fabric>[0-9A-Fa-f]{16})-(?P<node>[0-9A-Fa-f]{16})-MatterNodeDevice$"
)
# Home Assistant 2026.12 can split a node into child devices, for example one
# per socket of a power strip (helpers.get_child_device_identifier): the
# identifier is the node's with "-<endpoint>" appended, the entry is a
# ChildDeviceEntry whose parent_device_id is the node device, and it is not in
# DeviceRegistry.devices. Bridged devices ("deviceid_<fabric>-<node>-<endpoint>")
# match neither pattern and stay refused.
_CHILD_IDENTIFIER = re.compile(
    r"^deviceid_(?P<fabric>[0-9A-Fa-f]{16})-(?P<node>[0-9A-Fa-f]{16})"
    r"-MatterNodeDevice-(?P<endpoint>[0-9]+)$"
)

# Attribute paths are "<endpoint>/<cluster>/<attribute>".
_NETWORK_COMMISSIONING_FEATURE_MAP = "0/49/65532"
_THREAD_FEATURE_BIT = 0x02
_POWER_SOURCE_CLUSTER = 47
_POWER_SOURCE_BATTERY_BIT = 0x02
_ICD_MANAGEMENT_CLUSTER = 70
_FEATURE_MAP_ATTRIBUTE = 65532
# Thread Network Diagnostics NetworkName: which Thread network the node is
# on, used only to tell which config entry is responsible for it.
_THREAD_NETWORK_NAME = "0/53/2"
# Thread Network Diagnostics ExtendedPanId: tells two networks with the same
# name apart and survives a rename.
_THREAD_EXT_PAN_ID = "0/53/4"
# Thread Network Diagnostics Channel: compared with the channel UniFi lists
# (drift check only).
_THREAD_CHANNEL = "0/53/0"
_ROUTING_ROLE = "0/53/1"
# Thread Network Diagnostics RoutingRole: 2 SleepyEndDevice, 3 EndDevice,
# 4 REED, 5 Router, 6 Leader (0 unspecified and 1 unassigned mean unknown).
_ROUTING_ROLE_SLEEPY = 2
_ROUTING_ROLES_NOT_SLEEPY = frozenset({4, 5, 6})
_ROUTING_ROLES_KNOWN = frozenset({2, 3, 4, 5, 6})
_SUPPORTED_FABRICS = "0/62/2"
_COMMISSIONED_FABRICS = "0/62/3"
# GeneralDiagnostics NetworkInterfaces. Struct field ids: 6 IPv6Addresses
# (list of 16 byte octet strings), 7 Type (4 is Thread).
_NETWORK_INTERFACES = "0/51/0"
_FIELD_IPV6_ADDRESSES = 6
_FIELD_TYPE = 7
_IPV6_FIELD_NAMES = ("IPv6Addresses", "iPv6Addresses", "ipv6Addresses")
_TYPE_FIELD_NAMES = ("Type", "type")
_INTERFACE_TYPE_THREAD = 4
_INTERFACE_TYPE_OTHER = -1
_HEX_ADDRESS = re.compile(r"[0-9A-Fa-f]{32}")
_OCTET_PREFIXES = ("hex:", "b64:", "base64:")
# OperationalCredentials Fabrics. Struct field ids: 1 RootPublicKey,
# 2 VendorID, 3 FabricID, 4 NodeID, 5 Label, 254 FabricIndex. Only the vendor
# id and a boolean derived from the label are ever read; the other fields are
# never touched or kept.
_FABRICS = "0/62/1"
_FIELD_VENDOR_ID = 2
_FIELD_LABEL = 5
_VENDOR_FIELD_NAMES = ("VendorID", "vendorId", "vendor_id", "vendorID")
_LABEL_FIELD_NAMES = ("Label", "label")
# Connectivity Standards Alliance vendor id of Ubiquiti Inc.
UNIFI_VENDOR_ID = 5587
_UNIFI_LABEL_WORDS = ("unifi", "ubiquiti")
_SCALARS = (str, bytes, bytearray, int, float, list, tuple)
# MatterFabricData from get_matter_fabrics. The fabric id is never read.
_DATA_VENDOR_NAMES = ("vendor_id", "vendorId", "vendorID", "VendorID")
_DATA_LABEL_NAMES = ("fabric_label", "fabricLabel", "label", "Label")
_DATA_VENDOR_NAME_NAMES = ("vendor_name", "vendorName")
_NO_FIELD_ID = -1

# get_matter_fabrics sends a read to the device: bounded per node, at most a
# few at a time, and cached in memory for a while (a fabric table rarely
# changes). A read right before a commissioning window is never cached.
FABRIC_READ_TIMEOUT = 8.0
FABRIC_READ_CONCURRENCY = 3
# A manual report reads again, without the cache, the few devices whose
# cached verdict holds UniFi's fabric and that are missing, stale or
# ambiguous (issue 75). Same per read timeout and concurrency, and the whole
# refresh is capped by this budget; whatever is not read in time keeps its
# cached verdict.
FABRIC_REFRESH_BUDGET = 30.0

# A revoke that hangs must not hold the sync lock forever.
REVOKE_TIMEOUT = 10.0


class CommissioningWindowError(HomeAssistantError):
    """The Matter server raised while opening a commissioning window.

    Carries only the exception class name and a sanitized error code, never
    the exception message, which may contain parameters.
    """

    def __init__(
        self,
        error_class: str,
        error_code: str | None,
        status: str | None = None,
    ) -> None:
        """Initialize with the class name, the sanitized code and the status.

        `status` is a key of WINDOW_STATUS_HINTS when the failure was
        recognised as an AdministratorCommissioning status, else None.
        """
        known = status if status in WINDOW_STATUS_HINTS else None
        super().__init__(
            translation_domain=DOMAIN,
            translation_key=(
                f"commissioning_window_{known}"
                if known
                else "commissioning_window_open_failed"
            ),
            translation_placeholders={"error_class": error_class},
        )
        self.error_class = error_class
        self.error_code = error_code
        self.status = known

    @property
    def hint(self) -> str:
        """Return a short plain explanation of the status, or an empty text."""
        return WINDOW_STATUS_HINTS.get(self.status or "", "")


# AdministratorCommissioning status codes: Busy (2) and PAKEParameterError (3)
# for OpenCommissioningWindow, WindowNotOpen (4) for RevokeCommissioning. The
# Matter server client does not expose the cluster status as an attribute, so
# it is also recognised from the error text, which is searched and never kept.
WINDOW_STATUS_HINTS: Final[dict[str, str]] = {
    "busy": (
        "A commissioning window is already open on the device, or a "
        "commissioning attempt is still running. Wait for it to end and try again."
    ),
    "pake": (
        "The device rejected the commissioning window parameters (PAKE "
        "parameter error)."
    ),
    "not_open": "The device reports that no commissioning window is open.",
}
_WINDOW_STATUS_CODES: Final = {2: "busy", 3: "pake", 4: "not_open"}
_WINDOW_STATUS_WORDS: Final = (
    ("busy", ("busy",)),
    ("pake", ("pakeparametererror", "pake_parameter_error", "pake parameter")),
    ("not_open", ("windownotopen", "window_not_open", "window not open")),
)


def window_status(err: BaseException) -> str | None:
    """Return busy, pake or not_open when err carries that status, else None."""
    for name in ("cluster_status", "clusterStatus"):
        value = getattr(err, name, None)
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and value in _WINDOW_STATUS_CODES
        ):
            return _WINDOW_STATUS_CODES[value]
    try:
        text = str(err).casefold()
    except Exception:  # noqa: BLE001 - a hostile str() must not break this
        return None
    for status, words in _WINDOW_STATUS_WORDS:
        if any(word in text for word in words):
            return status
    return None


def _error_code(err: BaseException) -> str | None:
    """Return a sanitized error_code attribute of err, if it has one."""
    value = getattr(err, "error_code", None)
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    return sanitize_error_code(value)


def _raise_unavailable(hass: HomeAssistant) -> NoReturn:
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_MATTER_UNAVAILABLE,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_MATTER_UNAVAILABLE,
    )
    raise HomeAssistantError(
        translation_domain=DOMAIN, translation_key="matter_unavailable"
    )


def peek_matter_client(hass: HomeAssistant) -> Any:
    """Return the Matter client, or None. Never raises, never touches issues."""
    client: Any = None
    try:
        # get_matter raises IndexError when no Matter entry is loaded.
        client = get_matter(hass).matter_client
    except AttributeError, IndexError, KeyError:
        client = None
    if client is None or not callable(getattr(client, "get_nodes", None)):
        return None
    return client


def get_matter_client(hass: HomeAssistant) -> Any:
    """Return the Matter client used by HA's Matter integration."""
    client = peek_matter_client(hass)
    if client is None:
        _raise_unavailable(hass)
    ir.async_delete_issue(hass, DOMAIN, ISSUE_MATTER_UNAVAILABLE)
    return client


@dataclass(frozen=True, slots=True)
class MatterPreflight:
    """What the setup doctor may know about Matter. Counts and booleans only.

    `fabric` is Home Assistant's compressed fabric id, only to compare it with
    the store; it is kept out of repr and never shown.
    """

    loaded: bool
    client: bool
    readable: bool
    thread_nodes: int = 0
    ipv6_nodes: int = 0
    unavailable: int = 0
    fabric: str | None = field(default=None, repr=False)
    # Thread nodes per reported Thread network name, and how many report
    # none. Used by the doctor for counts only; names are never shown.
    networks: Mapping[str, int] = field(default_factory=dict, repr=False)
    no_network: int = 0
    # The Thread network each Thread node reports (drift check, counts only).
    thread_reports: tuple[HaThreadReport, ...] = field(default=(), repr=False)


def preflight(hass: HomeAssistant) -> MatterPreflight:
    """Inspect the Matter side read only, from the client's cached nodes.

    Unlike get_matter_client it never creates or deletes a repair issue and
    never raises. It sends nothing to any device: get_nodes() and the node
    attributes are the Matter server's cache.
    """
    loaded = bool(hass.config_entries.async_loaded_entries(MATTER_DOMAIN))
    client = peek_matter_client(hass)
    if client is None:
        return MatterPreflight(loaded=loaded, client=False, readable=False)
    try:
        raw_nodes = list(client.get_nodes())
    except Exception:  # noqa: BLE001 - unverified client API, unknown
        return MatterPreflight(loaded=loaded, client=True, readable=False)
    thread = ipv6_count = unavailable = no_network = 0
    networks: dict[str, int] = {}
    reports: list[HaThreadReport] = []
    node_ids: list[int] = []
    for raw in raw_nodes:
        node_id = getattr(raw, "node_id", None)
        if not isinstance(node_id, int) or isinstance(node_id, bool):
            continue
        node_ids.append(node_id)
        attributes = _node_attributes(raw)
        if (
            node_id >= TEST_NODE_ID_MIN
            or bool(getattr(raw, "is_bridge_device", False))
            or not _is_thread(attributes)
        ):
            continue
        thread += 1
        reports.append(
            HaThreadReport(
                thread_network_name(attributes),
                clean_ext_pan_id(attributes.get(_THREAD_EXT_PAN_ID)),
                thread_channel(attributes),
            )
        )
        if (network := thread_network_name(attributes)) is None:
            no_network += 1
        else:
            networks[network] = networks.get(network, 0) + 1
        if not bool(getattr(raw, "available", False)):
            unavailable += 1
        if parse_network_interfaces(
            attributes.get(_NETWORK_INTERFACES), _thread_confirmed(attributes)
        ):
            ipv6_count += 1
    return MatterPreflight(
        loaded=loaded,
        client=True,
        readable=True,
        thread_nodes=thread,
        ipv6_nodes=ipv6_count,
        unavailable=unavailable,
        fabric=_fabric_of(hass, client, node_ids),
        networks=networks,
        no_network=no_network,
        thread_reports=tuple(reports),
    )


def _node_attributes(node: Any) -> Mapping[str, Any]:
    node_data = getattr(node, "node_data", None)
    attributes = getattr(node_data, "attributes", None)
    return attributes if isinstance(attributes, Mapping) else {}


def _thread_confirmed(attributes: Mapping[str, Any]) -> bool:
    feature_map = attributes.get(_NETWORK_COMMISSIONING_FEATURE_MAP)
    return (
        isinstance(feature_map, int)
        and not isinstance(feature_map, bool)
        and bool(feature_map & _THREAD_FEATURE_BIT)
    )


def _is_thread(attributes: Mapping[str, Any]) -> bool:
    feature_map = attributes.get(_NETWORK_COMMISSIONING_FEATURE_MAP)
    if isinstance(feature_map, int) and not isinstance(feature_map, bool):
        return bool(feature_map & _THREAD_FEATURE_BIT)
    # Not detectable: assume Thread, the user can ignore the node in options.
    return True


def _struct_field(struct: Any, field_id: int, names: tuple[str, ...]) -> Any:
    """Return a struct field by numeric id, numeric string or name, else None."""
    if isinstance(struct, Mapping):
        folded = {name.casefold() for name in names}
        for key, value in struct.items():
            # A bool key equals 0 or 1, never a field id used here.
            if isinstance(key, int):
                if key == field_id:
                    return value
                continue
            if isinstance(key, str) and (
                key.strip() == str(field_id) or key.strip().casefold() in folded
            ):
                return value
        return None
    for name in names:
        value = getattr(struct, name, None)
        if value is not None:
            return value
    return None


def _interface_type(value: Any) -> int | None:
    """Return the interface type, None when missing, OTHER when unknown."""
    if value is None:
        return None
    if isinstance(value, bool):
        return _INTERFACE_TYPE_OTHER
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            return int(text)
        if "thread" in text.casefold():
            return _INTERFACE_TYPE_THREAD
    return _INTERFACE_TYPE_OTHER


def _decode_hex(text: str) -> bytes | None:
    try:
        return bytes.fromhex(text)
    except ValueError:
        return None


def _decode_b64(text: str) -> bytes | None:
    try:
        return base64.b64decode(text, validate=True)
    except binascii.Error, ValueError:
        return None


def _octets(value: Any) -> bytes | None:
    """Decode an octet string from bytes, a list of ints, hex or base64."""
    if isinstance(value, bytes | bytearray):
        return bytes(value)
    if isinstance(value, list | tuple):
        if all(
            isinstance(i, int) and not isinstance(i, bool) and 0 <= i <= 255
            for i in value
        ):
            return bytes(value)
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    lowered = text.casefold()
    if lowered.startswith("hex:"):
        return _decode_hex(text[4:])
    for prefix in _OCTET_PREFIXES[1:]:
        if lowered.startswith(prefix):
            return _decode_b64(text[len(prefix) :])
    if _HEX_ADDRESS.fullmatch(text):
        return bytes.fromhex(text)
    return _decode_b64(text)


def _stable_address(value: Any) -> str | None:
    """Return the stable address for one encoded entry, else None."""
    if isinstance(value, str):
        lowered = value.strip().casefold()
        if not lowered.startswith(_OCTET_PREFIXES) and ":" in lowered:
            return ipv6.stable_from_text(value)
    raw = _octets(value)
    return ipv6.stable_from_packed(raw) if raw is not None else None


def parse_network_interfaces(value: Any, thread_confirmed: bool) -> tuple[str, ...]:
    """Return the stable Thread IPv6 addresses from NetworkInterfaces.

    Interfaces of type Thread count. An interface without a type counts only
    when it is the node's only interface and the node is Thread confirmed.
    Never raises; unparsable parts are skipped.
    """
    try:
        if not isinstance(value, list | tuple):
            return ()
        found: list[str] = []
        untyped_allowed = thread_confirmed and len(value) == 1
        for interface in value:
            addresses = _struct_field(
                interface, _FIELD_IPV6_ADDRESSES, _IPV6_FIELD_NAMES
            )
            if not isinstance(addresses, list | tuple):
                continue
            kind = _interface_type(
                _struct_field(interface, _FIELD_TYPE, _TYPE_FIELD_NAMES)
            )
            if kind is None and not untyped_allowed:
                continue
            if kind is not None and kind != _INTERFACE_TYPE_THREAD:
                continue
            found.extend(
                address
                for entry in addresses
                if (address := _stable_address(entry)) is not None
            )
        return ipv6.unique(found)
    except Exception:  # noqa: BLE001 - unknown live encoding, never raise
        return ()


def _vendor_id(value: Any) -> int | None:
    """Return a vendor id from an int, a decimal or 0x hex string, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            return int(text)
        if text[:2].casefold() == "0x" and text[2:] and _is_hex(text[2:]):
            return int(text[2:], 16)
    return None


def _is_hex(text: str) -> bool:
    return all(char in "0123456789abcdefABCDEF" for char in text)


def _label_says_unifi(value: Any) -> bool | None:
    """Return whether a label names UniFi, None when there is no text label."""
    if not isinstance(value, str):
        return None
    folded = value.casefold()
    return any(word in folded for word in _UNIFI_LABEL_WORDS)


def _verdict(vendor_raw: Any, texts: Iterable[Any]) -> bool | None:
    """Return whether one fabric is UniFi's, None when it cannot be told.

    UniFi's fabric is recognised by vendor id; the texts (label, vendor name)
    are only a fallback when the vendor id is missing or unreadable.
    """
    vendor = _vendor_id(vendor_raw)
    if vendor is not None:
        return vendor == UNIFI_VENDOR_ID
    verdicts = [_label_says_unifi(text) for text in texts]
    if any(verdict is True for verdict in verdicts):
        return True
    if any(verdict is False for verdict in verdicts):
        return False
    return None


def _fabric_is_unifi(entry: Any) -> bool | None:
    """Return the verdict for one 0/62/1 struct, None when it is unreadable."""
    if entry is None or isinstance(entry, _SCALARS):
        return None
    return _verdict(
        _struct_field(entry, _FIELD_VENDOR_ID, _VENDOR_FIELD_NAMES),
        [_struct_field(entry, _FIELD_LABEL, _LABEL_FIELD_NAMES)],
    )


def _fabric_data_is_unifi(entry: Any) -> bool | None:
    """Return the verdict for one MatterFabricData, None when it is unreadable."""
    if entry is None or isinstance(entry, _SCALARS):
        return None
    return _verdict(
        _struct_field(entry, _NO_FIELD_ID, _DATA_VENDOR_NAMES),
        [
            _struct_field(entry, _NO_FIELD_ID, _DATA_LABEL_NAMES),
            _struct_field(entry, _NO_FIELD_ID, _DATA_VENDOR_NAME_NAMES),
        ],
    )


def _table_verdict(
    value: Any, entry_verdict: Callable[[Any], bool | None]
) -> tuple[bool | None, int | None]:
    try:
        if not isinstance(value, list | tuple):
            return None, None
        verdicts = [entry_verdict(entry) for entry in value]
        if any(verdict is True for verdict in verdicts):
            return True, len(verdicts)
        if any(verdict is None for verdict in verdicts):
            return None, len(verdicts)
        return False, len(verdicts)
    except Exception:  # noqa: BLE001 - unknown live encoding, never raise
        return None, None


def parse_fabrics(value: Any) -> tuple[bool | None, int | None]:
    """Return (UniFi fabric present, number of fabrics) from 0/62/1.

    (None, None) when the attribute is not a list. With an unreadable entry
    the answer is True only when another entry is UniFi's, else None
    (unknown). Never raises and never keeps an identifier, key or label.
    """
    return _table_verdict(value, _fabric_is_unifi)


def parse_fabric_data(value: Any) -> tuple[bool | None, int | None]:
    """Return (UniFi fabric present, number of fabrics) from get_matter_fabrics.

    Same rules as parse_fabrics, for MatterFabricData objects or dicts. The
    label or the vendor name count only when the vendor id is missing.
    """
    return _table_verdict(value, _fabric_data_is_unifi)


def cached_fabric_verdict(value: Any) -> tuple[bool | None, int | None]:
    """Return the verdict from the cached, fabric filtered 0/62/1 attribute.

    The cache comes from a fabric filtered subscription: it can show that
    UniFi's fabric is there, but never that it is absent. So False becomes
    None (unknown) and is not counted as readable; only True is kept.
    """
    verdict, count = parse_fabrics(value)
    return (True if verdict is True else None), count


def _fabrics_call(client: Any) -> Callable[..., Any] | None:
    call = getattr(client, "get_matter_fabrics", None)
    return call if callable(call) else None


@dataclass(frozen=True, slots=True)
class _FabricRead:
    at: datetime
    unifi_fabric: bool | None
    fabric_count: int | None


class FabricReader:
    """Read fabric tables with get_matter_fabrics: bounded, cached, in memory.

    Only nodes the caller asks for are read. An unavailable node is never
    read (the call would return the filtered cache) and stays unknown. A
    failed or timed out call is unknown and is not cached. Holds only a
    boolean and a count per node.
    """

    def __init__(self) -> None:
        """Initialize an empty cache."""
        self._cache: dict[int, _FabricRead] = {}

    def clear(self) -> None:
        """Forget every cached result."""
        self._cache.clear()

    async def async_update_nodes(
        self,
        hass: HomeAssistant,
        nodes: Iterable[HaMatterNode],
        wanted: Callable[[HaMatterNode], bool],
        *,
        fresh: bool = False,
    ) -> list[HaMatterNode]:
        """Return the nodes with fabric results for the wanted ones.

        Nodes that are not wanted are returned unchanged. When the client has
        no get_matter_fabrics, every node is returned unchanged (their values
        came from the cached attribute). fresh=True skips the cache.
        """
        node_list = list(nodes)
        call = _fabrics_call(get_matter_client(hass))
        if call is None:
            return node_list
        now = dt_util.utcnow()
        semaphore = asyncio.Semaphore(FABRIC_READ_CONCURRENCY)

        async def one(node: HaMatterNode) -> HaMatterNode:
            if not wanted(node):
                return node
            if not node.available:
                return replace(node, unifi_fabric=None, fabric_count=None)
            cached = self._cache.get(node.node_id)
            if not fresh and cached is not None and now - cached.at < FABRIC_CACHE_TTL:
                return replace(
                    node,
                    unifi_fabric=cached.unifi_fabric,
                    fabric_count=cached.fabric_count,
                    fabric_cached=True,
                )
            async with semaphore:
                read = await _async_read_fabrics(call, node.node_id)
            if read is None:
                self._cache.pop(node.node_id, None)
                return replace(
                    node, unifi_fabric=None, fabric_count=None, fabric_cached=False
                )
            self._cache[node.node_id] = _FabricRead(dt_util.utcnow(), *read)
            return replace(
                node, unifi_fabric=read[0], fabric_count=read[1], fabric_cached=False
            )

        return list(await asyncio.gather(*(one(node) for node in node_list)))

    def forget(self, node_id: int) -> None:
        """Forget the cached result of one node (after a fabric removal)."""
        self._cache.pop(node_id, None)

    async def async_refresh_nodes(
        self,
        hass: HomeAssistant,
        nodes: Iterable[HaMatterNode],
        wanted: Callable[[HaMatterNode], bool],
        *,
        budget: float | None = None,
    ) -> list[HaMatterNode]:
        """Read the wanted nodes again without the cache, for a manual report.

        Only available nodes are read, at most FABRIC_READ_CONCURRENCY at a
        time, each within FABRIC_READ_TIMEOUT and all within budget seconds
        (FABRIC_REFRESH_BUDGET by default).
        A read that fails or does not finish in time keeps the node exactly
        as it was (its cached verdict, still marked cached): a failed refresh
        never turns a present fabric into unknown or absent. Report only: the
        read right before a window is async_update_nodes with fresh=True.
        """
        node_list = list(nodes)
        call = _fabrics_call(get_matter_client(hass))
        picked = [n for n in node_list if n.available and wanted(n)]
        if call is None or not picked:
            return node_list
        semaphore = asyncio.Semaphore(FABRIC_READ_CONCURRENCY)
        done: dict[int, _FabricRead] = {}

        async def one(node: HaMatterNode) -> None:
            async with semaphore:
                read = await _async_read_fabrics(call, node.node_id)
            if read is not None:
                entry = _FabricRead(dt_util.utcnow(), *read)
                self._cache[node.node_id] = entry
                done[node.node_id] = entry

        try:
            async with asyncio.timeout(
                FABRIC_REFRESH_BUDGET if budget is None else budget
            ):
                await asyncio.gather(*(one(node) for node in picked))
        except TimeoutError:
            _LOGGER.debug("Fabric refresh did not finish in time")
        return [
            replace(
                node,
                unifi_fabric=entry.unifi_fabric,
                fabric_count=entry.fabric_count,
                fabric_cached=False,
            )
            if (entry := done.get(node.node_id)) is not None
            else node
            for node in node_list
        ]


async def _async_read_fabrics(
    call: Callable[..., Any], node_id: int
) -> tuple[bool | None, int | None] | None:
    """Call get_matter_fabrics once; None when it failed or timed out."""
    try:
        async with asyncio.timeout(FABRIC_READ_TIMEOUT):
            result = call(node_id)
            if inspect.isawaitable(result):
                result = await result
    except Exception as err:  # noqa: BLE001 - unverified client API, unknown
        # Only the class name: the message may contain the node id.
        _LOGGER.debug("Fabric read failed: %s", type(err).__name__)
        return None
    return parse_fabric_data(result)


def _is_battery_or_icd(attributes: Mapping[str, Any]) -> bool:
    """Return True when the node is sleepy by what it reports.

    Thread RoutingRole (0/53/1) decides when it is known: Router, Leader and
    REED are never sleepy, SleepyEndDevice always is. Otherwise an ICD
    Management attribute on the root endpoint marks it sleepy, and the Power
    Source Battery bit only counts when no RoutingRole is known (a mains
    powered router with a backup battery is not sleepy).
    """
    role = attributes.get(_ROUTING_ROLE)
    if isinstance(role, int) and not isinstance(role, bool):
        if role in _ROUTING_ROLES_NOT_SLEEPY:
            return False
        if role == _ROUTING_ROLE_SLEEPY:
            return True
    icd = False
    battery = False
    for path, value in attributes.items():
        parts = path.split("/")
        if len(parts) != 3:
            continue
        try:
            endpoint, cluster, attribute = (int(p) for p in parts)
        except ValueError:
            continue
        if cluster == _ICD_MANAGEMENT_CLUSTER and endpoint == 0:
            icd = True
        elif (
            cluster == _POWER_SOURCE_CLUSTER
            and attribute == _FEATURE_MAP_ATTRIBUTE
            and isinstance(value, int)
            and value & _POWER_SOURCE_BATTERY_BIT
        ):
            battery = True
    if icd:
        return True
    role_known = isinstance(role, int) and role in _ROUTING_ROLES_KNOWN
    return battery and not role_known


def model_is_sleepy(vendor: str, model: str, sleepy_models: Iterable[str]) -> bool:
    """Return True when every word of a sleepy list entry is in vendor+model."""
    haystack = f"{vendor} {model}".casefold()
    for entry in sleepy_models:
        words = entry.casefold().split()
        if words and all(word in haystack for word in words):
            return True
    return False


def _server_fabric(client: Any) -> str | None:
    """Return the compressed fabric id from server_info, as HA formats it."""
    try:
        info = getattr(client, "server_info", None)
        value = getattr(info, "compressed_fabric_id", None)
    except Exception:  # noqa: BLE001 - unverified client API, unknown
        return None
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**64:
        return f"{value:016X}"
    return None


def _pairs(identifiers: Iterable[Any]) -> Iterator[tuple[Any, Any]]:
    """Yield the two-part (domain, value) identifiers, skipping any other shape.

    Some integrations register identifiers with three parts; unpacking those
    into two names raises ValueError (issue 175).
    """
    for identifier in identifiers:
        if len(identifier) == 2:
            yield identifier[0], identifier[1]


def _registry_identities(hass: HomeAssistant) -> list[tuple[str, int, dr.DeviceEntry]]:
    """Return (fabric, node id, device) for every Matter node identifier.

    Only node devices count: child devices (2026.12 and later) are not in
    DeviceRegistry.devices and their identifiers do not match, so a node
    keeps mapping to its node device and never gains a second claimant.
    """
    found: list[tuple[str, int, dr.DeviceEntry]] = []
    devices: Any = dr.async_get(hass).devices
    # HA 2026.10 exposes a Collection of entries; older versions a mapping.
    entries = devices.values() if isinstance(devices, Mapping) else devices
    for device in entries:
        for domain, identifier in _pairs(device.identifiers):
            if domain != MATTER_DOMAIN:
                continue
            if match := _NODE_IDENTIFIER.match(identifier):
                found.append(
                    (
                        match.group("fabric").upper(),
                        int(match.group("node"), 16),
                        device,
                    )
                )
    return found


def _fabric_of(hass: HomeAssistant, client: Any, node_ids: Iterable[int]) -> str | None:
    if (fabric := _server_fabric(client)) is not None:
        return fabric
    wanted = set(node_ids)
    fabrics = {f for f, node, _ in _registry_identities(hass) if node in wanted}
    # Only an unanimous answer counts: two fabrics for the current nodes
    # means the registry still holds another fabric's devices.
    return fabrics.pop() if len(fabrics) == 1 else None


def current_fabric(hass: HomeAssistant) -> str | None:
    """Return Home Assistant's Matter fabric (compressed id, hex), or None.

    None when it cannot be told: no server_info value and the device
    registry does not agree on one fabric for the current nodes. Raises
    HomeAssistantError (like async_get_nodes) when Matter is unavailable.
    """
    client = get_matter_client(hass)
    try:
        node_ids = [
            node_id
            for raw in client.get_nodes()
            if isinstance(node_id := getattr(raw, "node_id", None), int)
        ]
    except Exception:  # noqa: BLE001 - unverified client API, unknown
        return None
    return _fabric_of(hass, client, node_ids)


def _node_devices(hass: HomeAssistant, fabric: str | None) -> dict[int, dr.DeviceEntry]:
    """Return the registry device per node id of the given fabric.

    With a known fabric only identifiers of that fabric count. With an
    unknown fabric a node id claimed by two different devices maps to none
    of them, so names and created_at never mix between fabrics.
    """
    result: dict[int, dr.DeviceEntry] = {}
    conflicts: set[int] = set()
    for device_fabric, node_id, device in _registry_identities(hass):
        if fabric is not None and device_fabric != fabric:
            continue
        known = result.get(node_id)
        if known is not None and known.id != device.id:
            conflicts.add(node_id)
        result[node_id] = device
    for node_id in conflicts:
        del result[node_id]
    return result


def _identified_node(
    device: Any, pattern: re.Pattern[str], fabric: str | None
) -> tuple[str, int] | None:
    """Return (fabric, node id) from the device's first matching identifier.

    When Home Assistant's fabric is known, identifiers of another fabric
    (left over after a Matter server reset) do not count.
    """
    for domain, identifier in _pairs(getattr(device, "identifiers", ())):
        if domain == MATTER_DOMAIN and (match := pattern.match(identifier)):
            device_fabric = match.group("fabric").upper()
            if fabric is not None and device_fabric != fabric:
                continue
            return device_fabric, int(match.group("node"), 16)
    return None


def _resolve_device(hass: HomeAssistant, device_id: str) -> tuple[int, bool] | None:
    """Return (node id, is a child device) for an HA device id, or None.

    A child device (Home Assistant 2026.12 and later) resolves to its node
    only when its parent is the node device of the same fabric and node, so
    a child never stands for anything but its own node. Its name is never
    read: names always come from the node device (see async_get_nodes).
    """
    registry = dr.async_get(hass)
    device = registry.async_get(device_id)
    if device is None:
        return None
    try:
        fabric = current_fabric(hass)
    except HomeAssistantError:
        fabric = None
    if (node := _identified_node(device, _NODE_IDENTIFIER, fabric)) is not None:
        return node[1], False
    if (child := _identified_node(device, _CHILD_IDENTIFIER, fabric)) is None:
        return None
    # parent_device_id only exists on ChildDeviceEntry (2026.12 and later):
    # on older versions this is never reached with a parent.
    parent_id = getattr(device, "parent_device_id", None)
    if not isinstance(parent_id, str) or parent_id == device.id:
        return None
    parent = registry.async_get(parent_id)
    if parent is None or _identified_node(parent, _NODE_IDENTIFIER, fabric) != child:
        return None
    return child[1], True


def node_id_for_device(hass: HomeAssistant, device_id: str) -> int:
    """Return the Matter node id for an HA device id.

    When Home Assistant's fabric is known, a device of another fabric (left
    over after a Matter server reset) is refused like a non Matter device.
    A child device resolves to its node (share, add, report and name sync
    act on the whole node anyway); a bridged device is refused.
    """
    if (resolved := _resolve_device(hass, device_id)) is not None:
        return resolved[0]
    raise ServiceValidationError(
        translation_domain=DOMAIN, translation_key="device_not_matter"
    )


def is_child_device(hass: HomeAssistant, device_id: str) -> bool:
    """Return True when the device id is a child device of a Matter node."""
    resolved = _resolve_device(hass, device_id)
    return resolved is not None and resolved[1]


def _info(node: Any, attr: str) -> str:
    value = getattr(getattr(node, "device_info", None), attr, None)
    return value if isinstance(value, str) else ""


async def async_get_nodes(
    hass: HomeAssistant, sleepy_models: Iterable[str] = DEFAULT_SLEEPY_MODELS
) -> list[HaMatterNode]:
    """Return one HaMatterNode per Matter node.

    The fabric fields come from the cached attribute only when the client has
    no get_matter_fabrics. Otherwise they stay unknown here (the cache is
    fabric filtered and would wrongly say UniFi's fabric is absent) and
    FabricReader fills them in.
    """
    client = get_matter_client(hass)
    try:
        raw_nodes = list(client.get_nodes())
    except Exception:  # noqa: BLE001 - unverified client API, fail closed
        _raise_unavailable(hass)
    use_attribute = _fabrics_call(client) is None
    sleepy_list = list(sleepy_models)
    devices = _node_devices(
        hass,
        _fabric_of(
            hass,
            client,
            [
                n
                for raw in raw_nodes
                if isinstance(n := getattr(raw, "node_id", None), int)
            ],
        ),
    )
    nodes: list[HaMatterNode] = []
    for raw in raw_nodes:
        node_id = getattr(raw, "node_id", None)
        if not isinstance(node_id, int):
            continue
        device = devices.get(node_id)
        name = (
            ((device.name_by_user or device.name) if device else None)
            or _info(raw, "nodeLabel")
            or _info(raw, "productName")
            or f"Node {node_id}"
        )
        vendor = (device.manufacturer if device else None) or _info(raw, "vendorName")
        model = (device.model if device else None) or _info(raw, "productName")
        attributes = _node_attributes(raw)
        thread_confirmed = _thread_confirmed(attributes)
        unifi_fabric, fabric_count = (
            cached_fabric_verdict(attributes.get(_FABRICS))
            if use_attribute
            else (None, None)
        )
        nodes.append(
            HaMatterNode(
                node_id=node_id,
                name=name,
                vendor=vendor,
                model=model,
                available=bool(getattr(raw, "available", False)),
                is_sleepy=model_is_sleepy(vendor, model, sleepy_list)
                or _is_battery_or_icd(attributes),
                is_bridge=bool(getattr(raw, "is_bridge_device", False)),
                is_thread=_is_thread(attributes),
                is_test_node=node_id >= TEST_NODE_ID_MIN,
                ha_device_id=device.id if device else None,
                added_at=getattr(device, "created_at", None) if device else None,
                thread_confirmed=thread_confirmed,
                supported_fabrics=_opt_int(attributes.get(_SUPPORTED_FABRICS)),
                commissioned_fabrics=_opt_int(attributes.get(_COMMISSIONED_FABRICS)),
                ipv6_addresses=parse_network_interfaces(
                    attributes.get(_NETWORK_INTERFACES), thread_confirmed
                ),
                unifi_fabric=unifi_fabric,
                fabric_count=fabric_count,
                thread_network=thread_network_name(attributes),
                thread_ext_pan_id=clean_ext_pan_id(attributes.get(_THREAD_EXT_PAN_ID)),
                thread_channel=thread_channel(attributes),
            )
        )
    return nodes


def thread_network_name(attributes: Mapping[str, Any]) -> str | None:
    """Return the cached Thread network name of a node, None when unknown."""
    return clean_network(attributes.get(_THREAD_NETWORK_NAME))


def thread_channel(attributes: Mapping[str, Any]) -> int | None:
    """Return the cached Thread channel of a node (11 to 26), None when unknown."""
    channel = _opt_int(attributes.get(_THREAD_CHANNEL))
    return channel if channel is not None and 11 <= channel <= 26 else None


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def async_open_commissioning_window(
    hass: HomeAssistant, node_id: int
) -> MatterShareCode:
    """Open an enhanced commissioning window on a node and return its codes.

    Always called with default arguments (the Matter server default window
    of 300 s); a timeout is never passed. Live-sensitive, not yet verified
    live: no retries and no further parameters.
    """
    client = get_matter_client(hass)
    try:
        params = await client.open_commissioning_window(node_id)
    except Exception as err:  # noqa: BLE001 - unverified client API
        error_class = type(err).__name__
        code = _error_code(err)
        _LOGGER.warning(
            "Matter server could not open a commissioning window: %s%s",
            error_class,
            f" ({code})" if code else "",
        )
        # The message may contain parameters: neither it nor the cause is kept.
        raise CommissioningWindowError(error_class, code, window_status(err)) from None
    manual = getattr(params, "setup_manual_code", None)
    qr_code = getattr(params, "setup_qr_code", None)
    if not isinstance(manual, str) or not isinstance(qr_code, str):
        # The window was opened by this call, so close it again.
        await async_revoke_commissioning(hass, node_id)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="commissioning_window_failed"
        )
    return MatterShareCode(
        manual_code=manual,
        qr_code=qr_code,
        setup_pin_code=_opt_int(getattr(params, "setup_pin_code", None)),
        discriminator=_opt_int(getattr(params, "discriminator", None)),
        vendor_id=_opt_int(getattr(params, "vendor_id", None)),
        product_id=_opt_int(getattr(params, "product_id", None)),
        expires_at=dt_util.utcnow() + timedelta(seconds=SHARE_TIMEOUT_DEFAULT),
    )


def _build_revoke_command() -> Any:
    """Return an AdministratorCommissioning RevokeCommissioning command if possible.

    python-matter-server's client has no revoke method; a revoke can only be
    sent with send_device_command, which needs the chip cluster objects
    (installed with Home Assistant's Matter integration).
    """
    try:
        from chip.clusters import Objects as Clusters  # type: ignore[import-not-found,import-untyped,unused-ignore]  # noqa: PLC0415
    except ImportError:
        return None
    return Clusters.AdministratorCommissioning.Commands.RevokeCommissioning()


# AdministratorCommissioning StatusCode WindowNotOpen.
_STATUS_WINDOW_NOT_OPEN = 4
_WINDOW_NOT_OPEN_WORDS = ("windownotopen", "window_not_open", "window not open")


def _window_not_open(err: BaseException) -> bool:
    """Return True when a revoke failed because no window was open.

    The text is only searched, never logged or kept: it may hold parameters.
    """
    for name in ("cluster_status", "clusterStatus"):
        status = getattr(err, name, None)
        if status == _STATUS_WINDOW_NOT_OPEN and not isinstance(status, bool):
            return True
    try:
        text = str(err).casefold()
    except Exception:  # noqa: BLE001 - a hostile str() must not break this
        return False
    return any(word in text for word in _WINDOW_NOT_OPEN_WORDS)


async def async_revoke_commissioning(hass: HomeAssistant, node_id: int) -> bool:
    """Best effort revoke of an open commissioning window (10 s at most).

    Returns True when the revoke was sent and answered. Per the Matter spec a
    revoke also expires an armed fail-safe, so callers send it only while no
    other controller can be commissioning with the code. The log line tells
    apart: no revoke path on this Matter server ("revoke unsupported"), no
    window open any more ("window already closed") and any other failure
    ("revoke failed" with the class name only).
    """
    try:
        client = get_matter_client(hass)
        revoke = getattr(client, "revoke_commissioning", None)
        async with asyncio.timeout(REVOKE_TIMEOUT):
            if callable(revoke):
                await revoke(node_id)
            else:
                command = _build_revoke_command()
                send = getattr(client, "send_device_command", None)
                if command is None or not callable(send):
                    _LOGGER.info("revoke unsupported: no revoke command available")
                    return False
                await send(node_id, 0, command, timed_request_timeout_ms=5000)
    except Exception as err:  # noqa: BLE001 - best effort only, includes TimeoutError
        if _window_not_open(err):
            _LOGGER.info("revoke not needed: window already closed")
        else:
            _LOGGER.info("revoke failed: %s", type(err).__name__)
        return False
    _LOGGER.info("revoked")
    return True


# ------------------------------------------------- guarded stale fabric removal
#
# Issue 15. Used only by the remove_stale_fabric service, one device per call.
# The fabric index and fabric id of each entry are needed to pick the fabric
# to remove and to recognise Home Assistant's own; they live in memory for
# that one call and are never stored, logged or returned.

# OperationalCredentials CurrentFabricIndex. Read from the cached node data:
# the Matter server's subscription is Home Assistant's own, so this is the
# index of Home Assistant's fabric on the device (the value Home Assistant's
# Manage fabrics dialog uses to protect its own entry).
_CURRENT_FABRIC_INDEX = "0/62/5"
_DATA_INDEX_NAMES = ("fabric_index", "fabricIndex")
_DATA_FABRIC_ID_NAMES = ("fabric_id", "fabricId", "fabricID")
# FabricIndex 0 and 255 are reserved by the Matter specification.
FABRIC_INDEX_MIN = 1
FABRIC_INDEX_MAX = 254
_VENDOR_ID_MAX = 0xFFFF
# One RemoveFabric command, never retried.
REMOVE_FABRIC_TIMEOUT = 15.0


@dataclass(frozen=True, slots=True)
class FabricEntry:
    """One entry of a fresh fabric table. The repr hides the index."""

    index: int | None = field(repr=False)
    vendor_id: int | None
    # True when the entry's fabric id equals Home Assistant's server fabric
    # id, False when it differs, None when either is unreadable.
    server_fabric_id: bool | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class FabricTable:
    """One fresh, unfiltered fabric table read. In memory only, never logged."""

    entries: tuple[FabricEntry, ...] = field(repr=False)
    # Home Assistant's own fabric index on the device, None when unknown.
    own_index: int | None = field(repr=False)
    # The same verdict a report computes from this read (see parse_fabric_data).
    unifi_fabric: bool | None
    fabric_count: int | None


def _strict_int(value: Any, low: int, high: int) -> int | None:
    """Return value when it is a real int in [low, high], else None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if low <= value <= high else None


def _server_fabric_id(client: Any) -> int | None:
    """Return server_info.fabric_id (Home Assistant's fabric id), or None."""
    try:
        value = getattr(getattr(client, "server_info", None), "fabric_id", None)
    except Exception:  # noqa: BLE001 - unverified client API, unknown
        return None
    return _strict_int(value, 1, 2**64 - 1)


def parse_fabric_entries(
    value: Any, server_fabric_id: int | None
) -> tuple[FabricEntry, ...] | None:
    """Return the entries of a get_matter_fabrics result, strictly.

    None when the result is not a list. An entry whose index or vendor id is
    not a plain integer in range keeps None there, so the caller can refuse.
    Never raises.
    """
    try:
        if not isinstance(value, list | tuple):
            return None
        entries: list[FabricEntry] = []
        for entry in value:
            if entry is None or isinstance(entry, _SCALARS):
                entries.append(FabricEntry(None, None, None))
                continue
            index = _strict_int(
                _struct_field(entry, _NO_FIELD_ID, _DATA_INDEX_NAMES),
                FABRIC_INDEX_MIN,
                FABRIC_INDEX_MAX,
            )
            vendor = _strict_int(
                _struct_field(entry, _NO_FIELD_ID, _DATA_VENDOR_NAMES),
                0,
                _VENDOR_ID_MAX,
            )
            fabric_id = _strict_int(
                _struct_field(entry, _NO_FIELD_ID, _DATA_FABRIC_ID_NAMES),
                1,
                2**64 - 1,
            )
            same: bool | None = (
                None
                if fabric_id is None or server_fabric_id is None
                else fabric_id == server_fabric_id
            )
            entries.append(FabricEntry(index, vendor, same))
        return tuple(entries)
    except Exception:  # noqa: BLE001 - unknown live encoding, never raise
        return None


def _raw_node(client: Any, node_id: int) -> Any:
    try:
        for raw in client.get_nodes():
            if getattr(raw, "node_id", None) == node_id:
                return raw
    except Exception:  # noqa: BLE001 - unverified client API, unknown
        return None
    return None


async def async_read_fabric_table(
    hass: HomeAssistant, node_id: int
) -> FabricTable | None:
    """Read one node's fabric table fresh from the device, or None.

    None (unknown) when the client has no get_matter_fabrics, the node is
    not listed or not available (the call would return the filtered cache),
    or the read fails, times out or returns something that is not a list.
    Never cached. Only the error class is logged.
    """
    client = get_matter_client(hass)
    call = _fabrics_call(client)
    if call is None:
        return None
    raw = _raw_node(client, node_id)
    if raw is None or getattr(raw, "available", False) is not True:
        return None
    own_index = _strict_int(
        _node_attributes(raw).get(_CURRENT_FABRIC_INDEX),
        FABRIC_INDEX_MIN,
        FABRIC_INDEX_MAX,
    )
    try:
        async with asyncio.timeout(FABRIC_READ_TIMEOUT):
            result = call(node_id)
            if inspect.isawaitable(result):
                result = await result
    except Exception as err:  # noqa: BLE001 - unverified client API, unknown
        _LOGGER.debug("Fabric table read failed: %s", type(err).__name__)
        return None
    entries = parse_fabric_entries(result, _server_fabric_id(client))
    if entries is None:
        return None
    unifi_fabric, fabric_count = parse_fabric_data(result)
    return FabricTable(entries, own_index, unifi_fabric, fabric_count)


def _build_remove_fabric_command(fabric_index: int) -> Any:
    """Return an OperationalCredentials RemoveFabric command, or None.

    Like the revoke, it is sent with send_device_command, which needs the chip
    cluster objects installed with Home Assistant's Matter integration.
    RemoveFabric is not a timed command (must_use_timed_invoke is False in
    the cluster definition), so no timed request timeout is passed.
    """
    try:
        from chip.clusters import Objects as Clusters  # type: ignore[import-not-found,import-untyped,unused-ignore]  # noqa: PLC0415
    except ImportError:
        return None
    return Clusters.OperationalCredentials.Commands.RemoveFabric(
        fabricIndex=fabric_index
    )


def fabric_removal_supported(hass: HomeAssistant) -> bool:
    """Return True when this Matter server can read and remove fabrics."""
    client = get_matter_client(hass)
    return (
        _fabrics_call(client) is not None
        and callable(getattr(client, "send_device_command", None))
        and _build_remove_fabric_command(FABRIC_INDEX_MIN) is not None
    )


def _noc_status(response: Any) -> int | None:
    """Return the NOCResponse StatusCode when the answer carries one."""
    for name in ("statusCode", "status_code", "StatusCode"):
        value = (
            response.get(name)
            if isinstance(response, Mapping)
            else getattr(response, name, None)
        )
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


async def async_remove_fabric(
    hass: HomeAssistant, node_id: int, fabric_index: int
) -> str | None:
    """Send ONE OperationalCredentials RemoveFabric to a node. Never retried.

    Returns None when the device answered with success (or with no status),
    otherwise a short error text: the exception class name or the NOCResponse
    status number. The caller verifies the outcome by reading the fabric
    table again, because an error does not prove that nothing was removed.
    """
    if _strict_int(fabric_index, FABRIC_INDEX_MIN, FABRIC_INDEX_MAX) is None:
        return "InvalidFabricIndex"
    client = get_matter_client(hass)
    send = getattr(client, "send_device_command", None)
    command = _build_remove_fabric_command(fabric_index)
    if command is None or not callable(send):
        return "RemoveFabricUnsupported"
    try:
        async with asyncio.timeout(REMOVE_FABRIC_TIMEOUT):
            response = await send(node_id, 0, command)
    except Exception as err:  # noqa: BLE001 - unverified client API, includes TimeoutError
        # Only the class name: the message may contain the node id.
        return type(err).__name__
    status = _noc_status(response)
    if status is None or status == 0:
        return None
    return f"NOCResponse status {status}"
