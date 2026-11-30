"""Write path fails closed: issues 54, 46, 36, 59, 57 and 61. Fakes only.

Every value here is synthetic: fake node ids, fake codes, fake fabrics.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import DOMAIN
from custom_components.unifi_matter_sync.matter_source import cached_fabric_verdict

from .conftest import add_ha_nodes
from .fakes import (
    HA_VENDOR,
    OTHER_VENDOR,
    UNIFI_VENDOR,
    FakeMatterClient,
    fabric,
)


async def _call(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "sync", data, blocking=True, return_response=True
    )
    assert response is not None
    return dict(response)


# ------------------------------------------- 54/46: filtered cache fallback


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ([fabric(HA_VENDOR)], (None, 1)),
        ([fabric(HA_VENDOR), fabric(OTHER_VENDOR, index=2)], (None, 2)),
        ([fabric(HA_VENDOR), fabric(UNIFI_VENDOR, index=2)], (True, 2)),
        ("garbage", (None, None)),
        (None, (None, None)),
    ],
)
def test_cached_table_never_proves_absence(table: Any, expected: Any) -> None:
    assert cached_fabric_verdict(table) == expected


async def test_client_without_fabric_call_is_unknown_and_not_readable(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
    setup_integration: MockConfigEntry,
) -> None:
    # The default fake has no get_matter_fabrics: the cached attribute is used.
    assert not hasattr(fake_matter_client, "get_matter_fabrics")
    add_ha_nodes(
        hass,
        matter_entry,
        fake_matter_client,
        [{"node_id": 31, "name": "Cached plug", "fabric_table": [fabric(HA_VENDOR)]}],
    )
    nodes = {n.node_id: n for n in await matter_source.async_get_nodes(hass)}
    assert nodes[31].unifi_fabric is None
    response = await _call(hass)
    assert response["fabric_evidence"]["readable"] == 0
    assert response["fabric_evidence"]["unifi_fabric_present"] == 0
