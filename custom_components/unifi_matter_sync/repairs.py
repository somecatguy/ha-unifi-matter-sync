"""Fix flows for the three repair issues that one confirmation can resolve.

Only these issues are fixable, and none of their flows talks to UniFi:

- untested_version: turns on 'allow untested version' (reports only). It is
  refused while a later automatic run could write: with 'allow writes on an
  untested version' on, or with write mode api and automatic sync on.
- certificate_changed: starts the existing reauth flow, which asks for the
  credentials and a fresh confirmation of the new fingerprint.
- unknown_fabric: adds the fabrics the issue lists to the stored baseline
  (keys only, as the health coordinator stores them).

Every other issue (write_unsupported, untested_version_write, readd_failed,
missing_device, auto_sync_paused, thread_scope*) stays a plain notice: it
asks for a decision only the options form or the UniFi app can make.

The entry comes from the issue's data (entry_id) when the issue carries it.
An issue raised before the data was added (an upgraded install) is matched
by its id: EntryIds.owns_issue covers both the original global ids and the
ids that carry the entry id.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import probatio

from .const import (
    CONF_WRITE_MODE,
    DOMAIN,
    ISSUE_CERTIFICATE_CHANGED,
    ISSUE_UNKNOWN_FABRIC,
    ISSUE_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from .coordinator import UnifiMatterSyncConfigEntry
from .drift import fabric_key
from .health import fabric_labels
from .issues import ISSUE_DATA_ENTRY_ID
from .scope import entry_ids

FIXABLE_ISSUES = frozenset(
    {ISSUE_UNTESTED_VERSION, ISSUE_CERTIFICATE_CHANGED, ISSUE_UNKNOWN_FABRIC}
)

ABORT_ENTRY_NOT_LOADED = "entry_not_loaded"
ABORT_UNTESTED_WRITE_ON = "untested_write_on"
ABORT_API_AUTO_SYNC = "api_auto_sync"
ABORT_REAUTH_STARTED = "reauth_started"
ABORT_NO_UNKNOWN_FABRIC = "no_unknown_fabric"


def _entries(hass: HomeAssistant) -> list[UnifiMatterSyncConfigEntry]:
    return hass.config_entries.async_entries(DOMAIN)


def resolve_entry(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> UnifiMatterSyncConfigEntry | None:
    """Return the config entry an issue belongs to, or None.

    data["entry_id"] wins when present: an id that names no entry of this
    integration resolves to None, never to another entry. Without data the
    issue id decides, and only when exactly one entry owns it.
    """
    entry_id = (data or {}).get(ISSUE_DATA_ENTRY_ID)
    if isinstance(entry_id, str) and entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            return None
        return entry
    owners = [e for e in _entries(hass) if entry_ids(e).owns_issue(issue_id)]
    return owners[0] if len(owners) == 1 else None


def issue_base(entry: UnifiMatterSyncConfigEntry, issue_id: str) -> str | None:
    """Return which fixable issue an id is for this entry, or None."""
    ids = entry_ids(entry)
    for base in FIXABLE_ISSUES:
        if issue_id == ids.issue(base):
            return base
    return None


def _placeholders(hass: HomeAssistant, issue_id: str) -> dict[str, str]:
    """Return the issue's own placeholders (entry title, version, labels)."""
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if issue is None or issue.translation_placeholders is None:
        return {}
    return dict(issue.translation_placeholders)


class _AbortFlow(RepairsFlow):
    """Abort right away: the entry is gone, not loaded or not the owner."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Abort with the stored reason."""
        return self.async_abort(reason=self._reason)


class _EntryFlow(RepairsFlow):
    """A confirm step bound to one config entry."""

    def __init__(self, entry: UnifiMatterSyncConfigEntry) -> None:
        self._entry = entry

    def _loaded(self) -> bool:
        return self._entry.state is ConfigEntryState.LOADED

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Show the confirm step, or abort when it cannot be done."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm, then fix."""
        raise NotImplementedError

    def _show_confirm(self, **extra: str) -> RepairsFlowResult:
        return self.async_show_form(
            step_id="confirm",
            data_schema=probatio.Schema({}),
            description_placeholders={
                **_placeholders(self.hass, self.issue_id),
                **extra,
            },
        )


