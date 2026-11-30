"""Validate JSON and YAML files used by HA, HACS and CI."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import yaml

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / "unifi_matter_sync"


def main() -> int:
    """Load every JSON and YAML file that matters and report failures."""
    failures = 0
    json_files = [
        COMPONENT / "manifest.json",
        COMPONENT / "strings.json",
        COMPONENT / "icons.json",
        *sorted((COMPONENT / "translations").glob("*.json")),
        ROOT / "hacs.json",
    ]
    yaml_files = [
        COMPONENT / "services.yaml",
        *sorted((ROOT / ".github" / "workflows").glob("*.yml")),
        *sorted((ROOT / "dev").glob("*.yml")),
    ]
    for path in json_files:
        try:
            json.loads(path.read_text())
            print(f"json ok: {path.relative_to(ROOT)}")
        except ValueError as err:
            failures += 1
            print(f"json FAIL: {path.relative_to(ROOT)}: {err}")
    for path in yaml_files:
        try:
            yaml.safe_load(path.read_text())
            print(f"yaml ok: {path.relative_to(ROOT)}")
        except yaml.YAMLError as err:
            failures += 1
            print(f"yaml FAIL: {path.relative_to(ROOT)}: {err}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
