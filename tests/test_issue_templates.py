"""Issue templates and the compatibility page exist and are well formed."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
TEMPLATES = ROOT / ".github" / "ISSUE_TEMPLATE"


def _ids(name: str) -> set[str]:
    data = yaml.safe_load((TEMPLATES / name).read_text(encoding="utf-8"))
    return {item["id"] for item in data["body"] if "id" in item}


def test_config_disables_blank_issues() -> None:
    data = yaml.safe_load((TEMPLATES / "config.yml").read_text(encoding="utf-8"))
    assert data["blank_issues_enabled"] is False
    assert data["contact_links"]


def test_bug_report_asks_for_the_needed_facts() -> None:
    assert {
        "integration_version",
        "ha_version",
        "unifi_version",
        "console_model",
        "report_text",
        "diagnostics",
    } <= _ids("bug_report.yml")


def test_compatibility_report_asks_for_versions_and_result() -> None:
    assert {
        "integration_version",
        "ha_version",
        "unifi_version",
        "console_model",
        "devices",
        "result",
    } <= _ids("compatibility_report.yml")


@pytest.mark.parametrize("name", ["bug_report.yml", "compatibility_report.yml"])
def test_templates_have_the_required_keys(name: str) -> None:
    data = yaml.safe_load((TEMPLATES / name).read_text(encoding="utf-8"))
    assert data["name"]
    assert data["description"]
    assert data["body"]


def test_compatibility_page_and_link() -> None:
    text = (ROOT / "docs" / "compatibility.md").read_text(encoding="utf-8")
    for heading in ("## Tested", "## Unverified", "## Known not to work"):
        assert heading in text
    assert "Everything not listed under" in text
    limits = (ROOT / "docs" / "known-limitations.md").read_text(encoding="utf-8")
    assert "(compatibility.md)" in limits
