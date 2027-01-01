"""The average price over at least 24 hours, as the limit for buying.

It counts after some valid calculations in a row.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import (
    AVERAGE_THRESHOLD_HYSTERESIS_COUNT,
)
from .helpers import (
    extract_price_from_interval,
    parse_datetime_cached,
    resolve_local_deadline,
)
from .site import site_from_config

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

# Minimum hours required for a stable average threshold
_MIN_HOURS = 24


def _required_window(now: datetime) -> timedelta:
    """Return the minimum window: 24h, or 23h on the spring DST day.

    Until tomorrow is published only today's prices exist, and that day has no
    24 hours to offer.
    """
    today = dt_util.as_local(now).date()
    day_length = dt_util.as_utc(
        resolve_local_deadline(today + timedelta(days=1), 0)
    ) - dt_util.as_utc(resolve_local_deadline(today, 0))
    return min(timedelta(hours=_MIN_HOURS), day_length)


def _start(slot: dict[str, Any]) -> datetime | None:
    start = parse_datetime_cached(slot["start"]) if slot.get("start") else None
    return None if start is None else dt_util.as_utc(start)


def _shortest_slot(*price_maps: dict[str, Any] | None) -> timedelta:
    """Return the length of a price slot, from the start times."""
    steps = []
    for price_map in price_maps:
        for slots in (price_map or {}).values():
            if isinstance(slots, list):
                starts = sorted(start for slot in slots if (start := _start(slot)))
                steps += [b - a for a, b in zip(starts, starts[1:]) if b > a]
    return min(steps, default=timedelta(minutes=15))


class ThresholdCalculator:
    """Calculate a 24h rolling-average price threshold with hysteresis."""

    def __init__(self, coordinator: "ElectricityPlannerCoordinator") -> None:
        self._coordinator = coordinator
        self.valid_count: int = 0
        self.enabled: bool = False

    def calculate(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]] | None,
    ) -> float | None:
        """Calculate average threshold from a minimum 24-hour rolling window.

        Uses future prices when available, but backfills with recent past prices
        to ensure at least 24 hours of data for a stable threshold.
        """
        if not prices_today and not prices_tomorrow:
            return None

        now = dt_util.utcnow()
        today = self._priced(prices_today, transport_lookup, now)
        tomorrow = self._priced(prices_tomorrow, transport_lookup, now)
        future = [price for start, price in sorted(today + tomorrow) if start >= now]
        if not future:
            _LOGGER.warning("No future price intervals available for average threshold")
            return None

        slot = _shortest_slot(prices_today, prices_tomorrow)
        needed = max(1, int(_required_window(now) / slot))
        prices = future
        if missing := max(0, needed - len(future)):
            past = [price for start, price in sorted(today) if start < now]
            if len(past) >= missing:
                prices = past[-missing:] + future
        average = round(sum(prices) / len(prices), 4)
        enough = len(prices) >= needed
        _LOGGER.debug(
            "Average threshold %.4f €/kWh from %d of %d intervals, %d ahead",
            average,
            len(prices),
            needed,
            len(future),
        )

        # Once on, it stays on while there are prices ahead.
        if not self.enabled:
            self.valid_count = self.valid_count + 1 if enough else 0
            if self.valid_count >= AVERAGE_THRESHOLD_HYSTERESIS_COUNT:
                self.enabled = True
                _LOGGER.info(
                    "Average threshold enabled after %d valid calculations: %.4f €/kWh",
                    self.valid_count,
                    average,
                )
        elif not enough:
            _LOGGER.warning(
                "Average threshold: %d intervals instead of the %d for %dh - "
                "continuing with available data",
                len(prices),
                needed,
                _MIN_HOURS,
            )
        return average

    def _priced(
        self,
        price_map: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]] | None,
        now: datetime,
    ) -> list[tuple[datetime, float]]:
        """Return (start, price paid) of every usable slot of the first area."""
        contracts = site_from_config(self._coordinator.config).main.contracts
        slots = next(iter((price_map or {}).values()), None)
        result: list[tuple[datetime, float]] = []
        for slot in slots if isinstance(slots, list) else ():
            try:
                start = _start(slot)
                price = extract_price_from_interval(slot)
                if start is None or price is None:
                    continue
                transport = self._coordinator._resolve_transport_cost(
                    transport_lookup, start, reference_now=now
                )
                paid = contracts.buy_price(price / 1000, transport or 0.0, start)
                if paid is not None:
                    result.append((start, paid))
            except Exception:
                _LOGGER.warning("Price slot ignored: %s", slot, exc_info=True)
        return result
