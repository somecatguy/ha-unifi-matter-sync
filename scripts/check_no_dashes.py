"""Fail if any text file in the repo contains U+2014 or U+2013."""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).parents[1]
SKIP = {".git", ".venv", ".mypy_cache", ".ruff_cache", ".pytest_cache", "__pycache__"}
BAD = (chr(0x2014), chr(0x2013))


def main() -> int:
    """Scan the repository and report offending files."""
    hits: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or SKIP & set(path.relative_to(ROOT).parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if any(ch in line for ch in BAD):
                hits.append(f"{path.relative_to(ROOT)}:{lineno}")
    for hit in hits:
        print(f"dash character found: {hit}")
    print(f"dash scan: {len(hits)} hit(s)")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
