"""UniFi endpoints used by the client, and the tested Network versions.

Every request is a GET, except the login POST, the single Matter add POST and
the single Matter node name PUT. The client refuses any (method, path) pair
that is not in ALLOWED_REQUESTS and any method other than GET, POST or PUT.
There is no delete, patch or other update endpoint.

The name PUT is the one rename the maintainer captured from the UniFi Network
11 UI: body exactly {"name": "<new name>"}, node id from matter/nodes. Its
response, lowest role, name limits and effect on other lists are NOT verified
(see docs/name-sync-research.md).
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

# One Matter node. {node_id} is filled only with a validated digits only
# segment (see client.node_path_params). The only request on it is the name
# PUT below.
MATTER_NODE: Final = MATTER_NODES + "/{node_id}"
METHOD_PUT: Final = "PUT"

# The only methods the client can send at all.
ALLOWED_METHODS: Final[frozenset[str]] = frozenset({"GET", "POST", METHOD_PUT})

# Requests that change state on the console: the login, one add and one name
# change of one node.
MUTATING_REQUESTS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("POST", LOGIN),
        ("POST", MATTER_NODES),
        (METHOD_PUT, MATTER_NODE),
    }
)

# Name limits. UniFi's real limit is NOT known: 64 characters is a
# conservative guess, never a claim about what UniFi accepts.
NODE_NAME_MAX_LENGTH: Final = 64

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
