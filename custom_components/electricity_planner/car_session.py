"""The running car charge: what is kept between updates and over a restart."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import (
    CONF_CAR_READY_CONNECTED_ENTITY,
    CONF_MIN_CAR_CHARGING_THRESHOLD,
    DEFAULT_MIN_CAR_CHARGING_THRESHOLD,
)

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

# So long the last power of a charging car stands in for a missing reading.
_POWER_BRIDGE = timedelta(minutes=30)
# A charge that ran this recently goes on after a restart.
_MAX_AGE = timedelta(minutes=30)
# While the car draws power, the stored time is renewed this often.
_REFRESH = timedelta(minutes=5)


class CarSession:
    """Remember a car charge from the grid."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        # A solar-only session is authorized but is not a grid session: it must
        # still pass the minimum-window check before it may import.
        self.from_grid = False
        # The running charge as stored: its price limit and when the car last drew
        # power. None without a charge from the grid.
        self.stored: dict[str, Any] | None = None
        # The car started on the fallback limit, before the 24-hour average was
        # known. That limit is not kept; the average is, as soon as it is known.
        self._lock_pending = False
        # A charge from before a restart, until the plug and a price are known.
        self._restored = False
        self._power_seen: tuple[float, datetime] | None = None

    @property
    def _least_power(self) -> float:
        return self._coordinator.config.get(
            CONF_MIN_CAR_CHARGING_THRESHOLD, DEFAULT_MIN_CAR_CHARGING_THRESHOLD
        )

    def _plug(self) -> tuple[str | None, str | None]:
        """Return the entity that knows whether the car is connected, and its state."""
        entity_id = self._coordinator.config.get(CONF_CAR_READY_CONNECTED_ENTITY)
        state = self._coordinator.hass.states.get(entity_id) if entity_id else None
        return entity_id, state.state if state is not None else None

    def _draws_power(self, data: dict[str, Any]) -> bool:
        return (data.get("car_charging_power") or 0.0) >= self._least_power

    def bridge_power(self, power: float | None) -> float | None:
        """Keep the last power of a charging car while its reading is missing.

        Counted as 0 W the grid would stop feeding the car, and the house battery
        would do it. The bridge ends with the permission, the cable or the time.
        """
        now = dt_util.utcnow()
        if power is not None:
            self._power_seen = (power, now)
            return power
        if self._power_seen is None:
            return None
        last, seen_at = self._power_seen
        if (
            last < self._least_power
            or now - seen_at > _POWER_BRIDGE
            or not self.from_grid
            or self._plug()[1] == "off"
        ):
            return None
        return last

    def restore(self, stored: Any) -> None:
        """Go on with a charge that was running shortly before the restart."""
        if stored is None:
            return
        if not isinstance(stored, dict):
            raise ValueError("car charge")
        limit, seen = stored.get("limit"), stored.get("charging_at")
        charging_at = dt_util.parse_datetime(seen) if isinstance(seen, str) else None
        if (
            not isinstance(limit, (int, float))
            or not isfinite(limit)
            or charging_at is None
        ):
            raise ValueError("car charge")
        charging_at = dt_util.as_utc(charging_at)
        if not timedelta(0) <= dt_util.utcnow() - charging_at <= _MAX_AGE:
            return
        self.from_grid = self._restored = True
        self.stored = {"limit": limit, "charging_at": charging_at.isoformat()}

    def before_decision(
        self, data: dict[str, Any], threshold: float, fallback_threshold: bool
    ) -> None:
        """Drop a restored charge when the car was unplugged; settle its limit."""
        if self._restored:
            entity_id, plug = self._plug()
            if plug == "off" and not self._draws_power(data):
                self.from_grid = self._restored = False
                data["car_charging_locked_threshold"] = None
            elif data.get("current_price") is not None and (
                not entity_id or plug == "on"
            ):
                self._restored = False
        if self._lock_pending and not fallback_threshold:
            data["car_charging_locked_threshold"] = threshold
            self._lock_pending = False
        data["previous_car_charging"] = self.from_grid

    def after_decision(
        self,
        data: dict[str, Any],
        charging: bool,
        solar_only: bool,
        fallback_threshold: bool,
    ) -> None:
        """Remember whether the car now charges from the grid, and at what limit."""
        from_grid = charging and not solar_only
        if self._restored and data.get("current_price") is None:
            # Just restarted and no price yet: this says nothing about the car.
            from_grid = True
        if not from_grid:
            self._lock_pending = False
        elif not self.from_grid and fallback_threshold:
            data["car_charging_locked_threshold"] = None
            self._lock_pending = True
        self.from_grid = from_grid
        self.stored = self._to_store(data)

    def _to_store(self, data: dict[str, Any]) -> dict[str, Any] | None:
        """Return what a restart needs to go on with the running charge."""
        limit = data.get("car_charging_locked_threshold")
        if not self.from_grid or limit is None:
            return None
        if not self._draws_power(data):
            return {**self.stored, "limit": limit} if self.stored else None
        now = dt_util.utcnow()
        if self.stored and self.stored["limit"] == limit:
            seen = dt_util.parse_datetime(self.stored["charging_at"])
            if seen is not None and timedelta(0) <= now - seen < _REFRESH:
                return self.stored
        return {"limit": limit, "charging_at": now.isoformat()}
