"""Several config entries (issue 16): Thread network scope and per entry ids.

Home Assistant has one Matter fabric and one Matter server, but each config
entry talks to one UniFi console and site. A Matter Thread node that one
console does not list may simply be on the Thread network of another
console, so an entry may judge only the nodes it is responsible for: its
scope, the Thread network name chosen in setup or reconfigure (the name
UniFi lists, compared with the NetworkName a node reports in its Thread
Network Diagnostics).

Rules, all decided by ScopeView.classify:

- One entry (no other entry of this integration): every node is in scope,
  as before issue 16. With a scope set, a node that reports another network
  name is out of scope; a node without a network name stays in scope.
- More than one entry: a node is in scope only when it reports the entry's
  network name and no other entry has the same scope. A node of another
  network is out of scope (ignored: never reported missing, stale or
  added). A node without a network name, any node of an entry without a
  scope, and a node of a scope two entries share have an unknown owner: a
  match still counts, but a missing or stale verdict is not trusted (shown as
  skipped) and nothing is added for it.
- More than one entry and no scope, or a scope another entry also has:
  writes and automatic adds of that entry are refused (write_block).

Ids: an entry without CONF_ENTRY_LABEL (every entry from before issue 16 and
any entry created while no other entry existed) keeps the original global
repair issue and notification ids, so an upgraded single entry install
changes nothing. An entry created next to another one carries its entry id
in every id. At most one entry uses the global ids, because a new entry
gets them only when no other entry exists.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
import hashlib
import re
from typing import Any

from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ENTRY_LABEL,
    CONF_SITE,
    CONF_THREAD_EXT_PAN_ID,
    CONF_THREAD_NETWORK,
    DEFAULT_SITE,
    DOMAIN,
    ISSUE_AUTO_SYNC_PAUSED,
    ISSUE_CERTIFICATE_CHANGED,
    ISSUE_MISSING_PREFIX,
    ISSUE_MISSING_SUMMARY,
    ISSUE_READD_PREFIX,
    ISSUE_THREAD_SCOPE,
    ISSUE_THREAD_SCOPE_RENAMED,
    ISSUE_UNKNOWN_FABRIC,
    ISSUE_UNTESTED_VERSION,
    ISSUE_UNTESTED_VERSION_WRITE,
    ISSUE_WRITE_UNSUPPORTED,
)
from .display import display_name
from .models import HaMatterNode, MatchResult, MatchState, SkipReason
from .unifi.api import clean_ext_pan_id

# Thread network names are at most 16 bytes; anything longer or not text is
# treated as unknown.
MAX_NETWORK_NAME = 16
# Separates the console id from the rest of a unique id; never in the
# console id (a UUID, or host- and hex digits).
UNIQUE_ID_SEPARATOR = "|"
DEFAULT_TITLE = "UniFi Matter Sync"

# Write refusals, also the translation keys of the exceptions and the issue.
SCOPE_REQUIRED = "thread_scope_required"
SCOPE_SHARED = "thread_scope_shared"

SCOPE_UNKNOWN_MESSAGE = (
    "More than one UniFi entry is set up and it is not known which one this "
    "device belongs to (no Thread network scope, or the device reports no "
    "Thread network name), so its absence here is not evidence. Not added."
)
SCOPE_SHARED_MESSAGE = (
    "Two UniFi entries have this device's Thread network as their scope, so "
    "it is not known which console must list it. Not added."
)
OUT_OF_SCOPE_MESSAGE = (
    "outside this entry's Thread network scope (it belongs to another "
    "network), not added"
)

# Entry specific issue ids of an entry with the original global ids.
_LEGACY_ISSUES = frozenset(
    {
        ISSUE_CERTIFICATE_CHANGED,
        ISSUE_UNTESTED_VERSION,
        ISSUE_UNTESTED_VERSION_WRITE,
        ISSUE_WRITE_UNSUPPORTED,
        ISSUE_AUTO_SYNC_PAUSED,
        ISSUE_MISSING_SUMMARY,
        ISSUE_THREAD_SCOPE,
        ISSUE_THREAD_SCOPE_RENAMED,
        ISSUE_UNKNOWN_FABRIC,
    }
)
_LEGACY_MISSING = re.compile(re.escape(ISSUE_MISSING_PREFIX) + r"[0-9a-f]{12}")
_LEGACY_READD = re.compile(re.escape(ISSUE_READD_PREFIX) + r"[0-9a-f]{12}")


class Ownership(StrEnum):
    """Whether an entry is responsible for a node."""

    IN = "in"
    OUT = "out"
    UNKNOWN = "unknown"
    SHARED = "shared"


def clean_network(value: object) -> str | None:
    """Return a Thread network name, None for anything unusable."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text.encode()) > MAX_NETWORK_NAME:
        return None
    return text


