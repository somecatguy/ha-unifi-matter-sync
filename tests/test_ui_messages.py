"""UI review 1.2: plain report notification, short repair texts, README."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import re

import pytest

from custom_components.unifi_matter_sync.const import (
    ISSUE_WRITE_UNSUPPORTED,
    LATCH_FABRIC_CHANGED,
    LATCH_STORE_RESET,
)
from custom_components.unifi_matter_sync.issues import write_unsupported_key
from custom_components.unifi_matter_sync.models import (
    HaMatterNode,
    MatchResult,
    MatchState,
    MatchStrength,
    SkipReason,
    SyncReport,
)
from custom_components.unifi_matter_sync.notify import render_report

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / "unifi_matter_sync"
STRINGS = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
README = (ROOT / "README.md").read_text(encoding="utf-8")


def _node(name: str) -> HaMatterNode:
    return HaMatterNode(
        node_id=1,
        name=name,
        vendor="Vendor",
        model="Model",
        available=True,
        is_sleepy=False,
        is_bridge=False,
        is_thread=True,
        is_test_node=False,
        ha_device_id="dev",
    )


def _report(*results: MatchResult, **kwargs: object) -> SyncReport:
    return SyncReport(
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        controller_version="x",
        results=tuple(results),
        **kwargs,  # type: ignore[arg-type]
    )


def test_report_leads_with_one_plain_sentence_and_no_table() -> None:
    text = render_report(
        _report(
            MatchResult(node=_node("Lamp"), state=MatchState.MISSING),
            MatchResult(node=_node("Plug"), state=MatchState.MISSING),
        )
    )
    assert text.startswith("2 devices are missing in UniFi. Nothing was changed.")
    assert "|" not in text
    assert "**Missing in UniFi (2)**" in text
    assert "Next step:" in text
    assert "- Lamp (Vendor / Model) (missing)" in text


@pytest.mark.parametrize(
    ("state", "label", "code"),
    [
        (MatchState.MISSING, "Missing in UniFi", "missing"),
        (MatchState.AMBIGUOUS, "Needs a manual check", "ambiguous"),
        (
            MatchState.PRESENT_OFFLINE,
            "Probably in UniFi, but offline",
            "present_offline",
        ),
        (MatchState.MATCHED, "Already in UniFi", "matched"),
        (MatchState.SKIPPED, "Not compared", "skipped"),
    ],
)
def test_states_have_a_label_and_keep_the_code_in_parentheses(
    state: MatchState, label: str, code: str
) -> None:
    text = render_report(_report(MatchResult(node=_node("Lamp"), state=state)))
    assert f"**{label} (1)**" in text
    assert f"({code})" in text
    # The raw code is never the group heading.
    assert f"**{code}" not in text


def test_nothing_missing_says_so() -> None:
    text = render_report(
        _report(MatchResult(node=_node("Lamp"), state=MatchState.MATCHED))
    )
    assert text.startswith("Every device that was compared is in UniFi.")


def test_reasons_use_plain_words() -> None:
    text = render_report(
        _report(
            MatchResult(
                node=_node("Lamp"),
                state=MatchState.MATCHED,
                strength=MatchStrength.IPV6,
            ),
            MatchResult(
                node=_node("Plug"),
                state=MatchState.SKIPPED,
                reason=SkipReason.NOT_THREAD,
            ),
        )
    )
    assert "matched by IPv6 address" in text
    assert "not a Thread device" in text
    assert "via ipv6" not in text


def test_write_run_does_not_claim_nothing_changed() -> None:
    text = render_report(
        _report(
            MatchResult(node=_node("Lamp"), state=MatchState.MATCHED),
            apply_lines=("Lamp: added",),
        )
    )
    assert "Nothing was changed" not in text
    assert "- Lamp: added" in text


def test_notification_has_no_dashes_and_points_to_the_doctor() -> None:
    text = render_report(_report())
    assert "Run setup doctor" in text
    assert not any(ch in text for ch in (chr(0x2014), chr(0x2013)))


@pytest.mark.parametrize(
    ("reason", "suffix"),
    [
        ("http_403", "refused"),
        ("http_404", "refused"),
        ("http_405", "refused"),
        ("unexpected_response", "unexpected"),
        ("unknown_status:teapot", "unexpected"),
        (LATCH_STORE_RESET, "store_reset"),
        (LATCH_FABRIC_CHANGED, "fabric_changed"),
    ],
)
def test_each_latch_reason_has_its_own_translation(reason: str, suffix: str) -> None:
    key = write_unsupported_key(reason)
    assert key == f"{ISSUE_WRITE_UNSUPPORTED}_{suffix}"
    assert key in STRINGS["issues"]


CODE_WORDS = re.compile(
    r"http_40\d|unexpected_response|unknown_status|store_reset|"
    r"matter_fabric_changed|generate_share_code|\(code \{code\}\)"
)


def test_repair_texts_are_short_and_hide_internal_codes() -> None:
    for key, issue in STRINGS["issues"].items():
        # A fixable issue has its text in the fix flow (hassfest allows
        # description or fix_flow, not both).
        texts = [issue["description"]] if "description" in issue else []
        if "fix_flow" in issue:
            flow = issue["fix_flow"]
            texts.append(flow["step"]["confirm"]["description"])
            texts.extend(flow["abort"].values())
        assert texts, key
        for text in texts:
            assert not CODE_WORDS.search(text), key
            assert len(text) <= 420, key
            assert "{code}" not in text, key


def test_untested_version_is_an_error_that_says_reports_pause() -> None:
    assert "paused" in STRINGS["issues"]["untested_version"]["title"].lower()
    source = (COMPONENT / "sync.py").read_text(encoding="utf-8")
    block = source.split("translation_key=ISSUE_UNTESTED_VERSION,")[0]
    assert block.rstrip().splitlines()[-1].strip() == "severity=ir.IssueSeverity.ERROR,"


def test_readme_quick_start_covers_doctor_card_and_blueprints() -> None:
    assert "Run setup doctor" in README
    assert "**UniFi Matter Sync report**" in README
    assert "unifi_matter_sync_report" not in README
    assert "Thread mesh topology" in README
    assert README.count("blueprint_import") == 4
    assert "action: unifi_matter_sync.sync" in README
    assert "dry_run: false" in README and "confirm: true" in README
    for page in ("doctor.md", "automations.md", "sleepy-devices.md"):
        assert f"(docs/{page})" in README
    assert README.index("## Safety in five bullets") < README.index("## Setup")
