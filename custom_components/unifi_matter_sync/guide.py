"""Guided manual add for one sleepy device (issue 9). Read only.

Sleepy and battery devices are skipped by the bulk report and never added by
a write run unless targeted. This guide checks one such device with the same
evidence as a manual report and explains, step by step, how to add it by
hand: share it in Home Assistant's own UI, then enter the code in UniFi.

What the guide never does: open or revoke a commissioning window; generate,
request, log, store, return or show a pairing code; send UniFi anything but
the read requests a report sends; change stored records, options, mappings,
repair issues or the report notification. Its only output is the service
response and its own persistent notification.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from . import matter_source
from .const import (
    DEFAULT_SLEEPY_MODELS,
    DOMAIN,
    GUIDE_NOTIFICATION_ID,
    OPT_SLEEPY_MODELS,
    SHARE_TIMEOUT_DEFAULT,
)
from .coordinator import UnifiMatterSyncConfigEntry
from .display import display_name, plain_text
from .models import MatchResult, MatchState, MatchStrength, SkipReason
from .scope import Ownership
from .unifi.api import UnifiError

SERVICE_GUIDE_SLEEPY_DEVICE = "guide_sleepy_device"
DOCS_URL = (
    "https://github.com/somecatguy/ha-unifi-matter-sync/blob/main/docs/"
    "sleepy-devices.md"
)

# Reasons a device gets no guide. The values are stable for automations.
REASON_NOT_SLEEPY = "not_sleepy"
REASON_BLOCKED = "report_blocked"
REASON_NOT_EVALUATED = "not_evaluated"
REASON_UNAVAILABLE = "unavailable"
REASON_NOT_MISSING = "not_missing"
REASON_PRESENT_OFFLINE = "present_offline"
REASON_STALE = "stale_unifi_fabric"
REASON_UNCONFIRMED = "missing_unconfirmed"
REASON_MANUAL_MAPPING = "manual_mapping"
REASON_ADD_RECORD = "add_record"
REASON_PENDING = "pending_attempt"
REASON_STORED_MAPPING = "stored_mapping"
REASON_THREAD = "thread_not_confirmed"
REASON_FABRICS_FULL = "fabrics_full"
# More than one entry (issue 16): this entry is not the one responsible for
# the device's Thread network, so its absence here proves nothing.
REASON_SCOPE = "thread_scope"

_REASON_MESSAGES: dict[str, str] = {
    REASON_NOT_SLEEPY: (
        "This device is not treated as sleepy. Use the report and write mode "
        "(unifi_matter_sync.sync) for it instead of this guide."
    ),
    REASON_SCOPE: (
        "This entry is not responsible for the device: it is on another "
        "Thread network, or more than one UniFi entry could own it. Call the "
        "guide with the entry whose Thread network the device is on."
    ),
    REASON_NOT_EVALUATED: (
        "The report did not evaluate this device, so its absence from UniFi "
        "is not confirmed. Run the report and check the device's row."
    ),
    REASON_UNAVAILABLE: (
        "Home Assistant marks this device unavailable, so its absence from "
        "UniFi cannot be checked. Wake it (usually by pressing its button), "
        "wait until Home Assistant shows it as available, then call the "
        "guide again."
    ),
    REASON_PRESENT_OFFLINE: (
        "UniFi lists a commissioned Matter node of this model without a live "
        "client, so this device may already be in UniFi. Check the UniFi "
        "Matter device list; do not add it again."
    ),
    REASON_STALE: (
        "This device still holds UniFi's fabric although UniFi does not list "
        "it. UniFi would reject a new add (COMMISSIONING_REJECTED). Fix the "
        "stale fabric first, see Stale UniFi fabric in the docs, then run the "
        "report and call the guide again."
    ),
    REASON_UNCONFIRMED: (
        "The report shows this device as missing, but the absence from UniFi "
        "is not confirmed. Check the UniFi Matter device list first; map it "
        "manually if UniFi lists it."
    ),
    REASON_MANUAL_MAPPING: (
        "A manual mapping in the options points at a UniFi client that UniFi "
        "does not list. Check the UniFi UI, then fix or remove the mapping."
    ),
    REASON_ADD_RECORD: (
        "This device has an add record from an earlier add, so it may already "
        "be in UniFi. Check the UniFi UI; clear the add record in the "
        "integration settings only if you removed it from UniFi on purpose."
    ),
    REASON_PENDING: (
        "An earlier add attempt is recorded for this device and may still be "
        "in UniFi. Check the UniFi UI, then clear pending attempts for this "
        "device in the integration settings."
    ),
    REASON_STORED_MAPPING: (
        "A stored mapping points at a UniFi client that UniFi does not list. "
        "Check the UniFi UI, then clear the add records or map it manually."
    ),
    REASON_THREAD: (
        "Home Assistant does not confirm that this device uses Thread, so "
        "this integration does not guide its add."
    ),
    REASON_FABRICS_FULL: (
        "The device reports no free fabric slot, so UniFi cannot add it. Free "
        "a slot first (Manage fabrics in Home Assistant), never removing Home "
        "Assistant's own fabric."
    ),
}

WINDOW_MINUTES = SHARE_TIMEOUT_DEFAULT // 60
TIME_LIMITS = (
    "Home Assistant's commissioning window lasts about "
    f"{SHARE_TIMEOUT_DEFAULT} seconds ({WINDOW_MINUTES} minutes) by default, "
    "then it closes by itself. The device must be awake while UniFi "
    "commissions it: a sleepy device answers only for a short time after it "
    "wakes."
)
IF_REJECTED = (
    "If UniFi shows COMMISSIONING_REJECTED, the device most likely still "
    "holds a stale UniFi fabric from an earlier pairing. Do not retry right "
    "away. Check the UniFi Matter device list first. Only if the device is "
    "not there, open the device page in Home Assistant, choose Manage fabrics "
    "and remove only the entry of Ubiquiti Inc. (or labelled UniFi), never "
    "Home Assistant's own fabric or another ecosystem's. Then run the report "
    "and start again. If UniFi shows FAILED or times out instead, the device "
    "was probably asleep, or UniFi cannot reach it (see Network requirements "
    "in Troubleshooting)."
)
CONFIRM_AFTERWARDS = (
    "Afterwards run the report for this device: call unifi_matter_sync.sync "
    "with this device as device_id (the bulk report skips sleepy devices). "
    "The device should show as matched. If it still shows as missing, UniFi "
    "may list it under another name (often Node N); map it manually in the "
    "integration options."
)
FABRIC_UNREAD_NOTE = (
    "The device's fabric table could not be read (it may be asleep), so a "
    "stale UniFi fabric cannot be ruled out. If UniFi rejects the add, see "
    "what to do on COMMISSIONING_REJECTED."
)
NO_CODE_NOTE = (
    "This guide opened no commissioning window and sent nothing to the "
    "device or to UniFi. The pairing code exists only in Home Assistant's "
    "Share device dialog; this integration never sees it."
)


def _steps(name: str) -> list[str]:
    """Return the manual add steps for one device. The name is sanitised."""
    return [
        (
            "Get ready: open the UniFi Network application in one window and "
            "Home Assistant in another, and have the device at hand."
        ),
        (
            f"Wake {name} right before you share it, usually by pressing its "
            "button. Check its manual first: on some devices, for example "
            "smoke sensors, the button also runs a loud test alarm."
        ),
        (
            "In Home Assistant open Settings, Devices and services, Matter, "
            f"then the device page of {name}. In the Matter section choose "
            "Share device. Home Assistant opens a commissioning window and "
            "shows a pairing code."
        ),
        (
            "In the UniFi Network application choose Add Device, then Matter, "
            "and enter the code Home Assistant shows. Do it right away: the "
            f"window closes after about {SHARE_TIMEOUT_DEFAULT} seconds."
        ),
        (
            "Keep the device awake until UniFi reports the add as done. If the "
            "window closes first, start again at the wake step; Share device "
            "then gives a new code."
        ),
        CONFIRM_AFTERWARDS,
    ]


@dataclass(frozen=True, slots=True)
class Guide:
    """The guide for one device. Holds no code and no identifier."""

    device: str
    eligible: bool
    reason: str | None = None
    message: str = ""
    steps: tuple[str, ...] = ()
    notes: tuple[str, ...] = field(default_factory=tuple)

    def as_response(self) -> dict[str, Any]:
        """Return the service response."""
        return {
            "device": self.device,
            "eligible": self.eligible,
            "reason": self.reason,
            "message": self.message,
            "steps": list(self.steps),
            "notes": list(self.notes),
            "time_limits": TIME_LIMITS if self.eligible else "",
            "commissioning_window_seconds": (
                SHARE_TIMEOUT_DEFAULT if self.eligible else None
            ),
            "if_rejected": IF_REJECTED if self.eligible else "",
            "confirm_afterwards": CONFIRM_AFTERWARDS if self.eligible else "",
            "docs": DOCS_URL,
        }


def _refuse(name: str, reason: str, message: str | None = None) -> Guide:
    return Guide(
        device=name,
        eligible=False,
        reason=reason,
        message=message or _REASON_MESSAGES[reason],
    )


def evaluate(result: MatchResult | None, name: str, record_block: str | None) -> Guide:
    """Decide from a read only targeted report whether the guide applies.

    Eligible only when the device is confirmed missing (MISSING and not
    unconfirmed), has no mapping, add record or pending attempt, uses Thread
    and has a free fabric slot. Same evidence rules as a write run, without
    the write mode and debounce checks.
    """
    if result is None:
        return _refuse(name, REASON_NOT_EVALUATED)
    state = result.state
    if state is MatchState.SKIPPED and result.reason is SkipReason.UNAVAILABLE:
        return _refuse(name, REASON_UNAVAILABLE)
    if state is MatchState.PRESENT_OFFLINE:
        return _refuse(name, REASON_PRESENT_OFFLINE)
    if state is MatchState.STALE_UNIFI_FABRIC:
        return _refuse(name, REASON_STALE)
    if state is not MatchState.MISSING:
        detail = result.reason.value if result.reason is not None else ""
        why = f"{state.value} ({detail})" if detail else state.value
        return _refuse(
            name,
            REASON_NOT_MISSING,
            f"The report does not show this device as missing (state {why}), "
            "so there is nothing to add.",
        )
    if result.unconfirmed:
        extra = plain_text(result.message) if result.message else ""
        message = _REASON_MESSAGES[REASON_UNCONFIRMED]
        return _refuse(
            name, REASON_UNCONFIRMED, f"{message} {extra}" if extra else message
        )
    if result.strength is MatchStrength.MANUAL:
        return _refuse(name, REASON_MANUAL_MAPPING)
    if record_block is not None:
        return _refuse(name, record_block)
    node = result.node
    if not node.thread_confirmed:
        return _refuse(name, REASON_THREAD)
    if node.fabrics_full:
        return _refuse(name, REASON_FABRICS_FULL)
    notes = [NO_CODE_NOTE]
    if node.unifi_fabric is None:
        notes.insert(0, FABRIC_UNREAD_NOTE)
    return Guide(
        device=name,
        eligible=True,
        message=(
            f"{name} is a sleepy device and is confirmed missing in UniFi. "
            "Add it by hand with the steps below."
        ),
        steps=tuple(_steps(name)),
        notes=tuple(notes),
    )


def render(guide: Guide) -> str:
    """Render the guide as Markdown. Only sanitised and constant text."""
    lines = [guide.message, ""]
    if guide.eligible:
        lines.extend(f"{i}. {step}" for i, step in enumerate(guide.steps, 1))
        lines.extend(
            [
                "",
                f"**Time limits.** {TIME_LIMITS}",
                "",
                f"**If UniFi rejects the add.** {IF_REJECTED}",
            ]
        )
        for note in guide.notes:
            lines.extend(["", f"Note: {note}"])
    else:
        lines.append(f"Reason: {guide.reason}")
    lines.extend(["", f"[Sleepy devices guide]({DOCS_URL})"])
    return "\n".join(lines)


async def async_guide(
    hass: HomeAssistant, entry: UnifiMatterSyncConfigEntry, device_id: str
) -> Guide:
    """Build the guide for one device and show it as a notification."""
    sync_manager = entry.runtime_data.sync_manager
    node_id = matter_source.node_id_for_device(hass, device_id)
    sleepy_models = entry.options.get(OPT_SLEEPY_MODELS, DEFAULT_SLEEPY_MODELS)
    nodes = await matter_source.async_get_nodes(hass, list(sleepy_models))
    node = next((n for n in nodes if n.node_id == node_id), None)
    if node is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="device_not_matter"
        )
    name = display_name(node.name)
    if sync_manager.ownership(node) is not Ownership.IN:
        guide = _refuse(name, REASON_SCOPE)
    elif not node.is_sleepy:
        guide = _refuse(name, REASON_NOT_SLEEPY)
    else:
        try:
            report = await sync_manager.async_inspect(device_id)
        except UnifiError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="report_failed"
            ) from err
        if report.blocked_reason:
            guide = _refuse(
                name,
                REASON_BLOCKED,
                f"The report could not run: {plain_text(report.blocked_reason)}",
            )
        else:
            result = next(
                (r for r in report.results if r.node.node_id == node_id), None
            )
            block = sync_manager.record_block(result.node) if result else None
            guide = evaluate(result, name, block)
    ids = sync_manager.ids
    persistent_notification.async_create(
        hass,
        render(guide),
        title=ids.notification_title(
            f"UniFi Matter Sync: add {name} by hand"
            if guide.eligible
            else f"UniFi Matter Sync: no guide for {name}"
        ),
        notification_id=ids.notification(GUIDE_NOTIFICATION_ID),
    )
    return guide
