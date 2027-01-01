"""Car ready by a time, for the car behind another grid connection.

The planner of the first car does the work, unchanged. It gets a stand-in for the
coordinator that answers for the other connection: its contract, its month peak, its
house and its car sensors. The plan is shown and counts in the shared plan. It orders
nothing: the charger there is not controlled yet. What it learned of a session stays in
memory. The choices of the owner are kept by their switch and time.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .car_ready import CarReadyPlanner
from .connections import settings_of
from .const import (
    CAR_READY_ENTITIES,
    CONF_CAR_READY_CONNECTED_ENTITY,
    CONF_CAR_READY_KWH_PER_PERCENT,
    CONF_MAX_CAR_POWER,
    DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN,
    PRICE_INTERVAL_MINUTES,
)
from .contracts import DynamicPrice
from .convert import finite_number
from .helpers import PriceInterval
from .load_forecast import forecast
from .shared_plan import inverter_from_settings

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator
    from .site import GridConnection

_LOGGER = logging.getLogger(__name__)

CAR_FIELDS = (*CAR_READY_ENTITIES, CONF_CAR_READY_KWH_PER_PERCENT, CONF_MAX_CAR_POWER)


def car_settings_of(config: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return the extra connections with the sensors of a car."""
    return [
        item
        for item in settings_of(config)
        if item.get(CONF_CAR_READY_CONNECTED_ENTITY)
    ]


class _StandIn:
    """What the car planner asks of the coordinator, for another connection."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator, key: str) -> None:
        self._coordinator = coordinator
        self.key = key
        self.hass = coordinator.hass
        self.connection: GridConnection | None = None
        self.config: dict[str, Any] = {}
        self.data: dict[str, Any] = {}
        # One object answers for all parts.
        self.price_lists = self.decision_engine = self._smart_charging_planner = self

    # -- prices
    def purchase(
        self, today: Any, tomorrow: Any, lookup: Any, transport: Any, now: datetime
    ) -> Any:
        """Return the slots with the price of the contract there."""
        lists, contracts = self._coordinator.price_lists, self.connection.contracts

        def price(_slot: Any, raw: float, start: datetime) -> float | None:
            cost = lists._transport(lookup, transport, start, now)
            return contracts.buy_price(raw, cost, start)

        slots = lists.parse_intervals(today, tomorrow, now, price)
        return slots or self._contract_slots(price, now)

    def _contract_slots(self, price: Any, now: datetime) -> list[PriceInterval]:
        """Return today and tomorrow without the exchange list, as it may be late.

        Only when the contracts there tell every price without it. One unknown slot
        makes the whole list unknown: the plan must not choose by half of a night.
        """
        first = dt_util.start_of_local_day(dt_util.as_local(now))
        end = dt_util.as_utc(first + timedelta(days=2))
        start, step = dt_util.as_utc(first), timedelta(minutes=PRICE_INTERVAL_MINUTES)
        slots = []
        while start < end:
            contract = self.connection.contracts.at(start)
            if contract is None or isinstance(contract.buy, DynamicPrice):
                return []
            # The exchange price does not count in these contracts.
            paid = price(None, 0.0, start)
            if paid is None:
                return []
            slots.append(PriceInterval(start, start + step, paid))
            start += step
        return slots

    # -- limits
    def grid_charge_limit(self, month_peak: float | None) -> int:
        """Return the import that house and car may use there (W).

        An inverter of the shared battery there uses some of it itself.
        """
        here = self.connection
        peak = max(float(here.base_grid_setpoint), finite_number(month_peak) or 0.0)
        limit = min(
            peak * DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN, float(here.max_grid_power)
        )
        item = next(
            i for i in settings_of(self._coordinator.config) if i["key"] == self.key
        )
        inverter = inverter_from_settings(item)
        own_use = inverter.standby_kw * 1000 if inverter else 0.0
        return max(0, int(limit - own_use))

    # -- house and battery
    def setting(self, key: str) -> float:
        """Return a setting of the smart plan."""
        return self._coordinator._smart_charging_planner.setting(key)

    def _load_profile(self, now: datetime) -> Any:
        return forecast(self._coordinator.shared_plan.history_of(self.key), now)

    def _battery(self, _data: Any) -> None:
        """No battery helps this car: the shared plan divides the battery."""

    def _reserve_soc(self) -> float:
        return 0.0

    def _price_level(self, _data: Any, _now: datetime) -> None:
        return None

    async def _async_refresh_statistics(self, _now: datetime) -> None:
        """Nothing to read: the shared plan keeps the history."""


class ConnectionCars:
    """The car plans of the extra connections."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        self.planners: dict[str, CarReadyPlanner] = {
            str(item["key"]): CarReadyPlanner(_StandIn(coordinator, str(item["key"])))
            for item in car_settings_of(coordinator.config)
        }
        self.plans: dict[str, dict[str, Any]] = {}
        self._running = False

    def start(self, data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Calculate beside this update; return the last plans. Never raises."""
        if self.planners and not self._running:
            self._running = True
            try:
                self._coordinator.hass.async_create_background_task(
                    self._async_run(dict(data)), "electricity_planner other cars"
                )
            except Exception:
                self._running = False
                _LOGGER.debug("The other car plans could not start", exc_info=True)
        return self.plans

    async def _async_run(self, data: dict[str, Any]) -> None:
        try:
            for item in car_settings_of(self._coordinator.config):
                key = str(item["key"])
                if key not in self.planners:
                    continue
                try:
                    self.plans[key] = await self._async_plan(key, item, data)
                except Exception:
                    _LOGGER.debug("Car plan of %s", key, exc_info=True)
                    self.plans.pop(key, None)
        finally:
            self._running = False

    async def _async_plan(
        self, key: str, item: Mapping[str, Any], data: dict[str, Any]
    ) -> dict[str, Any]:
        connection = self._coordinator.connection_watcher.connections.get(key)
        if connection is None:
            raise ValueError("the connection is not usable")
        planner = self.planners[key]
        here = planner._coordinator
        here.connection = connection
        here.config = {
            field: item.get(field) for field in CAR_FIELDS if item.get(field)
        }
        seen = (data.get("connections") or {}).get(key) or {}
        import_w = seen.get("import_w")
        here.data = {
            **{
                name: data.get(name)
                for name in (
                    "nordpool_prices_today",
                    "nordpool_prices_tomorrow",
                    "transport_cost_lookup",
                    "transport_cost",
                )
            },
            "car_charging_power": seen.get("car_w"),
            "house_consumption": seen.get("load_w"),
            "monthly_grid_peak": seen.get("month_peak_w"),
            # Import below zero, like the main meter.
            "grid_power": None if import_w is None else -import_w,
        }
        return await planner.async_build_plan(here.data)
