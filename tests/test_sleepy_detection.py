"""Sleepy detection from RoutingRole, ICD Management and Power Source."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.unifi_matter_sync.matter_source import _is_battery_or_icd

_BATTERY = {"0/47/65532": 2}
_NO_BATTERY = {"0/47/65532": 1}


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ({}, False),
        (_NO_BATTERY, False),
        # Battery alone, role unknown: sleepy as before.
        (_BATTERY, True),
        ({**_BATTERY, "0/53/1": 0}, True),
        # Mains powered routers with a backup battery are not sleepy.
        ({**_BATTERY, "0/53/1": 5}, False),
        ({**_BATTERY, "0/53/1": 6}, False),
        ({**_BATTERY, "0/53/1": 4}, False),
        ({**_BATTERY, "0/53/1": 3}, False),
        ({**_BATTERY, "0/70/0": 1, "0/53/1": 5}, False),
        # SleepyEndDevice is sleepy on its own.
        ({**_NO_BATTERY, "0/53/1": 2}, True),
        # ICD Management on the root endpoint.
        ({"0/70/0": 1}, True),
        ({"0/70/0": 1, "0/53/1": 3}, True),
        # An ICD child on another endpoint does not mark the node.
        ({"1/70/0": 1}, False),
        ({"1/70/0": 1, **_NO_BATTERY}, False),
        # Malformed paths and values are ignored.
        ({"bogus": 1, "0/x/1": 1, "0/53/1": True, "0/47/65532": "2"}, False),
    ],
)
def test_is_battery_or_icd(attributes: dict[str, Any], expected: bool) -> None:
    assert _is_battery_or_icd(attributes) is expected
