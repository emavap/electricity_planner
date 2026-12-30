"""Whether the price stays low long enough from now to start the car."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import (
    CONF_MIN_CAR_CHARGING_DURATION,
    CONF_PRICE_THRESHOLD,
    DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    DEFAULT_MIN_CAR_CHARGING_DURATION,
    DEFAULT_PRICE_THRESHOLD,
    PRICE_INTERVAL_GAP_TOLERANCE_SECONDS,
)
from .convert import optional_float
from .defaults import relax_price_threshold
from .forecast_summary import price_timeline_cache_key
from .helpers import PriceInterval

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)


class ChargingWindowValidator:
    """Validate whether a minimum low-price charging window exists from now."""

    def __init__(self, coordinator: "ElectricityPlannerCoordinator") -> None:
        self._coordinator = coordinator

    def check(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]] | None,
        current_transport_cost: float | None,
        average_threshold: float | None = None,
        permissive_mode_active: bool = False,
        permissive_multiplier: float = DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    ) -> bool:
        """Return True if a minimum low-price charging window exists from now."""
        coordinator = self._coordinator
        if not prices_today and not prices_tomorrow:
            return False

        now = dt_util.utcnow()
        threshold = (
            average_threshold
            if coordinator._should_use_average_threshold(average_threshold)
            else coordinator.config.get(CONF_PRICE_THRESHOLD, DEFAULT_PRICE_THRESHOLD)
        )
        if permissive_mode_active:
            multiplier = optional_float(permissive_multiplier)
            if multiplier is None:
                _LOGGER.warning(
                    "Invalid car permissive threshold multiplier %s, not used",
                    permissive_multiplier,
                )
            elif multiplier > 1.0:
                threshold = relax_price_threshold(threshold, multiplier)

        timeline = coordinator.price_lists.purchase(
            prices_today,
            prices_tomorrow,
            transport_lookup,
            current_transport_cost,
            now,
        )
        if not timeline:
            return False

        coordinator._last_price_timeline = timeline
        coordinator._last_price_timeline_generated_at = now
        coordinator._last_price_timeline_data_hash = price_timeline_cache_key(
            coordinator,
            prices_today,
            prices_tomorrow,
            transport_lookup,
            current_transport_cost,
        )

        required = timedelta(
            hours=coordinator.config.get(
                CONF_MIN_CAR_CHARGING_DURATION, DEFAULT_MIN_CAR_CHARGING_DURATION
            )
        )
        found = self._low_price_ahead(timeline, now, threshold, required)
        _LOGGER.debug(
            "Charging window: %.1f of %.1f hours at or below %.4f €/kWh from now",
            found.total_seconds() / 3600,
            required.total_seconds() / 3600,
            threshold,
        )
        return found > timedelta(0) and found >= required

    @staticmethod
    def _low_price_ahead(
        timeline: list[PriceInterval],
        now: datetime,
        threshold: float,
        enough: timedelta,
    ) -> timedelta:
        """Return how long the price stays low from now on, without a pause."""
        ahead = [slot for slot in timeline if slot[1] > now]
        found, reached = timedelta(0), now
        # The present moment itself must be covered; after that small gaps may be.
        gap = timedelta(0)
        for start, end, price in ahead:
            if found >= enough and found > timedelta(0):
                break
            if start > reached + gap or price > threshold:
                break
            gap = timedelta(seconds=PRICE_INTERVAL_GAP_TOLERANCE_SECONDS)
            begin = max(reached, start)
            if end > begin:
                found += end - begin
                reached = end
        return found
