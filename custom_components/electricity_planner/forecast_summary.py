"""The cheapest slot and the best charging hours in the known prices."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import (
    CONF_BUY_VAT_MULTIPLIER,
    CONF_MIN_CAR_CHARGING_DURATION,
    CONF_PRICE_ADJUSTMENT_MULTIPLIER,
    CONF_PRICE_ADJUSTMENT_OFFSET,
    DEFAULT_MIN_CAR_CHARGING_DURATION,
)

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)


def price_timeline_cache_key(
    coordinator, prices_today, prices_tomorrow, transport_lookup, current_transport_cost
) -> str:
    """Key every input used to price the shared purchase timeline."""
    return json.dumps(
        (
            coordinator._compute_price_data_hash(prices_today, prices_tomorrow),
            json.dumps(
                {
                    "transport_lookup": transport_lookup,
                    "current_transport_cost": current_transport_cost,
                    "config": {
                        key: coordinator.config.get(key)
                        for key in (
                            CONF_BUY_VAT_MULTIPLIER,
                            CONF_PRICE_ADJUSTMENT_MULTIPLIER,
                            CONF_PRICE_ADJUSTMENT_OFFSET,
                        )
                    },
                },
                sort_keys=True,
                default=str,
            ),
        ),
        default=str,
    )


class ForecastSummaryCalculator:
    """Build forecast insights (cheapest interval, best charging window)."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator

    def _forget(self) -> None:
        self._coordinator._last_price_timeline = None
        self._coordinator._last_price_timeline_generated_at = None
        self._coordinator._last_price_timeline_data_hash = None

    def calculate(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]] | None,
        current_transport_cost: float | None,
        minimum_average_threshold: float | None,
    ) -> dict[str, Any]:
        """Produce forecast insights (cheapest interval and best charging window)."""
        coordinator = self._coordinator
        now = dt_util.utcnow()

        stale = False

        # Check if cached timeline is too old
        if (
            coordinator._last_price_timeline_generated_at is not None
            and now - coordinator._last_price_timeline_generated_at
            > coordinator._price_timeline_max_age
        ):
            _LOGGER.debug(
                "Price timeline cache expired (age: %.1f hours), clearing",
                (now - coordinator._last_price_timeline_generated_at).total_seconds()
                / 3600,
            )
            self._forget()

        # Compute hash of current price data to detect changes
        current_price_hash = price_timeline_cache_key(
            coordinator,
            prices_today,
            prices_tomorrow,
            transport_lookup,
            current_transport_cost,
        )

        # Invalidate cache if price data has changed — but only when we
        # actually *have* new price data.  When both are None the caller has
        # no data at all and we should fall through to the stale-cache path
        # below instead of wiping the cache.
        if (prices_today or prices_tomorrow) and (
            coordinator._last_price_timeline is not None
            and coordinator._last_price_timeline_data_hash != current_price_hash
        ):
            _LOGGER.debug(
                "Price data changed (hash mismatch), invalidating timeline cache"
            )
            self._forget()

        if not prices_today and not prices_tomorrow:
            timeline = coordinator._last_price_timeline
            stale = True
        else:
            timeline = (
                coordinator._last_price_timeline
                or coordinator.price_lists.purchase(
                    prices_today,
                    prices_tomorrow,
                    transport_lookup,
                    current_transport_cost,
                    now,
                )
            )
            if timeline and coordinator._last_price_timeline is None:
                coordinator._last_price_timeline = timeline
                coordinator._last_price_timeline_generated_at = now
                coordinator._last_price_timeline_data_hash = current_price_hash

        # Consider only intervals that are in the future
        future_segments = [
            (start, end, price) for start, end, price in timeline or () if end > now
        ]
        if not future_segments:
            self._forget()
            return {"available": False}

        cheapest_segment = min(future_segments, key=lambda segment: segment[2])

        min_duration_hours = coordinator.config.get(
            CONF_MIN_CAR_CHARGING_DURATION, DEFAULT_MIN_CAR_CHARGING_DURATION
        )
        required_duration = timedelta(hours=min_duration_hours)

        best_window = self._find_best_window(future_segments, now, required_duration)

        def _iso_local(dt_obj: datetime) -> str:
            return dt_util.as_local(dt_obj).isoformat()

        summary: dict[str, Any] = {
            "available": True,
            "cheapest_interval_start": _iso_local(cheapest_segment[0]),
            "cheapest_interval_end": _iso_local(cheapest_segment[1]),
            "cheapest_interval_price": round(cheapest_segment[2], 4),
            "average_threshold": minimum_average_threshold,
            "evaluated_at": _iso_local(now),
        }

        if stale:
            summary["stale"] = True
        if coordinator._last_price_timeline_generated_at:
            summary["timeline_generated_at"] = _iso_local(
                coordinator._last_price_timeline_generated_at
            )

        if best_window:
            summary.update(
                {
                    "best_window_hours": min_duration_hours,
                    "best_window_start": _iso_local(best_window["start"]),
                    "best_window_end": _iso_local(best_window["end"]),
                    "best_window_average_price": round(best_window["average_price"], 4),
                }
            )

        return summary

    @staticmethod
    def _find_best_window(
        future_segments: list[tuple[datetime, datetime, float]],
        now: datetime,
        required_duration: timedelta,
    ) -> dict[str, Any] | None:
        """Scan future segments for the cheapest contiguous window of required duration."""
        best_window: dict[str, Any] | None = None
        for idx, (start, _end, _price) in enumerate(future_segments):
            window_start = max(start, now)
            window_end = window_start + required_duration
            window_duration = timedelta(0)
            price_sum = 0.0
            current_time = window_start

            for segment_start, segment_end, price in future_segments[idx:]:
                begin = max(segment_start, current_time)
                end = min(segment_end, window_end)
                if end <= begin:
                    continue
                price_sum += price * ((end - begin).total_seconds() / 3600)
                window_duration += end - begin
                current_time = end
                if current_time >= window_end:
                    break

            if window_duration > timedelta(0) and window_duration >= required_duration:
                average_price = price_sum / (window_duration.total_seconds() / 3600)
                if best_window is None or average_price < best_window["average_price"]:
                    best_window = {
                        "start": window_start,
                        "end": current_time,
                        "average_price": average_price,
                    }
        return best_window
