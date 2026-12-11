"""Repair issues shared by setup, the coordinators, services and the flows.

A small module of its own so that coordinator.py, autosync.py and health.py
can all raise the same issues without importing each other. Every entry
specific issue id comes from the entry's EntryIds (scope.py), so one entry
never creates, deletes or overwrites another entry's issues.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import (
    DOMAIN,
    ISSUE_AUTO_SYNC_PAUSED,
    ISSUE_CERTIFICATE_CHANGED,
    ISSUE_READD_PREFIX,
    ISSUE_THREAD_SCOPE,
    ISSUE_THREAD_SCOPE_RENAMED,
    ISSUE_UNKNOWN_FABRIC,
    ISSUE_WRITE_UNSUPPORTED,
    LATCH_FABRIC_CHANGED,
    LATCH_STORE_RESET,
)
from .scope import LEGACY_IDS, EntryIds
from .store import AutoPause, WriteLatch

# Key of the data a fixable issue carries (see repairs.py). Only the three
# fixable issues carry it; the value is the entry id, nothing else.
ISSUE_DATA_ENTRY_ID = "entry_id"


def issue_data(ids: EntryIds) -> dict[str, str | int | float | None]:
    """Return the data of a fixable issue: the id of the entry it belongs to.

    LEGACY_IDS has no entry id; the fix flow then finds the entry by the
    issue id instead (EntryIds.owns_issue).
    """
    return {ISSUE_DATA_ENTRY_ID: ids.entry_id}


@callback
def async_create_certificate_issue(
    hass: HomeAssistant, ids: EntryIds = LEGACY_IDS
) -> None:
    """Create the certificate changed repair issue of one entry."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ids.issue(ISSUE_CERTIFICATE_CHANGED),
        data=issue_data(ids),
        # Fixable: the fix flow starts the reauth flow (repairs.py).
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_CERTIFICATE_CHANGED,
        translation_placeholders=ids.placeholders(),
    )


@callback
def async_create_auto_paused_issue(
    hass: HomeAssistant, reason: str, code: str | None, ids: EntryIds = LEGACY_IDS
) -> None:
    """Create the issue that explains why automatic adds are paused."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ids.issue(ISSUE_AUTO_SYNC_PAUSED),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_AUTO_SYNC_PAUSED,
        translation_placeholders=ids.placeholders(reason=reason, code=code or "none"),
    )


_REFUSED_REASONS = frozenset({"http_403", "http_404", "http_405"})


def write_unsupported_key(reason: str) -> str:
    """Return the translation key that explains one latch reason.

    One short text per cause, so the repair never lists reasons that do not
    apply and never shows the internal reason code.
    """
    if reason in _REFUSED_REASONS:
        return f"{ISSUE_WRITE_UNSUPPORTED}_refused"
    if reason == LATCH_STORE_RESET:
        return f"{ISSUE_WRITE_UNSUPPORTED}_store_reset"
    if reason == LATCH_FABRIC_CHANGED:
        return f"{ISSUE_WRITE_UNSUPPORTED}_fabric_changed"
    return f"{ISSUE_WRITE_UNSUPPORTED}_unexpected"


@callback
def async_create_write_unsupported_issue(
    hass: HomeAssistant, reason: str, version: str, ids: EntryIds = LEGACY_IDS
) -> None:
    """Create the issue that explains why write mode was latched off."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ids.issue(ISSUE_WRITE_UNSUPPORTED),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=write_unsupported_key(reason),
        translation_placeholders=ids.placeholders(reason=reason, version=version),
    )


def readd_failed_key(outcome: str | None, code: str | None) -> str:
    """Return the translation key that names why a re-add was given up.

    One short text per cause. A refused commissioning (COMMISSIONING_REJECTED)
    most likely means a stale UniFi fabric on the device.
    """
    if code == "COMMISSIONING_REJECTED":
        return f"{ISSUE_READD_PREFIX}rejected"
    if outcome == "window_failed":
        return f"{ISSUE_READD_PREFIX}window"
    if outcome in ("timeout", "outcome_unknown"):
        return f"{ISSUE_READD_PREFIX}unknown"
    return f"{ISSUE_READD_PREFIX}failed"