def entry_scope(entry: ConfigEntry[Any]) -> str | None:
    """Return the entry's Thread network scope, None when not set."""
    return clean_network(entry.data.get(CONF_THREAD_NETWORK))


def entry_scope_id(entry: ConfigEntry[Any]) -> str | None:
    """Return the extended PAN id stored with the scope, None when unknown.

    Entries from before the id was stored have the name only. An id without
    a scope name is ignored.
    """
    if entry_scope(entry) is None:
        return None
    return clean_ext_pan_id(entry.data.get(CONF_THREAD_EXT_PAN_ID))


def same_network(
    name_a: str | None,
    id_a: str | None,
    name_b: str | None,
    id_b: str | None,
) -> bool | None:
    """Return whether two Thread network descriptions are the same network.

    Both extended PAN ids known: they decide (equal ids with different names
    is a renamed network, equal names with different ids are two networks).
    Otherwise the names decide. None when neither is comparable.
    """
    if id_a is not None and id_b is not None:
        return id_a == id_b
    if name_a is not None and name_b is not None:
        return name_a == name_b
    return None


def other_entries(hass: HomeAssistant, entry_id: str) -> list[ConfigEntry[Any]]:
    """Return every other entry of this integration.

    Ignored entries and entries disabled by the user are left out: a disabled
    entry does nothing, so it neither makes a service call ambiguous nor
    shares or blocks the scope of a live entry. Entries that are only failing
    (setup error or retry) still count, they may recover.
    """
    return [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != entry_id
        and e.source != SOURCE_IGNORE
        and e.disabled_by is None
    ]


@dataclass(frozen=True, slots=True)
class ScopeView:
    """The entry's scope and the scopes of every other entry, right now.

    Scopes are Thread network names; `own_id` and `others_ids` hold the
    extended PAN id of each scope when it is known (None for an entry from
    before the id was stored). Where both sides have an id it decides, else
    the name does (same_network).
    """

    own: str | None = None
    # One item per other entry; None for an entry without a scope.
    others: tuple[str | None, ...] = ()
    own_id: str | None = None
    # Parallel to `others`; may be shorter (missing means unknown).
    others_ids: tuple[str | None, ...] = ()

    @property
    def multi(self) -> bool:
        """Return True when another entry of this integration exists."""
        return bool(self.others)

    def _other_pairs(self) -> list[tuple[str | None, str | None]]:
        ids = self.others_ids + (None,) * (len(self.others) - len(self.others_ids))
        return list(zip(self.others, ids, strict=False))

    def _own_is_shared(self) -> bool:
        """Return True when another entry has the same scope as this one."""
        return any(
            same_network(self.own, self.own_id, name, xpan) is True
            for name, xpan in self._other_pairs()
        )

    def write_block(self) -> str | None:
        """Return why this entry may not write, None when it may."""
        if not self.multi:
            return None
        if self.own is None:
            return SCOPE_REQUIRED
        if self._own_is_shared():
            return SCOPE_SHARED
        return None

    def classify(self, network: str | None, ext_pan_id: str | None = None) -> Ownership:
        """Return whether this entry is responsible for a node.

        A node reporting a different network (by id when both have one, else
        by name) is OUT, never IN: a mismatch fails closed.
        """
        if not self.multi:
            if self.own is None:
                return Ownership.IN
            same = same_network(self.own, self.own_id, network, ext_pan_id)
            return Ownership.OUT if same is False else Ownership.IN
        if network is None and ext_pan_id is None:
            return Ownership.UNKNOWN
        if self.own is None:
            if any(
                same_network(name, xpan, network, ext_pan_id) is True
                for name, xpan in self._other_pairs()
            ):
                return Ownership.OUT
            return Ownership.UNKNOWN
        same = same_network(self.own, self.own_id, network, ext_pan_id)
        if same is None:
            return Ownership.UNKNOWN
        if not same:
            return Ownership.OUT
        return Ownership.SHARED if self._own_is_shared() else Ownership.IN


