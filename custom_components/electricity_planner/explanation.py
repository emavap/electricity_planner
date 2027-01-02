"""Explains in plain words what the planner does, why, and what comes next.

This module decides nothing. It reads the decision of this cycle, the schedule
that belongs to it and the measured power, and turns them into short sentences.
Charging is only called charging when power is measured; permission is never
shown as charging.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .batteries import main_battery, main_battery_level
from .const import (
    CONF_BATTERY_CAPACITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_CAR_READY_CONNECTED_ENTITY,
    CONF_CAR_READY_LIMIT_ENTITY,
    CONF_EMERGENCY_SOC_THRESHOLD,
    CONF_MAX_INVERTER_POWER,
    CONF_MIN_CAR_CHARGING_DURATION,
    DEFAULT_EMERGENCY_SOC,
    DEFAULT_MAX_INVERTER_POWER,
    DEFAULT_MIN_CAR_CHARGING_DURATION,
)
from .convert import finite_number
from .force_charge import FULL_SOC
from .helpers import device_name
from .manual_overrides import UNREAD_CHOICE
from .stored_file import DAMAGED

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

# The battery power follows from meter, sun, house and car, which do not change
# at the same second: a smaller value counts as rest.
_BATTERY_W = 250.0
_CAR_W = 100.0
# From this level a battery takes little or nothing, and that is normal. It is not
# full yet: that is FULL_SOC, the level at which a charge without a limit ends.
_ALMOST_FULL_SOC = 97.0
_SUN_W = 50.0
# Loose quarters with less time in between belong to one charge.
_SAME_CHARGE = timedelta(hours=3)
_SAME_BLOCK = timedelta(minutes=30)
_WARN_PRICES = timedelta(hours=1)
_WARN_PLAN = timedelta(hours=1)
_WARN_BATTERY = timedelta(minutes=5)
_WARN_NO_POWER = timedelta(minutes=15)
# Slower than half the plan for this long: something outside the planner limits it.
_SLOW_AFTER = timedelta(minutes=5)
# An automation may bring the inverter back first.
_WARN_INVERTER = timedelta(minutes=30)
_MAX_WINDOWS = 24

ATTRIBUTES = (
    "mode",
    "short",
    "next_short",
    "now",
    "why",
    "next",
    "next_detail",
    "money",
    "sun_now",
    "sun_why",
    "windows",
    "start_soc",
    "target_soc",
    "kwh",
    "cost_eur",
    "benefit_eur",
    "car_state",
    "car_now",
    "car_why",
    "car_connected",
    "car_price_limit",
    "warning",
    "warning_action",
)
STATES = (
    "charging",
    "charging_sun",
    "may_charge",
    "powering_house",
    "resting",
    "selling",
    "unknown",
)
# The reasons of the smart planner without a plan, in plain words.
_NO_PLAN = (
    ("battery level", "the level of the main battery is missing"),
    ("two hours of prices", "too few prices are known"),
    ("price history", "there is not enough price history yet"),
    ("load history", "there is not enough history of the house use yet"),
    ("house consumption", "the house use is not known"),
    ("solar forecast", "the sun forecast is missing"),
    ("statistics", "the history could not be read"),
)


def cents(price: float) -> str:
    """Return a price per kWh as spoken: 19 cent, minus 2 cent."""
    value = round(price * 100)
    return f"minus {-value} cent" if value < 0 else f"{value} cent"


def cents_apart(first: float, second: float) -> tuple[str, str]:
    """Return two prices, with a decimal when they would look the same."""
    if cents(first) != cents(second):
        return cents(first), cents(second)
    one, two = f"{first * 100:.1f} cent", f"{second * 100:.1f} cent"
    return (one, two) if one != two else (one, "almost the same")


def euro(amount: float) -> str:
    """Return an amount in euros."""
    return f"€{amount:.2f}"


def clock(moment: datetime) -> str:
    """Return the local time of day."""
    return f"{dt_util.as_local(moment):%H:%M}"


def day_word(moment: datetime, now: datetime) -> str:
    """Return Today, Tonight, Tomorrow or the weekday."""
    moment, now = dt_util.as_local(moment), dt_util.as_local(now)
    days = (moment.date() - now.date()).days
    if days == 0:
        return "Tonight" if moment.hour >= 18 or moment.hour < 6 else "Today"
    if days == 1:
        # The night that starts this evening is still "tonight".
        return "Tonight" if moment.hour < 6 <= now.hour else "Tomorrow"
    return f"{moment:%A}"


def _lower_day(word: str) -> str:
    return word.lower() if word in ("Today", "Tonight", "Tomorrow") else f"on {word}"


def _groups(rows: list[dict[str, Any]], gap: timedelta) -> list[list[dict[str, Any]]]:
    """Split slots where the pause between two of them is longer than ``gap``."""
    groups: list[list[dict[str, Any]]] = []
    for row in rows:
        if groups and row["start"] - groups[-1][-1]["end"] <= gap:
            groups[-1].append(row)
        else:
            groups.append([row])
    return groups


def _kwh(rows: list[dict[str, Any]]) -> float:
    return sum(row["kwh"] for row in rows)


def _cost(rows: list[dict[str, Any]]) -> float:
    return sum(row["kwh"] * row["price"] for row in rows)


class PlanExplainer:
    """Turn the data of one cycle into one explanation."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        self._since: dict[str, datetime] = {}

    def build(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return the explanation of this cycle; never raises."""
        result: dict[str, Any] = dict.fromkeys(ATTRIBUTES)
        result["state"] = "unknown"
        for part in (self._battery, self._next, self._sun, self._car, self._warning):
            try:
                result.update(part(data, dt_util.utcnow()))
            except Exception:
                _LOGGER.debug("Explanation incomplete", exc_info=True)
        if result["now"] is None:
            result["now"] = "Not known what the battery does"
        for name, brief in (("short", self._short), ("next_short", self._next_short)):
            try:
                result[name] = brief(data, result)
            except Exception:
                _LOGGER.debug("Short text incomplete", exc_info=True)
        return result

    # -- shared readings --------------------------------------------------
    def _for(self, key: str, active: bool, now: datetime) -> timedelta | None:
        """Return how long something has been so, or None."""
        if not active:
            self._since.pop(key, None)
            return None
        return now - self._since.setdefault(key, now)

    @staticmethod
    def _has_prices(data: dict[str, Any]) -> bool:
        return bool((data.get("price_analysis") or {}).get("data_available"))

    @staticmethod
    def _price(data: dict[str, Any]) -> float | None:
        return finite_number((data.get("price_analysis") or {}).get("current_price"))

    def _mode(self, data: dict[str, Any]) -> str:
        """Return what decides about the battery now."""
        plan = data.get("smart_charge_plan") or {}
        if self._hand(data):
            return "by_hand"
        if not self._has_prices(data):
            return "no_prices"
        if data.get("negative_buy_mode_active"):
            return "paid_to_use"
        if data.get("arbitrage_mode_active"):
            return "selling"
        if plan.get("available"):
            return "plan"
        return "simple_rules" if plan.get("enabled") else "smart_off"

    @staticmethod
    def _hand(data: dict[str, Any]) -> dict[str, Any] | None:
        """Return what was set by hand: the battery, else the grid power."""
        overrides = data.get("manual_overrides") or {}
        return overrides.get("battery_grid_charging") or overrides.get("grid_setpoint")

    @staticmethod
    def _typed_power(data: dict[str, Any]) -> str | None:
        """Say which grid power was set by hand; None when a force decides."""
        overrides = data.get("manual_overrides") or {}
        battery = overrides.get("battery_grid_charging") or {}
        if battery.get("value") or "grid_setpoint" not in overrides:
            return None
        watts = finite_number(data.get("grid_setpoint")) or 0.0
        if watts == 0:
            return "no power from the grid"
        way = "from" if watts > 0 else "to"
        return f"{abs(watts) / 1000:.1f} kW {way} the grid"

    @staticmethod
    def _battery_power(data: dict[str, Any]) -> float | None:
        """Return the measured power into the batteries (W): all other flows."""
        values = [
            finite_number(data.get(key))
            for key in ("grid_power", "solar_production", "house_consumption")
        ]
        if any(value is None for value in values):
            return None
        grid, sun, house = values
        # The grid sensor counts export as positive.
        return (
            -grid + sun - house - (finite_number(data.get("car_charging_power")) or 0.0)
        )

    def _level(self, data: dict[str, Any]) -> float | None:
        """Return the level of the battery that the grid charges."""
        level = main_battery_level(
            self._coordinator.config, data.get("battery_details")
        )
        if level is not None:
            return level
        return finite_number((data.get("smart_charge_plan") or {}).get("battery_soc"))

    def _almost_full(self, data: dict[str, Any]) -> bool:
        """Return whether it is normal that this battery takes little power."""
        level = self._level(data)
        return level is not None and level >= _ALMOST_FULL_SOC

    def _by_hand(self, override: dict[str, Any], now: datetime) -> str:
        if override.get("reason") == UNREAD_CHOICE:
            return f"{UNREAD_CHOICE}."
        until = override.get("expires_at")
        until = dt_util.parse_datetime(str(until)) if until else None
        if until is None:
            return "You chose this by hand, until you change it."
        return f"You chose this by hand, {self._until(until, now)}."

    @staticmethod
    def _until(until: datetime, now: datetime) -> str:
        word = day_word(until, now)
        day = "" if word in ("Today", "Tonight") else f"{_lower_day(word)} "
        return f"until {day}{clock(until)}"

    @staticmethod
    def _force(data: dict[str, Any], target: str) -> dict[str, Any] | None:
        """Return the force charge of "battery" or "car", when one runs."""
        force = data.get("force_charge") or {}
        return force if force.get(f"{target}_active") else None

    def _force_paused(self, data: dict[str, Any]) -> bool:
        """Return whether a forced battery waits and nothing else charges it."""
        force = self._force(data, "battery")
        return bool(
            force
            and force.get("battery_paused")
            and not data.get("battery_grid_charging")
        )

    @staticmethod
    def _force_stop(force: dict[str, Any], now: datetime) -> str:
        """Say when a forced battery stops: the percentage, else the end time."""
        end = force["battery_until"]
        word = day_word(end, now)
        day = "" if word in ("Today", "Tonight") else f"{_lower_day(word)} "
        return f"at {force['battery_target']:.0f}%, at the latest {day}at {clock(end)}"

    # -- battery, now -----------------------------------------------------
    def _battery(self, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        mode = self._mode(data)
        power = self._battery_power(data)
        allowed = bool(data.get("battery_grid_charging"))
        plan = data.get("smart_charge_plan") or {}
        rest = self._rest_feeds(data)
        resting = bool(
            data.get("battery_reserve_hold") and not data.get("battery_rest")
        )
        sun = finite_number(data.get("solar_production")) or 0.0
        house = finite_number(data.get("house_consumption")) or 0.0
        imported = max(0.0, -(finite_number(data.get("grid_power")) or 0.0))
        asked = True
        if power is None:
            state = "unknown"
            text = "Not known what the battery does"
            if allowed:
                text = "The battery may charge from the grid"
        elif power > _BATTERY_W:
            from_sun = sun - house > 0.5 * power and imported < 0.5 * power
            state = "charging_sun" if from_sun else "charging"
            text = f"The battery charges with {power / 1000:.1f} kW"
            text += " from the sun" if from_sun else ""
            if state == "charging" and allowed:
                text = f"The battery charges from the grid with {power / 1000:.1f} kW"
            asked = allowed or from_sun
        elif power < -_BATTERY_W:
            state, text = "powering_house", "The battery powers the house"
            if data.get("arbitrage_mode_active"):
                state, text = "selling", "The battery sells power to the grid"
            elif (data.get("car_ready_plan") or {}).get("battery_help_w"):
                text = "The battery powers the house and helps the car"
        elif allowed:
            state = "may_charge"
            text = "The battery may charge, but takes no power now"
            level = self._level(data)
            # A level that is clearly wrong says nothing about full.
            if level is not None and not data.get("main_battery_wrong"):
                if level >= FULL_SOC:
                    text = "The battery is full"
                elif level >= _ALMOST_FULL_SOC:
                    # Rounded down: 99.6 % is not 100 %.
                    text = (
                        f"The battery is at {int(level)}% and takes little or no "
                        "power now"
                    )
        else:
            state, text = "resting", "The battery rests"
        why = self._battery_why(data, now, mode, plan, allowed)
        if state == "resting" and resting:
            kept = "The grid powers the house. The rest is kept for high peaks."
            # A choice by hand stays the first thing to know.
            why = f"{why} {kept}" if mode == "by_hand" else kept
        elif state == "powering_house" and mode == "plan" and rest:
            # Above the import limit, or a few seconds behind the house use.
            why = f"The grid and the battery power the house together. {why}"
        elif state == "powering_house" and allowed:
            why = f"It may charge, but takes no power from the grid now. {why}"
        elif not asked and not self._typed_power(data) and not self._force_paused(data):
            why = f"The planner did not ask for this. {why}"
        elif state == "charging_sun" and not allowed and not self._typed_power(data):
            why = "There is more sun than the house uses."
        elif state == "unknown":
            missing = "The meter, the sun or the house use cannot be read."
            why = f"{missing} {why}"
        return {"state": state, "mode": mode, "now": text, "why": why}

    def _battery_why(
        self,
        data: dict[str, Any],
        now: datetime,
        mode: str,
        plan: dict[str, Any],
        allowed: bool,
    ) -> str:
        price = self._price(data)
        costs = f"Power costs {cents(price)} now." if price is not None else ""
        if typed := self._typed_power(data):
            override = data["manual_overrides"]["grid_setpoint"]
            until = dt_util.parse_datetime(str(override.get("expires_at")))
            end = f", {self._until(until, now)}" if until else ""
            return f"Set by hand: {typed}{end}."
        if self._force_paused(data):
            fault = "clearly wrong" if data.get("main_battery_wrong") else "missing"
            if data["force_charge"].get("battery_level_old"):
                fault = "old. It did not move while the battery charged"
            return f"Your forced charge is paused: the battery level is {fault}."
        if mode == "by_hand":
            override = self._hand(data)
            if override.get("reason") == UNREAD_CHOICE:
                return self._by_hand(override, now)
            if not allowed and not override.get("expires_at"):
                return "Grid charging is switched off by hand."
            force = self._force(data, "battery")
            if force:
                # The end stands under "Next".
                return "You chose this by hand, at any price."
            return self._by_hand(override, now)
        if mode == "no_prices":
            return "There are no prices, so the battery does not charge from the grid."
        if mode == "paid_to_use":
            return f"{costs} You get money for using it."
        if mode == "selling":
            return "The price for selling is high now."
        if data.get("main_battery_wrong") and not allowed:
            return f"The level of the {self._main_battery()} is clearly wrong."
        level = finite_number((data.get("battery_analysis") or {}).get("average_soc"))
        emergency = finite_number(
            self._coordinator.config.get(
                CONF_EMERGENCY_SOC_THRESHOLD, DEFAULT_EMERGENCY_SOC
            )
        )
        if allowed and level is not None and level <= (emergency or 0.0):
            return "The battery is almost empty."
        if mode != "plan":
            if data.get("main_battery_missing"):
                return f"The level of the {self._main_battery()} is missing."
            decides = "Without a plan the simple rules decide."
            if mode == "smart_off":
                decides = "Smart charging is off, the simple rules decide."
            return f"{costs} {decides}".strip()

        usual = finite_number(plan.get("usual_price"))
        if allowed:
            if usual is not None:
                return f"{costs} The usual price is {cents(usual)}."
            return costs
        if plan.get("charge"):
            return "Charging from the grid is planned, but the sun takes over now."
        if self._rest_feeds(data):
            return f"{costs} {self._kept_for(now)}".strip()
        rows = self._rows(data)
        if not rows:
            maximum = self._coordinator.smart_charge_setting("smart_charge_max_soc")
            soc = finite_number(plan.get("battery_soc"))
            if soc is not None and soc >= maximum - 3:
                if self._together() and level is not None and level >= maximum - 5:
                    return "The batteries are full enough."
                return "It is full enough."
            return f"{costs} Charging from the grid does not pay now."
        first = _groups(rows, _SAME_CHARGE)[0]
        block = max(_groups(first, _SAME_BLOCK), key=_kwh)
        cheap = _cost(block) / _kwh(block)
        if price is not None and round(cheap * 100) < round(price * 100):
            when = day_word(block[0]["start"], now)
            if when not in ("Today", "Tonight", "Tomorrow"):
                when = f"On {when}"
            return f"{costs} {when} it drops to {cents(cheap)}."
        return f"{costs} It charges later."

    @staticmethod
    def _rest_feeds(data: dict[str, Any]) -> bool:
        """Return whether the grid is asked to feed a planned rest, and does."""
        return bool(
            data.get("battery_rest")
            and (finite_number(data.get("grid_setpoint")) or 0.0) > 0
            # The grid sensor counts export as positive.
            and -(finite_number(data.get("grid_power")) or 0.0) > _BATTERY_W
        )

    def _kept_for(self, now: datetime) -> str:
        """Say for which hour a resting battery is kept."""
        schedule = self._coordinator._smart_charging_planner.schedule or {}
        if not schedule.get("kept_for"):
            return "The battery is kept for later."
        start, price = schedule["kept_for"]
        word = day_word(start, now)
        day = "" if word in ("Today", "Tonight") else f"{_lower_day(word)} "
        return f"The battery is kept for {day}{clock(start)} ({cents(price)})."

    # -- battery, next ----------------------------------------------------
    def _rows(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the slots that still charge, from the plan that decides."""
        schedule = self._coordinator._smart_charging_planner.schedule or {}
        now = dt_util.utcnow()
        allowed = bool(data.get("battery_grid_charging"))
        return [
            row
            for row in schedule.get("rows") or []
            # The present slot counts only while charging is really allowed.
            if row["end"] > now and (row["start"] > now or allowed)
        ]

    def _next(self, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        mode = self._mode(data)
        plan = data.get("smart_charge_plan") or {}
        force = self._force(data, "battery")
        if self._force_paused(data):
            back = "is right again" if data.get("main_battery_wrong") else "is back"
            meanwhile = ""
            if force.get("battery_level_old"):
                back = "moves again"
                meanwhile = "Until then the planner decides as without it. "
                if force.get("never_charge_waits"):
                    meanwhile = "Until then nothing is bought for the battery. "
            return {
                "next": f"Goes on when the battery level {back}",
                "next_detail": f"{meanwhile}It stops {self._force_stop(force, now)}. "
                "“Stop” on the page Settings ends it now.",
            }
        if mode == "no_prices":
            return {
                "next": "Starts again when the prices are back",
                "next_detail": "Until then the battery does not charge from the grid.",
            }
        if mode == "by_hand":
            if force:
                return {
                    "next": f"Stops {self._force_stop(force, now)}",
                    "next_detail": f"{force.get('battery_detail') or ''} "
                    "“Stop” on the page Settings ends it now.".strip(),
                }
            override = self._hand(data)
            until = override.get("expires_at")
            until = dt_util.parse_datetime(str(until)) if until else None
            if until is None and override.get("value") is False:
                return {
                    "next": "No charging from the grid",
                    "next_detail": "“Never charge from the grid” is on. "
                    "Switch it off on the page Settings.",
                }
            when = f"From {clock(until)} " if until else "After that "
            return {
                "next": f"{when}the planner decides again",
                "next_detail": "“Back to automatic” on the page Settings does it now.",
            }
        if data.get("main_battery_wrong") and not data.get("battery_grid_charging"):
            return {
                "next": "No charging from the grid",
                "next_detail": "It can start again when the level of the "
                f"{self._main_battery()} is right again.",
            }
        if data.get("main_battery_missing") and not data.get("battery_grid_charging"):
            name = self._main_battery()
            return {
                "next": "No charging from the grid",
                "next_detail": f"It can start again when the level of the {name} "
                "is back.",
            }
        if mode in ("simple_rules", "smart_off"):
            maximum = finite_number(
                (data.get("battery_analysis") or {}).get("max_soc_threshold")
            )
            detail = "The simple rules only look at the price now, not ahead."
            if maximum is not None:
                detail += f" They charge up to {maximum:.0f}%{self._together()}"
                detail += (
                    ", to leave room for the sun of a sunny day."
                    if data.get("sunny_day_active")
                    else "."
                )
            if mode == "smart_off":
                title = "No plan: smart charging is off"
            else:
                title = "No plan at the moment"
                detail = f"{self._no_plan(plan)} {detail}"
            return {"next": title, "next_detail": detail}
        if mode != "plan":
            return {
                "next": "After this the plan decides again",
                "next_detail": "",
            }

        until = dt_util.parse_datetime(str(plan.get("known_until")))
        rows = self._rows(data)
        if not rows:
            known = ""
            if until is not None:
                # Midnight at the end of a day belongs to that day.
                last = dt_util.as_local(until - timedelta(seconds=1))
                day = {0: "today", 1: "tomorrow"}.get(
                    (last.date() - dt_util.as_local(now).date()).days, f"{last:%A}"
                )
                ends = clock(until).replace("00:00", "24:00")
                known = f" until {ends} {day}"
            return {
                "next": f"No grid charging{known or ' planned'}",
                "next_detail": self._no_charge_reason(plan),
            }
        return self._charge_text(data, now, rows)

    def _no_charge_reason(self, plan: dict[str, Any]) -> str:
        """Say with numbers why the plan buys nothing."""
        planner = self._coordinator._smart_charging_planner
        prices = (planner.schedule or {}).get("prices")
        if not prices:
            return "It does not pay with the prices known."
        full, dear = cents_apart(prices["with_losses"], prices["dearest_hour"])
        text = (
            f"Cheapest power {cents(prices['cheapest'])}, with losses and wear {full}. "
            f"Dearest hour {dear}."
        )
        if prices["with_losses"] >= prices["dearest"]:
            return text
        soc = finite_number(plan.get("battery_soc"))
        if soc is not None and soc >= planner.setting("smart_charge_max_soc") - 3:
            return f"{text} The battery is full enough."
        if plan.get("planned_slots"):
            return text
        return f"{text} With the expected sun and house use that saves nothing."

    @staticmethod
    def _no_plan(plan: dict[str, Any]) -> str:
        reason = str(plan.get("reason") or "")
        for part, words in _NO_PLAN:
            if part in reason:
                return f"{words[0].upper()}{words[1:]}."
        return "The planner could not make one."

    def _charge_text(
        self, data: dict[str, Any], now: datetime, rows: list[dict[str, Any]]
    ) -> dict[str, Any]:
        charges = _groups(rows, _SAME_CHARGE)
        first = charges[0]
        start, end = first[0]["start"], first[-1]["end"]
        low, high = first[0]["soc_before"], first[-1]["soc_after"]
        kwh, cost = _kwh(first), _cost(first)
        running = start <= now
        if running:
            title = f"Charging until {self._end(end, now)}"
            soc = finite_number(
                (data.get("smart_charge_plan") or {}).get("battery_soc")
            )
            low = low if soc is None else soc
            if self._battery_power(data) is None or (
                (self._battery_power(data) or 0) <= _BATTERY_W
            ):
                title = f"May charge until {self._end(end, now)}"
        else:
            title = f"{day_word(start, now)} {clock(start)} to {self._end(end, start)}"

        blocks = _groups(first, _SAME_BLOCK)
        main = max(blocks, key=_kwh)
        mostly = ""
        if len(blocks) > 1 and _kwh(main) >= 0.5 * kwh:
            mostly = (
                f", mostly between {clock(main[0]['start'])} "
                f"and {clock(main[-1]['end'])}"
            )
        levels = f"from {low:.0f}% to about {max(low, high):.0f}%"
        if f"{low:.0f}" == f"{max(low, high):.0f}":
            levels = f"and stays at about {low:.0f}%"
        detail = f"The {self._main_battery()} charges from the grid{mostly}, {levels}."
        if len(charges) > 1:
            later = charges[1][0]["start"]
            word = _lower_day(day_word(later, now))
            detail += f" After that again {word} from {clock(later)}."

        benefit = finite_number(
            (self._coordinator._smart_charging_planner.schedule or {}).get(
                "benefit_eur"
            )
        )
        result: dict[str, Any] = {
            "next": title,
            "windows": self._windows(rows),
            "start_soc": round(low),
            "target_soc": round(max(low, high)),
        }
        car = finite_number(data.get("car_charging_power")) or 0.0
        power = self._battery_power(data)
        if running and power is not None and power <= _BATTERY_W:
            # Something outside the planner may have stopped it: promise nothing.
            return {
                **result,
                "next_detail": f"The plan is about {max(low, high):.0f}% then, but "
                "the battery takes no power now.",
            }
        if self._slow(rows, power if running else None, low, now) and car <= _CAR_W:
            detail += " It charges slower than planned now, so it may not get that far."
            return {**result, "next_detail": detail}
        if car > _CAR_W and not (data.get("car_ready_plan") or {}).get("control"):
            # The plan counts a charging car only for the present quarter.
            detail += (
                " While the car charges, little or no power is left for the battery."
            )
            return {**result, "next_detail": detail}
        amount = "Still about" if running else "About"
        money = (
            f"{amount} {kwh:.0f} kWh for {euro(cost)} ({cents(cost / kwh)} per kWh)."
        )
        if kwh < 0.95:
            money = f"{amount} {kwh:.1f} kWh for {euro(cost)}."
        if cost < 0:
            money = f"{amount} {kwh:.0f} kWh. You get about {euro(-cost)} for it."
        if benefit is not None and benefit >= 0.05:
            whole = " of the whole plan" if len(charges) > 1 else ""
            money += (
                f" Expected benefit{whole} about {euro(benefit)}, "
                "after losses and wear."
            )
        return {
            **result,
            "next_detail": detail,
            "money": money,
            "kwh": round(kwh, 1),
            "cost_eur": round(cost, 2),
            "benefit_eur": None if benefit is None else round(benefit, 2),
        }

    def _slow(
        self,
        rows: list[dict[str, Any]],
        power: float | None,
        soc: float,
        now: datetime,
    ) -> bool:
        """Return whether a charge stays far below the power of the plan."""
        slow = False
        # The present slot may be cut; near full every battery charges slower.
        if power is not None and len(rows) > 1 and soc < 90:
            hours = (rows[1]["end"] - rows[1]["start"]).total_seconds() / 3600
            slow = power < 500 * rows[1]["kwh"] / hours
        lasted = self._for("slow", slow, now)
        return lasted is not None and lasted >= _SLOW_AFTER

    @staticmethod
    def _end(end: datetime, start: datetime) -> str:
        hours = (end - start).total_seconds() / 3600
        return clock(end) if hours < 20 else f"{dt_util.as_local(end):%a %H:%M}"

    @staticmethod
    def _windows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "start": dt_util.as_local(block[0]["start"]).isoformat(),
                "end": dt_util.as_local(block[-1]["end"]).isoformat(),
                "kwh": round(_kwh(block), 1),
                "price": round(_cost(block) / _kwh(block), 3),
            }
            for block in _groups(rows, timedelta())[:_MAX_WINDOWS]
        ]

    def _together(self) -> str:
        """Return how a level of more than one battery is meant."""
        count = len(self._coordinator.config.get(CONF_BATTERY_SOC_ENTITIES) or [])
        if count < 2:
            return ""
        return f", {'both' if count == 2 else 'all'} batteries together"

    def _main_battery(self) -> str:
        """Return the name of the battery that the grid can charge."""
        config = self._coordinator.config
        if len(config.get(CONF_BATTERY_SOC_ENTITIES) or []) < 2:
            return "battery"
        hass = getattr(self._coordinator, "hass", None)
        return device_name(hass, main_battery(config), "main battery")

    # -- the same in at most four words, for the picture on the first page -
    def _short(self, data: dict[str, Any], result: dict[str, Any]) -> str:
        """Return what the battery does."""
        state = result["state"]
        if state == "charging":
            power = self._battery_power(data) or 0.0
            imported = -(finite_number(data.get("grid_power")) or 0.0)
            from_grid = imported >= 0.5 * power
            return "Charging from grid" if from_grid else "Battery charges"
        if state == "may_charge":
            full = self._almost_full(data) and not data.get("main_battery_wrong")
            return "Battery is full" if full else "Waiting"
        if state == "resting" and data.get("battery_reserve_hold"):
            if not data.get("battery_rest") or self._rest_feeds(data):
                return "Grid powers house"
        return {
            "charging_sun": "Charging from sun",
            "powering_house": "Battery powers house",
            "selling": "Battery sells power",
            "resting": "Waiting",
        }.get(state, "Not known")

    def _next_short(self, data: dict[str, Any], result: dict[str, Any]) -> str | None:
        """Return the next step."""
        now = dt_util.utcnow()
        mode = self._mode(data)
        allowed = bool(data.get("battery_grid_charging"))
        faulty = data.get("main_battery_wrong") or data.get("main_battery_missing")
        if self._force_paused(data) or (
            faulty and not allowed and mode not in ("no_prices", "by_hand")
        ):
            return "Check the battery level"
        if mode == "no_prices":
            return "Waiting for prices"
        if mode == "by_hand":
            if force := self._force(data, "battery"):
                return f"Charges to {force['battery_target']:.0f}%"
            until = (self._hand(data) or {}).get("expires_at")
            until = dt_util.parse_datetime(str(until)) if until else None
            if until is None:
                return "Changed by hand" if allowed else "Never charge is on"
            return f"By hand {self._until(until, now)}"
        if mode in ("simple_rules", "smart_off"):
            return "No plan now"
        if mode != "plan":
            return "Then the plan again"
        rows = self._rows(data)
        if not rows:
            until = dt_util.parse_datetime(
                str((data.get("smart_charge_plan") or {}).get("known_until"))
            )
            if until is None:
                return "No grid charging planned"
            # Midnight at the end of a day belongs to that day.
            last = dt_util.as_local(until - timedelta(seconds=1)).date()
            today = last <= dt_util.as_local(now).date()
            return "No grid charging today" if today else "No grid charging planned"
        first = _groups(rows, _SAME_CHARGE)[0]
        start, end = first[0]["start"], first[-1]["end"]
        if start <= now:
            return f"Until {self._end(end, now)}, to {result['target_soc']}%"
        word = day_word(start, now)
        day = "" if word in ("Today", "Tonight") else f"{_lower_day(word)} "
        return f"Next: charges {day}{clock(start)}-{self._end(end, start)}"

    # -- sun --------------------------------------------------------------
    def _sun(self, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        """Return where extra sun goes; empty when there is nothing to say."""
        nothing = {"sun_now": None, "sun_why": None}
        sun = finite_number(data.get("solar_production"))
        price = finite_number(data.get("feedin_effective_price"))
        if sun is None or sun < _SUN_W or not self._has_prices(data):
            return nothing
        if data.get("feedin_solar"):
            sold = finite_number(data.get("grid_power")) or 0.0
            if sold <= _BATTERY_W or data.get("arbitrage_mode_active"):
                return nothing
            why = "The house and the batteries do not need it now."
            if price is not None:
                why = f"It pays {cents(price)} per kWh. {why}"
            return {
                "sun_now": f"Extra sun is sold: {sold / 1000:.1f} kW",
                "sun_why": why,
            }
        why = "Selling sun pays too little now"
        if price is not None and round(price * 100) < 0:
            why = f"Selling sun would cost {cents(-price)} per kWh now"
        elif price is not None:
            why = f"Selling sun pays only {cents(price)} per kWh now"
        out = finite_number(data.get("grid_power")) or 0.0
        if out > _BATTERY_W:
            # Slow, stuck or still free: whatever the reason, it flows out now.
            return {
                "sun_now": f"Extra sun flows out: {out / 1000:.1f} kW",
                "sun_why": f"{why}.",
            }
        target = finite_number(data.get("inverter_derating_target"))
        maximum = finite_number(
            self._coordinator.config.get(
                CONF_MAX_INVERTER_POWER, DEFAULT_MAX_INVERTER_POWER
            )
        )
        if target is not None and maximum is not None and target < maximum:
            return {
                "sun_now": f"The solar panels are held back to {target / 1000:.1f} kW",
                "sun_why": f"{why}. So they make only what the house, the "
                "batteries and the car can use."
                # Not next to the warning that the inverter ignores its limit.
                + ("" if data.get("inverter_derating_alarm") else " This is normal."),
            }
        return {
            "sun_now": "No sun is sold now",
            "sun_why": f"{why}. The house, the batteries and the car take the sun.",
        }

    # -- car --------------------------------------------------------------
    def _car(self, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        ready = self._coordinator.car_ready
        cable = ready._state(CONF_CAR_READY_CONNECTED_ENTITY)
        connected = {"on": True, "off": False}.get(cable.state) if cable else None
        power = finite_number(data.get("car_charging_power"))
        override = (data.get("manual_overrides") or {}).get("car_grid_charging")
        allowed = bool(data.get("car_grid_charging"))
        sun_only = bool(data.get("car_solar_only")) and override is None
        limit = finite_number(data.get("car_price_limit"))
        plan = data.get("car_ready_plan") or {}
        charging = power is not None and power > _CAR_W

        if charging:
            state, text = "charging", f"Charging with {power / 1000:.1f} kW"
            target = ready._reading(CONF_CAR_READY_LIMIT_ENTITY)
            if target is not None and 0 < target <= 100:
                text += f", up to {target:.0f}%"
        elif connected is False:
            # The sensor belongs to one charger; a car may hang on another one.
            entity = self._coordinator.config.get(CONF_CAR_READY_CONNECTED_ENTITY)
            hass = getattr(self._coordinator, "hass", None)
            name = f"{device_name(hass, entity, '')} charger".strip()
            state, text = "no_cable", f"No cable in the {name}"
        elif allowed:
            state = "may_charge"
            text = "The car may charge now"
            if connected and power is not None:
                text = "The car may charge, but takes no power now"
            if sun_only:
                text = "The car may use power from the sun"
        elif connected is None:
            state, text = "waiting", "The car may not charge now"
        else:
            state, text = "waiting", "The car waits"

        why = self._car_why(data, now, plan, override, allowed, sun_only, limit)
        if data.get("car_no_room") and not allowed:
            why = (
                "There is no room for it on the grid connection now: the level of the "
                f"{self._main_battery()} is missing."
            )
        if data.get("car_room_is_back") and not allowed:
            why = "There is room again. It starts when that lasts for 5 minutes."
        if charging and not allowed:
            why = f"The planner did not ask for this. {why}"
        elif state == "no_cable" and not ready.enabled and why:
            verb = "it may charge" if allowed else "it waits"
            why = f"If you plug it in now, {verb}: {why[0].lower()}{why[1:]}"
        if allowed and not charging and finite_number(data.get("charger_limit")) == 0:
            why += " There is no room for it on the grid connection now."
        return {
            "car_state": state,
            "car_now": text,
            "car_why": why.strip(),
            "car_connected": connected,
            "car_price_limit": None if limit is None else round(limit, 3),
        }

    def _car_why(
        self,
        data: dict[str, Any],
        now: datetime,
        plan: dict[str, Any],
        override: dict[str, Any] | None,
        allowed: bool,
        sun_only: bool,
        limit: float | None,
    ) -> str:
        force = self._force(data, "car")
        if force and override is not None and override.get("value"):
            text = "You chose this by hand. It stops at the car's own limit"
            if force.get("car_until"):
                text += f", at the latest at {clock(force['car_until'])}"
            if not allowed:
                return f"{text}. No grid power is free for it now."
            return f"{text}."
        if override is not None:
            return self._by_hand(override, now)
        if not self._has_prices(data):
            if plan.get("control") and allowed:
                return "There are no prices, but it must be ready in time."
            return "Without prices it gets no power from the grid."
        if plan.get("control"):
            return self._ready_text(plan)
        if self._coordinator.car_ready.enabled:
            if plan.get("state") == "blocked":
                return f"{plan.get('reason')}."
            return f"Plug it in before {clock(plan['ready_at'])}."
        price = self._price(data)
        if price is None or limit is None:
            return ""
        now_price, top = cents(price), cents(limit)
        if data.get("arbitrage_mode_active") and allowed:
            return "It may use power that the battery sells."
        if price > limit:
            text = f"{now_price} is above {self._limit_text(data, limit)}."
            if now_price == top:
                text = f"{now_price} is just above {self._limit_text(data, limit)}."
            return f"Only the sun, because {text}" if sun_only else text
        if allowed and not sun_only:
            if now_price == top:
                return f"{now_price} is just within {self._limit_text(data, limit)}."
            return f"{now_price} is below {self._limit_text(data, limit)}."
        hours = finite_number(
            self._coordinator.config.get(
                CONF_MIN_CAR_CHARGING_DURATION, DEFAULT_MIN_CAR_CHARGING_DURATION
            )
        )
        text = f"The price stays low for less than {hours or 0:g} hours."
        return f"{text} Until then only the sun." if sun_only else text

    @staticmethod
    def _limit_text(data: dict[str, Any], limit: float) -> str:
        """Return the car's limit and where it comes from."""
        average = finite_number(data.get("average_threshold"))
        if average is None:
            return f"its fixed limit of {cents(limit)} (the day's average is not known)"
        if abs(limit - average) < 0.0005:
            return f"the day's average of {cents(limit)}"
        if data.get("car_permissive_mode_active") and limit > average:
            return f"its limit of {cents(limit)} (you accept a higher price)"
        # The limit of the start stays while the car charges.
        return f"its limit of {cents(limit)}"

    @staticmethod
    def _ready_text(plan: dict[str, Any]) -> str:
        """Return the plan of Ready by; it says nothing about power."""
        state, soc = plan.get("state"), finite_number(plan.get("expected_soc_at_ready"))
        if state not in ("charging", "waiting") or soc is None:
            reason = str(plan.get("reason") or "")
            return f"{reason}." if reason and reason[-1] != "." else reason
        text = f"About {soc:.0f}% at {clock(plan['ready_at'])}."
        start = dt_util.parse_datetime(str(plan.get("next_start") or ""))
        if state == "waiting" and start is not None:
            text = f"It is cheaper from {clock(start)}. {text}"
        cost = finite_number(plan.get("estimated_cost_eur"))
        if cost is not None and cost > 0:
            text += f" Costs about {euro(cost)}."
        return text

    # -- warning ----------------------------------------------------------
    def _stored_files(self) -> list[tuple[str, str]]:
        """Say which stored files could not be read at the start."""
        found = []
        overrides = getattr(self._coordinator, "_manual_override_manager", None)
        if overrides and overrides.blocked():
            found.append(
                (
                    "Your stored choice about charging could not be read",
                    "Nothing is charged from the grid until you choose again. On the "
                    "page Settings, switch “Never charge from the grid” off, or off "
                    "and on again to keep it.",
                )
            )
        for file in getattr(self._coordinator, "stored_files", ()):
            if file.problem == DAMAGED:
                what = "It is kept in the folder .storage, with .corrupt in its name."
            else:
                what = "It is not changed, and read again at the next start."
            if file.problem:
                found.append((f"The file with {file.name} could not be read", what))
        return found

    def _warning(self, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        """Return a warning only when the user must do something."""
        found: list[tuple[str, str]] = []

        def after(key: str, active: bool, wait: timedelta) -> datetime | None:
            lasted = self._for(key, active, now)
            return self._since[key] if lasted is not None and lasted >= wait else None

        found.extend(self._stored_files())
        prices = self._has_prices(data)
        config = self._coordinator.config
        plan = data.get("smart_charge_plan") or {}
        since = after("prices", not prices, _WARN_PRICES)
        if since:
            found.append(
                (
                    f"No prices since {clock(since)}",
                    "Open Settings, Devices & services, Nord Pool and choose Reload.",
                )
            )
        lost = bool(data.get("main_battery_missing"))
        if after("battery", lost, _WARN_BATTERY):
            capacities = config.get(CONF_BATTERY_CAPACITIES) or {}
            batteries = config.get(CONF_BATTERY_SOC_ENTITIES) or []
            entity = max(batteries, key=lambda item: capacities.get(item) or 0)
            found.append(
                (
                    f"The level of the {self._main_battery()} is missing",
                    f"Look why {entity} gives no value. Until then there is no plan.",
                )
            )
        no_plan = (
            prices and not lost and plan.get("enabled") and not plan.get("available")
        )
        since = after("plan", bool(no_plan), _WARN_PLAN)
        if since:
            found.append((f"No plan since {clock(since)}", self._no_plan(plan)))
        if wrong := data.get("main_battery_wrong"):
            shown = (
                f"It says {wrong['level']:.0f}%" if wrong["level"] is not None else ""
            )
            if shown and wrong["second"] is not None:
                shown += f", the second reading says {wrong['second']:.0f}%"
            found.append(
                (
                    f"The level of the {self._main_battery()} is clearly wrong",
                    f"{shown + '. ' if shown else ''}Nothing is bought for the battery "
                    "until they agree again. Look at the battery system.",
                )
            )
        car = data.get("car_ready_plan") or {}
        if car.get("control") and car.get("state") == "blocked":
            found.append(
                (
                    "The car does not follow the plan",
                    f"{car.get('reason')}. Look at the charger or the car.",
                )
            )
        elif car.get("control") and car.get("state") == "late":
            found.append(
                (
                    "The car will not be ready in time",
                    f"{car.get('reason')}. Choose a later time if you can.",
                )
            )
        stuck = bool(data.get("inverter_derating_alarm"))
        if after("inverter", stuck, _WARN_INVERTER):
            found.append(
                (
                    "Too much sun power still flows out",
                    "The solar inverter does not follow its limit. "
                    "Look at the inverter and its connection.",
                )
            )
        power = self._battery_power(data)
        idle = (
            bool(data.get("battery_grid_charging"))
            and power is not None
            and power <= _BATTERY_W
            and not self._almost_full(data)
            and (finite_number(data.get("car_charging_power")) or 0.0) <= _CAR_W
            and (finite_number(data.get("grid_setpoint")) or 0.0) > 0
        )
        if after("no_power", idle, _WARN_NO_POWER):
            found.append(
                (
                    "The battery should charge, but takes no power",
                    "Look whether the battery system limits or stops charging.",
                )
            )
        peak = getattr(self._coordinator, "month_peak", None)
        if peak and peak.waits():
            found.append(
                (
                    "The meter still shows the month peak of last month",
                    "The starting value limits the import until the meter shows a "
                    "lower peak.",
                )
            )
        elif peak and peak.doubts():
            found.append(
                (
                    "The month peak is exactly that of last month",
                    "It may be an old reading. If it stays, it counts 36 hours after "
                    "the meter started again.",
                )
            )
        if not found:
            return {"warning": None, "warning_action": None}
        return {"warning": found[0][0], "warning_action": found[0][1]}