@callback
def async_create_readd_issue(
    hass: HomeAssistant,
    key: str,
    name: str,
    outcome: str | None,
    code: str | None,
    attempts: int,
    ids: EntryIds = LEGACY_IDS,
) -> None:
    """Create the issue that says re-adding a device was given up, and why."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ids.readd_issue(key),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=readd_failed_key(outcome, code),
        translation_placeholders=ids.placeholders(
            name=name, code=code or "none", attempts=str(attempts)
        ),
    )


@callback
def async_delete_readd_issue(
    hass: HomeAssistant, key: str, ids: EntryIds = LEGACY_IDS
) -> None:
    """Delete the re-add gave up issue of one device."""
    ir.async_delete_issue(hass, DOMAIN, ids.readd_issue(key))


@callback
def async_sync_scope_issue(
    hass: HomeAssistant, block: str | None, ids: EntryIds = LEGACY_IDS
) -> None:
    """Create or delete the Thread network scope issue of one entry.

    block is ScopeView.write_block(): the translation key of the issue, None
    when the entry may write.
    """
    issue_id = ids.issue(ISSUE_THREAD_SCOPE)
    if block is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=block,
        translation_placeholders=ids.placeholders(),
    )


@callback
def async_sync_scope_renamed_issue(
    hass: HomeAssistant, renamed: bool, ids: EntryIds = LEGACY_IDS
) -> None:
    """Create or delete the issue for a Thread network UniFi no longer lists."""
    issue_id = ids.issue(ISSUE_THREAD_SCOPE_RENAMED)
    if not renamed:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_THREAD_SCOPE_RENAMED,
        translation_placeholders=ids.placeholders(),
    )


@callback
def async_sync_unknown_fabric_issue(
    hass: HomeAssistant,
    unknown: list[str] | None,
    known: list[str],
    ids: EntryIds = LEGACY_IDS,
) -> None:
    """Create or delete the unknown fabric issue of one entry.

    `unknown` and `known` are display safe labels (display_name), already
    capped; None or empty `unknown` deletes the issue. `known` lists the
    fabrics that were already present when the baseline was taken, so the
    first alert also shows what the baseline accepted without asking.
    """
    issue_id = ids.issue(ISSUE_UNKNOWN_FABRIC)
    if not unknown:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        data=issue_data(ids),
        # Fixable: the fix flow accepts the listed fabrics into the stored
        # baseline (repairs.py). Local only.
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_UNKNOWN_FABRIC,
        translation_placeholders=ids.placeholders(
            fabrics=", ".join(unknown), known=", ".join(known) or "none"
        ),
    )


@callback
def async_sync_state_issues(
    hass: HomeAssistant,
    pause: AutoPause | None,
    latch: WriteLatch | None,
    ids: EntryIds = LEGACY_IDS,
) -> None:
    """Make the pause and latch issues of one entry match its stored state.

    Both states are persisted in the store, but the issue registry drops
    issues that are not persistent at startup. The store is the single
    source of truth, so setup recreates (or deletes) both issues from it.
    """
    if pause is not None:
        async_create_auto_paused_issue(hass, pause["reason"], pause["code"], ids)
    else:
        ir.async_delete_issue(hass, DOMAIN, ids.issue(ISSUE_AUTO_SYNC_PAUSED))
    if latch is not None:
        async_create_write_unsupported_issue(
            hass, latch["reason"], latch["version"], ids
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ids.issue(ISSUE_WRITE_UNSUPPORTED))


@callback
def async_delete_entry_issues(
    hass: HomeAssistant, ids: EntryIds, *, last_entry: bool
) -> None:
    """Delete the repair issues of one entry that is being removed.

    Only issues this entry owns are deleted while another entry exists. The
    Matter issue belongs to no entry (there is one Matter server); it and
    anything else of this integration go with the last entry, as before
    issue 16.
    """
    registry = ir.async_get(hass)
    for domain, issue_id in list(registry.issues):
        if domain == DOMAIN and (last_entry or ids.owns_issue(issue_id)):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
