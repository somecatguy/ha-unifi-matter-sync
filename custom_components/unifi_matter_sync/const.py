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

DEFAULT_PORT: Final = 443
DEFAULT_SITE: Final = "default"

# Options
OPT_IGNORED_DEVICES: Final = "ignored_devices"
OPT_MANUAL_MAPPINGS: Final = "manual_mappings"
OPT_SLEEPY_MODELS: Final = "sleepy_models"
OPT_ALLOW_UNTESTED_VERSION: Final = "allow_untested_version"

DEFAULT_SLEEPY_MODELS: Final[tuple[str, ...]] = ("BILRESA", "HEIMAN Smoke")

# Matching
PENDING_WINDOW: Final = timedelta(minutes=30)
TEST_NODE_ID_MIN: Final = 0xFFFFFFFE00000000

# Commissioning window (seconds)
SHARE_TIMEOUT_MIN: Final = 120
SHARE_TIMEOUT_MAX: Final = 300
SHARE_TIMEOUT_DEFAULT: Final = 180

# Services
SERVICE_SYNC: Final = "sync"
SERVICE_GENERATE_SHARE_CODE: Final = "generate_share_code"
ATTR_DRY_RUN: Final = "dry_run"
ATTR_CONFIRM: Final = "confirm"
ATTR_DEVICE_ID: Final = "device_id"
ATTR_TIMEOUT: Final = "timeout"

# Notification
NOTIFICATION_ID: Final = "unifi_matter_sync_report"

# Repair issue ids
ISSUE_MATTER_UNAVAILABLE: Final = "matter_unavailable"
ISSUE_CERTIFICATE_CHANGED: Final = "certificate_changed"
ISSUE_UNTESTED_VERSION: Final = "untested_version"
ISSUE_WRITE_UNSUPPORTED: Final = "write_unsupported"

# Storage
STORAGE_VERSION: Final = 1
