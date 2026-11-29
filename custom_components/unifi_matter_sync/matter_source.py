"""The ONLY module that touches Home Assistant Matter internals.

Everything here fails closed: when the Matter integration, its runtime data or
its client is missing, a translated HomeAssistantError is raised and a repair
issue is created, so the integration stays in report-only mode.

Accessed internals (unverified on the target HA version, see README):
- hass.config_entries.async_loaded_entries("matter")[0].runtime_data.adapter.matter_client
- MatterClient.get_nodes(), MatterClient.open_commissioning_window(node_id, timeout=...)
- MatterNode.node_id, .available, .is_bridge_device, .device_info, .node_data.attributes
- Device registry identifiers ("matter", "deviceid_<fabric>-<node>-MatterNodeDevice")
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from datetime import timedelta
import logging
import re
from typing import Any, NoReturn

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_SLEEPY_MODELS,
    DOMAIN,
    ISSUE_MATTER_UNAVAILABLE,
    MATTER_DOMAIN,
    SHARE_TIMEOUT_DEFAULT,
    SHARE_TIMEOUT_MAX,
    SHARE_TIMEOUT_MIN,
    TEST_NODE_ID_MIN,
)
from .models import HaMatterNode
from .unifi.api import MatterShareCode

_LOGGER = logging.getLogger(__name__)

_NODE_IDENTIFIER = re.compile(
    r"^deviceid_(?P<fabric>[0-9A-Fa-f]{16})-(?P<node>[0-9A-Fa-f]{16})-MatterNodeDevice$"
)

# Attribute paths are "<endpoint>/<cluster>/<attribute>".
_NETWORK_COMMISSIONING_FEATURE_MAP = "0/49/65532"
_THREAD_FEATURE_BIT = 0x02
_POWER_SOURCE_CLUSTER = 47
_POWER_SOURCE_BATTERY_BIT = 0x02
_ICD_MANAGEMENT_CLUSTER = 70
_FEATURE_MAP_ATTRIBUTE = 65532
_SUPPORTED_FABRICS = "0/62/2"
_COMMISSIONED_FABRICS = "0/62/3"

# A revoke that hangs must not hold the sync lock forever.
REVOKE_TIMEOUT = 10.0


def clamp_timeout(timeout: int | None) -> int:
    """Clamp a commissioning window timeout to 120..300 seconds."""
    if timeout is None:
        return SHARE_TIMEOUT_DEFAULT
    return max(SHARE_TIMEOUT_MIN, min(SHARE_TIMEOUT_MAX, int(timeout)))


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


def get_matter_client(hass: HomeAssistant) -> Any:
    """Return the Matter client used by HA's Matter integration."""
    client: Any = None
    try:
        entries = hass.config_entries.async_loaded_entries(MATTER_DOMAIN)
        client = entries[0].runtime_data.adapter.matter_client
    except AttributeError, IndexError, KeyError:
        client = None
    if client is None or not callable(getattr(client, "get_nodes", None)):
        _raise_unavailable(hass)
    ir.async_delete_issue(hass, DOMAIN, ISSUE_MATTER_UNAVAILABLE)
    return client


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


def _is_battery_or_icd(attributes: Mapping[str, Any]) -> bool:
    for path, value in attributes.items():
        parts = path.split("/")
        if len(parts) != 3:
            continue
        try:
            cluster, attribute = int(parts[1]), int(parts[2])
        except ValueError:
            continue
        if cluster == _ICD_MANAGEMENT_CLUSTER:
            return True
        if (
            cluster == _POWER_SOURCE_CLUSTER
            and attribute == _FEATURE_MAP_ATTRIBUTE
            and isinstance(value, int)
            and value & _POWER_SOURCE_BATTERY_BIT
        ):
            return True
    return False


def model_is_sleepy(vendor: str, model: str, sleepy_models: Iterable[str]) -> bool:
    """Return True when every word of a sleepy list entry is in vendor+model."""
    haystack = f"{vendor} {model}".casefold()
    for entry in sleepy_models:
        words = entry.casefold().split()
        if words and all(word in haystack for word in words):
            return True
    return False


def _node_devices(hass: HomeAssistant) -> dict[int, dr.DeviceEntry]:
    result: dict[int, dr.DeviceEntry] = {}
    devices: Any = dr.async_get(hass).devices
    # HA 2026.10 exposes a Collection of entries; older versions a mapping.
    entries = devices.values() if isinstance(devices, Mapping) else devices
    for device in entries:
        for domain, identifier in device.identifiers:
            if domain != MATTER_DOMAIN:
                continue
            if match := _NODE_IDENTIFIER.match(identifier):
                result[int(match.group("node"), 16)] = device
    return result


def node_id_for_device(hass: HomeAssistant, device_id: str) -> int:
    """Return the Matter node id for an HA device id."""
    device = dr.async_get(hass).async_get(device_id)
    if device is not None:
        for domain, identifier in device.identifiers:
            if domain == MATTER_DOMAIN and (
                match := _NODE_IDENTIFIER.match(identifier)
            ):
                return int(match.group("node"), 16)
    raise ServiceValidationError(
        translation_domain=DOMAIN, translation_key="device_not_matter"
    )


def _info(node: Any, attr: str) -> str:
    value = getattr(getattr(node, "device_info", None), attr, None)
    return value if isinstance(value, str) else ""


async def async_get_nodes(
    hass: HomeAssistant, sleepy_models: Iterable[str] = DEFAULT_SLEEPY_MODELS
) -> list[HaMatterNode]:
    """Return one HaMatterNode per Matter node."""
    client = get_matter_client(hass)
    try:
        raw_nodes = list(client.get_nodes())
    except Exception:  # noqa: BLE001 - unverified client API, fail closed
        _raise_unavailable(hass)
    sleepy_list = list(sleepy_models)
    devices = _node_devices(hass)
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
                thread_confirmed=_thread_confirmed(attributes),
                supported_fabrics=_opt_int(attributes.get(_SUPPORTED_FABRICS)),
                commissioned_fabrics=_opt_int(attributes.get(_COMMISSIONED_FABRICS)),
            )
        )
    return nodes


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def async_open_commissioning_window(
    hass: HomeAssistant, node_id: int, timeout: int | None = SHARE_TIMEOUT_DEFAULT
) -> MatterShareCode:
    """Open an enhanced commissioning window on a node and return its codes."""
    seconds = clamp_timeout(timeout)
    client = get_matter_client(hass)
    params = await client.open_commissioning_window(node_id, timeout=seconds)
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
        expires_at=dt_util.utcnow() + timedelta(seconds=seconds),
    )


def _build_revoke_command() -> Any:
    """Return an AdministratorCommissioning RevokeCommissioning command if possible."""
    try:
        from chip.clusters import Objects as Clusters  # type: ignore[import-not-found]  # noqa: PLC0415
    except ImportError:
        return None
    return Clusters.AdministratorCommissioning.Commands.RevokeCommissioning()


async def async_revoke_commissioning(hass: HomeAssistant, node_id: int) -> bool:
    """Best effort revoke of an open commissioning window (10 s at most)."""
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
                    _LOGGER.info("revoke unsupported")
                    return False
                await send(node_id, 0, command, timed_request_timeout_ms=5000)
    except Exception:  # noqa: BLE001 - best effort only, includes TimeoutError
        _LOGGER.info("revoke unsupported")
        return False
    _LOGGER.info("revoked")
    return True
