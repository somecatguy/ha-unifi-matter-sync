"""Check that relative links in the README and docs resolve."""

from __future__ import annotations

from pathlib import Path
import re

import pytest

ROOT = Path(__file__).parents[1]
README = ROOT / "README.md"
DOC_FILES = [README, *sorted((ROOT / "docs").glob("*.md"))]
MAX_README_LINES = 140

# [text](target); skips images' leading "!" naturally since the target is checked.
LINK_RE = re.compile(r"(?<!\\)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def _strip_code(text: str) -> str:
    """Remove fenced code blocks so example text is not parsed as links."""
    out: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            out.append(line)
    return "\n".join(out)


def _slug(heading: str) -> str:
    """GitHub style anchor for a heading."""
    text = re.sub(r"`", "", heading.strip().lower())
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    """All heading anchors of a markdown file, with GitHub duplicate suffixes."""
    seen: dict[str, int] = {}
    anchors: set[str] = set()
    for line in _strip_code(path.read_text(encoding="utf-8")).splitlines():
        match = HEADING_RE.match(line)
        if not match:
            continue
        slug = _slug(match.group(2))
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def _links(path: Path) -> list[str]:
    text = _strip_code(path.read_text(encoding="utf-8"))
    text = re.sub(r"`[^`\n]*`", "", text)
    return LINK_RE.findall(text)


def _relative_links() -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    for path in DOC_FILES:
        for target in _links(path):
            if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
                continue  # http, https, mailto
            found.append((path, target))
    return found


RELATIVE_LINKS = _relative_links()


def test_links_were_found() -> None:
    """Guard against the parser silently finding nothing."""
    assert len(RELATIVE_LINKS) >= 20
    assert README.exists()
    assert len(DOC_FILES) > 10


@pytest.mark.parametrize(
    ("source", "target"),
    RELATIVE_LINKS,
    ids=[f"{p.relative_to(ROOT)}->{t}" for p, t in RELATIVE_LINKS],
)
def test_relative_link_resolves(source: Path, target: str) -> None:
    """Every relative link points to an existing file and, when given, heading."""
    file_part, _, anchor = target.partition("#")
    dest = source if not file_part else (source.parent / file_part).resolve()
    assert dest.exists(), f"{source.relative_to(ROOT)}: missing file {target}"
    if anchor and dest.is_file() and dest.suffix == ".md":
        assert anchor in _anchors(dest), (
            f"{source.relative_to(ROOT)}: no heading for anchor {target}"
        )


def test_readme_is_short() -> None:
    """The README stays a quick start; details belong in docs/."""
    lines = README.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= MAX_README_LINES
