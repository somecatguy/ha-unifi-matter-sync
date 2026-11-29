"""UniFi endpoints used by the client, and the tested Network versions.

v0.1 is read-only: every request is a GET, except the login POST. The client
refuses any (method, path) pair that is not in ALLOWED_REQUESTS.
"""

from __future__ import annotations

from typing import Final

TESTED_NETWORK_VERSIONS: Final[frozenset[str]] = frozenset({"11.0.104"})

NETWORK_PREFIX: Final = "/proxy/network"

LOGIN: Final = "/api/auth/login"
SYSINFO: Final = NETWORK_PREFIX + "/api/s/{site}/stat/sysinfo"
ACTIVE_CLIENTS: Final = (
    NETWORK_PREFIX
    + "/v2/api/site/{site}/clients/active?includeMatterThreadClients=true"
)

ALLOWED_REQUESTS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("POST", LOGIN),
        ("GET", SYSINFO),
        ("GET", ACTIVE_CLIENTS),
    }
)

THREAD_CLIENT_TYPE: Final = "MATTER_THREAD"
