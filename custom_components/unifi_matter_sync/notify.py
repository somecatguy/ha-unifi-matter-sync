"""Report notification. Contains no share codes, addresses or serials."""

from __future__ import annotations

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant

from .const import NOTIFICATION_ID
from .display import display_name, plain_text
from .models import (
    MatchResult,
    MatchState,
    MatchStrength,
    NameAction,
    NameRow,
    SkipReason,
    SyncReport,
)
from .scope import LEGACY_IDS, EntryIds

TITLE = "UniFi Matter Sync report"


def _cell(value: str) -> str:
    """Return free text for a table cell or list item, safe as Markdown."""
    text = plain_text(value, limit=300)
    return text.replace("|", "/") or "-"


def _name_cell(value: str) -> str:
    """Return a device name (untrusted) for a table cell or list item."""
    return display_name(value)


# One place maps the internal states to plain words, the next step for the
# group and the document that explains it. The raw code stays in parentheses
# so a bug report can still quote it.
_GROUPS: tuple[tuple[MatchState, str, str], ...] = (
    (
        MatchState.MISSING,
        "Missing in UniFi",
        "Next step: add them in the UniFi Network app, or switch on write mode "
        "in the options (see docs/write-mode.md).",
    ),
    (
        MatchState.STALE_UNIFI_FABRIC,
        "Missing, but UniFi still has an old entry on the device",
        "Next step: check the UniFi Network app first (see docs/stale-fabric.md).",
    ),
    (
        MatchState.AMBIGUOUS,
        "Needs a manual check",
        "Next step: link the device to its UniFi client in the options "
        "(see docs/matching.md).",
    ),
    (
        MatchState.PRESENT_OFFLINE,
        "Probably in UniFi, but offline",
        "Next step: none needed. Check that the device is powered and on the network.",
    ),
    (MatchState.MATCHED, "Already in UniFi", ""),
    (MatchState.SKIPPED, "Not compared", ""),
)

_SKIP_TEXT = {
    SkipReason.UNAVAILABLE: "not available in Home Assistant",
    SkipReason.NOT_THREAD: "not a Thread device",
    SkipReason.BRIDGE: "a bridge",
    SkipReason.TEST_NODE: "a test node",
    SkipReason.IGNORED: "ignored in the options",
    SkipReason.SLEEPY: "sleepy",
    SkipReason.PENDING: "added recently, waiting for UniFi",
    SkipReason.SCOPE_UNKNOWN: "Thread network not chosen for this entry",
    SkipReason.SCOPE_SHARED: "Thread network shared by two entries",
}


def _reason(result: MatchResult) -> str:
    parts: list[str] = []
    if result.reason is not None:
        parts.append(_SKIP_TEXT.get(result.reason, result.reason.value))
    if result.strength is MatchStrength.MANUAL:
        # Name and stored matches render identically so reports stay stable
        # once a name match has been learned.
        parts.append("matched by your mapping")
    elif result.strength is MatchStrength.IPV6:
        parts.append("matched by IPv6 address")
    if result.message:
        parts.append(result.message)
    return "; ".join(parts)


def _code(result: MatchResult) -> str:
    code = result.state.value
    if result.reason is not None:
        code += f", {result.reason.value}"
    if result.unconfirmed:
        code += ", missing_unconfirmed"
    return code


def _outcome(report: SyncReport) -> str:
    missing = report.count(MatchState.MISSING)
    other = report.count(MatchState.AMBIGUOUS) + report.count(
        MatchState.STALE_UNIFI_FABRIC
    )
    if missing:
        noun = "device is" if missing == 1 else "devices are"
        text = f"{missing} {noun} missing in UniFi."
    elif other:
        noun = "device needs" if other == 1 else "devices need"
        text = f"No device is clearly missing, but {other} {noun} a closer look."
    else:
        text = "Every device that was compared is in UniFi."
    if not report.apply_lines:
        text += " Nothing was changed."
    return text


_NAME_ACTION_TEXT = {
    NameAction.WOULD_RENAME: "would rename",
    NameAction.ALREADY_EQUAL: "already equal",
    NameAction.SKIPPED: "skipped",
}


def _name_section(rows: tuple[NameRow, ...]) -> list[str]:
    """Return the name sync preview. Nothing here is ever sent by a report."""
    lines = ["", f"**Name sync preview ({len(rows)})**"]
    if not rows:
        lines.append("No device was compared.")
    for row in rows:
        current = _name_cell(row.unifi_name) if row.unifi_name else "no name"
        line = (
            f"- {_name_cell(row.node.name)}: UniFi {current}, "
            f"Home Assistant {_name_cell(row.ha_name)}: "
            f"{_NAME_ACTION_TEXT[row.action]}"
        )
        if row.message:
            line += f" ({_cell(row.message)})"
        lines.append(line)
    lines.append(
        "A report only previews names and renames nothing. Use the sync_names "
        "action (see docs/name-sync.md)."
    )
    return lines


def render_report(report: SyncReport) -> str:
    """Render a report as Markdown: an outcome, then lists grouped by result."""
    lines: list[str] = []
    if report.blocked_reason:
        lines.append(f"Report not run: {_cell(report.blocked_reason)}")
        return "\n".join(lines)
    lines.append(_outcome(report))
    if report.apply_lines:
        lines.append("")
        lines.append("Write run (no codes are shown here):")
        lines.extend(f"- {_cell(line)}" for line in report.apply_lines)
    for state, label, step in _GROUPS:
        group = [r for r in report.results if r.state is state]
        if not group:
            continue
        lines.append("")
        lines.append(f"**{label} ({len(group)})**")
        for result in group:
            node = result.node
            line = (
                f"- {_name_cell(node.name)} "
                f"({_name_cell(node.vendor)} / {_name_cell(node.model)})"
            )
            reason = _reason(result)
            if reason:
                line += f": {_cell(reason)}"
            lines.append(f"{line} ({_code(result)})")
        if step:
            lines.append(step)
    if report.name_rows is not None:
        lines.extend(_name_section(report.name_rows))
    if report.out_of_scope:
        lines.append("")
        lines.append(
            "Matter nodes of another Thread network, not compared: "
            f"{report.out_of_scope}."
        )
    if report.ipv6_evidence is not None:
        lines.append("")
        lines.append(f"{report.ipv6_evidence.summary()}.")
    if report.fabric_evidence is not None:
        lines.append("")
        lines.append(f"{report.fabric_evidence.summary()}.")
    lines.append("")
    if report.node_list_available:
        lines.append(
            f"UniFi nodes without a live Thread client: {report.orphan_nodes}."
        )
    else:
        lines.append("UniFi Matter node list not available.")
    if report.only_in_unifi:
        lines.append("")
        lines.append("Only in UniFi (no action):")
        lines.extend(
            f"- {_name_cell(c.name)} ({_name_cell(c.vendor)} / {_name_cell(c.model)})"
            for c in report.only_in_unifi
        )
    for warning in report.warnings:
        lines.append("")
        lines.append(f"Note: {_cell(warning)}")
    lines.append("")
    lines.append(
        "Unsure what a row means? Press Run setup doctor, or see "
        "docs/states-and-outcomes.md."
    )
    return "\n".join(lines)


def async_publish_report(
    hass: HomeAssistant, report: SyncReport, ids: EntryIds = LEGACY_IDS
) -> None:
    """Create or update the entry's report notification."""
    persistent_notification.async_create(
        hass,
        render_report(report),
        title=ids.notification_title(TITLE),
        notification_id=ids.notification(NOTIFICATION_ID),
    )
