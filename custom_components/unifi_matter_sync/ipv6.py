"""Stable IPv6 address normalization shared by matter_source and matching.

No Home Assistant imports. A stable address is kept as canonical lowercase
text. Excluded: link-local (fe80::/10), multicast, loopback, unspecified,
IPv4-mapped and Thread RLOC or ALOC style addresses (interface identifier
0:ff:fe00:xxxx), because the RLOC changes when the Thread topology changes.
Addresses are evidence for matching only and are never logged or shown.
"""

from __future__ import annotations

from collections.abc import Iterable
import ipaddress

# Bytes 8..13 of a Thread RLOC or ALOC address: 0000:00ff:fe00.
_RLOC_IID_PREFIX = bytes((0x00, 0x00, 0x00, 0xFF, 0xFE, 0x00))


def is_rloc(address: ipaddress.IPv6Address) -> bool:
    """Return True for a Thread RLOC or ALOC style address."""
    return address.packed[8:14] == _RLOC_IID_PREFIX


def stable_address(address: ipaddress.IPv6Address) -> str | None:
    """Return canonical text for a stable address, else None."""
    if (
        address.is_link_local
        or address.is_multicast
        or address.is_loopback
        or address.is_unspecified
        or address.ipv4_mapped is not None
        or is_rloc(address)
    ):
        return None
    return address.compressed.lower()


def stable_from_packed(value: bytes) -> str | None:
    """Return the stable address for 16 raw bytes, else None."""
    if len(value) != 16:
        return None
    return stable_address(ipaddress.IPv6Address(value))


def stable_from_text(value: object) -> str | None:
    """Return the stable address for an IPv6 text form, else None. Never raises."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    # A zone index (fe80::1%eth0) only appears on link-local addresses.
    text = text.split("%", 1)[0]
    text = text.split("/", 1)[0]
    try:
        address = ipaddress.IPv6Address(text)
    except ValueError:
        return None
    return stable_address(address)


def stable_set(values: Iterable[object]) -> frozenset[str]:
    """Return the stable addresses among text values."""
    return frozenset(
        address for value in values if (address := stable_from_text(value))
    )


def unique(values: Iterable[str]) -> tuple[str, ...]:
    """Return values without duplicates, in a stable sorted order."""
    return tuple(sorted(set(values)))