UNSCOPED = ScopeView()


def scope_view(hass: HomeAssistant, entry: ConfigEntry[Any]) -> ScopeView:
    """Return the scope view of an entry from the current config entries."""
    others = other_entries(hass, entry.entry_id)
    return ScopeView(
        own=entry_scope(entry),
        others=tuple(entry_scope(e) for e in others),
        own_id=entry_scope_id(entry),
        others_ids=tuple(entry_scope_id(e) for e in others),
    )


def split_nodes(
    nodes: Iterable[HaMatterNode], view: ScopeView
) -> tuple[list[HaMatterNode], list[HaMatterNode]]:
    """Return (nodes to compare, nodes out of scope)."""
    kept: list[HaMatterNode] = []
    out: list[HaMatterNode] = []
    for node in nodes:
        if view.classify(node.thread_network, node.thread_ext_pan_id) is Ownership.OUT:
            out.append(node)
        else:
            kept.append(node)
    return kept, out


# A verdict that depends on this console being the node's console.
_SCOPED_STATES = frozenset({MatchState.MISSING, MatchState.STALE_UNIFI_FABRIC})


def apply_scope(
    results: Sequence[MatchResult], view: ScopeView
) -> tuple[MatchResult, ...]:
    """Turn missing and stale verdicts of nodes of unknown owner into skipped."""
    if not view.multi:
        return tuple(results)
    out: list[MatchResult] = []
    for result in results:
        owner = view.classify(result.node.thread_network, result.node.thread_ext_pan_id)
        if result.state in _SCOPED_STATES and owner in (
            Ownership.UNKNOWN,
            Ownership.SHARED,
        ):
            shared = owner is Ownership.SHARED
            result = replace(
                result,
                state=MatchState.SKIPPED,
                strength=None,
                reason=SkipReason.SCOPE_SHARED if shared else SkipReason.SCOPE_UNKNOWN,
                unconfirmed=False,
                message=SCOPE_SHARED_MESSAGE if shared else SCOPE_UNKNOWN_MESSAGE,
            )
        out.append(result)
    return tuple(out)


# ------------------------------------------------------------------ unique id


def console_site(entry: ConfigEntry[Any]) -> tuple[str, str]:
    """Return (console id, site) of an entry from its unique id and data.

    The unique id starts with the console id; the site is the entry's
    current site. Entries from before issue 16 have the console id alone
    for any site, and a unique id never changes after setup (reconfigure of
    the site keeps it), so the site is always read from the data.
    """
    site = str(entry.data.get(CONF_SITE, DEFAULT_SITE))
    console = (entry.unique_id or "").partition(UNIQUE_ID_SEPARATOR)[0]
    return console, site


def unique_id_for(console: str, site: str, taken: Iterable[str | None]) -> str:
    """Return a free unique id for a new console and site.

    The default site gets the console id alone, as before issue 16, when it
    is free. Otherwise console id, separator and site, with a number added
    in the rare case that an earlier entry (whose site was changed since)
    holds it. Whether the console and site are already set up is checked
    separately, with console_site.
    """
    used = set(taken)
    if site == DEFAULT_SITE and console not in used:
        return console
    base = f"{console}{UNIQUE_ID_SEPARATOR}{site}"
    candidate = base
    number = 2
    while candidate in used:
        candidate = f"{base}{UNIQUE_ID_SEPARATOR}{number}"
        number += 1
    return candidate


