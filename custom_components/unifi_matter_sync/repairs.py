"""Fix flows for the three repair issues that one confirmation can resolve.

Only these issues are fixable, and none of their flows talks to UniFi:

- untested_version: turns on 'allow untested version' (reports only). Like
  the option itself it is not bound to the version: it stays on for later
  untested versions until it is turned off in the options, and the issue
  stays away while it is on. It is refused while a later automatic run
  could write: with 'allow writes on an untested version' on, or with write
  mode api and automatic sync on.
- certificate_changed: starts the existing reauth flow, which asks for the
  credentials and a fresh confirmation of the new fingerprint.
- unknown_fabric: shows every unknown fabric (one line each, with the
  vendor id it reports) and adds exactly those to the stored baseline (keys
  only, as the health coordinator stores them). Nothing is added when more
  than MAX_CONFIRM_FABRICS are unknown or the set changed before submit.

Every other issue (write_unsupported, untested_version_write, readd_failed,
missing_device, auto_sync_paused, thread_scope*) stays a plain notice: it
asks for a decision only the options form or the UniFi app can make.

The entry comes from the issue's data (entry_id) when the issue carries it.
An issue raised before the data was added (an upgraded install) is matched
by its id: EntryIds.owns_issue covers both the original global ids and the
ids that carry the entry id.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from typing import Any
import unicodedata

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
from .health import fabric_label
from .issues import ISSUE_DATA_ENTRY_ID
from .scope import entry_ids
from .unifi.api import ThreadFabric

FIXABLE_ISSUES = frozenset(
    {ISSUE_UNTESTED_VERSION, ISSUE_CERTIFICATE_CHANGED, ISSUE_UNKNOWN_FABRIC}
)

ABORT_ENTRY_NOT_LOADED = "entry_not_loaded"
ABORT_UNTESTED_WRITE_ON = "untested_write_on"
ABORT_API_AUTO_SYNC = "api_auto_sync"
ABORT_REAUTH_STARTED = "reauth_started"
ABORT_NO_UNKNOWN_FABRIC = "no_unknown_fabric"
ABORT_TOO_MANY_FABRICS = "too_many_unknown_fabrics"
ABORT_FABRICS_CHANGED = "unknown_fabrics_changed"

# The most unknown fabrics one confirm form lists; above it nothing is added.
MAX_CONFIRM_FABRICS = 20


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


def unknown_by_key(entry: UnifiMatterSyncConfigEntry) -> dict[str, ThreadFabric]:
    """Return the unknown fabrics of the last health poll by fabric key."""
    data = entry.runtime_data.health.data
    unknown = (data.unknown_fabrics if data is not None else None) or ()
    by_key: dict[str, ThreadFabric] = {}
    for fabric in unknown:
        by_key.setdefault(fabric_key(fabric), fabric)
    return by_key


def _fold(text: str | None) -> str | None:
    return unicodedata.normalize("NFKC", text) if text else text


def fabric_line(fabric: ThreadFabric) -> str:
    """Return one display safe line of a fabric: label and vendor id.

    NFKC folds look alike punctuation (fullwidth parentheses, semicolons) to
    ASCII first, so display_name strips it and a label cannot fake the
    vendor id or a separator.
    """
    folded = replace(
        fabric, label=_fold(fabric.label), vendor_name=_fold(fabric.vendor_name)
    )
    vendor = str(fabric.vendor_id) if fabric.vendor_id is not None else "?"
    return f"{fabric_label(folded)} ({vendor})"


def fabric_lines(fabrics: list[ThreadFabric]) -> str:
    """Return one markdown list line per fabric; same looking lines are marked."""
    texts = [fabric_line(f) for f in fabrics]
    counts = Counter(texts)
    return "\n".join(
        sorted(
            f"- {text} ({counts[text]} fabrics with this label)"
            if counts[text] > 1
            else f"- {text}"
            for text in texts
        )
    )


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
        self._lines = ""

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm the fabrics shown, then add exactly those to the baseline.

        Every unknown fabric is shown, one line each. More than
        MAX_CONFIRM_FABRICS, or a set that changed between the form and the
        submit, adds nothing.
        """
        if not self._loaded():
            return self.async_abort(reason=ABORT_ENTRY_NOT_LOADED)
        current = unknown_by_key(self._entry)
        if self._keys is None:
            if not current:
                return self.async_abort(reason=ABORT_NO_UNKNOWN_FABRIC)
            if len(current) > MAX_CONFIRM_FABRICS:
                return self.async_abort(reason=ABORT_TOO_MANY_FABRICS)
            self._keys = frozenset(current)
            self._lines = fabric_lines(list(current.values()))
        if user_input is None:
            return self._show_confirm(fabrics=self._lines, count=str(len(self._keys)))
        if frozenset(current) != self._keys:
            return self.async_abort(reason=ABORT_FABRICS_CHANGED)
        runtime = self._entry.runtime_data
        store = runtime.store
        await store.async_set_known_fabrics(
            (store.known_fabrics or frozenset()) | self._keys
        )
        # The entities follow now, from the data already read: a refresh
        # would poll UniFi, and no fix flow talks to UniFi.
        health = runtime.health
        if (data := health.data) is not None and data.unknown_fabrics is not None:
            health.async_set_updated_data(
                replace(
                    data,
                    unknown_fabrics=tuple(
                        f
                        for f in data.unknown_fabrics
                        if fabric_key(f) not in self._keys
                    ),
                )
            )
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
