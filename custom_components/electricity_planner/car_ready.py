"""Car ready by a time: a charging plan for one session.

While switched on, the plan alone decides when the car may charge from the grid.
It takes the cheapest price slots before the chosen time that fit within the
import limit, and lets the house battery add power when that is needed or
cheaper. It switches itself off when the session ends.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from statistics import fmean
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .car_ready_optimizer import CarPlan, CarSlot, cost_at_once, plan_car
from .const import (
    CAR_READY_ENTITIES,
    CONF_CAR_READY_CHARGER_ENTITY,
    CONF_CAR_READY_CONNECTED_ENTITY,
    CONF_CAR_READY_ENERGY_ENTITY,
    CONF_CAR_READY_KWH_PER_PERCENT,
    CONF_CAR_READY_LIMIT_ENTITY,
    CONF_CAR_READY_LOCATION_ENTITY,
    CONF_CAR_READY_REPORT_ENTITY,
    CONF_CAR_READY_SCHEDULE_END_ENTITY,
    CONF_CAR_READY_SCHEDULE_ENTITY,
    CONF_CAR_READY_SCHEDULE_START_ENTITY,
    CONF_CAR_READY_SOC_ENTITY,
    CONF_MAX_BATTERY_POWER,
    CONF_MAX_CAR_POWER,
    CONF_SMART_CHARGE_EFFICIENCY,
    CONF_SMART_CHARGE_FUTURE_VALUE,
    CONF_SMART_CHARGE_WEAR_COST,
    DEFAULT_CAR_READY_KWH_PER_PERCENT,
    DEFAULT_CAR_READY_TIME,
    DEFAULT_MAX_BATTERY_POWER,
    DEFAULT_MAX_CAR_POWER,
)
from .convert import finite_number
from .defaults import DEFAULT_SYSTEM_LIMITS
from .grid_signs import sensor_grid_import_w
from .helpers import is_in_month_peak_transition_window

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

_SLOT = timedelta(minutes=15)
# The charger must report "no car" this long before the session ends.
_UNPLUGGED_AFTER = timedelta(minutes=3)
# Arming the charger takes a moment after plugging in.
_BLOCKED_AFTER = timedelta(minutes=2)
# Charging allowed, but no power for this long: finished, or something blocks it.
_IDLE_AFTER = timedelta(minutes=10)
# Below its limit the car counts as finished after this long without power.
_STOPPED_AFTER = timedelta(minutes=30)
_CHARGING_W = 100.0
# Once started or stopped, stay so for this long.
_MIN_RUN = timedelta(minutes=30)
# A battery report younger than this is current; older ones are counted on.
_FRESH_REPORT = timedelta(minutes=15)
# Reports shortly before arrival can seed the session's meter estimate.
_PRE_PLUG_REPORT_MAX_AGE = timedelta(minutes=30)
# Give the first car report time to arrive before starting a paid fallback run.
_WAIT_FOR_FIRST_REPORT = timedelta(minutes=15)
_FIRST_REPORT_DEADLINE_MARGIN = timedelta(hours=3)
# After a start of Home Assistant the prices can come later than the car.
_WAIT_FOR_PRICES = timedelta(minutes=5)
# Report age is informational; it does not invalidate a parked car's level.
_REPORT_SILENCE = timedelta(hours=6)
# Measured car power / allowed power: chargers work in whole amperes.
_ACHIEVED = 0.92
_ACHIEVED_RANGE = (0.6, 1.0)
# The combined power sensor reads a little low compared with the charger meter.
_POWER_TO_METER = 1.05
# Above this level a car may charge slower; plan 20% more time for that part.
_TAPER_SOC = 90.0
_TAPER_EXTRA = 0.2
# Level assumed for a car without a usable battery reading.
_UNKNOWN_SOC = 20.0
_UNKNOWN_LIMIT = 90.0
# Share of the configured battery power counted on for house and car together.
_BATTERY_SHARE = 0.9
# Battery power kept free for a sudden house load, so it does not reach the grid.
_HOUSE_JUMP_W = 1000.0
# Import above the limit for this long while the battery should help: it does not.
_IMPORT_TOLERANCE = 1.1
_IMPORT_TRIP = timedelta(seconds=60)
_HELP_PAUSE = timedelta(minutes=15)
_MIN_HELP_W = 200


def _when(value: Any) -> datetime | None:
    """Parse a stored or reported moment; without a time zone it is local."""
    if isinstance(value, datetime):
        parsed: datetime | None = value
    else:
        parsed = dt_util.parse_datetime(str(value)) if value else None
    return None if parsed is None else dt_util.as_utc(parsed)


def _clock(value: Any) -> time | None:
    return dt_util.parse_time(str(value)) if value is not None else None


def next_occurrence(clock: time, now: datetime) -> datetime:
    """Return the next moment (UTC) at which local clocks show ``clock``."""
    local = dt_util.as_local(now)
    for days in range(3):
        moment = datetime.combine(
            local.date() + timedelta(days=days), clock, tzinfo=local.tzinfo
        )
        result = dt_util.as_utc(moment)
        if result > now:
            return result
    raise ValueError("no next occurrence")  # pragma: no cover


class CarReadyPlanner:
    """Own the switches, the session and the plan."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        self.store: Any = None
        # -- kept over a restart
        self.enabled = False
        self.use_battery = False
        self.ready_time = DEFAULT_CAR_READY_TIME
        self.ready_at: datetime | None = None
        self._result: dict[str, Any] | None = None
        self._connected = False
        self._plugged_at: datetime | None = None
        self._unplugged_since: datetime | None = None
        self._limit: float | None = None
        # Energy counter: the charger meter, bridged with measured power.
        self._counter = 0.0
        self._meter: float | None = None
        self._bridged = 0.0
        self._counter_at_plug = 0.0
        self._report: dict[str, Any] | None = (
            None  # soc, at, counter, optional HA time flag
        )
        self._charging = False
        self._changed_at: datetime | None = None
        self._drew_power = False
        # The present run began only because no price was known.
        self._blind_start = False
        # -- this process only
        self._first_cycle: datetime | None = None
        self._last_cycle: datetime | None = None
        self._limit_available = False
        self._idle_since: datetime | None = None
        self._charger_off_since: datetime | None = None
        self._achieved = _ACHIEVED
        self._decision_key: tuple[Any, ...] | None = None
        self._decision: dict[str, Any] | None = None
        self._prices: dict[datetime, tuple[datetime, float]] = {}
        self._over_import_since: datetime | None = None
        self._help_paused_until: datetime | None = None
        self._help_failures = 0
        self._dirty = False

    # -- storage ----------------------------------------------------------
    def _as_dict(self) -> dict[str, Any]:
        def iso(value: datetime | None) -> str | None:
            return value.isoformat() if value else None

        return {
            "enabled": self.enabled,
            "use_battery": self.use_battery,
            "ready_time": self.ready_time,
            "ready_at": iso(self.ready_at),
            "result": self._result,
            "connected": self._connected,
            "plugged_at": iso(self._plugged_at),
            "unplugged_since": iso(self._unplugged_since),
            "limit": self._limit,
            "counter": self._counter,
            "meter": self._meter,
            "bridged": self._bridged,
            "counter_at_plug": self._counter_at_plug,
            "report": self._report
            and {**self._report, "at": self._report["at"].isoformat()},
            "charging": self._charging,
            "changed_at": iso(self._changed_at),
            "drew_power": self._drew_power,
            **({"blind_start": True} if self._blind_start else {}),
        }

    async def async_load(self) -> None:
        """Restore the session after a restart."""
        if self.store is None:
            return
        try:
            stored = await self.store.async_load()
        except Exception as err:
            _LOGGER.warning("Unable to load the car session: %s", err)
            return
        if not isinstance(stored, dict):
            return
        try:
            self._restore(stored)
        except Exception:
            store = self.store
            self.__init__(self._coordinator)
            self.store = store
            raise

    def _restore(self, stored: dict[str, Any]) -> None:
        self.ready_at = _when(stored.get("ready_at"))
        self.enabled = stored.get("enabled") is True and self.ready_at is not None
        self.use_battery = self.enabled and stored.get("use_battery") is True
        if _clock(stored.get("ready_time")):
            self.ready_time = stored["ready_time"]
        result = stored.get("result")
        self._result = result if isinstance(result, dict) else None
        self._connected = stored.get("connected") is True
        self._charging = stored.get("charging") is True
        self._drew_power = stored.get("drew_power") is True
        self._blind_start = stored.get("blind_start") is True
        self._plugged_at = _when(stored.get("plugged_at"))
        self._unplugged_since = _when(stored.get("unplugged_since"))
        self._changed_at = _when(stored.get("changed_at"))
        self._limit = finite_number(stored.get("limit"))
        self._meter = finite_number(stored.get("meter"))
        for name in ("counter", "bridged", "counter_at_plug"):
            setattr(self, f"_{name}", finite_number(stored.get(name)) or 0.0)
        report = stored.get("report")
        if isinstance(report, dict):
            at, soc = _when(report.get("at")), finite_number(report.get("soc"))
            counter = finite_number(report.get("counter"))
            if at and soc is not None and counter is not None:
                self._report = {"soc": soc, "at": at, "counter": counter}
                if report.get("ha_time") is True:
                    self._report["ha_time"] = True

    async def async_save(self) -> None:
        """Write the session to disk."""
        self._dirty = False
        if self.store is not None:
            await self.store.async_save(self._as_dict())

    # -- controls ---------------------------------------------------------
    async def async_set_enabled(self, enabled: bool) -> None:
        """Switch the plan on for this charge, or off."""
        self._result = self._decision = None
        self._help_paused_until, self._help_failures = None, 0
        self.enabled = self.use_battery = enabled
        self.ready_at = self._next_ready() if enabled else None
        await self.async_save()

    async def async_set_use_battery(self, enabled: bool) -> None:
        """Let the house battery help; only while the plan is on."""
        self.use_battery = enabled and self.enabled
        self._decision = None
        await self.async_save()

    async def async_set_ready_time(self, value: time) -> None:
        """Remember the time; a running plan moves to its next occurrence."""
        self.ready_time = value.strftime("%H:%M")
        if self.enabled:
            self.ready_at = self._next_ready()
            self._decision = None
        await self.async_save()

    def _next_ready(self) -> datetime:
        clock = _clock(self.ready_time) or time(7)
        return next_occurrence(clock, dt_util.utcnow())

    @property
    def active(self) -> bool:
        """Return whether the plan decides about the car now."""
        return self.enabled and self._connected

    # -- inputs -----------------------------------------------------------
    def tracked_entities(self) -> list[str]:
        """Return the car entities that should refresh the planner."""
        config = self._coordinator.config
        return [config[key] for key in CAR_READY_ENTITIES if config.get(key)]

    def _state(self, key: str) -> Any:
        entity_id = self._coordinator.config.get(key)
        state = self._coordinator.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in ("unknown", "unavailable", None, ""):
            return None
        return state

    def _reading(self, key: str) -> float | None:
        state = self._state(key)
        return None if state is None else finite_number(state.state)

    @property
    def kwh_per_percent(self) -> float:
        """Return the charger energy for one percent of the car battery."""
        value = finite_number(
            self._coordinator.config.get(CONF_CAR_READY_KWH_PER_PERCENT)
        )
        return value if value and value > 0 else DEFAULT_CAR_READY_KWH_PER_PERCENT

    def _follow_charger(self, now: datetime, power: float) -> bool:
        """Follow the plug and the meter; return True when the car was unplugged."""
        meter = self._reading(CONF_CAR_READY_ENERGY_ENTITY)
        if meter is not None:
            if self._meter is not None and meter >= self._meter:
                self._counter += meter - self._meter - self._bridged
            self._meter, self._bridged = meter, 0.0
        elif self._last_cycle is not None:
            hours = min(300.0, (now - self._last_cycle).total_seconds()) / 3600
            energy = max(0.0, power) / 1000 * hours * _POWER_TO_METER
            self._counter += energy
            self._bridged += energy
        self._last_cycle = now

        state = self._state(CONF_CAR_READY_CONNECTED_ENTITY)
        if state is None or state.state not in ("on", "off"):
            # An unknown interval does not establish a continuous disconnect.
            if self._unplugged_since is not None:
                self._unplugged_since, self._dirty = None, True
            return False
        if state.state == "on":
            if self._unplugged_since is not None:
                self._unplugged_since, self._dirty = None, True
            if not self._connected:
                self._connected = self._dirty = True
                changed = _when(getattr(state, "last_changed", None))
                self._plugged_at = min(changed or now, now)
                self._counter_at_plug = self._counter
                self._charging = self._drew_power = self._blind_start = False
                self._changed_at = self._idle_since = None
                self._result = self._decision = None
            return False
        if not self._connected:
            return False
        if self._unplugged_since is None:
            self._unplugged_since, self._dirty = now, True
        if now - self._unplugged_since < _UNPLUGGED_AFTER:
            return False
        self._connected, self._dirty = False, True
        self._unplugged_since = self._plugged_at = None
        return True

    def _follow_car(self, now: datetime) -> None:
        """Remember the last battery report and the car's charge limit."""
        limit = self._reading(CONF_CAR_READY_LIMIT_ENTITY)
        self._limit_available = limit is not None and 0 < limit <= 100
        if self._limit_available and limit != self._limit:
            self._limit, self._dirty = limit, True

        level = self._state(CONF_CAR_READY_SOC_ENTITY)
        soc = finite_number(level.state) if level is not None else None
        if soc is None or not 0 <= soc <= 100:
            return
        reported = self._state(CONF_CAR_READY_REPORT_ENTITY)
        try:
            at = _when(reported.state) if reported is not None else None
        except ValueError:
            at = None  # A bad live timestamp can fall back to the HA receipt.
        fallback_time = at is None or at > now
        ha_time = fallback_time and bool(
            self._coordinator.config.get(CONF_CAR_READY_REPORT_ENTITY)
        )
        if fallback_time:
            # A poll can re-send the same level without a new car measurement.
            at = _when(getattr(level, "last_updated", None))
        if at is None or at > now:
            return
        old = self._report
        if old and at < old["at"]:
            return
        if old and soc == old["soc"] and (fallback_time or at == old["at"]):
            counter = old["counter"]
            if self._connected and self._soc_warning() is None:
                at = old["at"]
            elif self._plugged_at is not None and old["at"] < self._plugged_at <= at:
                counter = max(counter, self._counter_at_plug)
            if at == old["at"] and ha_time == old.get("ha_time", False):
                return
        else:
            counter = self._counter
        self._report = {"soc": soc, "at": at, "counter": counter}
        if ha_time:
            self._report["ha_time"] = True
        self._dirty = self._dirty or self.active

    def _elsewhere(self) -> bool:
        """Return whether this car is not at home, as far as is known."""
        state = self._state(CONF_CAR_READY_LOCATION_ENTITY)
        if state is None or state.state == "home":
            return False
        # A late report keeps the last known place: only home counts as here.
        zones = (getattr(state, "attributes", None) or {}).get("in_zones") or ()
        return "zone.home" not in zones

    def _before_plug(self) -> bool:
        """Whether the meter estimate must start at the plug-in, not the report."""
        if self._report is None or self._plugged_at is None:
            return False
        return self._report["at"] < self._plugged_at

    def _soc_warning(self) -> str | None:
        """Explain why the last report cannot describe this charging session."""
        if self._elsewhere():
            return "Another car is connected: battery level unknown"
        if self._report is None or (self._plugged_at is None and not self._connected):
            return "No battery level reported for this plug-in"
        at = self._report["at"]
        if self._before_plug() and self._plugged_at - at > _PRE_PLUG_REPORT_MAX_AGE:
            return "Last battery level was reported before this plug-in"
        return None

    def _limit_warning(self) -> str | None:
        if self._limit_available:
            return None
        if self._limit is None:
            return "Car charge limit unknown"
        return f"Using the last known charge limit ({self._limit:g}%)"

    def _soc(self) -> float | None:
        """Return the car battery level, counted on since the last report."""
        if self._report is None or self._soc_warning():
            return None
        anchor = (
            self._counter_at_plug if self._before_plug() else self._report["counter"]
        )
        added = max(0.0, self._counter - anchor)
        return min(100.0, self._report["soc"] + added / self.kwh_per_percent)

    def _follow_power(self, now: datetime, power: float) -> None:
        """Learn the achieved power and notice a car that takes none."""
        if power > _CHARGING_W:
            self._idle_since = None
            if self._charging and not self._drew_power:
                self._drew_power = self._dirty = True
            last = self._coordinator.data or {}
            allowed = finite_number(last.get("charger_limit"))
            steady = self._changed_at and now - self._changed_at > _IDLE_AFTER
            if self._charging and steady and allowed and power <= allowed * 1.1:
                low, high = _ACHIEVED_RANGE
                self._achieved += 0.05 * (
                    min(high, max(low, power / allowed)) - self._achieved
                )
        elif not self._charging:
            self._idle_since = None
        elif self._idle_since is None:
            self._idle_since = now

    # -- plan -------------------------------------------------------------
    async def async_build_plan(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return the plan for this cycle; never raises."""
        try:
            plan = await self._async_plan(data)
        except Exception:
            _LOGGER.exception("Car plan failed; the ordinary rules decide")
            plan = self._plain("off", "Internal error, see the log")
        if self._dirty:
            try:
                await self.async_save()
            except Exception as err:
                _LOGGER.warning("Unable to save the car session: %s", err)
        return plan

    def _plain(self, state: str, reason: str, **extra: Any) -> dict[str, Any]:
        """Return a plan without charging windows."""
        soc = self._soc()
        report = self._report
        age = (dt_util.utcnow() - report["at"]).total_seconds() / 60 if report else None
        return {
            "state": state,
            "control": False,
            "charge": False,
            "battery_help_w": 0,
            "slots": {},
            "ready_at": self.ready_at,
            "target_soc": self._limit,
            "battery_soc": None if soc is None else round(soc, 1),
            "battery_age_min": None if age is None else round(age),
            "needed_kwh": None,
            "planned_windows": [],
            "next_start": None,
            "expected_soc_at_ready": None,
            "estimated_cost_eur": None,
            "estimated_cost_now_eur": None,
            "battery_kwh_planned": 0,
            "reason": reason[:80],
            **extra,
        }

    def _finish(self, state: str, reason: str) -> dict[str, Any]:
        """End the session: both switches off, keep the result for the screen."""
        self._result = {"state": state, "reason": reason}
        self.enabled = self.use_battery = False
        self.ready_at = None
        self._charging = self._blind_start = False
        self._decision = None
        self._dirty = True
        return self._plain(state, reason)

    async def _async_plan(self, data: dict[str, Any]) -> dict[str, Any]:
        now = dt_util.utcnow()
        self._first_cycle = self._first_cycle or now
        power = finite_number(data.get("car_charging_power")) or 0.0
        previous_soc = self._soc()
        unplugged = self._follow_charger(now, power)
        self._follow_car(now)
        if data.get("car_charging_power") is None:
            self._idle_since = None  # a missing reading is not a stopped car
        else:
            self._follow_power(now, power)
        if not self.enabled:
            if self._result:
                return self._plain(self._result["state"], self._result["reason"])
            return self._plain("off", "Switched off")
        soc, target = self._soc(), self._limit
        if unplugged:
            level = "" if previous_soc is None else f" at about {previous_soc:.0f}%"
            return self._finish("off", f"Unplugged{level}")
        if not self._coordinator.config.get(CONF_CAR_READY_CONNECTED_ENTITY):
            return self._plain("blocked", "The car sensors are not configured")
        ready = f"{dt_util.as_local(self.ready_at):%H:%M}"
        if not self._connected:
            if now >= self.ready_at:
                return self._finish("off", f"No car connected before {ready}")
            return self._plain("not_connected", f"Plug in the car before {ready}")

        known = soc is not None and target is not None
        charger = self._state(CONF_CAR_READY_CHARGER_ENTITY)
        if charger is not None and charger.state == "off":
            self._idle_since = None  # the charger stopped, not the car
        without = now - self._idle_since if self._idle_since else timedelta()
        idle = without >= _IDLE_AFTER
        if known:
            fresh = now - self._report["at"] <= _FRESH_REPORT
            enough = _IDLE_AFTER if soc >= target - 5 else _STOPPED_AFTER
            stopped = self._drew_power and without >= enough
            if soc >= target + 3 or (fresh and self._report["soc"] >= target - 0.5):
                return self._finish("done", f"Ready at {min(soc, 100):.0f}%")
            if stopped:
                return self._finish("done", f"The car stopped at about {soc:.0f}%")
        elif self._drew_power and without >= _STOPPED_AFTER:
            return self._finish("done", "The car stopped by itself")
        if not known and now >= self.ready_at:
            warning = self._soc_warning() or "Car charge limit unknown"
            return self._finish("off", f"Time passed: {warning}")

        needed = self._needed(soc, target)
        waiting_for_limit = target is None and self._coordinator.config.get(
            CONF_CAR_READY_LIMIT_ENTITY
        )
        if (soc is None or waiting_for_limit) and self._can_wait_for_first_report(
            data, now
        ):
            missing = "battery level" if soc is None else "charge limit"
            return self._plain(
                "unknown_battery",
                f"Waiting briefly for the car {missing}",
                control=True,
                battery_warning=self._soc_warning() or self._limit_warning(),
            )
        if await self._can_wait_for_prices(data, now, needed, known):
            return self._plain(
                "waiting",
                "Waiting briefly for the prices after a restart",
                control=True,
                battery_warning=self._soc_warning() or self._limit_warning(),
            )
        decision = await self._async_decide(data, now, needed, known)
        return self._publish(data, now, power, soc, target, needed, decision, idle)

    def _can_wait_for_first_report(self, data: dict[str, Any], now: datetime) -> bool:
        """Hold a paid start for a missing reading when ready time is not close."""
        if (
            self._plugged_at is None
            or self.ready_at is None
            or self._charging
            or self._elsewhere()
            or self.ready_at - now <= _FIRST_REPORT_DEADLINE_MARGIN
            or now >= self._plugged_at + _WAIT_FOR_FIRST_REPORT
        ):
            return False
        prices = self._price_slots(data, now, self.ready_at)
        return not (prices[0][3] and prices[0][2] <= 0)

    async def _can_wait_for_prices(
        self, data: dict[str, Any], now: datetime, needed: float, known: bool
    ) -> bool:
        """Hold a new start just after a restart, when the prices are not there yet.

        A run from before the restart goes on. Without enough time left after the
        wait, counted with the grid alone, the car starts at once.
        """
        resume = (self._first_cycle or now) + _WAIT_FOR_PRICES
        if self._charging or now >= resume or resume >= self.ready_at:
            return False
        prices = self._price_slots(data, resume, self.ready_at)
        if self._prices:
            return False
        await self._coordinator._smart_charging_planner._async_refresh_statistics(now)
        slots, _spare = self._car_slots(data, resume, prices)
        return sum(s.grid_kwh for s in slots) >= self._time_needed(needed, known)

    def _time_needed(self, needed: float, known: bool) -> float:
        """Return the energy to reserve time for: the last percents go slower."""
        if known and self._limit > _TAPER_SOC:
            top = min(needed, (self._limit - _TAPER_SOC) * self.kwh_per_percent)
            return needed + top * _TAPER_EXTRA
        return needed

    def _needed(self, soc: float | None, target: float | None) -> float:
        """Return the energy still to charge, at the charger meter."""
        if soc is not None and (
            target is not None
            or self._coordinator.config.get(CONF_CAR_READY_LIMIT_ENTITY)
        ):
            # A counted level may be off by some percent: the car itself stops.
            return max(0.5, ((target or _UNKNOWN_LIMIT) - soc) * self.kwh_per_percent)
        # Without a limit sensor, retain the original fallback energy budget.
        goal = (target or _UNKNOWN_LIMIT) - _UNKNOWN_SOC
        delivered = self._counter - self._counter_at_plug
        return max(0.5, goal * self.kwh_per_percent - delivered)

    # -- prices and power ---------------------------------------------------
    def _price_slots(
        self, data: dict[str, Any], now: datetime, until: datetime
    ) -> list[tuple[datetime, datetime, float, bool]]:
        """Return gap-free (start, end, price, known) slots from now on.

        Hours without a published price get the price of the same hour one day
        earlier, or else the average.
        """
        timeline = self._coordinator.price_lists.purchase(
            data.get("nordpool_prices_today"),
            data.get("nordpool_prices_tomorrow"),
            data.get("transport_cost_lookup"),
            data.get("transport_cost"),
            dt_util.as_utc(dt_util.start_of_local_day(now)),  # also past hours
        )
        for start, end, price in timeline or []:
            if (value := finite_number(price)) is not None:
                self._prices[dt_util.as_utc(start)] = (dt_util.as_utc(end), value)
        oldest = now - timedelta(days=2)
        self._prices = {s: v for s, v in self._prices.items() if s >= oldest}
        average = fmean(v[1] for v in self._prices.values()) if self._prices else 0.0

        def at(moment: datetime) -> tuple[datetime, float] | None:
            for minutes in (0, 15, 30, 45):
                start = moment - timedelta(minutes=minutes)
                item = self._prices.get(start)
                if item is not None and item[0] > moment:
                    return item
            return None

        slots = []
        start = now.replace(
            minute=now.minute - now.minute % 15, second=0, microsecond=0
        )
        while start < until:
            item = at(start)
            known = item is not None
            if item is None:
                item = at(start - timedelta(days=1)) or at(start - timedelta(days=2))
            price = item[1] if item else average
            slots.append((start, min(start + _SLOT, until), price, known))
            start += _SLOT
        return slots

    def _car_slots(
        self,
        data: dict[str, Any],
        now: datetime,
        prices: list[tuple[datetime, datetime, float, bool]],
    ) -> tuple[list[CarSlot], float]:
        """Return the possible energy per slot and what the battery may give."""
        coordinator = self._coordinator
        smart, engine = coordinator._smart_charging_planner, coordinator.decision_engine
        live = max(0.0, finite_number(data.get("house_consumption")) or 0.0) / 1000
        profile = smart._load_profile(now) or (lambda _when: live)
        car_kw = (
            min(
                coordinator.config.get(CONF_MAX_CAR_POWER, DEFAULT_MAX_CAR_POWER),
                DEFAULT_SYSTEM_LIMITS.max_car_charger_power,
            )
            / 1000
        )
        limit_now = engine.grid_charge_limit(data.get("monthly_grid_peak")) / 1000
        limit_new = engine.grid_charge_limit(None) / 1000
        month = dt_util.as_local(now).month

        battery = smart._battery(data)
        one_way = (smart.setting(CONF_SMART_CHARGE_EFFICIENCY) / 100) ** 0.5
        stored = 0.0
        if battery:
            above = battery["soc"] - smart._reserve_soc()
            stored = max(0.0, above) / 100 * battery["capacity"] * one_way
        loads = [profile(start) for start, *_ in prices]
        helps = self._battery_can_help(data, now)
        spare = stored - self._house_until_cheap(now, prices, loads) if helps else 0.0
        battery_kw = (
            coordinator.config.get(CONF_MAX_BATTERY_POWER, DEFAULT_MAX_BATTERY_POWER)
            / 1000
            * _BATTERY_SHARE
            - _HOUSE_JUMP_W / 1000
        )
        slots, carried = [], stored
        for (start, end, price, _known), load in zip(prices, loads):
            hours = (end - max(start, now)).total_seconds() / 3600
            new_month = dt_util.as_local(start).month != month
            late = start > now and is_in_month_peak_transition_window(now=start)
            limit = limit_new if new_month or late else limit_now
            # Below its reserve the battery rests and the grid supplies the house.
            house_from_battery = carried >= load * hours
            if house_from_battery:
                carried -= load * hours
            grid_kw = min(car_kw, max(0.0, limit - (0 if house_from_battery else load)))
            help_kw = 0.0
            if spare > 0:
                help_kw = max(0.0, min(car_kw - grid_kw, battery_kw - load))
            factor = hours * self._achieved
            slots.append(CarSlot(price, grid_kw * factor, help_kw * factor))
        return slots, max(0.0, spare)

    @staticmethod
    def _house_until_cheap(
        now: datetime,
        prices: list[tuple[datetime, datetime, float, bool]],
        loads: list[float],
    ) -> float:
        """Return the house use until the next cheap hours, two hours at least."""
        known = sorted(price for *_, price, is_known in prices if is_known)
        cheap = known[len(known) // 4] if known else None
        energy = hours = 0.0
        for (start, end, price, is_known), load in zip(prices, loads):
            if hours >= 2 and is_known and cheap is not None and price <= cheap:
                break
            part = (end - max(start, now)).total_seconds() / 3600
            hours += part
            energy += load * part
        return energy

    def _battery_can_help(self, data: dict[str, Any], now: datetime) -> bool:
        """Return whether the battery may supply the car in this cycle."""
        if not self.use_battery:
            return False
        if self._help_paused_until is not None and now < self._help_paused_until:
            return False
        if data.get("arbitrage_mode_active") or data.get("negative_buy_mode_active"):
            return False
        battery = self._coordinator._smart_charging_planner._battery(data)
        if battery is None:
            return False
        # The planner bridges a short dropout with the last level; that is not
        # good enough to load the battery on purpose.
        state = self._coordinator.hass.states.get(battery["entity_id"])
        return state is not None and finite_number(state.state) is not None

    def _battery_value(self, data: dict[str, Any], now: datetime) -> float | None:
        """Return what battery energy is worth to the house, after losses, €/kWh."""
        smart = self._coordinator._smart_charging_planner
        level = smart._price_level(data, now)
        future = [price for start, (_e, price) in self._prices.items() if start > now]
        if level is None or not future:
            return None
        refill = min(future) / (smart.setting(CONF_SMART_CHARGE_EFFICIENCY) / 100)
        usual = level * smart.setting(CONF_SMART_CHARGE_FUTURE_VALUE) / 100
        return max(refill, usual) + smart.setting(CONF_SMART_CHARGE_WEAR_COST)

    # -- decision -----------------------------------------------------------
    async def _async_decide(
        self, data: dict[str, Any], now: datetime, needed: float, known: bool
    ) -> dict[str, Any]:
        """Plan once per slot, and at once when something important changes."""
        overdue = now >= self.ready_at
        # After the chosen time only one thing remains: finish.
        until = now + timedelta(hours=12) if overdue else self.ready_at
        prices = self._price_slots(data, now, until)
        # No price at all, not even yesterday's: nothing to choose by, so at once.
        blind = not self._prices
        helps = self._battery_can_help(data, now)
        key = (
            prices[0][0],
            self.ready_at,
            self._limit,
            known,
            helps,
            blind,
            # Use revised values at the next slot boundary; don't switch the
            # charger in response to every value revision within a slot.
            sum(is_known for *_, is_known in prices),
        )
        if self._decision is not None and key == self._decision_key:
            return self._decision
        await self._coordinator._smart_charging_planner._async_refresh_statistics(now)
        slots, spare = self._car_slots(data, now, prices)
        time_needed = self._time_needed(needed, known)
        # Prices are here: judge a run that began without them like a new start.
        judge_again = self._charging and self._blind_start and not blind
        if overdue or blind:
            plan = self._everything(slots, time_needed)
        else:
            value = self._battery_value(data, now)
            plan = await self._coordinator.hass.async_add_executor_job(
                lambda: plan_car(
                    slots,
                    time_needed,
                    running=self._charging and not judge_again,
                    battery_kwh=spare,
                    battery_value=value,
                )
            )
        charge = plan.grid[0] + plan.battery[0] > 0
        if (
            charge != self._charging
            and self._changed_at
            and not plan.short_kwh
            and not judge_again
        ):
            # The minimum time counts from the slot boundary.
            if now - self._changed_at < _MIN_RUN - timedelta(minutes=1):
                charge = self._charging
        help_w = 0
        if charge and plan.battery[0] > 0 and slots[0].help_kwh > 0:
            hours = (prices[0][1] - max(prices[0][0], now)).total_seconds() / 3600
            help_w = int(plan.battery[0] / hours / self._achieved * 1000)
        floor = None
        smart = self._coordinator._smart_charging_planner
        battery = smart._battery(data)
        if battery and spare > 0:
            one_way = (smart.setting(CONF_SMART_CHARGE_EFFICIENCY) / 100) ** 0.5
            floor = battery["soc"] - spare / one_way / battery["capacity"] * 100
        self._decision_key = key
        self._decision = {
            "charge": charge,
            "help_w": help_w if help_w >= _MIN_HELP_W else 0,
            "floor": floor,
            "plan": plan,
            "prices": prices,
            "slots": slots,
            "needed": needed,
            "time_factor": time_needed / needed,
            "late": overdue or plan.short_kwh > 0,
            "blind": blind,
        }
        if charge != self._charging:
            self._charging, self._changed_at, self._dirty = charge, now, True
            self._blind_start = charge and blind
            if judge_again:
                self._changed_at = None  # the planned start may be minutes away
        elif judge_again:
            self._blind_start, self._dirty = False, True
        return self._decision

    @staticmethod
    def _everything(slots: list[CarSlot], needed: float) -> CarPlan:
        """Return a plan that charges from now on without waiting."""
        grid = []
        for slot in slots:
            grid.append(min(slot.grid_kwh, needed))
            needed -= grid[-1]
        cost = sum(e * slot.price for e, slot in zip(grid, slots))
        return CarPlan(tuple(grid), (0.0,) * len(slots), cost, max(0.0, needed))

    def _live_help(
        self, data: dict[str, Any], now: datetime, decision: dict[str, Any]
    ) -> int:
        """Return the battery power for the car now; 0 the moment it fails."""
        help_w = decision["help_w"]
        if not help_w:
            self._over_import_since = None
            return 0
        smart = self._coordinator._smart_charging_planner
        battery = smart._battery(data)
        if battery is None or battery["soc"] <= (decision["floor"] or 0.0):
            decision["help_w"] = 0  # stays off until the next slot
            return 0
        engine = self._coordinator.decision_engine
        limit = engine.grid_charge_limit(data.get("monthly_grid_peak"))
        meter = finite_number(data.get("grid_power"))
        if meter is None or sensor_grid_import_w(meter) <= limit * _IMPORT_TOLERANCE:
            self._over_import_since = None
        elif self._over_import_since is None:
            self._over_import_since = now
        elif now - self._over_import_since >= _IMPORT_TRIP:
            self._over_import_since = None
            self._help_failures += 1
            # A second failure: no more help during this session.
            pause = _HELP_PAUSE if self._help_failures < 2 else timedelta(days=2)
            self._help_paused_until = now + pause
            self._decision = None
            return 0
        house = max(0.0, finite_number(data.get("house_consumption")) or 0.0)
        maximum = float(
            self._coordinator.config.get(
                CONF_MAX_BATTERY_POWER, DEFAULT_MAX_BATTERY_POWER
            )
        )
        return int(
            max(0.0, min(help_w, maximum * _BATTERY_SHARE - _HOUSE_JUMP_W - house))
        )

    # -- result -------------------------------------------------------------
    def _blocked(self, now: datetime, windows: list[tuple[datetime, datetime]]) -> str:
        """Return why the charger will not follow the plan, or an empty text."""
        charger = self._state(CONF_CAR_READY_CHARGER_ENTITY)
        if charger is None or charger.state != "off":
            self._charger_off_since = None
        else:
            self._charger_off_since = self._charger_off_since or now
            if now - self._charger_off_since >= _BLOCKED_AFTER:
                return "Charger is switched off"
        schedule = self._state(CONF_CAR_READY_SCHEDULE_ENTITY)
        if schedule is None or schedule.state != "on":
            return ""
        begin = self._state(CONF_CAR_READY_SCHEDULE_START_ENTITY)
        finish = self._state(CONF_CAR_READY_SCHEDULE_END_ENTITY)
        first = _clock(begin.state) if begin is not None else None
        last = _clock(finish.state) if finish is not None else None
        if first is None or last is None:
            return ""

        def covered(moment: datetime) -> bool:
            clock = dt_util.as_local(moment).time()
            if first <= last:
                return first <= clock < last
            return clock >= first or clock < last

        for start, end in windows:
            moment = start
            while moment < end:
                if not covered(moment):
                    return (
                        f"The car's own schedule {first:%H:%M}-{last:%H:%M} "
                        "blocks the plan"
                    )
                moment += _SLOT
        return ""

    def _publish(
        self,
        data: dict[str, Any],
        now: datetime,
        power: float,
        soc: float | None,
        target: float | None,
        needed: float,
        decision: dict[str, Any],
        idle: bool,
    ) -> dict[str, Any]:
        plan, prices, slots = decision["plan"], decision["prices"], decision["slots"]
        charge = decision["charge"]
        help_w = self._live_help(data, now, decision) if charge else 0
        used = [g + b > 0 for g, b in zip(plan.grid, plan.battery)]
        used[0] = charge
        windows: list[tuple[datetime, datetime]] = []
        for on, (start, end, *_rest) in zip(used, prices):
            if not on:
                continue
            if windows and windows[-1][1] == start:
                windows[-1] = (windows[-1][0], end)
            else:
                windows.append((start, end))

        # Energy still to come: the plan minus what this slot already gave.
        factor = decision["time_factor"]
        expected = None
        if soc is not None and target is not None:
            added = plan.total / factor / self.kwh_per_percent
            before = (decision["needed"] - needed) / self.kwh_per_percent
            expected = min(target, soc + max(0.0, added - before))
        share = min(1.0, needed / decision["needed"])
        local = dt_util.as_local
        ready = f"{local(self.ready_at):%H:%M}"
        next_start = windows[0][0] if windows else None

        late = decision["late"] and (expected is None or expected < target - 1)
        late = late or now >= self.ready_at
        warning = self._soc_warning() if soc is None else None
        if soc is not None:
            if self._report.get("ha_time"):
                warning = (
                    "Car report time invalid; using Home Assistant's level update time"
                )
            elif now - self._report["at"] > _REPORT_SILENCE:
                warning = (
                    "No new battery level for over six hours; counting charger energy"
                )
            elif self._before_plug():
                warning = (
                    "Using a recent level from before plug-in until the car reports"
                )
        limit_warning = self._limit_warning()
        if target is None:
            limit_warning = f"Car charge limit unknown; assuming {_UNKNOWN_LIMIT:g}%"
        warning = "; ".join(text for text in (limit_warning, warning) if text) or None
        blocked = self._blocked(now, windows)
        if blocked:
            state, reason = "blocked", blocked
        elif idle and charge:
            state, reason = "blocked", "Charging is allowed, but the car takes no power"
        elif soc is None or target is None:
            state = "unknown_battery"
            reason = warning or "Battery level unknown"
        elif late:
            state = "late"
            reason = f"Not enough time: about {expected:.0f}% at {ready}"
            if now >= self.ready_at:
                reason = f"Later than {ready}: charging on to {target:.0f}%"
        elif charge:
            state = "charging"
            reason = f"Charging now, {expected:.0f}% at {ready}"
            if decision["blind"]:
                reason = f"No prices known: charging now, {expected:.0f}% at {ready}"
            if help_w:
                reason = f"Charging with the house battery, {expected:.0f}% at {ready}"
        else:
            state = "waiting"
            start = f"{local(next_start):%H:%M}" if next_start else ready
            reason = f"Cheaper from {start}, {expected:.0f}% at {ready}"

        self._dirty = self._dirty or (charge and not self._drew_power and power > 100)
        result = self._plain(
            state,
            reason,
            control=True,
            battery_warning=warning,
            target_soc=target if target is not None else _UNKNOWN_LIMIT,
            charge=charge,
            battery_help_w=help_w,
            slots={
                start: (
                    g / self._hours(start, end, now) / self._achieved,
                    b / self._hours(start, end, now) / self._achieved,
                )
                for (start, end, *_rest), g, b in zip(prices, plan.grid, plan.battery)
                if g + b > 0 and end > now
            },
            needed_kwh=None if soc is None or target is None else round(needed, 1),
            planned_windows=[
                {"start": local(a).isoformat(), "end": local(b).isoformat()}
                for a, b in windows
            ],
            next_start=local(next_start).isoformat() if next_start else None,
            expected_soc_at_ready=None if expected is None else round(expected),
            estimated_cost_eur=round(plan.cost / factor * share, 2),
            estimated_cost_now_eur=round(cost_at_once(slots, needed), 2),
            battery_kwh_planned=round(sum(plan.battery) / factor, 1),
        )
        if decision["blind"]:
            # Without a price there is no cost to tell.
            result.update(estimated_cost_eur=None, estimated_cost_now_eur=None)
        return result

    @staticmethod
    def _hours(start: datetime, end: datetime, now: datetime) -> float:
        return max(1 / 60, (end - max(start, now)).total_seconds() / 3600)
