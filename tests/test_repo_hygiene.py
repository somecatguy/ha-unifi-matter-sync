"""Repository hygiene: fixture secret scan, JSON/YAML validity, dash scan."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
import re

import pytest
import yaml

ROOT = Path(__file__).parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
COMPONENT = ROOT / "custom_components" / "unifi_matter_sync"
SKIP_DIRS = {
    ".venv",
    ".git",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "__pycache__",
}

HTML_LIKE = re.compile(r"<[A-Za-z/!][^>]*>")


def _string_values(node: object) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [s for value in node.values() for s in _string_values(value)]
    if isinstance(node, list):
        return [s for value in node for s in _string_values(value)]
    return []


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json"])
def test_translation_strings_have_no_html_like_text(name: str) -> None:
    # hassfest rejects strings containing HTML, including a bare <PLACEHOLDER>.
    data = json.loads((COMPONENT / name).read_text())
    bad = [s[:80] for s in _string_values(data) if HTML_LIKE.search(s)]
    assert bad == []


MAC = re.compile(r"\b([0-9A-Fa-f]{2})(?::[0-9A-Fa-f]{2}){5}\b")
IPV4 = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
FORBIDDEN_PATTERNS = {
    "matter qr payload": re.compile(r"MT:[0-9A-Z.\-]{10,}"),
    "jwt": re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"),
    "11 digit run": re.compile(r"(?<!\d)\d{11}(?!\d)"),
}


# Private (RFC 1918) addresses are never allowed in tracked files, because a real
# home network prefix would identify its owner. The check is generic so this file
# names no network. Only these obviously synthetic addresses are tolerated, none
# of which is currently used; add one here only with a justification: it must be
# an unmistakable placeholder (all zero host bits or a documentation style value),
# never an address copied from a real network.
SYNTHETIC_PRIVATE_ALLOWLIST: frozenset[str] = frozenset()

PRIVATE_NETWORKS = (
    ipaddress.ip_network((".".join(["10", "0", "0", "0"]), 8)),
    ipaddress.ip_network((".".join(["172", "16", "0", "0"]), 12)),
    ipaddress.ip_network((".".join(["192", "168", "0", "0"]), 16)),
)
IPV4_ANY = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d])")


def private_addresses(text: str) -> list[str]:
    """Return RFC 1918 IPv4 addresses in text that are not allowlisted."""
    found = []
    for match in IPV4_ANY.finditer(text):
        if any(int(g) > 255 for g in match.groups()):
            continue
        addr = ".".join(match.groups())
        ip = ipaddress.ip_address(addr)
        if any(ip in net for net in PRIVATE_NETWORKS) and (
            addr not in SYNTHETIC_PRIVATE_ALLOWLIST
        ):
            found.append(addr)
    return found


def _files(base: Path) -> list[Path]:
    return [
        p
        for p in base.rglob("*")
        if p.is_file() and not (SKIP_DIRS & set(p.relative_to(ROOT).parts))
    ]


@pytest.mark.parametrize("path", sorted(FIXTURES.rglob("*")), ids=lambda p: p.name)
def test_fixture_secret_scan(path: Path) -> None:
    text = path.read_text()
    for label, pattern in FORBIDDEN_PATTERNS.items():
        assert not pattern.search(text), f"{label} in {path.name}"
    for match in MAC.finditer(text):
        first_octet = int(match.group(1), 16)
        assert first_octet & 0x02, f"non locally administered MAC in {path.name}"
    for match in IPV4.finditer(text):
        octets = [int(x) for x in match.groups()]
        assert octets[:3] in ([192, 0, 2], [198, 51, 100], [203, 0, 113]), (
            f"non RFC 5737 IPv4 in {path.name}"
        )


def test_private_address_detector() -> None:
    # Built from pieces so this file itself holds no private address literal.
    a = ".".join(["10", "1", "2", "3"])
    b = ".".join(["172", "16", "0", "9"])
    c = ".".join(["172", "31", "255", "1"])
    d = ".".join(["192", "168", "0", "1"])
    assert private_addresses(f"x {a} y {b},{c} ({d})") == [a, b, c, d]
    for ok in ("172.15.0.1", "172.32.0.1", "192.0.2.1", "8.8.8.8", "1.10.1.1.1"):
        assert private_addresses(ok) == []
    assert private_addresses("version 10.300.1.1") == []


def test_no_private_addresses_in_tracked_files() -> None:
    bad = {}
    for path in _files(ROOT):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        hits = private_addresses(text)
        if hits:
            bad[str(path.relative_to(ROOT))] = len(hits)
    assert bad == {}


def test_no_em_or_en_dashes_in_repo() -> None:
    bad = []
    for path in _files(ROOT):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if chr(0x2014) in text or chr(0x2013) in text:
            bad.append(str(path.relative_to(ROOT)))
    assert bad == []


@pytest.mark.parametrize(
    "path",
    [
        COMPONENT / "manifest.json",
        COMPONENT / "strings.json",
        COMPONENT / "icons.json",
        COMPONENT / "translations" / "en.json",
        ROOT / "hacs.json",
    ],
    ids=lambda p: p.name,
)
def test_json_valid(path: Path) -> None:
    json.loads(path.read_text())


def test_yaml_valid() -> None:
    paths = [
        COMPONENT / "services.yaml",
        *(ROOT / ".github" / "workflows").glob("*.yml"),
    ]
    assert len(paths) >= 4
    for path in paths:
        assert yaml.safe_load(path.read_text()) is not None, path


def test_strings_match_translations() -> None:
    assert json.loads((COMPONENT / "strings.json").read_text()) == json.loads(
        (COMPONENT / "translations" / "en.json").read_text()
    )


def test_manifest_and_hacs() -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    assert manifest["domain"] == "unifi_matter_sync"
    assert manifest["dependencies"] == ["matter"]
    assert manifest["requirements"] == []
    assert manifest["version"] == "1.4.0"
    hacs = json.loads((ROOT / "hacs.json").read_text())
    assert hacs == {"name": "UniFi Matter Sync", "homeassistant": "2026.10.0"}


# The hacs.json keys documented on https://hacs.xyz/docs/publish/start (read
# 2026-11-30). render_readme is not listed any more; HACS renders the README.
HACS_KEYS = frozenset(
    {
        "name",
        "content_in_root",
        "zip_release",
        "filename",
        "hide_default_branch",
        "country",
        "homeassistant",
        "hacs",
        "persistent_directory",
    }
)


def test_hacs_json_uses_documented_keys_only() -> None:
    hacs = json.loads((ROOT / "hacs.json").read_text())
    assert "name" in hacs
    assert set(hacs) <= HACS_KEYS


def test_services_yaml_matches_strings() -> None:
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    strings = json.loads((COMPONENT / "strings.json").read_text())["services"]
    assert set(services) == set(strings)
    for name, spec in services.items():
        assert set(spec["fields"]) == set(strings[name]["fields"])


def test_workflows_least_privilege() -> None:
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        data = yaml.safe_load(path.read_text())
        assert data["permissions"] == {"contents": "read"}, path


def test_single_integration_and_hacs_layout() -> None:
    integrations = [
        p
        for p in (ROOT / "custom_components").iterdir()
        if p.is_dir() and p.name != "__pycache__"
    ]
    assert [p.name for p in integrations] == ["unifi_matter_sync"]
    for name in ("README.md", "LICENSE", "hacs.json"):
        assert (ROOT / name).is_file(), name
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    for key in (
        "domain",
        "name",
        "version",
        "documentation",
        "issue_tracker",
        "codeowners",
        "dependencies",
        "requirements",
        "config_flow",
    ):
        assert key in manifest, key


@pytest.mark.parametrize(
    ("name", "size"),
    [("icon.png", 256), ("icon@2x.png", 512), ("logo.png", 256), ("logo@2x.png", 512)],
)
def test_brand_images(name: str, size: int) -> None:
    from PIL import Image

    with Image.open(COMPONENT / "brand" / name) as img:
        assert img.format == "PNG"
        assert img.size == (size, size)
