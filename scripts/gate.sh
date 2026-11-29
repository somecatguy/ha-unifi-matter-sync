#!/usr/bin/env bash
# Local quality gate. Run from the repo root after `uv venv --python 3.14`
# and `uv pip install -r requirements_test.txt`.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin
echo "== ruff check";        $PY/ruff check .
echo "== ruff format";       $PY/ruff format --check .
echo "== mypy";              $PY/mypy custom_components/unifi_matter_sync
echo "== json/yaml";         $PY/python scripts/check_files.py
echo "== dash scan";         $PY/python scripts/check_no_dashes.py
echo "== pytest";            $PY/pytest --cov --cov-report=term-missing -q
