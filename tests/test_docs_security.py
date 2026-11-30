"""Security relevant documentation must not drift from the code (issue 56)."""

from __future__ import annotations

from pathlib import Path

import pytest

from custom_components.unifi_matter_sync.unifi.endpoints import ALLOWED_REQUESTS

ROOT = Path(__file__).parents[1]
DOCS = ROOT / "docs"
PERMISSIONS = (DOCS / "unifi-account-permissions.md").read_text()
README = (ROOT / "README.md").read_text()


@pytest.mark.parametrize(
    ("method", "path"), sorted(ALLOWED_REQUESTS), ids=lambda v: str(v)
)
def test_every_allowed_request_is_in_the_permissions_table(
    method: str, path: str
) -> None:
    assert f"| `{method} {path}` |" in PERMISSIONS


def test_permissions_table_has_no_extra_requests() -> None:
    rows = [
        line
        for line in PERMISSIONS.splitlines()
        if line.startswith("| `GET ") or line.startswith("| `POST ")
    ]
    assert len(rows) == len(ALLOWED_REQUESTS)


def test_safety_model_mentions_thread_networks() -> None:
    text = (DOCS / "safety-model.md").read_text()
    assert "Thread networks" in text
    assert "unifi-account-permissions.md" in text


def test_polling_frequency_is_documented() -> None:
    assert "every health interval (default 5 minutes)" in PERMISSIONS


def test_automatic_sync_documents_the_standing_credential() -> None:
    text = (DOCS / "automatic-sync.md").read_text()
    assert "## Standing Site Admin credential" in text
    assert "backup" in text and "firewall rules" in text
    for name in ("unifi-account-permissions.md", "safety-model.md"):
        assert (
            "automatic-sync.md#standing-site-admin-credential"
            in (DOCS / name).read_text()
        )


def test_readme_links_automatic_sync() -> None:
    assert "docs/automatic-sync.md" in README
