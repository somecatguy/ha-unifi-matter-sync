"""The Swedish translation must mirror strings.json exactly."""

from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

COMPONENT = Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync"
STRINGS = COMPONENT / "strings.json"
SV = COMPONENT / "translations" / "sv.json"

PLACEHOLDER = re.compile(r"\{[^{}]*\}")
HTML_LIKE = re.compile(r"<[A-Za-z/!][^>]*>")
ANGLE = re.compile(r"[<>]")
DASHES = (chr(0x2014), chr(0x2013))

# English strings that are legitimately identical in Swedish: the word "Port"
# is the same in both languages, and the integration and service names are
# product names. Anything else left in English is an untranslated sentence.
SAME_AS_ENGLISH = {
    "Port",
    "Site",
    "UniFi Matter Sync",
    "UniFi Matter Sync {entry}",
}


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _flatten(node: object, prefix: str = "") -> dict[str, str]:
    if isinstance(node, dict):
        out: dict[str, str] = {}
        for key, value in node.items():
            out.update(_flatten(value, f"{prefix}/{key}"))
        return out
    assert isinstance(node, str), f"{prefix} is not a string"
    return {prefix: node}


EN = _flatten(_load(STRINGS))
SWEDISH = _flatten(_load(SV))


def test_key_set_equals_strings_json() -> None:
    missing = sorted(set(EN) - set(SWEDISH))
    extra = sorted(set(SWEDISH) - set(EN))
    assert not missing, f"missing in sv.json: {missing}"
    assert not extra, f"not in strings.json: {extra}"


def test_nested_structure_is_identical() -> None:
    def shape(node: object) -> object:
        if isinstance(node, dict):
            return {k: shape(v) for k, v in node.items()}
        return None

    assert shape(_load(SV)) == shape(_load(STRINGS))


@pytest.mark.parametrize("key", sorted(EN))
def test_placeholders_match(key: str) -> None:
    assert sorted(PLACEHOLDER.findall(SWEDISH[key])) == sorted(
        PLACEHOLDER.findall(EN[key])
    ), key


@pytest.mark.parametrize("key", sorted(EN))
def test_no_angle_brackets_or_html(key: str) -> None:
    assert not ANGLE.search(SWEDISH[key]), key
    assert not HTML_LIKE.search(SWEDISH[key]), key


@pytest.mark.parametrize("key", sorted(EN))
def test_no_dashes(key: str) -> None:
    assert not any(ch in SWEDISH[key] for ch in DASHES), key


@pytest.mark.parametrize("key", sorted(EN))
def test_not_left_in_english(key: str) -> None:
    if EN[key] in SAME_AS_ENGLISH:
        return
    assert SWEDISH[key] != EN[key], f"{key} is identical to English"


@pytest.mark.parametrize("key", sorted(EN))
def test_non_empty(key: str) -> None:
    assert SWEDISH[key].strip(), key


def test_sv_is_valid_utf8_json_with_swedish_letters() -> None:
    text = SV.read_text(encoding="utf-8")
    assert all(ch in text for ch in "åäö")
    assert not any(ch in text for ch in DASHES)
