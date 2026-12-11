"""No real identifier from a console or a home ever lands in tests/fixtures.

Every string value (and every number, for the pairing code check) of every
JSON fixture is scanned for MAC addresses, IPv4 and IPv6 addresses (ULA
fd00::/8 included), runs of 16 or more hex digits, UUIDs, 11 digit Matter
manual pairing codes and MT: QR payloads. A hit fails the test unless the
exact value is on the short allowlist below of synthetic values that the
existing hand written fixtures use. A sanitized raw capture must use
placeholders that match none of the patterns, not grow this allowlist.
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
HEX_RUN = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{16,}(?![0-9a-f])")
UUID = re.compile(
    r"(?i)(?<![0-9a-f])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"(?![0-9a-f])"
)
MANUAL_CODE = re.compile(r"(?<!\d)(?:\d{11}|\d{4}-\d{3}-\d{4})(?!\d)")
QR_PAYLOAD = re.compile(r"MT:[0-9A-Z.\-]+")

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


def findings(text: str) -> list[str]:
    """Return every identifier like substring of one value."""
    hits: list[str] = []
    for pattern in (MAC, IPV4, HEX_RUN, UUID, MANUAL_CODE, QR_PAYLOAD):
        hits.extend(m.group(0) for m in pattern.finditer(text))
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
    ],
)
def test_patterns_catch_identifiers(value: str) -> None:
    assert findings(value)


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
    ],
)
def test_patterns_leave_placeholders_alone(value: str) -> None:
    assert findings(value) == []
