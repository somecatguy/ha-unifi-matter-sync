"""Display sanitising for names that come from outside the trust boundary.

Device names reach the integration from Home Assistant (user names, Matter
NodeLabel) and from UniFi (client names). Any administrator of another Matter
fabric or of UniFi can set them, so they are treated as untrusted text wherever
they are rendered: Markdown notifications, repair issues, the notify message,
entity states and attributes, and the topology view. Pure Python.
"""

from __future__ import annotations

import re
import unicodedata

MAX_LABEL_CHARS = 32
MAX_DISPLAY_CHARS = 64
EMPTY_LABEL = "unnamed"
UNNAMED_DEVICE = "unnamed device"

# Characters that can break out of a Mermaid label, a Markdown line or a
# Home Assistant template. Each is replaced by a space. The colon and the slash
# also stop URLs from being recognised as links.
_UNSAFE = frozenset("<>\"'`|[]{}()\\*_#&;~$%!^=+/@:")
# Markdown characters that start a link, image, autolink or HTML tag. Used for
# free text that is not a name (reasons, warnings), where the rest is kept.
_MARKUP = frozenset("[]<>`!")
_WWW = re.compile(r"(?i)\bwww\.")
_SEPARATORS = re.compile(r"[\s:.\-]")
_HEX = re.compile(r"[0-9A-Fa-f]+")


def looks_like_hardware_address(text: str) -> bool:
    """Return True for a MAC (6 bytes) or EUI-64 (8 bytes) in any separator form."""
    stripped = _SEPARATORS.sub("", str(text))
    return len(stripped) in (12, 16) and _HEX.fullmatch(stripped) is not None


def sanitise_label(name: str, limit: int = MAX_LABEL_CHARS) -> str:
    """Return a display-safe label: no markup, quotes, pipes or control chars.

    A name shaped like a MAC or EUI-64 is replaced by `unnamed device` so a
    hardware address never reaches a state, attribute or notification.
    """
    if looks_like_hardware_address(name):
        return UNNAMED_DEVICE
    out: list[str] = []
    for ch in str(name):
        if ch in _UNSAFE or unicodedata.category(ch)[0] in ("C", "Z"):
            out.append(" ")
        else:
            out.append(ch)
    text = " ".join("".join(out).split())
    # "www." is auto linked by Markdown renderers even without a scheme.
    text = _WWW.sub("www ", text)
    if not text:
        return EMPTY_LABEL
    if len(text) > limit:
        text = text[: max(limit - 3, 1)].rstrip() + "..."
    return text


def display_name(value: object) -> str:
    """Return a name made safe for Markdown, repairs, notify and entity text."""
    return sanitise_label(str(value), MAX_DISPLAY_CHARS)


def plain_text(value: object, limit: int = 200) -> str:
    """Return free text with control characters and link or HTML starters removed."""
    out = []
    for ch in str(value):
        if ch in _MARKUP or unicodedata.category(ch)[0] in ("C", "Z"):
            out.append(" ")
        else:
            out.append(ch)
    text = " ".join("".join(out).split()).replace("://", " ")
    text = _WWW.sub("www ", text)
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text
