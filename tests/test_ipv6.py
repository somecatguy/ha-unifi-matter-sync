"""IPv6 normalization and the tolerant NetworkInterfaces parser.

All addresses are synthetic: documentation and ULA style prefixes with made
up interface identifiers.
"""

from __future__ import annotations

import base64
import ipaddress
from typing import Any

import pytest

from custom_components.unifi_matter_sync import ipv6
from custom_components.unifi_matter_sync.matter_source import (
    parse_network_interfaces,
)

MLEID = "fd00:db8:a:1:1111:2222:3333:4444"
OMR = "fd00:db8:b:2:5555:6666:7777:8888"
RLOC = "fd00:db8:a:1:0:ff:fe00:1c00"
ALOC = "fd00:db8:a:1:0:ff:fe00:fc00"
LINK_LOCAL = "fe80::1111:2222:3333:4444"
GLOBAL_DOC = "2001:db8:c:3:9999:aaaa:bbbb:cccc"


def packed(text: str) -> bytes:
    return ipaddress.IPv6Address(text).packed


def iface(addresses: list[Any], kind: Any = 4, key: Any = 6, type_key: Any = 7) -> dict:
    entry: dict[Any, Any] = {key: addresses}
    if kind is not None:
        entry[type_key] = kind
    return entry


# ---------------------------------------------------------------- ipv6 module


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (MLEID, MLEID),
        ("FD00:0DB8:000A:0001:1111:2222:3333:4444", MLEID),
        (GLOBAL_DOC, GLOBAL_DOC),
        (f"{OMR}/64", OMR),
        (RLOC, None),
        (ALOC, None),
        (LINK_LOCAL, None),
        ("fe80::1%eth0", None),
        ("ff02::1", None),
        ("::1", None),
        ("::", None),
        ("::ffff:192.0.2.1", None),
        ("not an address", None),
        ("192.0.2.1", None),
        (None, None),
        (42, None),
    ],
)
def test_stable_from_text(text: object, expected: str | None) -> None:
    assert ipv6.stable_from_text(text) == expected


def test_rloc_rule_is_bytes_8_to_13() -> None:
    # Same IID tail but byte 11 differs: not an RLOC, kept.
    assert ipv6.stable_from_text("fd00:db8:a:1:0:fe:fe00:1c00") is not None
    assert ipv6.is_rloc(ipaddress.IPv6Address(RLOC))
    assert ipv6.stable_from_packed(b"\x00" * 15) is None


def test_stable_set_and_unique() -> None:
    assert ipv6.stable_set([MLEID, MLEID.upper(), RLOC, LINK_LOCAL, 7]) == {MLEID}
    assert ipv6.unique([OMR, MLEID, OMR]) == tuple(sorted({OMR, MLEID}))


# ---------------------------------------------------------------- the parser


@pytest.mark.parametrize(
    "encode",
    [
        pytest.param(lambda t: packed(t).hex(), id="hex"),
        pytest.param(lambda t: packed(t).hex().upper(), id="hex_upper"),
        pytest.param(lambda t: base64.b64encode(packed(t)).decode(), id="base64"),
        pytest.param(lambda t: "hex:" + packed(t).hex(), id="hex_prefix"),
        pytest.param(lambda t: "HEX:" + packed(t).hex(), id="hex_prefix_upper"),
        pytest.param(
            lambda t: "b64:" + base64.b64encode(packed(t)).decode(), id="b64_prefix"
        ),
        pytest.param(
            lambda t: "base64:" + base64.b64encode(packed(t)).decode(),
            id="base64_prefix",
        ),
        pytest.param(lambda t: list(packed(t)), id="list_of_ints"),
        pytest.param(lambda t: tuple(packed(t)), id="tuple_of_ints"),
        pytest.param(packed, id="bytes"),
        pytest.param(lambda t: bytearray(packed(t)), id="bytearray"),
        pytest.param(lambda t: t, id="text"),
    ],
)
def test_each_octet_encoding(encode: Any) -> None:
    value = [iface([encode(MLEID), encode(RLOC), encode(LINK_LOCAL), encode(OMR)])]
    assert parse_network_interfaces(value, thread_confirmed=False) == tuple(
        sorted({MLEID, OMR})
    )


