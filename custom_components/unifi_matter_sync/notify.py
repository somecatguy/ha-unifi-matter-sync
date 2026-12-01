"""Report notification. Contains no share codes, addresses or serials."""

from __future__ import annotations

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant

from .const import NOTIFICATION_ID
from .display import display_name, plain_text
from .models import MatchResult, MatchState, MatchStrength, SyncReport
from .scope import LEGACY_IDS, EntryIds

TITLE = "UniFi Matter Sync report"


def _cell(value: str) -> str:
    """Return free text for a table cell or list item, safe as Markdown."""
    text = plain_text(value, limit=300)
    return text.replace("|", "/") or "-"


def _name_cell(value: str) -> str:
    """Return a device name (untrusted) for a table cell or list item."""
    return display_name(value)


def _reason(result: MatchResult) -> str:
    parts: list[str] = []
    if result.reason is not None:
        parts.append(result.reason.value)
    if result.strength is MatchStrength.MANUAL:
        # Name and stored matches render identically so reports stay stable
        # once a name match has been learned.
        parts.append("via manual mapping")
    elif result.strength is MatchStrength.IPV6:
        parts.append("via ipv6")
    if result.message:
        parts.append(result.message)
    return "; ".join(parts)


def render_report(report: SyncReport) -> str:
    """Render a report as Markdown."""
    lines: list[str] = []
    if report.blocked_reason:
        lines.append(f"Report not run: {_cell(report.blocked_reason)}")
        return "\n".join(lines)
    lines.append(
        f"Missing in UniFi: {report.count(MatchState.MISSING)}, "
        f"ambiguous: {report.count(MatchState.AMBIGUOUS)}, "
        f"matched: {report.count(MatchState.MATCHED)}, "
        f"present offline: {report.count(MatchState.PRESENT_OFFLINE)}, "
        f"stale UniFi fabric: {report.count(MatchState.STALE_UNIFI_FABRIC)}, "
        f"skipped: {report.count(MatchState.SKIPPED)}."
    )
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
    lines.append("")
    if report.apply_lines:
        lines.append("Write run (no codes are shown here):")
        lines.extend(f"- {_cell(line)}" for line in report.apply_lines)
    else:
        lines.append("This is a report only. Nothing was changed in UniFi or Matter.")
    lines.append("")
    lines.append("| Device | Vendor / Model | State | Reason |")
    lines.append("|---|---|---|---|")
    for result in report.results:
        node = result.node
        lines.append(
            f"| {_name_cell(node.name)} "
            f"| {_name_cell(node.vendor)} / {_name_cell(node.model)} "
            f"| {result.state.value} | {_cell(_reason(result))} |"
        )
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
