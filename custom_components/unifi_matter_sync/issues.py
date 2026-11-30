"""Repair issues shared by setup, the coordinators, services and the flows.

A small module of its own so that coordinator.py, autosync.py and health.py
can all raise the same issues without importing each other.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import (
    DOMAIN,
    ISSUE_AUTO_SYNC_PAUSED,
    ISSUE_CERTIFICATE_CHANGED,
    ISSUE_WRITE_UNSUPPORTED,
)
from .store import AutoPause, WriteLatch


@callback
def async_create_certificate_issue(hass: HomeAssistant) -> None:
    """Create the certificate changed repair issue."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_CERTIFICATE_CHANGED,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_CERTIFICATE_CHANGED,
    )


@callback
def async_create_auto_paused_issue(
    hass: HomeAssistant, reason: str, code: str | None
) -> None:
    """Create the issue that explains why automatic adds are paused."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_AUTO_SYNC_PAUSED,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_AUTO_SYNC_PAUSED,
        translation_placeholders={"reason": reason, "code": code or "none"},
    )


@callback
def async_create_write_unsupported_issue(
    hass: HomeAssistant, reason: str, version: str
) -> None:
    """Create the issue that explains why write mode was latched off."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_WRITE_UNSUPPORTED,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_WRITE_UNSUPPORTED,
        translation_placeholders={"reason": reason, "version": version},
    )


@callback
def async_sync_state_issues(
    hass: HomeAssistant, pause: AutoPause | None, latch: WriteLatch | None
) -> None:
    """Make the pause and latch issues match the stored state.

    Both states are persisted in the store, but the issue registry drops
    issues that are not persistent at startup. The store is the single
    source of truth, so setup recreates (or deletes) both issues from it.
    """
    if pause is not None:
        async_create_auto_paused_issue(hass, pause["reason"], pause["code"])
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_AUTO_SYNC_PAUSED)
    if latch is not None:
        async_create_write_unsupported_issue(hass, latch["reason"], latch["version"])
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_WRITE_UNSUPPORTED)


@callback
def async_delete_all_issues(hass: HomeAssistant) -> None:
    """Delete every repair issue of this domain (the entry is being removed).

    With one config entry per installation every issue of the domain belongs
    to that entry.
    """
    registry = ir.async_get(hass)
    for domain, issue_id in list(registry.issues):
        if domain == DOMAIN:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
