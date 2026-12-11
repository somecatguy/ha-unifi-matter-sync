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

# Verified by hand with real devices: report and write mode.
TESTED_NETWORK_VERSIONS: Final[frozenset[str]] = frozenset({"11.0.104"})

# Checked automatically (see docs/compatibility.md, "Checked automatically"):
# every read parses, the web UI declares the same Matter statuses, error
# codes and requests, and a fake pairing code ends FAILED with
# COMMISSIONING_REJECTED. Adding a real device is NOT proven on these
# versions. There is no certification tool in this repository yet; a version
# is added here by hand, one line per version inside this tuple, sorted, and
# only with its evidence. Keep this exact format.
_CONTRACT_CHECKED: Final[tuple[str, ...]] = (
    # certified versions
)
CONTRACT_CHECKED_NETWORK_VERSIONS: Final[frozenset[str]] = frozenset(_CONTRACT_CHECKED)

# Versions on which reports and writes run without the untested toggles.
ALLOWED_NETWORK_VERSIONS: Final[frozenset[str]] = (
    TESTED_NETWORK_VERSIONS | CONTRACT_CHECKED_NETWORK_VERSIONS
)

# Reports verified (see docs/compatibility.md, "Reports verified"): raw
# responses of every read, captured from a real console of this version,
# parse with the integration's own code and carry every key the parser
# reads. Reports run on these versions without the untested toggle. Writes
# do NOT: they still need "allow writes on an untested version" bound to
# exactly this version, and that toggle is never bound automatically on a
# reports verified version (see SyncManager._untested_write_block).
#
# Empty on purpose. A version is added here only in the same commit as its
# sanitized raw capture fixtures (tests/fixtures, checked by
# tests/test_fixture_privacy.py) and the key-set diff evidence against the
# tested version. One line per version, sorted, never in
# ALLOWED_NETWORK_VERSIONS; keep this exact format.
_READ_CHECKED: Final[tuple[str, ...]] = (
    # reports verified versions
)
READ_CHECKED_NETWORK_VERSIONS: Final[frozenset[str]] = frozenset(_READ_CHECKED)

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

# Matter node statuses. QUEUED, COMMISSIONING, COMMISSIONED and FAILED were
# seen on Network 11.0.104; PROVISIONING, UNVERIFIED and REMOVED are declared
# by the 11.1 web UI. Anything else latches write mode off, because the add
# flow cannot reason about an unknown state.
NODE_STATUS_QUEUED: Final = "QUEUED"
NODE_STATUS_COMMISSIONING: Final = "COMMISSIONING"
NODE_STATUS_PROVISIONING: Final = "PROVISIONING"
NODE_STATUS_COMMISSIONED: Final = "COMMISSIONED"
NODE_STATUS_FAILED: Final = "FAILED"
NODE_STATUS_UNVERIFIED: Final = "UNVERIFIED"
NODE_STATUS_REMOVED: Final = "REMOVED"
# Not finished in UniFi: no new add starts while a node is in one of these,
# and the add poll keeps waiting. The 11.1 UI refuses to remove QUEUED,
# COMMISSIONING and UNVERIFIED nodes and to rename QUEUED, COMMISSIONING and
# PROVISIONING nodes, so all four count as not finished.
NODE_STATUSES_IN_PROGRESS: Final[frozenset[str]] = frozenset(
    {
        NODE_STATUS_QUEUED,
        NODE_STATUS_COMMISSIONING,
        NODE_STATUS_PROVISIONING,
        NODE_STATUS_UNVERIFIED,
    }
)
# Finished without a device in UniFi: never presence, never in progress.
NODE_STATUSES_ENDED: Final[frozenset[str]] = frozenset(
    {NODE_STATUS_FAILED, NODE_STATUS_REMOVED}
)
KNOWN_NODE_STATUSES: Final[frozenset[str]] = frozenset(
    {*NODE_STATUSES_IN_PROGRESS, NODE_STATUS_COMMISSIONED, *NODE_STATUSES_ENDED}
)

# error_code values declared by the 11.1 web UI. They are shown sanitized;
# only NO_SETUP_CODE changes the flow (it latches write mode off).
ERROR_COMMISSIONING_REJECTED: Final = "COMMISSIONING_REJECTED"
ERROR_MATTER_CONTROLLER_UNREACHABLE: Final = "MATTER_CONTROLLER_UNREACHABLE"
ERROR_COMMISSIONING_TIMED_OUT: Final = "COMMISSIONING_TIMED_OUT"
ERROR_NO_SETUP_CODE: Final = "NO_SETUP_CODE"
KNOWN_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        ERROR_COMMISSIONING_REJECTED,
        ERROR_MATTER_CONTROLLER_UNREACHABLE,
        ERROR_COMMISSIONING_TIMED_OUT,
        ERROR_NO_SETUP_CODE,
    }
)
# Set by this integration, never by UniFi: our node turned REMOVED without
# an error code.
ERROR_NODE_REMOVED: Final = "NODE_REMOVED"
LATCH_NO_SETUP_CODE: Final = "no_setup_code"
