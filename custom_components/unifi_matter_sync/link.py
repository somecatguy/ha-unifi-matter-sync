"""Link quality tracking: weak signal and parent flapping, in memory only.

One LinkTracker per health coordinator. Nothing here is stored, so every
restart starts from nothing. The tracker compares the parent reference UniFi
sends (a border router MAC or another client id) between polls; that
reference never leaves this module, only counts and times do.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .const import (
    LINK_ALERTS_DEFAULT,
    OPT_LINK_ALERTS,
    OPT_PARENT_FLAP_CHANGES,
    OPT_PARENT_FLAP_WINDOW_MINUTES,
    OPT_WEAK_SIGNAL_DBM,
    OPT_WEAK_SIGNAL_POLLS,
    PARENT_FLAP_CHANGES_DEFAULT,
    PARENT_FLAP_CHANGES_MAX,
    PARENT_FLAP_CHANGES_MIN,
    PARENT_FLAP_WINDOW_MINUTES_DEFAULT,
    PARENT_FLAP_WINDOW_MINUTES_MAX,
    PARENT_FLAP_WINDOW_MINUTES_MIN,
    WEAK_SIGNAL_DBM_DEFAULT,
    WEAK_SIGNAL_DBM_MAX,
    WEAK_SIGNAL_DBM_MIN,
    WEAK_SIGNAL_HYSTERESIS_DB,
    WEAK_SIGNAL_POLLS_DEFAULT,
    WEAK_SIGNAL_POLLS_MAX,
    WEAK_SIGNAL_POLLS_MIN,
)


def _clamped(raw: Any, default: int, low: int, high: int) -> int:
    """Return `raw` as an int within [low, high], `default` when unusable."""
    try:
        value = int(float(raw))
    except TypeError, ValueError, OverflowError:
        return default
    return max(low, min(high, value))


@dataclass(frozen=True, slots=True)
class LinkSettings:
    """The link alert options, clamped to their ranges."""

    enabled: bool = LINK_ALERTS_DEFAULT
    weak_dbm: int = WEAK_SIGNAL_DBM_DEFAULT
    weak_polls: int = WEAK_SIGNAL_POLLS_DEFAULT
    flap_changes: int = PARENT_FLAP_CHANGES_DEFAULT
    flap_window: timedelta = timedelta(minutes=PARENT_FLAP_WINDOW_MINUTES_DEFAULT)


def link_settings(options: Mapping[str, Any]) -> LinkSettings:
    """Read the link alert options; a missing or bad value is its default."""
    return LinkSettings(
        enabled=bool(options.get(OPT_LINK_ALERTS, LINK_ALERTS_DEFAULT)),
        weak_dbm=_clamped(
            options.get(OPT_WEAK_SIGNAL_DBM, WEAK_SIGNAL_DBM_DEFAULT),
            WEAK_SIGNAL_DBM_DEFAULT,
            WEAK_SIGNAL_DBM_MIN,
            WEAK_SIGNAL_DBM_MAX,
        ),
        weak_polls=_clamped(
            options.get(OPT_WEAK_SIGNAL_POLLS, WEAK_SIGNAL_POLLS_DEFAULT),
            WEAK_SIGNAL_POLLS_DEFAULT,
            WEAK_SIGNAL_POLLS_MIN,
            WEAK_SIGNAL_POLLS_MAX,
        ),
        flap_changes=_clamped(
            options.get(OPT_PARENT_FLAP_CHANGES, PARENT_FLAP_CHANGES_DEFAULT),
            PARENT_FLAP_CHANGES_DEFAULT,
            PARENT_FLAP_CHANGES_MIN,
            PARENT_FLAP_CHANGES_MAX,
        ),
        flap_window=timedelta(
            minutes=_clamped(
                options.get(
                    OPT_PARENT_FLAP_WINDOW_MINUTES, PARENT_FLAP_WINDOW_MINUTES_DEFAULT
                ),
                PARENT_FLAP_WINDOW_MINUTES_DEFAULT,
                PARENT_FLAP_WINDOW_MINUTES_MIN,
                PARENT_FLAP_WINDOW_MINUTES_MAX,
            )
        ),
    )


@dataclass(frozen=True, slots=True)
class LinkState:
    """What the tracker concludes for one device after a poll."""

    weak: bool = False
    flapping: bool = False
    changes_in_window: int = 0
    last_parent_change: datetime | None = None


@dataclass(slots=True)
class _Track:
    below: int = 0
    weak: bool = False
    parent: str | None = field(default=None, repr=False)
    changes: deque[datetime] = field(default_factory=deque)
    last_change: datetime | None = None


class LinkTracker:
    """Per node key memory of the last polls. Never stored."""

    def __init__(self) -> None:
        """Start empty."""
        self._tracks: dict[str, _Track] = {}

    def clear(self) -> None:
        """Forget everything (link alerts switched off)."""
        self._tracks.clear()

    def prune(self, keep: Collection[str]) -> None:
        """Forget the keys that are not in `keep` (devices that no longer match)."""
        for key in [k for k in self._tracks if k not in keep]:
            del self._tracks[key]

    def observe(
        self,
        key: str,
        signal_dbm: int | None,
        parent_ref: str | None,
        now: datetime,
        settings: LinkSettings,
    ) -> LinkState:
        """Record one poll of one device and return its link state.

        A missing signal or parent leaves that part unchanged: only a sample
        that is there counts. Weak needs `weak_polls` samples in a row below
        the threshold; it clears at the threshold plus the hysteresis. A
        parent change is a different non empty parent than the last one seen.
        """
        track = self._tracks.setdefault(key, _Track())
        if signal_dbm is not None:
            if signal_dbm < settings.weak_dbm:
                track.below += 1
                if track.below >= settings.weak_polls:
                    track.weak = True
            else:
                track.below = 0
                if signal_dbm >= settings.weak_dbm + WEAK_SIGNAL_HYSTERESIS_DB:
                    track.weak = False
        if parent_ref:
            if track.parent is not None and parent_ref != track.parent:
                track.changes.append(now)
                track.last_change = now
            track.parent = parent_ref
        while track.changes and now - track.changes[0] > settings.flap_window:
            track.changes.popleft()
        count = len(track.changes)
        return LinkState(
            weak=track.weak,
            flapping=count >= settings.flap_changes,
            changes_in_window=count,
            last_parent_change=track.last_change,
        )
