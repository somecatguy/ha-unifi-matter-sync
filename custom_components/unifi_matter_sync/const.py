"""Constants for UniFi Matter Sync."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "unifi_matter_sync"
MATTER_DOMAIN: Final = "matter"

CONF_SITE: Final = "site"
CONF_FINGERPRINT: Final = "fingerprint"
CONF_WRITE_MODE: Final = "write_mode"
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
# Not stored: one shot toggles in the settings step.
OPT_CLEAR_PENDING: Final = "clear_pending"
OPT_CLEAR_ADD_RECORDS: Final = "clear_add_records"

DEFAULT_SLEEPY_MODELS: Final[tuple[str, ...]] = ("BILRESA", "HEIMAN Smoke")

# Matching
PENDING_WINDOW: Final = timedelta(minutes=30)
TEST_NODE_ID_MIN: Final = 0xFFFFFFFE00000000

# Write mode: a failed or timed out add blocks a new window for this long.
ADD_PENDING_TTL: Final = timedelta(minutes=30)
MAX_DEVICES_DEFAULT: Final = 1
MAX_DEVICES_LIMIT: Final = 10

# Commissioning window (seconds)
# Matter enhanced commissioning windows must stay open at least 180 s.
SHARE_TIMEOUT_MIN: Final = 180
SHARE_TIMEOUT_MAX: Final = 300
SHARE_TIMEOUT_DEFAULT: Final = 300
# The window length the Matter server uses when no timeout is passed. A
# request for exactly this length calls it with default arguments, the way
# Home Assistant's own share button does (live verified area).
MATTER_DEFAULT_WINDOW: Final = 300

# Services
SERVICE_SYNC: Final = "sync"
SERVICE_GENERATE_SHARE_CODE: Final = "generate_share_code"
ATTR_DRY_RUN: Final = "dry_run"
ATTR_CONFIRM: Final = "confirm"
ATTR_DEVICE_ID: Final = "device_id"
ATTR_TIMEOUT: Final = "timeout"
ATTR_MAX_DEVICES: Final = "max_devices"

# Notification
NOTIFICATION_ID: Final = "unifi_matter_sync_report"

# Repair issue ids
ISSUE_MATTER_UNAVAILABLE: Final = "matter_unavailable"
ISSUE_CERTIFICATE_CHANGED: Final = "certificate_changed"
ISSUE_UNTESTED_VERSION: Final = "untested_version"
ISSUE_WRITE_UNSUPPORTED: Final = "write_unsupported"
ISSUE_UNTESTED_VERSION_WRITE: Final = "untested_version_write"
LATCH_STORE_RESET: Final = "store_reset"

# Storage
STORAGE_VERSION: Final = 1
