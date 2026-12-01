"""#45: module structure (common modules, no late imports, typed runtime)."""

from __future__ import annotations

import inspect
from pathlib import Path

from custom_components.unifi_matter_sync.config_flow import UnifiMatterSyncOptionsFlow

COMPONENT = Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync"


def test_no_late_imports_in_the_integration() -> None:
    # The circular import between coordinator, autosync and health is gone
    # (issues.py). Only the optional chip import may stay late.
    late = [
        f"{p.name}: {line.strip()}"
        for p in sorted(COMPONENT.rglob("*.py"))
        for line in p.read_text().splitlines()
        if "PLC0415" in line and "chip" not in line
    ]
    assert late == []


def test_shared_entity_helper_lives_in_entity_module() -> None:
    # Platforms import shared helpers from entity.py, never from a platform.
    for name in ("sensor.py", "binary_sensor.py", "button.py"):
        text = (COMPONENT / name).read_text()
        assert "from .button import" not in text, name
        assert "from .sensor import" not in text, name
    assert "def service_device_info" in (COMPONENT / "entity.py").read_text()


def test_certificate_issue_has_one_home() -> None:
    for path in sorted(COMPONENT.glob("*.py")):
        if path.name == "issues.py":
            continue
        assert "def async_create_certificate_issue" not in path.read_text()


def test_active_client_ids_is_typed_with_runtime_data() -> None:
    hints = inspect.get_annotations(
        UnifiMatterSyncOptionsFlow._async_active_client_ids, eval_str=True
    )
    assert hints["runtime"].__name__ == "UnifiMatterSyncData"


def test_service_device_name_is_translated() -> None:
    # #41: the service device name comes from the translations.
    import json
    from types import SimpleNamespace

    from custom_components.unifi_matter_sync.entity import service_device_info

    # Issue 16: the helper reads the entry data (an entry with a label is
    # named after it); an entry without one keeps the original name.
    entry = SimpleNamespace(entry_id="e1", data={}, title="UniFi Matter Sync")
    info = service_device_info(entry)  # type: ignore[arg-type]
    assert "name" not in info
    assert info["translation_key"] == "service"
    strings = json.loads((COMPONENT / "strings.json").read_text())
    assert strings["device"]["service"]["name"] == "UniFi Matter Sync"