# ------------------------------------------------------------------------ ids


def _default_title() -> str:
    return DEFAULT_TITLE


@dataclass(frozen=True, slots=True)
class EntryIds:
    """Repair issue ids, notification ids and display names of one entry.

    label None: the original global ids (one entry installs and entries from
    before issue 16). Otherwise every id carries the entry id.
    """

    entry_id: str = ""
    label: str | None = None
    title_of: Callable[[], str] = field(default=_default_title, compare=False)

    @property
    def legacy(self) -> bool:
        """Return True when this entry keeps the original global ids."""
        return self.label is None

    @property
    def title(self) -> str:
        """Return the entry title as safe display text."""
        return display_name(self.title_of()) or DEFAULT_TITLE

    def issue(self, base: str) -> str:
        """Return the repair issue id for an entry specific issue."""
        return base if self.legacy else f"{base}_{self.entry_id}"

    def notification(self, base: str) -> str:
        """Return the persistent notification id."""
        return base if self.legacy else f"{base}_{self.entry_id}"

    def notification_title(self, base: str) -> str:
        """Return a notification title that names the entry when needed."""
        return base if self.legacy else f"{base} ({self.title})"

    def missing_issue(self, key: str) -> str:
        """Return the missing device issue id, without exposing the key."""
        digest = hashlib.sha256(key.encode()).hexdigest()[:12]
        if self.legacy:
            return f"{ISSUE_MISSING_PREFIX}{digest}"
        return f"{ISSUE_MISSING_PREFIX}{self.entry_id}_{digest}"

    def owns_missing_issue(self, issue_id: str) -> bool:
        """Return True for a missing device issue of this entry."""
        if self.legacy:
            return _LEGACY_MISSING.fullmatch(issue_id) is not None
        return issue_id.startswith(f"{ISSUE_MISSING_PREFIX}{self.entry_id}_")

    def readd_issue(self, key: str) -> str:
        """Return the re-add gave up issue id, without exposing the key."""
        digest = hashlib.sha256(key.encode()).hexdigest()[:12]
        if self.legacy:
            return f"{ISSUE_READD_PREFIX}{digest}"
        return f"{ISSUE_READD_PREFIX}{self.entry_id}_{digest}"

    def owns_readd_issue(self, issue_id: str) -> bool:
        """Return True for a re-add gave up issue of this entry."""
        if self.legacy:
            return _LEGACY_READD.fullmatch(issue_id) is not None
        return issue_id.startswith(f"{ISSUE_READD_PREFIX}{self.entry_id}_")

    def owns_issue(self, issue_id: str) -> bool:
        """Return True for any entry specific repair issue of this entry."""
        if self.owns_missing_issue(issue_id) or self.owns_readd_issue(issue_id):
            return True
        if self.legacy:
            return issue_id in _LEGACY_ISSUES
        return issue_id.endswith(f"_{self.entry_id}") and any(
            issue_id == f"{base}_{self.entry_id}" for base in _LEGACY_ISSUES
        )

    def placeholders(self, **values: str) -> dict[str, str]:
        """Return issue placeholders plus the entry title."""
        return {**values, "entry": self.title}


LEGACY_IDS = EntryIds()


def entry_ids(entry: ConfigEntry[Any]) -> EntryIds:
    """Return the ids of a config entry."""
    label = entry.data.get(CONF_ENTRY_LABEL)
    return EntryIds(
        entry_id=entry.entry_id,
        label=str(label) if isinstance(label, str) and label else None,
        title_of=lambda: entry.title,
    )


def new_entry_label(network: str | None, site: str) -> str:
    """Return the label of an entry created next to another one."""
    if network:
        return network
    return site if site and site != DEFAULT_SITE else "UniFi"


def new_entry_title(label: str | None) -> str:
    """Return the title of a new entry."""
    return DEFAULT_TITLE if label is None else f"{DEFAULT_TITLE} {label}"
