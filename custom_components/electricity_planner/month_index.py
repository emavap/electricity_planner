"""What the index of the running month will be, before anybody knows it.

Pure calculation. A monthly contract is paid with the mean exchange price of the whole
month. Known are the hours so far and the index of last month. The expected value mixes
both; the range around it says how careful a decision must be.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from homeassistant.util import dt as dt_util

# Last month counts like this many days of the present one. Best over 17 months.
_LAST_MONTH_DAYS = 5.0
# What the days to come can still change (€/kWh) when the whole month is ahead.
_STILL_OPEN = 0.015


@dataclass(frozen=True)
class MonthIndex:
    """The expected index and the range it will most likely be in (€/kWh)."""

    expected: float
    low: float
    high: float


def month_index(
    prices: Mapping[datetime, float], last_index: float | None, now: datetime
) -> MonthIndex | None:
    """Return the index of the running month.

    ``prices`` are hourly exchange prices by their start; ``last_index`` is the last
    published one. Without it the mean of last month's known hours counts.
    """
    local = dt_util.as_local(now)
    this, before = [], []
    for start, price in prices.items():
        day = dt_util.as_local(start)
        months = (local.year - day.year) * 12 + local.month - day.month
        if months == 0 and start <= now:
            this.append(price)
        elif months == 1:
            before.append(price)
    last = last_index
    if last is None and before:
        last = sum(before) / len(before)
    if last is None:
        if not this:
            return None
        last = sum(this) / len(this)
    seen = len(this) / 24
    expected = (sum(this) / 24 + last * _LAST_MONTH_DAYS) / (seen + _LAST_MONTH_DAYS)
    left = 1 - min(1.0, seen / monthrange(local.year, local.month)[1])
    margin = _STILL_OPEN * left
    # Early in the month last month's index is as likely as the mixture.
    low, high = sorted((expected, expected + (last - expected) * left))
    return MonthIndex(expected, low - margin, high + margin)
