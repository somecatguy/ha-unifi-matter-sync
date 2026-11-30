"""Check that the docs and the form strings describe the same fields."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / "unifi_matter_sync"
STRINGS = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
EN = json.loads((COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"))
CONFIGURATION = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
SETTINGS = STRINGS["options"]["step"]["settings"]["data"]
USER = STRINGS["config"]["step"]["user"]


def _plain(text: str) -> str:
    return " ".join(text.replace('"', "").casefold().split())


def test_strings_and_english_translation_are_equal() -> None:
    assert STRINGS == EN


@pytest.mark.parametrize(("key", "label"), sorted(SETTINGS.items()))
def test_every_settings_field_is_in_the_configuration_docs(
    key: str, label: str
) -> None:
    """Each field of the Settings step appears by its label in the docs."""
    assert _plain(label) in _plain(CONFIGURATION), key


@pytest.mark.parametrize("key", sorted(USER["data"]))
def test_every_user_step_field_has_a_description(key: str) -> None:
    assert USER["data_description"].get(key), key


def test_no_angle_brackets_in_form_strings() -> None:
    for text in (
        (COMPONENT / "strings.json").read_text(encoding="utf-8"),
        (COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"),
    ):
        assert "<" not in text
        assert ">" not in text
