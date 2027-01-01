"""The expected use of a house whose use can change from one day to the next.

Pure calculation. Recent days count most. When the last hours are clearly different
from what was expected, the expectation follows them at once, and trusts them less the
further it looks ahead.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

_HOUR = timedelta(hours=1)
_DAYS = 14
# The weight of a day against the day after it.
_DAY_WEIGHT = 0.8
# So many hours show whether the use has changed.
_RECENT_HOURS = 3
_CHANGED = 0.3
_LEAST_KW = 0.1
_RATIO = (0.25, 4.0)
# After so many hours half of a sudden change is still expected.
_HALF_LIFE_HOURS = 6.0


def _usual(history: Mapping[datetime, float], when: datetime, now: datetime) -> float:
    """Return the weighted use at this time of day, from complete hours before now."""
    total = weight = 0.0
    hour = when
    while hour >= now:
        hour -= timedelta(days=1)
    factor = 1.0
    for _ in range(_DAYS):
        if (kw := history.get(hour)) is not None:
            total += factor * kw
            weight += factor
        factor *= _DAY_WEIGHT
        hour -= timedelta(days=1)
    return total / weight if weight else sum(history.values()) / len(history)


def forecast(
    history: Mapping[datetime, float], now: datetime
) -> Callable[[datetime], float] | None:
    """Return the expected use (kW) at a later time, or None without any history.

    ``history`` holds the mean use of complete hours, by their start in UTC.
    """
    start = now.replace(minute=0, second=0, microsecond=0)
    known = {
        hour: max(0.0, kw)
        for hour, kw in history.items()
        if start - timedelta(days=_DAYS + 1) <= hour < start
    }
    if not known:
        return None
    ratio = 1.0
    recent = [start - n * _HOUR for n in range(1, _RECENT_HOURS + 1)]
    if all(hour in known for hour in recent):
        used = sum(known[hour] for hour in recent) / len(recent)
        # What was expected for these hours, without knowing them.
        expected = sum(_usual(known, h, h) for h in recent) / len(recent)
        ratio = max(used, _LEAST_KW) / max(expected, _LEAST_KW)
        if abs(ratio - 1) <= _CHANGED:
            ratio = 1.0
        ratio = min(_RATIO[1], max(_RATIO[0], ratio))

    def at(when: datetime) -> float:
        hour = when.replace(minute=0, second=0, microsecond=0)
        ahead = max(0.0, (hour - start) / _HOUR)
        factor = 1 + (ratio - 1) * 0.5 ** (ahead / _HALF_LIFE_HOURS)
        return _usual(known, hour, start) * factor

    return at
