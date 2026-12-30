"""Halve the charger for 15 minutes after 5 minutes of import above the month peak."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import (
    CONF_BASE_GRID_SETPOINT,
    CONF_MAX_GRID_POWER,
    CONF_MIN_CAR_CHARGING_THRESHOLD,
    DEFAULT_BASE_GRID_SETPOINT,
    DEFAULT_MAX_GRID_POWER,
    DEFAULT_MIN_CAR_CHARGING_THRESHOLD,
    PEAK_LIMIT_DURATION_MINUTES,
    PEAK_MONITORING_DURATION_MINUTES,
    PEAK_THRESHOLD_MULTIPLIER,
)
from .grid_signs import sensor_grid_import_w
from .helpers import is_in_month_peak_transition_window

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)


class CarPeakLimit:
    """Watch the import while the car charges."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        self.limited_until: datetime | None = None
        self.started_at: datetime | None = None

    def update(self, data: dict[str, Any]) -> None:
        """Follow the import; tell the engine whether the car is limited now."""
        config = self._coordinator.config
        now = dt_util.utcnow()

        # Check if hold period expired
        if self.limited_until and now >= self.limited_until:
            self.limited_until = None
            _LOGGER.debug("Car peak limit hold expired")

        # Calculate threshold (configurable % over effective peak)
        monthly_peak = data.get("monthly_grid_peak")
        base_grid_setpoint = config.get(
            CONF_BASE_GRID_SETPOINT, DEFAULT_BASE_GRID_SETPOINT
        )
        try:
            monthly_peak_value = max(0.0, float(monthly_peak or 0))
        except (TypeError, ValueError):
            monthly_peak_value = 0.0
        if is_in_month_peak_transition_window(now=now):
            monthly_peak_value = 0.0
        # Never above the connection, whatever the month peak was.
        effective_peak = min(
            max(monthly_peak_value, base_grid_setpoint),
            config.get(CONF_MAX_GRID_POWER, DEFAULT_MAX_GRID_POWER),
        )
        peak_threshold = (
            effective_peak * PEAK_THRESHOLD_MULTIPLIER if effective_peak > 0 else None
        )

        # Check current state
        grid_power = data.get("grid_power")
        car_power = data.get("car_charging_power") or 0.0
        min_car_threshold = config.get(
            CONF_MIN_CAR_CHARGING_THRESHOLD, DEFAULT_MIN_CAR_CHARGING_THRESHOLD
        )
        car_charging = car_power >= min_car_threshold
        currently_limited = bool(self.limited_until and now < self.limited_until)

        # Only monitor if car is charging, not already limited, and we have valid data
        if (
            peak_threshold
            and grid_power is not None
            and car_charging
            and not currently_limited
        ):
            # ``grid_power`` is the raw P1 sensor value.  Its opposite sign
            # from Planner setpoints is centralized in grid_signs.py.
            grid_import = sensor_grid_import_w(float(grid_power))

            if grid_import > peak_threshold:
                # Start or continue monitoring
                if self.started_at is None:
                    self.started_at = now
                    _LOGGER.debug(
                        "Grid import %.0fW > %.0fW: starting %d-minute monitoring",
                        grid_import,
                        peak_threshold,
                        PEAK_MONITORING_DURATION_MINUTES,
                    )
                else:
                    # Check if sustained for configured duration
                    exceed_duration = now - self.started_at
                    if exceed_duration >= timedelta(
                        minutes=PEAK_MONITORING_DURATION_MINUTES
                    ):
                        self.limited_until = now + timedelta(
                            minutes=PEAK_LIMIT_DURATION_MINUTES
                        )
                        self.started_at = None  # Reset monitoring
                        _LOGGER.info(
                            "Grid import %.0fW exceeded %.0fW for %d minutes. "
                            "Halving car charger limit for %d minutes.",
                            grid_import,
                            peak_threshold,
                            PEAK_MONITORING_DURATION_MINUTES,
                            PEAK_LIMIT_DURATION_MINUTES,
                        )
                        currently_limited = True
            else:
                # Dropped below threshold - reset monitoring
                if self.started_at is not None:
                    _LOGGER.debug(
                        "Grid import back below threshold (%.0fW <= %.0fW) - monitoring reset",
                        grid_import,
                        peak_threshold,
                    )
                self.started_at = None
        else:
            # Not eligible for monitoring - reset
            self.started_at = None

        # Expose minimal data
        data["car_peak_limited"] = currently_limited
        data["car_peak_limit_threshold"] = peak_threshold
