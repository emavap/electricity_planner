"""Smart grid charging: feeds live data to the optimizer and applies safeguards.

Once per price slot the planner compares the known prices, the price level of
the past days, the expected house load and the solar forecast, and decides
whether buying energy now replaces dearer energy later. Any missing input makes
the plan unavailable; the caller then uses the ordinary strategies.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from math import isfinite, pi, sin
from statistics import fmean, median
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .batteries import main_battery, main_battery_capacity, main_battery_level
from .connections import targets_of
from .const import (
    CONF_CURRENT_PRICE_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_MIN_SOC_THRESHOLD,
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_PHASE_GRID_POWER_ENTITY,
    CONF_PHASE_MODE,
    CONF_PHASES,
    CONF_SMART_CHARGE_EFFICIENCY,
    CONF_SMART_CHARGE_ENABLED,
    CONF_SMART_CHARGE_FUTURE_VALUE,
    CONF_SMART_CHARGE_HISTORY_DAYS,
    CONF_SMART_CHARGE_MAX_SOC,
    CONF_SMART_CHARGE_MIN_RUN_MINUTES,
    CONF_SMART_CHARGE_RESERVE_SOC,
    CONF_SMART_CHARGE_REST,
    CONF_SMART_CHARGE_SOLAR_CONFIDENCE,
    CONF_SMART_CHARGE_WEAR_COST,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
    CONF_SOLAR_FORECAST_TODAY_ENTITY,
    DEFAULT_MIN_SOC,
    PHASE_MODE_THREE,
    SMART_CHARGE_DEFAULTS,
    SMART_CHARGE_LIMITS,
)
from .convert import finite_number
from .helpers import is_in_month_peak_transition_window
from .input_ages import InputAges
from .shared_settings import ON, mode_of
from .site import site_from_config
from .smart_charge_optimizer import (
    RestRule,
    SmartChargeParams,
    SmartChargeSlot,
    follow_plan,
    kept_for,
    optimize,
)

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

# Prices must be known at least this far ahead, without a gap from now on.
_MIN_HORIZON = timedelta(hours=2)
# Share of the requested hourly price history that must exist.
_MIN_HISTORY_COVERAGE = 0.6
_LOAD_PROFILE_DAYS = 7
_STATISTICS_REFRESH = timedelta(hours=1)
_STATISTICS_RETRY = timedelta(minutes=5)
_STATISTICS_MAX_AGE = timedelta(hours=24)
_FORECAST_MAX_AGE = timedelta(hours=6)
# Charging is planned anyway and a later slot is only this much better (€/kWh):
# charge now, because the car or a changed forecast may take the later slot. The
# larger value for a running charge prevents switching between similar prices.
_START_TOLERANCE = 0.005
_CONTINUE_TOLERANCE = 0.01
# Never start for the last few percent: the charger tapers there and the SOC
# sensor moves in steps, which would switch charging on and off.
_START_MARGIN_SOC = 3.0
# The reserve hold ends this far above the reserve, so it does not switch on
# and off with every step of the SOC sensor.
_HOLD_RELEASE_SOC = 1.0
# Bridge a short dropout of the house load sensor.
_LOAD_MAX_AGE = timedelta(seconds=180)
# A load peak at the slot decision must not block charging for the whole slot:
# leave this much room for the battery (kW), the setpoint limits the import anyway.
_CHARGE_ROOM_KW = 0.5
# The shortest rest, and the wait after one that ended sooner or for a missing
# reading or price: what comes and goes would else move the grid power every time.
_REST_PAUSE = timedelta(minutes=30)
_METERS = (CONF_GRID_POWER_ENTITY, CONF_HOUSE_CONSUMPTION_ENTITY)
_PHASE_METERS = (CONF_PHASE_GRID_POWER_ENTITY, CONF_PHASE_CONSUMPTION_ENTITY)


class SmartChargingPlanner:
    """Decide once per price slot whether grid charging pays."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        self._statistics: dict[str, list[tuple[datetime, float]]] = {}
        self._statistics_at: datetime | None = None
        self._statistics_tried_at: datetime | None = None
        self._statistics_key: tuple[Any, ...] | None = None
        self._forecasts: dict[date, tuple[float, datetime]] = {}
        self._decision_key: tuple[Any, ...] | None = None
        self._decision: dict[str, Any] | None = None
        self._charging_since: datetime | None = None
        self._resting_since: datetime | None = None
        self._rest_from: datetime | None = None
        self._updated_at: datetime | None = None
        self._logged_problem: str | None = None
        self._holding = False
        self._reserve_failed = False
        self._load_reading: tuple[float, datetime] | None = None
        self._load_history: list[tuple[datetime, float]] = []
        self._statistics_problem: str | None = None
        # What the present decision will do; only for the explanation.
        self.schedule: dict[str, Any] | None = None

    # -- settings ---------------------------------------------------------
    @property
    def enabled(self) -> bool:
        """Return whether the user switched smart charging on."""
        return self._coordinator.config.get(CONF_SMART_CHARGE_ENABLED) is True

    @property
    def rest_enabled(self) -> bool:
        """Return whether the battery may rest while power is cheap.

        Not with shared targets: they decide themselves what the battery gives.
        """
        # Their settings are only in the entry, not in the config of the planner.
        return (
            self._coordinator.config.get(CONF_SMART_CHARGE_REST) is True
            and mode_of(targets_of(self._coordinator.entry)) != ON
        )

    def setting(self, key: str) -> float:
        """Return a setting inside its allowed range, or its default."""
        value = finite_number(self._coordinator.config.get(key))
        if value is None:
            return float(SMART_CHARGE_DEFAULTS[key])
        low, high = SMART_CHARGE_LIMITS[key][:2]
        return min(float(high), max(float(low), value))

    # -- plan -------------------------------------------------------------
    async def async_build_plan(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return the plan for this cycle; never raises."""
        holding = self._holding
        # First of all, so that no other end of a rest hides a missing reading.
        now = dt_util.utcnow()
        self._follow_rest(now)
        if self._resting_since is not None and not await self._rest_readings(data, now):
            self._pause_rest(now)
        if not self.enabled:
            self._stop()
            self._logged_problem = None
            plan = {
                "enabled": False,
                "available": False,
                "charge": False,
                "reason": "Smart grid charging is switched off",
            }
            return self._with_reserve(plan, data, holding)
        try:
            plan = await self._async_plan(data)
        except Exception:
            _LOGGER.exception("Smart grid charging failed; using the ordinary rules")
            plan = self._unavailable("internal error, see the log")
        problem = None if plan["available"] else plan["reason"]
        if problem and problem != self._logged_problem:
            _LOGGER.warning("%s", problem)
        self._logged_problem = problem
        return plan if plan["available"] else self._with_reserve(plan, data, holding)

    def _with_reserve(
        self, plan: dict[str, Any], data: dict[str, Any], holding: bool
    ) -> dict[str, Any]:
        """Keep the reserve for load peaks also when there is no smart plan.

        Never raises: without a reserve the ordinary rules still work.
        """
        try:
            battery = self._battery(data)
            load = self._house_load(data, dt_util.utcnow())
            if battery is not None:
                self._holding = holding
                plan.update(self._hold(battery["soc"], load))
            self._reserve_failed = False
        except Exception:
            if not self._reserve_failed:
                _LOGGER.exception("The reserve for load peaks could not be calculated")
            self._reserve_failed = True
        return plan

    def _stop(self) -> None:
        self._holding = False
        self._decision = None
        self._decision_key = None
        self._charging_since = None
        self.schedule = None

    def _unavailable(self, problem: str) -> dict[str, Any]:
        self._pause_rest(dt_util.utcnow())
        self._stop()
        return {
            "enabled": True,
            "available": False,
            "charge": False,
            "reason": f"Smart grid charging uses the ordinary rules: {problem}",
        }

    async def _async_plan(self, data: dict[str, Any]) -> dict[str, Any]:
        now = dt_util.utcnow()
        battery = self._battery(data)
        if battery is None:
            return self._unavailable("battery level or capacity unavailable")
        load = self._house_load(data, now)
        soc = battery["soc"]
        maximum = self.setting(CONF_SMART_CHARGE_MAX_SOC)

        slots = self._price_slots(data, now)
        if not slots or slots[-1][1] - now < _MIN_HORIZON:
            return self._unavailable("fewer than two hours of prices are known")
        await self._async_refresh_statistics(now)
        # Forecasts are read every cycle, so a short outage can be bridged.
        solar = await self._async_solar(now)

        key = (
            slots[0][0],
            battery["entity_id"],
            battery["capacity"],
            *(self.setting(name) for name in SMART_CHARGE_DEFAULTS),
        )
        may_rest = await self._may_rest(data, now)
        if may_rest:
            # Prices can change or be added within the slot; without rest the
            # decision of the slot stays, as it always did.
            key += ("rest", tuple(slots))
        car_plan = data.get("car_ready_plan") or {}
        car_slots = car_plan.get("slots") or {}
        if car_plan.get("control"):
            # The house battery plans around the car, so a new car plan counts.
            key += (tuple((start, car_slots[start][1] > 0) for start in car_slots),)
        if self._decision is None or key != self._decision_key:
            if isinstance(solar, str):
                return self._unavailable(solar)
            decision = await self._async_decide(
                data, now, battery, slots, solar, load, may_rest
            )
            if isinstance(decision, str):
                return self._unavailable(decision)
            self._decision = decision
            self._decision_key = key
        plan = dict(self._decision)
        if plan["charge"] and soc >= maximum:
            plan["charge"] = False
            plan["reason"] = (
                f"Smart: battery {soc:.0f}% reached the {maximum:.0f}% maximum"
            )
            # Remember it for the rest of the slot, a small dip must not restart.
            self._decision = dict(plan)
        if plan["charge"] and car_plan.get("battery_help_w"):
            plan["charge"] = False
            plan["reason"] = "Smart: paused, the battery is helping the car"
        if not plan["charge"]:
            self._charging_since = None
        elif self._charging_since is None:
            self._charging_since = now
        plan["battery_soc"] = round(soc, 1)
        plan.update(self._hold(soc, load))
        if "rest" in plan:
            # At the reserve the old rule holds.
            plan["rest"] = plan["rest"] and not plan["hold"]
        return plan

    def _follow_rest(self, now: datetime) -> None:
        """Learn from the last update whether the battery rested.

        What ends a rest does not matter: the plan, a choice by hand or selling. One
        that ends before its shortest time is followed by the wait, so a rest starts
        at most once per half hour.
        """
        last, self._updated_at = self._updated_at or now, now
        if (self._coordinator.data or {}).get("battery_rest"):
            self._resting_since = self._resting_since or last
        elif self._resting_since is not None:
            if last - self._resting_since < _REST_PAUSE:
                self._pause_rest(last)
            self._resting_since = None

    async def _may_rest(self, data: dict[str, Any], now: datetime) -> bool:
        """Return whether rest may be weighed; if not, all is as with rest off."""
        if not self.rest_enabled or (data.get("car_ready_plan") or {}).get(
            "battery_help_w"
        ):
            return False
        waited = self._rest_from is None or now >= self._rest_from
        return waited and await self._rest_readings(data, now)

    async def _rest_readings(self, data: dict[str, Any], now: datetime) -> bool:
        """Return whether everything is there that a rest needs.

        Rest asks power from the grid, so the grid meter and the house use must be
        numbers and young enough, and the battery must have a level. That has no
        highest age: it may only report when it changes, and in a rest it stands
        still. Prices must be known far enough ahead.
        """
        coordinator = self._coordinator
        sources = [(coordinator.config, _METERS)]
        if coordinator.config.get(CONF_PHASE_MODE) == PHASE_MODE_THREE:
            phases = (coordinator.config.get(CONF_PHASES) or {}).values()
            sources = [(phase or {}, _PHASE_METERS) for phase in phases]
        entities = [s[key] for s, keys in sources for key in keys if s.get(key)]
        # A level that is bridged after a dropout does not count.
        levels = [i for i in data.get("battery_soc") or () if not i.get("soc_held")]
        ages = InputAges(coordinator.hass, coordinator.config)
        values = [data.get("grid_power"), data.get("house_consumption")]
        values.append(main_battery_level(coordinator.config, levels))
        values += [await coordinator._get_state_value(entity) for entity in entities]
        try:
            slots = self._price_slots(data, now)
        except Exception:
            # The plan itself fails on the same prices, and says so.
            return False
        return (
            all(finite_number(value) is not None for value in values)
            and not any(ages.too_old(entity, now) for entity in entities)
            and not data.get("main_battery_wrong")
            and bool(slots)
            and slots[-1][1] - now >= _MIN_HORIZON
        )

    def _pause_rest(self, now: datetime) -> None:
        """After a rest that ended for something missing, wait before the next.

        A sensor that comes and goes would else move the grid power every time.
        """
        if self._resting_since is not None:
            self._rest_from = now + _REST_PAUSE

    def _reserve_soc(self) -> float:
        """Return the level kept for load peaks, never below the battery minimum."""
        minimum = finite_number(
            self._coordinator.config.get(CONF_MIN_SOC_THRESHOLD, DEFAULT_MIN_SOC)
        )
        reserve = max(self.setting(CONF_SMART_CHARGE_RESERVE_SOC), minimum or 0.0)
        return min(reserve, self.setting(CONF_SMART_CHARGE_MAX_SOC))

    def _house_load(self, data: dict[str, Any], now: datetime) -> float | None:
        """Return the house load (W), bridging a short sensor dropout."""
        load = finite_number(data.get("house_consumption"))
        if load is not None:
            self._load_reading = (max(0.0, load), now)
        reading = self._load_reading
        if reading is None or now - reading[1] > _LOAD_MAX_AGE:
            return None
        return reading[0]

    def _hold(self, soc: float, load: float | None) -> dict[str, Any]:
        """Return whether the battery should rest to keep its peak reserve."""
        if load is None:
            # The reserve must not go because a sensor is silent: use the load that
            # is usual at this hour.
            now = dt_util.utcnow()
            usual = self._load_profile(now)
            load = usual(now) * 1000 if usual else None
        reserve = self._reserve_soc()
        limit = reserve + (_HOLD_RELEASE_SOC if self._holding else 0.0)
        self._holding = (
            self.setting(CONF_SMART_CHARGE_RESERVE_SOC) >= reserve
            and soc <= limit
            and load is not None
        )
        return {
            "hold": self._holding,
            "hold_load_w": load,
            "hold_reason": f"keeping {reserve:.0f}% for load peaks",
        }

    def _battery(self, data: dict[str, Any]) -> dict[str, Any] | None:
        """Return the main battery, or None without its capacity or level."""
        config = self._coordinator.config
        capacity = main_battery_capacity(config)
        level = main_battery_level(config, data.get("battery_details"))
        if not capacity or capacity < 0 or level is None:
            return None
        return {"entity_id": main_battery(config), "capacity": capacity, "soc": level}

    def _price_slots(
        self, data: dict[str, Any], now: datetime
    ) -> list[tuple[datetime, datetime, float, float]]:
        """Return gap-free (start, end, buy, feed-in) slots from now on."""
        coordinator = self._coordinator
        prices = (
            data.get("nordpool_prices_today"),
            data.get("nordpool_prices_tomorrow"),
        )
        buy = coordinator.price_lists.purchase(
            *prices, data.get("transport_cost_lookup"), data.get("transport_cost"), now
        )
        feedin = {
            start: price
            for start, _, price in coordinator.price_lists.feed_in(*prices, now)
        }
        slots: list[tuple[datetime, datetime, float, float]] = []
        for start, end, price in buy:
            if end <= now:
                continue
            value = finite_number(price)
            expected_start = slots[-1][1] if slots else None
            if value is None or (
                start > now if expected_start is None else start != expected_start
            ):
                break
            slots.append((start, end, value, finite_number(feedin.get(start)) or 0.0))
        return slots

    async def _async_decide(
        self,
        data: dict[str, Any],
        now: datetime,
        battery: dict[str, Any],
        slots: list[tuple[datetime, datetime, float, float]],
        solar: dict[date, float],
        live_load: float | None,
        may_rest: bool,
    ) -> dict[str, Any] | str:
        coordinator = self._coordinator
        level = self._price_level(data, now)
        if level is None:
            return self._statistics_problem or "not enough price history yet"
        if live_load is None:
            return "house consumption unavailable"
        profile = self._load_profile(now)
        if profile is None:
            return self._statistics_problem or "not enough house load history yet"

        grid_limit = coordinator.decision_engine.grid_charge_limit(
            data.get("monthly_grid_peak")
        )
        car_kw = max(0.0, finite_number(data.get("car_charging_power")) or 0.0) / 1000
        max_charge_kw = (
            float(site_from_config(coordinator.config).main.max_battery_power) / 1000
        )
        room = min(max_charge_kw, grid_limit / 1000 - car_kw) - _CHARGE_ROOM_KW
        load_now = min(live_load / 1000, max(profile(now), room))
        confidence = self.setting(CONF_SMART_CHARGE_SOLAR_CONFIDENCE) / 100
        # This month's peak no longer counts after the month ends, so later slots
        # get the lower import limit of a new month.
        new_month_limit = coordinator.decision_engine.grid_charge_limit(None)
        month = dt_util.as_local(now).month
        # Below its minimum price the planner stops the export, so surplus sun is
        # then worth nothing, not less than nothing.
        minimum_feedin = coordinator.decision_engine.feedin_threshold
        model: list[SmartChargeSlot] = []
        car_slots = (data.get("car_ready_plan") or {}).get("slots") or {}
        for index, (start, end, buy_price, feedin_price) in enumerate(slots):
            begin = max(start, now)
            car_grid, car_help = car_slots.get(dt_util.as_utc(start), (0.0, 0.0))
            hours = (end - begin).total_seconds() / 3600
            sun = self._solar_kwh(begin, end, solar) * confidence / hours
            load = load_now if index == 0 else profile(start)
            other_month = dt_util.as_local(start).month != month
            late = index > 0 and is_in_month_peak_transition_window(now=start)
            model.append(
                SmartChargeSlot(
                    hours,
                    buy_price,
                    feedin_price if feedin_price >= minimum_feedin else 0.0,
                    load + car_help,
                    sun,
                    # Next to a car that uses the battery there is no room to charge.
                    max(
                        0.0 if index else car_kw,
                        grid_limit / 1000 if car_help > 0 else car_grid,
                    ),
                    (new_month_limit if other_month or late else grid_limit) / 1000,
                )
            )

        maximum = self.setting(CONF_SMART_CHARGE_MAX_SOC)
        params = SmartChargeParams(
            capacity_kwh=battery["capacity"],
            reserve_soc=self._reserve_soc(),
            max_soc=maximum,
            efficiency=self.setting(CONF_SMART_CHARGE_EFFICIENCY) / 100,
            wear_cost=self.setting(CONF_SMART_CHARGE_WEAR_COST),
            max_charge_kw=max_charge_kw,
            grid_limit_kw=grid_limit / 1000,
            future_price=level * self.setting(CONF_SMART_CHARGE_FUTURE_VALUE) / 100,
        )
        soc = battery["soc"]
        rule = self._rest_rule(slots[0][0]) if may_rest else ()
        result = await coordinator.hass.async_add_executor_job(
            optimize,
            battery["capacity"] * soc / 100,
            model,
            params,
            *rule,
        )
        decision = self._decision_from(result, now, soc, maximum, slots, level)
        for allowed in rule:
            self._add_rest(decision, result, allowed)
        self.schedule = self._schedule(decision, result, soc, slots, model, params)
        return decision

    def _rest_rule(self, start: datetime) -> tuple[RestRule, ...]:
        """Return the rule for rest, with the rest that runs."""
        running = None
        minimum = self.setting(CONF_SMART_CHARGE_MIN_RUN_MINUTES) / 60
        if self._resting_since is not None:
            running = max(0.0, (start - self._resting_since).total_seconds() / 3600)
            if self._decision_key and self._decision_key[0] == start:
                # Decided again in this slot, so with other prices: nothing has to
                # be finished.
                running = max(running, minimum)
        return (RestRule(minimum, running),)

    @staticmethod
    def _add_rest(decision: dict[str, Any], result: Any, rule: RestRule) -> None:
        """Add to a decision whether the battery rests."""
        if result.rest and rule.unfinished:
            # Also a charge waits for the end of a short rest.
            decision["charge"] = False
        decision["rest"] = result.rest and not decision["charge"]
        if decision["rest"]:
            decision["reason"] = (
                "Smart: the battery rests, later hours are dearer "
                f"({decision['current_price']:.3f}€/kWh now, usual level "
                f"{decision['usual_price']:.3f}€/kWh)"
            )

    def _schedule(
        self,
        decision: dict[str, Any],
        result: Any,
        soc: float,
        slots: list[tuple[datetime, datetime, float, float]],
        model: list[SmartChargeSlot],
        params: SmartChargeParams,
    ) -> dict[str, Any] | None:
        """Return times, levels, energy and money of this decision; never raises."""
        try:
            percent = params.capacity_kwh / 100
            planned = set(result.charge_slots) - {0}
            if decision["charge"]:
                planned.add(0)
            energy = soc * percent
            rows, cost = follow_plan(
                energy,
                model,
                params,
                planned,
                (
                    energy
                    if 0 in planned and self._charging_since is not None
                    else (params.max_soc - _START_MARGIN_SOC) * percent
                ),
                {*result.rest_slots} - {0} | ({0} if decision.get("rest") else set()),
            )
            without = follow_plan(energy, model, params, ())[1]
            kept = None
            if decision.get("rest"):
                kept = kept_for(energy, model, params, planned, {0, *result.rest_slots})
            return {
                "rows": [
                    {
                        "start": slots[number][0],
                        "end": slots[number][1],
                        "price": slots[number][2],
                        "soc_before": before / percent,
                        "soc_after": after / percent,
                        "kwh": bought,
                    }
                    for number, before, after, bought in rows
                ],
                "benefit_eur": without - cost,
                **(
                    {}
                    if kept is None
                    else {"kept_for": (slots[kept][0], slots[kept][2])}
                ),
                "prices": self._price_summary(slots, params),
            }
        except Exception:
            _LOGGER.debug("No schedule for the explanation", exc_info=True)
            return None

    @staticmethod
    def _price_summary(
        slots: list[tuple[datetime, datetime, float, float]], params: SmartChargeParams
    ) -> dict[str, float]:
        """Return the numbers that explain why no charge is planned (€/kWh)."""
        hours: dict[datetime, list[float]] = {}
        for start, _end, price, _feedin in slots:
            hours.setdefault(start.replace(minute=0), []).append(price)
        prices = [slot[2] for slot in slots]
        return {
            "cheapest": min(prices),
            "with_losses": (min(prices) + params.wear_cost) / params.efficiency,
            "dearest": max(prices),
            "dearest_hour": max(fmean(items) for items in hours.values()),
        }

    def _decision_from(
        self,
        result: Any,
        now: datetime,
        soc: float,
        maximum: float,
        slots: list[tuple[datetime, datetime, float, float]],
        level: float,
    ) -> dict[str, Any]:
        price = slots[0][2]
        running = self._charging_since is not None
        context = f"{price:.3f}€/kWh now, usual level {level:.3f}€/kWh"
        tolerance = _CONTINUE_TOLERANCE if running else _START_TOLERANCE
        charge = result.charge or (
            bool(result.charge_slots) and result.gain_per_kwh >= -tolerance
        )
        if charge and not running and soc > maximum - _START_MARGIN_SOC:
            charge = False
            reason = f"Smart: battery {soc:.0f}% is full enough ({context})"
        elif charge:
            reason = f"Smart: charging pays, up to about {result.target_soc:.0f}% ({context})"
        else:
            minimum = timedelta(minutes=self.setting(CONF_SMART_CHARGE_MIN_RUN_MINUTES))
            # Counted from the slot boundary: decisions fall seconds after it.
            elapsed = slots[0][0] - self._charging_since if running else minimum
            if elapsed < minimum - timedelta(minutes=1) and price <= level:
                charge = True
                reason = f"Smart: finishing the minimum charging time ({context})"
            elif result.charge_slots:
                start = dt_util.as_local(slots[result.charge_slots[0]][0])
                reason = (
                    f"Smart: waiting for a better moment, from {start:%a %H:%M} "
                    f"({context})"
                )
            else:
                reason = f"Smart: charging does not pay ({context})"
        return {
            "enabled": True,
            "available": True,
            "charge": charge,
            "reason": reason,
            "target_soc": round(result.target_soc, 1),
            "saving_now_per_kwh": (
                round(result.gain_per_kwh, 4) if isfinite(result.gain_per_kwh) else None
            ),
            "usual_price": round(level, 4),
            "current_price": round(price, 4),
            "next_charge_start": (
                dt_util.as_local(slots[result.charge_slots[0]][0]).isoformat()
                if result.charge_slots
                else None
            ),
            "planned_slots": len(result.charge_slots),
            "known_until": dt_util.as_local(slots[-1][1]).isoformat(),
            "decided_at": dt_util.as_local(now).isoformat(),
        }

    # -- history ----------------------------------------------------------
    async def _async_refresh_statistics(self, now: datetime) -> None:
        config = self._coordinator.config
        price_entity = config.get(CONF_CURRENT_PRICE_ENTITY)
        load_entities = self._load_entities()
        days = max(self.setting(CONF_SMART_CHARGE_HISTORY_DAYS), _LOAD_PROFILE_DAYS)
        key = (price_entity, load_entities, days)
        if key != self._statistics_key:
            self._statistics = {}
            self._load_history = []
            self._statistics_problem = None
            self._statistics_at = self._statistics_tried_at = None
            self._statistics_key = key
        fresh = self._statistics_at and now - self._statistics_at < _STATISTICS_REFRESH
        tried = (
            self._statistics_tried_at
            and now - self._statistics_tried_at < _STATISTICS_RETRY
        )
        if fresh or tried:
            return
        if not price_entity or not load_entities:
            self._statistics_problem = "no price or house consumption sensor configured"
            return
        self._statistics_tried_at = now
        try:
            statistics = await self._async_read_statistics(
                {price_entity, *load_entities}, now - timedelta(days=days), now
            )
        except Exception as err:
            self._statistics_problem = f"reading hourly statistics failed ({err})"
            return
        missing = [
            entity_id
            for entity_id in (price_entity, *load_entities)
            if not statistics.get(entity_id)
        ]
        if missing:
            self._statistics_problem = "no hourly statistics for " + ", ".join(missing)
            return
        self._statistics_problem = None
        self._statistics = statistics
        self._statistics_at = now
        # Three-phase installations have one load sensor per phase.
        series = [dict(statistics[entity_id]) for entity_id in load_entities]
        self._load_history = [
            (hour, sum(values[hour] for values in series))
            for hour in sorted(set.intersection(*(set(values) for values in series)))
        ]

    def _load_entities(self) -> tuple[str, ...]:
        """Return the configured house load sensors."""
        config = self._coordinator.config
        if self._coordinator.phase_mode == PHASE_MODE_THREE:
            phases = self._coordinator.phase_configs or {}
            return tuple(
                entity_id
                for phase in phases.values()
                if (entity_id := phase.get(CONF_PHASE_CONSUMPTION_ENTITY))
            )
        entity_id = config.get(CONF_HOUSE_CONSUMPTION_ENTITY)
        return (entity_id,) if entity_id else ()

    async def _async_read_statistics(
        self, entity_ids: set[str], start: datetime, end: datetime
    ) -> dict[str, list[tuple[datetime, float]]]:
        """Read hourly means from Home Assistant's long-term statistics."""
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        hass = self._coordinator.hass
        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            start,
            end,
            entity_ids,
            "hour",
            {"power": "W"},
            {"mean"},
        )
        result: dict[str, list[tuple[datetime, float]]] = {}
        for entity_id, items in rows.items():
            values = []
            for item in items:
                mean = finite_number(item.get("mean"))
                if mean is not None:
                    values.append((dt_util.utc_from_timestamp(item["start"]), mean))
            result[entity_id] = values
        return result

    def _recent(
        self, rows: list[tuple[datetime, float]], now: datetime
    ) -> list[tuple[datetime, float]]:
        """Return the rows unless they were read too long ago."""
        if self._statistics_at is None or (
            now - self._statistics_at > _STATISTICS_MAX_AGE
        ):
            return []
        return rows

    def _price_level(self, data: dict[str, Any], now: datetime) -> float | None:
        """Return the median all-in price of the past days."""
        coordinator = self._coordinator
        config = coordinator.config
        days = self.setting(CONF_SMART_CHARGE_HISTORY_DAYS)
        start = now - timedelta(days=days)
        contracts = site_from_config(config).main.contracts
        lookup = data.get("transport_cost_lookup")
        rows = self._statistics.get(config.get(CONF_CURRENT_PRICE_ENTITY) or "", [])
        prices = []
        for hour, raw in self._recent(rows, now):
            if hour < start:
                continue
            transport = coordinator._resolve_transport_cost(
                lookup, hour, reference_now=now
            )
            if transport is None:
                transport = finite_number(data.get("transport_cost")) or 0.0
            price = contracts.buy_price(raw, transport, hour)
            if price is not None:
                prices.append(price)
        if len(prices) < days * 24 * _MIN_HISTORY_COVERAGE:
            return None
        return median(prices)

    def _load_profile(self, now: datetime) -> Any:
        """Return a function giving the usual house load (kW) at a time."""
        start = now - timedelta(days=_LOAD_PROFILE_DAYS)
        by_hour: dict[int, list[float]] = {}
        values: list[float] = []
        for hour, watts in self._recent(self._load_history, now):
            if hour < start:
                continue
            load = max(0.0, watts) / 1000
            by_hour.setdefault(dt_util.as_local(hour).hour, []).append(load)
            values.append(load)
        if len(values) < 24:
            return None
        average = fmean(values)
        means = {hour: fmean(items) for hour, items in by_hour.items()}
        return lambda when: means.get(dt_util.as_local(when).hour, average)

    # -- solar ------------------------------------------------------------
    async def _async_solar(self, now: datetime) -> dict[date, float] | str:
        """Return the forecast per local day (kWh), or the problem."""
        coordinator = self._coordinator
        today = dt_util.as_local(now).date()
        self._forecasts = {
            day: item for day, item in self._forecasts.items() if day >= today
        }
        entities = (
            (today, CONF_SOLAR_FORECAST_TODAY_ENTITY),
            (today + timedelta(days=1), CONF_SOLAR_FORECAST_ENTITY_TOMORROW),
        )
        result: dict[date, float] = {}
        for day, key in entities:
            entity_id = coordinator.config.get(key)
            if not entity_id:
                return "solar forecast sensors for today and tomorrow are needed"
            value = finite_number(await coordinator._get_state_value(entity_id))
            if (
                day == today
                and day in self._forecasts
                and self._from_yesterday(entity_id, day)
            ):
                # Shortly after midnight the sensor still shows yesterday's total;
                # the value stored as "tomorrow" is the right one.
                value = None
            if value is not None and value >= 0:
                self._forecasts[day] = (value, now)
            stored = self._forecasts.get(day)
            if stored is None or now - stored[1] > _FORECAST_MAX_AGE:
                return "solar forecast unavailable"
            result[day] = stored[0]
        return result

    def _from_yesterday(self, entity_id: str, today: date) -> bool:
        """Return whether a sensor has not been written since midnight."""
        state = self._coordinator.hass.states.get(entity_id)
        written = getattr(state, "last_reported", None) or getattr(
            state, "last_updated", None
        )
        return written is not None and dt_util.as_local(written).date() < today

    def _solar_kwh(
        self, start: datetime, end: datetime, forecast: dict[date, float]
    ) -> float:
        """Return the forecast energy between two moments of one day."""
        day = dt_util.as_local(start).date()
        energy = forecast.get(day, 0.0)
        if energy <= 0:
            return 0.0
        sunrise, sunset = self._daylight(day)
        length = (sunset - sunrise).total_seconds()
        if length <= 0:
            return 0.0

        def share(moment: datetime) -> float:
            position = (moment - sunrise).total_seconds() / length
            # Integral of sin², which is flatter near sunrise and sunset.
            position = min(1.0, max(0.0, position))
            return position - sin(2 * pi * position) / (2 * pi)

        return energy * (share(end) - share(start))

    def _daylight(self, day: date) -> tuple[datetime, datetime]:
        """Return sunrise and sunset, or a fixed day when unknown."""
        try:
            from homeassistant.helpers.sun import get_astral_event_date

            sunrise = get_astral_event_date(self._coordinator.hass, "sunrise", day)
            sunset = get_astral_event_date(self._coordinator.hass, "sunset", day)
            if sunrise and sunset:
                return sunrise, sunset
        except Exception as err:
            _LOGGER.debug("Sunrise and sunset unavailable: %s", err)
        midnight = dt_util.start_of_local_day(day)
        return midnight + timedelta(hours=8), midnight + timedelta(hours=18)