class UntestedVersionFlow(_EntryFlow):
    """Turn on 'allow untested version' so reports run again.

    Refused while a later automatic run could write with it: the untested
    write toggle binds itself to the version on the first write run, so
    enabling reports next to it (or next to automatic adds in write mode
    api) would let an unattended run continue past the version gate.
    """

    def _refusal(self) -> str | None:
        options = self._entry.options
        if bool(options.get(OPT_ALLOW_UNTESTED_VERSION_WRITE, False)):
            return ABORT_UNTESTED_WRITE_ON
        write_mode = str(
            options.get(
                CONF_WRITE_MODE,
                self._entry.data.get(CONF_WRITE_MODE, WRITE_MODE_REPORT_ONLY),
            )
        )
        if write_mode == WRITE_MODE_API and bool(options.get(OPT_AUTO_SYNC, False)):
            return ABORT_API_AUTO_SYNC
        return None

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm, then turn on the one option. Checked again on submit."""
        if not self._loaded():
            return self.async_abort(reason=ABORT_ENTRY_NOT_LOADED)
        if (refusal := self._refusal()) is not None:
            return self.async_abort(reason=refusal)
        if user_input is None:
            return self._show_confirm()
        if not self._entry.options.get(OPT_ALLOW_UNTESTED_VERSION, False):
            # Intended: one option written directly, not through the options
            # flow. _async_save_settings is skipped on purpose: its side
            # effects (clearing a write latch or an auto pause, the per
            # device clears, rewriting every form field) belong to a user
            # who saves the whole form, and none of them may follow from
            # this confirmation. The update listener still passes the new
            # options to the sync manager, auto sync and health polling.
            self.hass.config_entries.async_update_entry(
                self._entry,
                options={**self._entry.options, OPT_ALLOW_UNTESTED_VERSION: True},
            )
        return self.async_create_entry(data={})


class CertificateChangedFlow(_EntryFlow):
    """Start the reauth flow, which re-checks and confirms the fingerprint.

    The entry need not be loaded: a certificate change found at setup leaves
    it not loaded, and reauth is how it is set up again. Nothing is trusted
    here; the reauth flow asks for the new fingerprint to be confirmed.
    """

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm, then start reauth. The issue stays until setup succeeds."""
        if user_input is None:
            return self._show_confirm()
        self._entry.async_start_reauth(self.hass)
        return self.async_abort(reason=ABORT_REAUTH_STARTED)


class UnknownFabricFlow(_EntryFlow):
    """Accept the listed fabrics into the stored baseline. Local only."""

    def __init__(self, entry: UnifiMatterSyncConfigEntry) -> None:
        super().__init__(entry)
        self._keys: frozenset[str] | None = None
        self._labels = ""

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm the fabrics shown, then add exactly those to the baseline."""
        if not self._loaded():
            return self.async_abort(reason=ABORT_ENTRY_NOT_LOADED)
        runtime = self._entry.runtime_data
        if self._keys is None:
            data = runtime.health.data
            unknown = (data.unknown_fabrics if data is not None else None) or ()
            if not unknown:
                return self.async_abort(reason=ABORT_NO_UNKNOWN_FABRIC)
            # The fabrics shown now are the ones accepted on submit, even if
            # a poll in between sees another one.
            self._keys = frozenset(fabric_key(f) for f in unknown)
            self._labels = ", ".join(fabric_labels(unknown))
        if user_input is None:
            return self._show_confirm(fabrics=self._labels)
        store = runtime.store
        await store.async_set_known_fabrics((store.known_fabrics or set()) | self._keys)
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the fix flow of one fixable issue of this integration."""
    entry = resolve_entry(hass, issue_id, data)
    if entry is None:
        return _AbortFlow(ABORT_ENTRY_NOT_LOADED)
    base = issue_base(entry, issue_id)
    if base == ISSUE_UNTESTED_VERSION:
        return UntestedVersionFlow(entry)
    if base == ISSUE_CERTIFICATE_CHANGED:
        return CertificateChangedFlow(entry)
    if base == ISSUE_UNKNOWN_FABRIC:
        return UnknownFabricFlow(entry)
    return _AbortFlow(ABORT_ENTRY_NOT_LOADED)
