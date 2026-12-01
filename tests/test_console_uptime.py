"""#62: the console uptime comes from the sysinfo response already read."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.unifi_matter_sync.unifi import endpoints

from .fakes import FakeResponse, FakeSession, load_fixture
from .test_unifi_client import login_ok, make, pairs


def _sysinfo(**extra: Any) -> dict[str, Any]:
    body = load_fixture("unifi_sysinfo.json")
    body["data"][0].update(extra)
    return body


async def test_uptime_is_parsed_from_sysinfo() -> None:
    session = FakeSession([login_ok(), FakeResponse(200, _sysinfo(uptime=3600))])
    client = make(session)
    await client.async_login()
    info = await client.async_get_controller_info()
    assert info.uptime == 3600
    # Nothing new is requested: the same single sysinfo GET as before.
    assert pairs(session)[1:] == [("GET", endpoints.SYSINFO.format(site="default"))]


@pytest.mark.parametrize(
    "value", [None, "3600", True, -1, 1.5, [1], {"a": 1}], ids=repr
)
async def test_unusable_uptime_is_unknown(value: Any) -> None:
    extra = {} if value is None else {"uptime": value}
    session = FakeSession([login_ok(), FakeResponse(200, _sysinfo(**extra))])
    client = make(session)
    await client.async_login()
    info = await client.async_get_controller_info()
    assert info.uptime is None
    assert info.version == "11.0.104"


def test_allowlist_is_unchanged() -> None:
    # #62 needs no new request: the allowlist stays the four GETs plus the
    # login, the single add POST and the single name PUT.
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
