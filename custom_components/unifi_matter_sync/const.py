"""Constants for UniFi Matter Sync."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "unifi_matter_sync"
MATTER_DOMAIN: Final = "matter"

CONF_SITE: Final = "site"
CONF_FINGERPRINT: Final = "fingerprint"
CONF_WRITE_MODE: Final = "write_mode"
# Thread network scope of an entry (issue 16): the network name UniFi lists.
# Absent or None: no scope chosen (every Matter Thread node, as before).
CONF_THREAD_NETWORK: Final = "thread_network"
# Extended PAN id of the scope network (16 hex digits), stored next to the name
# when UniFi lists it. Absent in entries from before it was stored.
CONF_THREAD_EXT_PAN_ID: Final = "thread_ext_pan_id"
# Set only on an entry created while another entry of this integration
# existed: its repair issue ids, notification ids and device names then
# carry the entry. Entries without it (every entry from before issue 16 and
# a first entry) keep the original global ids and names.
CONF_ENTRY_LABEL: Final = "entry_label"
# Form value for "no Thread network scope"; never stored.
THREAD_NETWORK_ALL: Final = "all_thread_networks"
WRITE_MODE_REPORT_ONLY: Final = "report_only"
WRITE_MODE_API: Final = "api"
WRITE_MODES: Final[tuple[str, ...]] = (WRITE_MODE_REPORT_ONLY, WRITE_MODE_API)

DEFAULT_PORT: Final = 443
DEFAULT_SITE: Final = "default"

# Options
OPT_IGNORED_DEVICES: Final = "ignored_devices"
OPT_MANUAL_MAPPINGS: Final = "manual_mappings"
OPT_SLEEPY_MODELS: Final = "sleepy_models"
OPT_ALLOW_UNTESTED_VERSION: Final = "allow_untested_version"
# Writes on an untested version need this separate toggle. It is bound to the
# first untested version it is used on and switched off when that changes.
OPT_ALLOW_UNTESTED_VERSION_WRITE: Final = "allow_untested_version_write"
OPT_UNTESTED_WRITE_VERSION: Final = "untested_write_version"
# Set before the first add POST. If storage later loads without write history,
# write mode latches off (store_reset) until the user re-arms it.
OPT_WRITE_HISTORY: Final = "write_history"
# Optional notify service, for example notify.mobile_app_phone. Empty: off.
OPT_NOTIFY_SERVICE: Final = "notify_service"
# Only services of this domain may be used as the notify target.
NOTIFY_DOMAIN: Final = "notify"
# Not stored: one shot toggles in the settings step.
OPT_CLEAR_PENDING: Final = "clear_pending"
OPT_CLEAR_ADD_RECORDS: Final = "clear_add_records"
# Guarded removal of a stale UniFi fabric (issue 15). Off by default: the
# remove_stale_fabric service refuses unless this is on. The only feature
# that changes a device.
OPT_ALLOW_FABRIC_REMOVAL: Final = "allow_fabric_removal"
# Second opt in: the user states this is the only UniFi console (issue 115).
OPT_ONLY_UNIFI_CONSOLE: Final = "fabric_removal_only_console"
# Name sync from Home Assistant to UniFi (issue 12). Off by default. Needs
# write mode api. Home Assistant is the master: with it on, a matched node
# gets the Home Assistant name whenever the UniFi name differs.
OPT_NAME_SYNC: Final = "name_sync"
# Re-add devices that disappeared from UniFi (off by default). Home Assistant
# is the master: a device with an add record that is gone from UniFi is added
# again. Needs write mode api. Not shown in the stored options until saved.
OPT_READD_DISAPPEARED: Final = "readd_disappeared"
# Automatic sync (off by default). The interval is stored as minutes text.
OPT_AUTO_SYNC: Final = "auto_sync"
OPT_AUTO_SYNC_INTERVAL: Final = "auto_sync_interval"
AUTO_SYNC_INTERVALS: Final[dict[str, timedelta]] = {
    "15": timedelta(minutes=15),
    "60": timedelta(hours=1),
    "360": timedelta(hours=6),
    "1440": timedelta(hours=24),
}
AUTO_SYNC_INTERVAL_DEFAULT: Final = "60"
# First automatic run after setup or after enabling, so Matter and UniFi
# are ready. Never applied to manual runs.
AUTO_SYNC_FIRST_DELAY: Final = timedelta(minutes=5)
# Debounce of automatic adds (#62). A device is added automatically only
# after it was confirmed missing in this many consecutive automatic runs,
# the first and the last at least AUTO_ADD_MIN_SPAN apart, with the same
# UniFi node count and no console restart in between. No automatic add
# while the console's Network application uptime (from sysinfo) is below
# CONSOLE_MIN_UPTIME or unknown. Manual runs are not debounced.
AUTO_ADD_MIN_RUNS: Final = 2
AUTO_ADD_MIN_SPAN: Final = timedelta(minutes=10)
CONSOLE_MIN_UPTIME: Final = timedelta(minutes=15)
# Re-adding a device that has an add record (opt in) is held to a stricter
# debounce: confirmed missing, with its own IPv6 evidence, in this many
# consecutive automatic reports. After an attempt the device rests for the
# cooldown; after READD_MAX_ATTEMPTS failed attempts it is given up and a
# repair issue names the cause.
READD_MIN_RUNS: Final = 3
READD_COOLDOWN: Final = timedelta(hours=6)
READD_MAX_ATTEMPTS: Final = 3
# How long a fabric table read is cached in memory (see matter_source).
FABRIC_CACHE_TTL: Final = timedelta(minutes=30)

# Diagnostics: add sanitised device names to the download. Off by default and
# not part of the options screen; read from the stored options only.
OPT_DIAGNOSTICS_NAMES: Final = "diagnostics_include_names"

# Thread health polling (read only): the client list plus the Thread networks,
# one request pair per poll. On by default, every 5 minutes.
OPT_HEALTH_POLLING: Final = "health_polling"
OPT_HEALTH_INTERVAL: Final = "health_interval_minutes"
HEALTH_POLLING_DEFAULT: Final = True
HEALTH_INTERVAL_DEFAULT: Final = 5
HEALTH_INTERVAL_MIN: Final = 1
HEALTH_INTERVAL_MAX: Final = 60
# After a failed poll the next one runs after HEALTH_BACKOFF_FIRST, then the
# wait doubles per failure, up to this multiple of the interval.
HEALTH_BACKOFF_MAX_FACTOR: Final = 4
# One minute: a restart glitch recovers quickly, and the login throttle (one
# login per 60 s, timed from before the failed poll) has always passed.
HEALTH_BACKOFF_FIRST: Final = timedelta(seconds=60)
# Per device entities of a device that no longer matches are removed once it
# has been missing from every successful poll for this long. Until then they
# show unavailable, so an offline device (UniFi may drop it from the active
# client list) can still trigger an "unavailable for N minutes" automation.
HEALTH_STALE_AFTER: Final = timedelta(hours=24)
# Translation keys of the per device entities; unique id is
# f"{entry_id}_{node_key}_{key}".
DEVICE_ENTITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "thread_signal",
        "thread_parent",
        "thread_last_seen",
        "thread_connectivity",
        "thread_weak_link",
        "thread_parent_flapping",
    }
)
# First poll after setup, so the Matter integration has loaded.
HEALTH_FIRST_DELAY: Final = timedelta(seconds=60)
# Opt in: each health poll also reads the UniFi Matter node list (one more
# GET) for the drift sensor. Off by default.
OPT_HEALTH_READ_NODES: Final = "health_read_nodes"
HEALTH_READ_NODES_DEFAULT: Final = False
# Opt in: a fabric UniFi lists that is not in the stored baseline raises a
# repair issue. Off by default; the baseline is taken silently either way.
OPT_FABRIC_ALERTS: Final = "fabric_alerts"
FABRIC_ALERTS_DEFAULT: Final = False
# Opt in: per device weak link and parent flapping binary sensors. Off by
# default; the state lives in memory only and starts over after a restart.
OPT_LINK_ALERTS: Final = "link_alerts"
LINK_ALERTS_DEFAULT: Final = False
# A device is weak after WEAK_SIGNAL_POLLS polls in a row below this signal
# (dBm; the unit of UniFi's Thread signal is not verified), and stops being
# weak once it is WEAK_SIGNAL_HYSTERESIS_DB above it.
OPT_WEAK_SIGNAL_DBM: Final = "weak_signal_dbm"
WEAK_SIGNAL_DBM_DEFAULT: Final = -90
WEAK_SIGNAL_DBM_MIN: Final = -120
WEAK_SIGNAL_DBM_MAX: Final = -40
WEAK_SIGNAL_HYSTERESIS_DB: Final = 3
OPT_WEAK_SIGNAL_POLLS: Final = "weak_signal_polls"
WEAK_SIGNAL_POLLS_DEFAULT: Final = 3
WEAK_SIGNAL_POLLS_MIN: Final = 1
WEAK_SIGNAL_POLLS_MAX: Final = 20
# A device flaps when its parent changed this many times within the window.
OPT_PARENT_FLAP_CHANGES: Final = "parent_flap_changes"
PARENT_FLAP_CHANGES_DEFAULT: Final = 3
PARENT_FLAP_CHANGES_MIN: Final = 2
PARENT_FLAP_CHANGES_MAX: Final = 20
OPT_PARENT_FLAP_WINDOW_MINUTES: Final = "parent_flap_window_minutes"
PARENT_FLAP_WINDOW_MINUTES_DEFAULT: Final = 60
PARENT_FLAP_WINDOW_MINUTES_MIN: Final = 5
PARENT_FLAP_WINDOW_MINUTES_MAX: Final = 1440
# A border router counts as stale when UniFi says it is not fresh, or last
# saw it longer ago than this.
BORDER_ROUTER_STALE_AFTER: Final = timedelta(minutes=30)

DEFAULT_SLEEPY_MODELS: Final[tuple[str, ...]] = ("BILRESA", "HEIMAN Smoke")

# Matching
PENDING_WINDOW: Final = timedelta(minutes=30)
TEST_NODE_ID_MIN: Final = 0xFFFFFFFE00000000

# Write mode: a failed or timed out add blocks a new window for this long.
ADD_PENDING_TTL: Final = timedelta(minutes=30)
MAX_DEVICES_DEFAULT: Final = 1
MAX_DEVICES_LIMIT: Final = 10

# Commissioning window (seconds). Fixed at the Matter server default: the
# window is always opened with default arguments (no timeout is passed),
# because one early attempt with an explicit timeout ended in UnknownError
# (cause unexplained, not shown to be the argument). Live-sensitive, not yet
# verified live. A shorter window stays unsupported until it is verified live.
SHARE_TIMEOUT_DEFAULT: Final = 300

# Services
SERVICE_SYNC: Final = "sync"
SERVICE_GENERATE_SHARE_CODE: Final = "generate_share_code"
# Read only setup doctor (issue 7).
SERVICE_DOCTOR: Final = "doctor"
SERVICE_REMOVE_STALE_FABRIC: Final = "remove_stale_fabric"
SERVICE_SYNC_NAMES: Final = "sync_names"
ATTR_DRY_RUN: Final = "dry_run"
ATTR_CONFIRM: Final = "confirm"
ATTR_DEVICE_ID: Final = "device_id"
ATTR_MAX_DEVICES: Final = "max_devices"

# Notification
NOTIFICATION_ID: Final = "unifi_matter_sync_report"
AUTO_NOTIFICATION_ID: Final = "unifi_matter_sync_auto_add"
AUTO_NAMES_NOTIFICATION_ID: Final = "unifi_matter_sync_auto_names"
DOCTOR_NOTIFICATION_ID: Final = "unifi_matter_sync_doctor"
GUIDE_NOTIFICATION_ID: Final = "unifi_matter_sync_sleepy_guide"

# Event fired when the set of missing devices changes and after every add.
EVENT_CHANGED: Final = "unifi_matter_sync_changed"
EVENT_REASON_MISSING_CHANGED: Final = "missing_changed"
EVENT_REASON_ADD: Final = "add"
# Fired after every real stale fabric removal attempt (no index or fabric id).
EVENT_FABRIC_REMOVED: Final = "unifi_matter_sync_fabric_removed"
# Fired after every real name change attempt, one per node (entry id, node
# id, old name, new name, result). Names are the user's own, not sanitised.
EVENT_NAME_SYNCED: Final = "unifi_matter_sync_name_synced"

# Repair issue ids
ISSUE_MATTER_UNAVAILABLE: Final = "matter_unavailable"
ISSUE_CERTIFICATE_CHANGED: Final = "certificate_changed"
ISSUE_UNTESTED_VERSION: Final = "untested_version"
ISSUE_WRITE_UNSUPPORTED: Final = "write_unsupported"
ISSUE_UNTESTED_VERSION_WRITE: Final = "untested_version_write"
ISSUE_AUTO_SYNC_PAUSED: Final = "auto_sync_paused"
# One repair issue per device whose re-add was given up (id carries a hash of
# the device key). The translation key adds the cause: _rejected, _failed,
# _window or _unknown.
ISSUE_READD_PREFIX: Final = "readd_failed_"
# One repair issue per missing device (id is a hash of the device key), capped.
ISSUE_MISSING_PREFIX: Final = "missing_device_"
ISSUE_MISSING_SUMMARY: Final = "missing_summary"
# More than one entry and this one has no confirmed Thread network scope, or
# shares it with another entry (issue 16).
ISSUE_THREAD_SCOPE: Final = "thread_scope"
# The entry's Thread network is no longer listed by UniFi (renamed or
# re-formed): every node would silently be out of scope.
ISSUE_THREAD_SCOPE_RENAMED: Final = "thread_scope_renamed"
# A Matter fabric on the Thread network that is not in the baseline
# (fabric_alerts on). Not fixable here.
ISSUE_UNKNOWN_FABRIC: Final = "unknown_fabric"
MAX_MISSING_ISSUES: Final = 20
LATCH_STORE_RESET: Final = "store_reset"
# Home Assistant's Matter fabric changed (Matter server reset or reinstall):
# the stored records belong to the old fabric and are no longer applied.
LATCH_FABRIC_CHANGED: Final = "matter_fabric_changed"

# Storage
STORAGE_VERSION: Final = 1
