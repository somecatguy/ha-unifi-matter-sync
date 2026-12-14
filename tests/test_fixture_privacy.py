"""No real identifier from a console or a home ever lands in tests/fixtures.

Every key, every string value (and every number, for the pairing code check)
of every JSON fixture is scanned for MAC addresses (colon, dash, dotted and
bare), IPv4 and IPv6 addresses (ULA fd00::/8 included), runs of 12 or more hex
digits (digit only runs of 13 to 15, millisecond timestamps, excepted), UUIDs,
11 digit Matter manual pairing codes, MT: QR payloads, email addresses and
local host names (.local, .lan, .internal, .localdomain, home.arpa). A hit
fails the test unless the exact value is on the short allowlist below of
synthetic values that the existing hand written fixtures use. Host name keys
must hold an example or reserved name, and secret keys a placeholder. A
sanitized raw capture must use placeholders that match none of the patterns,
not grow this allowlist.
"""

from __future__ import annotations

from collections.abc import Iterator
import ipaddress
import json
from pathlib import Path
import re
from typing import Any

import pytest

FIXTURES = Path(__file__).parent / "fixtures"

MAC = re.compile(r"(?i)(?<![0-9a-f:-])[0-9a-f]{2}(?:[:-][0-9a-f]{2}){5}(?![0-9a-f:-])")
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
# Candidates for IPv6: hex groups with at least two colons; each is parsed.
IPV6_CANDIDATE = re.compile(r"(?i)[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}")
ULA = re.compile(r"(?i)(?<![0-9a-f])fd[0-9a-f]{2}:")
HEX_RUN = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{12,}(?![0-9a-f])")
MAC_DOTTED = re.compile(
    r"(?i)(?<![0-9a-f.])[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}(?![0-9a-f.])"
)
EMAIL = re.compile(r"(?i)[a-z0-9._%+]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+")
LOCAL_HOST = re.compile(
    r"(?i)(?<![a-z0-9.-])[a-z0-9-]+(?:\.[a-z0-9-]+)*"
    r"\.(?:local|lan|internal|localdomain|home\.arpa)(?![a-z0-9.-])"
)
UUID = re.compile(
    r"(?i)(?<![0-9a-f])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"(?![0-9a-f])"
)
MANUAL_CODE = re.compile(r"(?<!\d)(?:\d{11}|\d{4}-\d{3}-\d{4})(?!\d)")
QR_PAYLOAD = re.compile(r"MT:[0-9A-Z.\-]+")

# A host name key holds an example name or one under a reserved suffix
# (RFC 2606, RFC 6761); a secret key holds None or a placeholder.
HOSTNAME_KEYS = frozenset({"hostname", "host_name", "host", "fqdn", "dns_name"})
RESERVED_SUFFIXES = (
    ".invalid",
    ".example",
    ".test",
    ".localhost",
    "example.com",
    "example.net",
    "example.org",
)
SECRET_KEYS = frozenset(
    {
        "network_key",
        "pskc",
        "password",
        "passphrase",
        "x_passphrase",
        "token",
        "api_key",
        "setup_code",
    }
)
SECRET_PLACEHOLDER = re.compile(r"\*+0000")

# Synthetic values of the existing hand written fixtures. None of them comes
# from a real console: the MACs are locally administered 02:00:5e addresses,
# the IPv4 addresses are TEST-NET-1 (RFC 5737), the IPv6 addresses sit in the
# fd00:db8 placeholder prefix, the 16 hex values are that prefix written as an
# extended PAN ID or address, and the UUID is all zeros but its version bits.
ALLOWED: frozenset[str] = frozenset(
    {
        # MAC
        "02:00:5e:00:00:01",
        "02:00:5e:00:10:01",
        "02:00:5e:00:10:02",
        # IPv4
        "192.0.2.10",
        "192.0.2.50",
        # IPv6
        "fd00:db8::1:1",
        "fd00:db8::1:2",
        "fd00:db8::1:3",
        "fd00:db8::1:4",
        "fd00:db8::2:1",
        "fd00:db8::2:2",
        "fd00:db8::2:3",
        "fd00:db8::2:4",
        "fd00:db8::3:1",
        "fd00:db8::4:1",
        "fd00:db8::4:2",
        "fd00:db8::7:1",
        "fd00:db8::10:1",
        "fd00:db8:1::",
        # 16 or more hex digits
        "fd00db8000000001",
        "fd00db8000000002",
        "fd00db80000010aa",
        # UUID
        "00000000-0000-4000-8000-000000000001",
    }
)


def _values(data: Any, path: str = "$") -> Iterator[tuple[str, str]]:
    if isinstance(data, dict):
        for key, value in data.items():
            yield f"{path}.<key>", str(key)
            yield from _values(value, f"{path}.{key}")
    elif isinstance(data, list):
        for index, value in enumerate(data):
            yield from _values(value, f"{path}[{index}]")
    elif isinstance(data, str):
        yield path, data
    elif isinstance(data, int | float) and not isinstance(data, bool):
        yield path, str(data)


def _ipv6(text: str) -> Iterator[str]:
    for match in IPV6_CANDIDATE.finditer(text):
        candidate = match.group(0)
        try:
            ipaddress.IPv6Address(candidate)
        except ValueError:
            continue
        yield candidate


def _items(data: Any, path: str = "$") -> Iterator[tuple[str, str, Any]]:
    if isinstance(data, dict):
        for key, value in data.items():
            yield f"{path}.{key}", str(key), value
            yield from _items(value, f"{path}.{key}")
    elif isinstance(data, list):
        for index, value in enumerate(data):
            yield from _items(value, f"{path}[{index}]")


