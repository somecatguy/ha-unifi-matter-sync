"""The shipped automation blueprints must match the integration (issue 10)."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote

import pytest
import yaml

from custom_components.unifi_matter_sync.const import (
    DOMAIN,
    EVENT_CHANGED,
    EVENT_REASON_ADD,
    EVENT_REASON_MISSING_CHANGED,
    ISSUE_AUTO_SYNC_PAUSED,
)
from tests.test_repo_hygiene import private_addresses

ROOT = Path(__file__).parents[1]
BLUEPRINT_DIR = ROOT / "blueprints" / "automation" / DOMAIN
COMPONENT = ROOT / "custom_components" / DOMAIN
DOC = ROOT / "docs" / "automations.md"
FILES = sorted(BLUEPRINT_DIR.glob("*.yaml"))
EXPECTED = {
    "missing_device.yaml",
    "thread_disconnected.yaml",
    "thread_signal_low.yaml",
    "auto_sync_paused.yaml",
}
RAW_BASE = (
    "https://raw.githubusercontent.com/somecatguy/ha-unifi-matter-sync/main/"
    "blueprints/automation/unifi_matter_sync/"
)
IMPORT_BASE = "https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url="
# Entity platforms the integration provides.
PLATFORMS = {"sensor", "binary_sensor"}
# Services that blueprints may call besides the integration's own and notify.
EXTERNAL_ACTIONS = {"persistent_notification.create"}
DASHES = (chr(0x2014), chr(0x2013))


class InputTag:
    """Placeholder for a !input reference."""

    def __init__(self, name: str) -> None:
        """Remember the input name."""
        self.name = name


class _Loader(yaml.SafeLoader):
    """Safe loader that tolerates the blueprint !input tag."""


_Loader.add_constructor(
    "!input", lambda loader, node: InputTag(str(loader.construct_scalar(node)))
)


def load(path: Path) -> dict[str, Any]:
    """Parse a blueprint file."""
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)
    assert isinstance(data, dict)
    return data


def walk(node: Any):
    """Yield every node of a parsed document."""
    yield node
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk(key)
            yield from walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


def strings(node: Any) -> list[str]:
    """Return every string value and key in a parsed document."""
    return [n for n in walk(node) if isinstance(n, str)]


def input_refs(node: Any) -> set[str]:
    """Return the names of all !input references."""
    return {n.name for n in walk(node) if isinstance(n, InputTag)}


def declared_inputs(data: dict[str, Any]) -> dict[str, Any]:
    """Return the inputs declared in the blueprint header."""
    return dict(data["blueprint"]["input"])


def integration_text() -> str:
    """All integration source, for checking names the blueprints rely on."""
    return "\n".join(
        p.read_text(encoding="utf-8") for p in sorted(COMPONENT.glob("*.py"))
    )


def ids() -> list[str]:
    """Test ids."""
    return [p.name for p in FILES]


def test_the_four_blueprints_exist() -> None:
    assert {p.name for p in FILES} == EXPECTED


def test_blueprints_live_in_the_standard_folder() -> None:
    assert BLUEPRINT_DIR.relative_to(ROOT).parts == (
        "blueprints",
        "automation",
        "unifi_matter_sync",
    )


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_header(path: Path) -> None:
    header = load(path)["blueprint"]
    for key in ("name", "description", "domain", "source_url", "input"):
        assert header.get(key), f"{path.name}: missing {key}"
    assert header["domain"] == "automation"
    assert header["source_url"] == RAW_BASE + path.name
    hacs = json.loads((ROOT / "hacs.json").read_text())
    assert header["homeassistant"]["min_version"] == hacs["homeassistant"]
    assert "unifi_matter_sync" in header["name"].lower().replace(" ", "_")


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_has_triggers_and_actions(path: Path) -> None:
    data = load(path)
    assert data["triggers"], path.name
    assert data["actions"], path.name
    assert data["mode"] in {"single", "queued", "restart", "parallel"}


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_every_input_reference_is_declared_and_used(path: Path) -> None:
    data = load(path)
    declared = set(declared_inputs(data))
    used = input_refs({k: v for k, v in data.items() if k != "blueprint"})
    assert used <= declared, f"undeclared: {used - declared}"
    assert declared <= used, f"unused: {declared - used}"


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_inputs_have_selectors_and_defaults(path: Path) -> None:
    for name, spec in declared_inputs(load(path)).items():
        assert spec.get("name"), f"{path.name}: {name} has no name"
        assert "selector" in spec, f"{path.name}: {name} has no selector"
        selector = spec["selector"]
        assert isinstance(selector, dict) and len(selector) == 1
        # Entity pickers have no sensible default; everything else has one.
        if "entity" not in selector or "default" in spec:
            assert "default" in spec, f"{path.name}: {name} has no default"


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_no_hard_coded_entity_ids(path: Path) -> None:
    data = load(path)
    body = {k: v for k, v in data.items() if k != "blueprint"}
    entity_id = re.compile(r"\b(sensor|binary_sensor|switch|light|device_tracker)\.\w+")
    for text in strings(body):
        assert not entity_id.search(text), f"{path.name}: {text}"
    for node in walk(body):
        if isinstance(node, dict):
            assert "device_id" not in node
            ent = node.get("entity_id")
            assert ent is None or isinstance(ent, InputTag), path.name


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_entity_selectors_target_this_integration(path: Path) -> None:
    for name, spec in declared_inputs(load(path)).items():
        entity = spec["selector"].get("entity")
        if entity is None:
            continue
        filters = entity["filter"]
        assert filters, f"{path.name}: {name}"
        for flt in filters:
            assert flt["integration"] == DOMAIN
            assert flt["domain"] in PLATFORMS


def test_selector_device_classes_exist_in_the_integration() -> None:
    sensor = (COMPONENT / "sensor.py").read_text()
    health_sensor = (COMPONENT / "health_sensor.py").read_text()
    binary = (COMPONENT / "binary_sensor.py").read_text()
    sources = {
        ("sensor", "timestamp"): sensor,
        ("sensor", "signal_strength"): health_sensor,
        ("binary_sensor", "connectivity"): binary,
    }
    for path in FILES:
        for spec in declared_inputs(load(path)).values():
            entity = spec["selector"].get("entity")
            for flt in (entity or {}).get("filter", []):
                device_class = flt.get("device_class")
                if device_class:
                    source = sources[(flt["domain"], device_class)]
                    assert f"DeviceClass.{device_class.upper()}" in source


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_events_exist_in_the_integration(path: Path) -> None:
    data = load(path)
    text = integration_text()
    for trig in data["triggers"]:
        if trig["trigger"] != "event":
            continue
        assert trig["event_type"] == EVENT_CHANGED
        reason = trig["event_data"]["reason"]
        assert reason in {EVENT_REASON_MISSING_CHANGED, EVENT_REASON_ADD}
    # Fields read from the event payload must be built in events.py.
    for string in strings(data["actions"] + data.get("conditions", [])):
        for field in re.findall(r"trigger\.event\.data\.(\w+)", string):
            assert f'"{field}"' in text, f"{path.name}: event field {field}"


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_attributes_exist_in_the_integration(path: Path) -> None:
    data = load(path)
    sensor = (COMPONENT / "sensor.py").read_text()
    for trig in data["triggers"]:
        if trig.get("attribute"):
            assert f'"{trig["attribute"]}"' in sensor
    for string in strings(data["actions"]):
        for attr in re.findall(r"state_attr\([^,]+,\s*'(\w+)'\)", string):
            assert attr == "friendly_name" or f'"{attr}"' in sensor


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_actions_and_services_exist(path: Path) -> None:
    data = load(path)
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    static: list[str] = []
    templated: list[str] = []
    for node in walk(data["actions"]):
        if isinstance(node, dict) and "action" in node:
            (templated if "{{" in str(node["action"]) else static).append(
                str(node["action"])
            )
    for action in static:
        domain, _, service = action.partition(".")
        if domain == DOMAIN:
            assert service in services, action
        else:
            assert action in EXTERNAL_ACTIONS, action
    # The only templated action is the notify service chosen by the user, and
    # the blueprint must refuse anything that is not a notify service.
    for action in templated:
        assert "notify_service" in action
    if templated:
        text = path.read_text()
        assert "startswith('notify.')" in text
        spec = declared_inputs(data)["notify_service"]
        assert spec["default"].startswith("notify.")
        assert "text" in spec["selector"]


@pytest.mark.parametrize("path", FILES, ids=ids())
def test_file_hygiene(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not any(ch in text for ch in DASHES)
    assert private_addresses(text) == []
    assert not re.search(r"(?<![\w.])[0-9a-f]{2}(:[0-9a-f]{2}){5}(?![\w:])", text, re.I)
    assert "\t" not in text
    # No angle brackets anywhere: they break the markdown rendering of the
    # description and are never needed (numeric comparisons use numeric_state).
    for value in strings(load(path)):
        assert "<" not in value and ">" not in value, value


def test_pause_issue_id_matches_the_description() -> None:
    text = (BLUEPRINT_DIR / "auto_sync_paused.yaml").read_text()
    assert ISSUE_AUTO_SYNC_PAUSED == "auto_sync_paused"
    assert "Automatic adds paused" in text
    strings_json = json.loads((COMPONENT / "strings.json").read_text())
    title = strings_json["issues"][ISSUE_AUTO_SYNC_PAUSED]["title"]
    # Issue 16: the title names the entry.
    assert title == "Automatic adds paused ({entry})"


def test_hacs_and_hassfest_are_unaffected() -> None:
    assert json.loads((ROOT / "hacs.json").read_text()) == {
        "name": "UniFi Matter Sync",
        "homeassistant": "2026.10.0",
    }
    # Hassfest only validates custom_components; blueprints sit beside it.
    assert not (COMPONENT / "blueprints").exists()


def test_docs_have_an_import_link_for_every_blueprint() -> None:
    doc = DOC.read_text(encoding="utf-8")
    for path in FILES:
        url = IMPORT_BASE + quote(RAW_BASE + path.name, safe="")
        assert url in doc, path.name


def test_docs_examples_are_valid_yaml_and_use_real_names() -> None:
    doc = DOC.read_text(encoding="utf-8")
    blocks = re.findall(r"```yaml\n(.*?)```", doc, re.S)
    assert len(blocks) == 4
    for block in blocks:
        parsed = yaml.safe_load(block)
        assert parsed["alias"]
        assert parsed["triggers"] and parsed["actions"]
    joined = "\n".join(blocks)
    assert EVENT_CHANGED in joined
    assert "adds_paused" in joined
    assert "pause_reason" in joined
    assert not any(ch in doc for ch in DASHES)
    assert private_addresses(doc) == []


def test_events_doc_links_the_automations_doc() -> None:
    text = (ROOT / "docs" / "events-and-notifications.md").read_text()
    assert "(automations.md)" in text