@pytest.mark.parametrize(
    ("key", "type_key"),
    [
        (6, 7),
        ("6", "7"),
        (" 6 ", "7"),
        ("IPv6Addresses", "Type"),
        ("iPv6Addresses", "type"),
        ("ipv6addresses", "TYPE"),
    ],
)
def test_struct_key_styles(key: Any, type_key: Any) -> None:
    value = [iface([packed(MLEID).hex()], key=key, type_key=type_key)]
    assert parse_network_interfaces(value, thread_confirmed=False) == (MLEID,)


def test_object_struct_with_attribute_names() -> None:
    class Iface:
        IPv6Addresses = [packed(MLEID)]
        type = 4

    assert parse_network_interfaces([Iface()], thread_confirmed=False) == (MLEID,)


@pytest.mark.parametrize(
    ("kind", "confirmed", "kept"),
    [
        (4, False, True),
        ("4", False, True),
        ("kThread", False, True),
        (1, True, False),
        (2, True, False),
        ("kWiFi", True, False),
        (True, True, False),
        (4.0, True, False),
        (None, True, True),
        (None, False, False),
    ],
)
def test_interface_type_rules(kind: Any, confirmed: bool, kept: bool) -> None:
    value = [iface([packed(MLEID)], kind=kind)]
    expected = (MLEID,) if kept else ()
    assert parse_network_interfaces(value, thread_confirmed=confirmed) == expected


def test_only_thread_interfaces_contribute() -> None:
    value = [
        iface([packed(GLOBAL_DOC)], kind=1),
        iface([packed(MLEID)], kind=4),
        {0: "lo", 7: 4},  # no address list at all
    ]
    assert parse_network_interfaces(value, thread_confirmed=True) == (MLEID,)


@pytest.mark.parametrize(
    "entry",
    [
        packed(MLEID)[:15],
        packed(MLEID) + b"\x00",
        list(packed(MLEID))[:8],
        [*list(packed(MLEID))[:15], 256],
        [*list(packed(MLEID))[:15], -1],
        [*list(packed(MLEID))[:15], True],
        "zz" * 16,
        packed(MLEID).hex()[:30],
        "hex:xyz",
        "b64:!!!",
        "not base64 at all",
        "",
        None,
        3.5,
        {"a": 1},
        packed("::ffff:c000:201"),
    ],
)
def test_garbage_and_wrong_lengths_are_skipped(entry: Any) -> None:
    value = [iface([entry, packed(OMR)])]
    assert parse_network_interfaces(value, thread_confirmed=True) == (OMR,)


@pytest.mark.parametrize(
    "value",
    [None, "0/51/0", 5, {}, {"6": [packed(MLEID)]}, [None, 1, "x", []], [{6: "x"}]],
)
def test_unparsable_attribute_gives_empty_tuple(value: Any) -> None:
    assert parse_network_interfaces(value, thread_confirmed=True) == ()


def test_parser_never_raises() -> None:
    class Hostile:
        def __getattr__(self, name: str) -> Any:
            raise RuntimeError("synthetic")

    class HostileMap(dict):  # type: ignore[type-arg]
        def items(self) -> Any:
            raise RuntimeError("synthetic")

    assert parse_network_interfaces([Hostile()], thread_confirmed=True) == ()
    assert parse_network_interfaces([HostileMap()], thread_confirmed=True) == ()


def test_duplicates_across_encodings_and_interfaces() -> None:
    value = [
        iface([packed(MLEID), packed(MLEID).hex(), MLEID.upper()]),
        iface([list(packed(MLEID)), packed(OMR)]),
    ]
    assert parse_network_interfaces(value, thread_confirmed=False) == tuple(
        sorted({MLEID, OMR})
    )


def test_bool_and_foreign_keys_are_not_field_ids() -> None:
    # True == 1 as a dict key must not be read as a field id.
    value = [{True: [packed(OMR)], None: [packed(OMR)], 6: [packed(MLEID)], 7: 4}]
    assert parse_network_interfaces(value, thread_confirmed=False) == (MLEID,)
    assert parse_network_interfaces([{True: 4, 6: [packed(MLEID)]}], False) == ()


def test_v4_untyped_interface_counts_only_when_it_is_the_only_one() -> None:
    thread = iface([packed(MLEID)], kind=4)
    untyped = iface([packed(OMR)], kind=None)
    assert parse_network_interfaces([thread, untyped], thread_confirmed=True) == (
        MLEID,
    )
    assert parse_network_interfaces([untyped], thread_confirmed=True) == (OMR,)
    assert parse_network_interfaces([untyped, untyped], thread_confirmed=True) == ()