def key_findings(key: str, value: Any) -> list[str]:
    """Return the value when a host name or secret key holds a real looking one."""
    name = key.lower()
    if name in HOSTNAME_KEYS and isinstance(value, str):
        host = value.lower()
        if not host.startswith("example") and not host.endswith(RESERVED_SUFFIXES):
            return [value]
    if name in SECRET_KEYS and value is not None:
        text = str(value)
        if "FAKE" not in text and not SECRET_PLACEHOLDER.fullmatch(text):
            return [text]
    return []


def findings(text: str) -> list[str]:
    """Return every identifier like substring of one value."""
    hits: list[str] = []
    for pattern in (
        MAC,
        MAC_DOTTED,
        IPV4,
        UUID,
        MANUAL_CODE,
        QR_PAYLOAD,
        EMAIL,
        LOCAL_HOST,
    ):
        hits.extend(m.group(0) for m in pattern.finditer(text))
    uuid_spans = [m.span() for m in UUID.finditer(text)]
    for m in HEX_RUN.finditer(text):
        run = m.group(0)
        if any(a <= m.start() and m.end() <= b for a, b in uuid_spans):
            continue
        # Millisecond timestamps (13 to 15 digits) are not identifiers.
        if run.isdigit() and 13 <= len(run) <= 15:
            continue
        hits.append(run)
    hits.extend(_ipv6(text))
    if ULA.search(text) and not any(h.lower().startswith("fd") for h in hits):
        hits.append(text)
    return hits


def _fixture_files() -> list[Path]:
    return sorted(FIXTURES.glob("*.json"))


def test_there_are_fixtures_to_scan() -> None:
    assert _fixture_files()


@pytest.mark.parametrize("path", _fixture_files(), ids=lambda p: p.name)
def test_fixture_holds_no_real_identifier(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    leaks = [
        f"{where}: {hit}"
        for where, value in _values(data)
        for hit in findings(value)
        if hit not in ALLOWED
    ]
    assert leaks == []


@pytest.mark.parametrize("path", _fixture_files(), ids=lambda p: p.name)
def test_hostname_and_secret_keys_hold_placeholders(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    leaks = [
        f"{where}: {hit}"
        for where, key, value in _items(data)
        for hit in key_findings(key, value)
    ]
    assert leaks == []


def test_every_allowlisted_value_is_still_used() -> None:
    """The allowlist only shrinks: an unused entry is removed."""
    seen = {
        hit
        for path in _fixture_files()
        for _, value in _values(json.loads(path.read_text(encoding="utf-8")))
        for hit in findings(value)
    }
    assert sorted(ALLOWED - seen) == []


@pytest.mark.parametrize(
    "value",
    [
        "aa:bb:cc:dd:ee:ff",
        "AA-BB-CC-DD-EE-FF",
        "198.51.100.7",
        "2001:db8:85a3::8a2e:370:7334",
        "fd12:3456:789a:1::1",
        "fdab:cdef::",
        "0123456789abcdef",
        "deadbeefdeadbeefdeadbeefdeadbeef",
        "123e4567-e89b-42d3-a456-426614174000",
        "12345678901",
        "1234-567-8901",
        "MT:Y.K9042C00KA0648G00",
        "aabbccddeeff",
        "AABBCCDDEEFF",
        "AABBCCDDEEFF00",
        "serial 0123456789ab",
        "001122334455",
        "1234567890123456",
        "aabb.ccdd.eeff",
        "owner@mail.example.se",
        "kitchen-tbr.local",
        "router.home.arpa",
    ],
)
def test_patterns_catch_identifiers(value: str) -> None:
    assert findings(value)


def test_dict_keys_are_scanned() -> None:
    data = {"aa:bb:cc:dd:ee:ff": 1}
    assert [hit for _, value in _values(data) for hit in findings(value)] == [
        "aa:bb:cc:dd:ee:ff"
    ]


def test_zero_uuid_yields_only_the_uuid() -> None:
    zero = "00000000-0000-4000-8000-000000000001"
    assert findings(zero) == [zero]


@pytest.mark.parametrize(
    ("key", "value", "leaks"),
    [
        ("hostname", "example-tbr-one", False),
        ("hostname", "unifi.example.invalid", False),
        ("host", "tbr.example.com", False),
        ("hostname", None, False),
        ("hostname", "unifi.ui.com", True),
        ("dns_name", "kitchen-tbr", True),
        ("network_key", None, False),
        ("network_key", "FAKE-NETWORK-KEY-NOT-REAL", False),
        ("setup_code", "*******0000", False),
        ("network_key", "0011aabb", True),
        ("password", "hunter2", True),
        ("name", "unifi.ui.com", False),
    ],
)
def test_hostname_and_secret_key_checks(key: str, value: Any, leaks: bool) -> None:
    assert bool(key_findings(key, value)) is leaks


@pytest.mark.parametrize(
    "value",
    [
        "11.0.104",
        "*******0000",
        "1700000200000",
        "1000201",
        "Example Border Router",
        "COMMISSIONING_REJECTED",
        "12:30",
        "nodes.json",
        "ot-br-posix.v1",
        "Eve Motion 2.Gen",
        "0xface",
        "deadbeef",
        "1767225600",
        "unifi.example.invalid",
        "tbr.example.com",
        "example-tbr-one",
        "FAKE-NETWORK-KEY-NOT-REAL",
    ],
)
def test_patterns_leave_placeholders_alone(value: str) -> None:
    assert findings(value) == []
