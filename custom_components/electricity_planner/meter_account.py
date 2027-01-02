"""What one meter used today and what that cost. Pure calculation, no Home Assistant.

Energy with a price and energy without one are counted apart. The cost is only that of the
first part, and ``priced_kwh`` tells whether there is such a part: the cost itself cannot,
because prices of zero or below can add up to exactly zero.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from datetime import date, datetime
from typing import Any

from homeassistant.util import dt as dt_util

from .convert import finite_number

# A sum of counters may go back this much by rounding; more is another meter.
_ROUNDING_KWH = 0.1
# Counters that only show whole kWh may jump one at any moment.
_ONE_STEP_KWH = 1.1


@dataclass
class DayAccount:
    """The totals of one local day."""

    day: date
    # Since when it counts: midnight, or the moment the watching began.
    since: datetime
    use_kwh: float = 0.0
    priced_kwh: float = 0.0
    unpriced_kwh: float = 0.0
    cost_eur: float = 0.0
    # What went back to the grid. Nobody pays for it here.
    returned_kwh: float = 0.0
    # The use as the power sensor tells it, to compare the counter with.
    power_kwh: float = 0.0
    # Hours in which nothing was measured.
    missing_h: float = 0.0
    # The last part of ``unpriced_kwh``, while the price is away.
    waiting_kwh: float = 0.0

    def use(self, kwh: float, price: float | None) -> None:
        """Count energy at a price; None: nobody knows it."""
        self.use_kwh += kwh
        if price is None:
            self.unpriced_kwh += kwh
            self.waiting_kwh += kwh
        else:
            self.priced_kwh += kwh
            self.cost_eur += kwh * price

    def price_is_back(self, price: float, same: bool) -> None:
        """End a time without a price. When it did not change, it was that price."""
        if same:
            self.unpriced_kwh = max(0.0, self.unpriced_kwh - self.waiting_kwh)
            self.priced_kwh += self.waiting_kwh
            self.cost_eur += self.waiting_kwh * price
        self.waiting_kwh = 0.0

    @property
    def cost(self) -> float | None:
        """Return the cost; None when there is use but no price for any of it."""
        if self.unpriced_kwh > 0 and self.priced_kwh <= 0:
            return None
        return self.cost_eur

    def as_dict(self) -> dict[str, Any]:
        """Return it for a file."""
        return {
            **asdict(self),
            "day": self.day.isoformat(),
            "since": self.since.isoformat(),
        }

    @classmethod
    def from_dict(cls, stored: Any, now: datetime) -> DayAccount | None:
        """Return a stored account; None when it cannot be right."""
        try:
            day = date.fromisoformat(stored["day"])
            since = dt_util.as_utc(datetime.fromisoformat(stored["since"]))
            amounts = {
                field.name: finite_number(stored[field.name])
                for field in fields(cls)
                if field.name not in ("day", "since")
            }
        except (KeyError, TypeError, ValueError):
            return None
        if since > now or day > dt_util.as_local(now).date():
            return None
        if any(
            value is None or (value < 0 and name != "cost_eur")
            for name, value in amounts.items()
        ):
            return None
        return cls(day, since, **amounts)


def counted(
    before: float, total: float, hours: float, max_kw: float, resets: bool
) -> float | None:
    """Return what a counter added (kWh); None when it is not the same count any more.

    A new meter or sensor begins at another number. That is no use. ``resets``: a lower
    number means that it began again at zero.
    """
    most = max(0.0, hours) * max_kw * 1.25 + _ONE_STEP_KWH
    more = total - before
    if more < 0:
        if more >= -_ROUNDING_KWH:
            return 0.0
        return total if resets and total <= most else None
    return more if more <= most else None
