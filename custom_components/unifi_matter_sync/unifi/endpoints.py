"""UniFi endpoints used by the client, and the tested Network versions.

Every request is a GET, except the login POST and the single Matter add POST.
The client refuses any (method, path) pair that is not in ALLOWED_REQUESTS and
any method other than GET or POST. There are no update or removal endpoints.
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
MATTER_NODES: Final = NETWORK_PREFIX + "/v2/api/site/{site}/matter/nodes"
# Read only: Thread network name, channel, device count and border routers.
THREAD_NETWORKS: Final = NETWORK_PREFIX + "/v2/api/site/{site}/thread-networks"

# The only methods the client can send at all.
ALLOWED_METHODS: Final[frozenset[str]] = frozenset({"GET", "POST"})

# Requests that change state on the console. Exactly the login and one add.
MUTATING_REQUESTS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("POST", LOGIN),
        ("POST", MATTER_NODES),
    }
)

ALLOWED_REQUESTS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("GET", SYSINFO),
        ("GET", ACTIVE_CLIENTS),
        ("GET", MATTER_NODES),
        ("GET", THREAD_NETWORKS),
        *MUTATING_REQUESTS,
    }
)

THREAD_CLIENT_TYPE: Final = "MATTER_THREAD"

# Matter node statuses seen on Network 11.0.104. Anything else latches write
# mode off, because the add flow cannot reason about an unknown state.
NODE_STATUS_QUEUED: Final = "QUEUED"
NODE_STATUS_COMMISSIONING: Final = "COMMISSIONING"
NODE_STATUS_COMMISSIONED: Final = "COMMISSIONED"
NODE_STATUS_FAILED: Final = "FAILED"
NODE_STATUSES_IN_PROGRESS: Final[frozenset[str]] = frozenset(
    {NODE_STATUS_QUEUED, NODE_STATUS_COMMISSIONING}
)
KNOWN_NODE_STATUSES: Final[frozenset[str]] = frozenset(
    {*NODE_STATUSES_IN_PROGRESS, NODE_STATUS_COMMISSIONED, NODE_STATUS_FAILED}
)
