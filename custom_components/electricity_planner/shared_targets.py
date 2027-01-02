"""The targets for two houses on one battery: read, calculate beside the planner, publish.

It decides nothing (``shared_decision.py`` does) and writes to no device. It runs by
itself: own clock, own sensor, and the calculation in a thread of its own. The planner of
the first house does not know that it exists, so an error or a hang here only means that
no new set comes; the last one ends by its own time.

Three positions: off; trial, where the inverter of the second house and the level of the
battery are calculated and the result is one text; on.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from statistics import fmean, median
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import shared_decision, shared_hand, shared_page
from . import shared_settings as form
from .connection_sensors import SharedBalance
from .connections import connection_from_settings, targets_of
from .const import (
    CONF_CURRENT_PRICE_ENTITY,
    CONF_SMART_CHARGE_FUTURE_VALUE,
    CONF_SMART_CHARGE_HISTORY_DAYS,
    CONF_SMART_CHARGE_SOLAR_CONFIDENCE,
    DOMAIN,
)
from .dashboard import async_setup_or_update_dashboard
from .contracts import Contracts
from .convert import finite_number
from .inputs import read
from .load_forecast import forecast
from .shared_hand import Hand
from .shared_sensors import TargetsSensor, TrialSensor
from .shared_shares import VALID_S, Clock, Reading, Shares, Start
from .shared_types import (
    HandChoice,
    HouseSlot,
    HouseSnapshot,
    HouseTarget,
    Input,
    Memory,
    PhaseSnapshot,
    PhaseTarget,
    PlannedFlow,
    PrivateSnapshot,
    Settings,
    Slot,
    Snapshot,
    TargetSet,
)
from .site import site_from_config

_LOGGER = logging.getLogger(__name__)

CONTRACT = 1
_TICK_S = 10
# A healthy set comes this often; a changed one at the next tick.
_EVERY_S = 20.0
_VALID = timedelta(seconds=VALID_S)
# A result that took longer is about another moment.
_TOO_LATE_S = 30.0
_HISTORY = timedelta(hours=1)
_LEAST_AHEAD = timedelta(hours=2)
_QUARTER_S = 900
# So much of a quarter must be seen before its mean is known.
_QUARTER_SEEN = 0.9
_SOON = timedelta(hours=1)
_NUMBER = f"{DOMAIN}_shared_number"
# Per planner the latest end of its sets; kept until Home Assistant restarts.
_ENDS = f"{DOMAIN}_shared_ends"
HOUSES = form.HOUSES


def _decide(
    snapshot: Snapshot, settings: Settings, memory: Memory
) -> tuple[TargetSet, Memory]:
    """Ask the decision; found at each call, so that a test can replace it."""
    return shared_decision.decide(snapshot, settings, memory)


def _waiting(end: float, set_back: bool) -> str:
    """Say until when both houses are safe after a start, for the set and the page."""
    until = dt_util.as_local(dt_util.utc_from_timestamp(end))
    if set_back:
        return f"clock was set back, waiting until {until:%H:%M:%S}"
    return f"starting, until {until:%H:%M:%S}"


def _told(choice: shared_hand.Choice) -> HandChoice:
    return HandChoice(choice.kind, choice.level, choice.power_w)


def _with_hand(
    snapshot: Snapshot, choices: Mapping[str, shared_hand.Choice]
) -> Snapshot:
    """Tell the decision the choice by hand of each house."""
    houses = {
        role: replace(getattr(snapshot, role), by_hand=_told(choice))
        for role, choice in choices.items()
    }
    return replace(snapshot, **houses)


# -- a set ------------------------------------------------------------------------
def _all_zero(target: HouseTarget, reason: str) -> HouseTarget:
    """Return the safe target with the same optional keys."""
    return replace(
        target,
        mode="safe",
        grid_target_w=0,
        max_charge_w=0,
        max_discharge_w=0,
        short_w=0,
        reason=reason,
        planned=PlannedFlow(0.0, 0.0, 0.0),
        car_allowed=None if target.car_allowed is None else False,
        car_limit_w=None if target.car_limit_w is None else 0,
        private_rest=None if target.private_rest is None else True,
        phases=tuple(PhaseTarget(0, 0, 0) for _ in target.phases),
    )


def safe_set(settings: Settings | None, reason: str) -> TargetSet:
    """Return a set in which everything rests."""
    houses = []
    for role in HOUSES:
        house = getattr(settings, role, None)
        car = role == "second" and house is not None and house.has_car
        rests = house is not None and any(p.can_rest for p in house.private)
        split = house is not None and house.phase_control and len(house.phases) == 3
        target = HouseTarget(
            "safe",
            0,
            0,
            0,
            0,
            reason,
            PlannedFlow(0.0, 0.0, 0.0),
            car_allowed=False if car else None,
            car_limit_w=0 if car else None,
            private_rest=True if rests else None,
            phases=(PhaseTarget(0, 0, 0),) * 3 if split else (),
        )
        houses.append(target)
    return TargetSet(*houses)


def as_attributes(
    targets: TargetSet, names: Mapping[str, str], number: int, start: datetime
) -> dict[str, Any]:
    """Return one set with the keys of the contract; what does not apply is absent."""
    result: dict[str, Any] = {
        "contract": CONTRACT,
        "number": number,
        "valid_from": dt_util.as_local(start).isoformat(),
        "valid_until": dt_util.as_local(start + _VALID).isoformat(),
        "missing": list(targets.missing),
    }
    for role in HOUSES:
        target: HouseTarget = getattr(targets, role)
        values: dict[str, Any] = {
            "name": names[role],
            "mode": target.mode,
            "grid_target_w": target.grid_target_w,
            "max_charge_w": target.max_charge_w,
            "max_discharge_w": target.max_discharge_w,
            "short_w": target.short_w,
            "reason": target.reason,
            "private_rest": target.private_rest,
        }
        if role == "second":
            values["car_allowed"] = target.car_allowed
            values["car_limit_w"] = target.car_limit_w
        for n, phase in enumerate(target.phases, 1):
            values[f"phase_{n}_grid_target_w"] = phase.grid_target_w
            values[f"phase_{n}_max_charge_w"] = phase.max_charge_w
            values[f"phase_{n}_max_discharge_w"] = phase.max_discharge_w
        result.update({f"{role}_{k}": v for k, v in values.items() if v is not None})
    return result


# -- reading ----------------------------------------------------------------------
@dataclass
class _Quarter:
    """The mean import of a house since the start of this quarter of an hour."""

    start: int = -1
    watt_s: float = 0.0
    seen_s: float = 0.0

    def add(self, now: datetime, seconds: float, watt: float | None) -> float | None:
        stamp = now.timestamp()
        start = int(stamp // _QUARTER_S)
        if start != self.start:
            # The part of the step before the border belongs to the quarter before.
            seconds = min(seconds, stamp - start * _QUARTER_S)
            self.start, self.watt_s, self.seen_s = start, 0.0, 0.0
        if watt is not None:
            self.watt_s += max(0.0, watt) * seconds
            self.seen_s += seconds
        passed = stamp - start * _QUARTER_S
        if self.seen_s <= 0 or self.seen_s < _QUARTER_SEEN * passed:
            return None
        return self.watt_s / self.seen_s


@dataclass
class Paper:
    """The battery of a trial: it begins at the real level and then goes its own way."""

    kwh: float

    def go_on(self, hours: float, planned: TargetSet, settings: Settings) -> None:
        """Let both planned flows go on for a while."""
        bank = settings.battery
        for target in (planned.first, planned.second):
            flow = target.planned
            out = bank.battery_efficiency * bank.discharge_efficiency
            self.kwh += flow.charge_w / 1000 * hours * bank.charge_efficiency
            self.kwh -= flow.discharge_w / 1000 * hours / out
        self.kwh = min(bank.capacity_kwh, max(0.0, self.kwh))


class Reader:
    """Makes a snapshot of what the sensors say. Changes nothing outside itself."""

    def __init__(
        self, hass: HomeAssistant, planner: Any, block: Mapping[str, Any], trial: bool
    ) -> None:
        self._hass, self._planner = hass, planner
        self._block, self._trial = block, trial
        self._quarters = {role: _Quarter() for role in HOUSES}
        self._sun: dict[str, dict[date, float]] = {role: {} for role in HOUSES}
        self._use: dict[str, dict[datetime, float]] = {}
        self._usual: list[float] = []
        self._read_at: float | None = None
        self.reading_history = False

    # -- one sensor ---------------------------------------------------------
    def _input(
        self,
        entity_id: str | None,
        kind: str | None,
        now: datetime,
        name: str,
        turned: bool = False,
    ) -> Input:
        """Return a sensor with the time since its last report."""
        if not entity_id:
            return Input(name, None)
        found = read(self._hass, entity_id, kind, None, now)
        value = finite_number(found.value)
        if value is not None and turned:
            value = -value
        age = (
            None
            if found.measured_at is None
            else (now - found.measured_at).total_seconds()
        )
        return Input(entity_id, value, age)

    def _off(self, entity_id: str | None) -> bool:
        """Return whether something says that it is off; silence counts as off."""
        if not entity_id:
            return False
        state = self._hass.states.get(entity_id)
        return state is None or state.state != "on"

    def level(self, now: datetime) -> Input:
        """Return the measured level of the shared battery, and of nothing else."""
        bank = self._block.get("battery") or {}
        name = "level of the shared battery"
        return self._input(bank.get("level_entity"), "level", now, name)

    def limits(self, now: datetime) -> tuple[Reading | None, Reading | None]:
        """Return the sensors of the two battery limits; None: the setting counts."""
        bank, found = self._block.get("battery") or {}, []
        for key in form.LIMIT_SENSORS:
            if not (name := bank.get(key)):
                found.append(None)
                continue
            source = self._input(name, "power", now, name)
            ages = [source.age_s]
            alive = self._hass.states.get(bank.get(form.alive_of(key)) or "")
            if alive is not None and alive.state not in ("unknown", "unavailable"):
                ages.append((now - alive.last_reported).total_seconds())
            known = [age for age in ages if age is not None]
            found.append(Reading(name, source.value, min(known, default=None)))
        return tuple(found)

    # -- one house ----------------------------------------------------------
    def _house(self, role: str, now: datetime, seconds: float) -> HouseSnapshot:
        item = self._block.get(role) or {}
        paper = self._trial and role == "second"
        meter_turned = item.get("import_is_negative") is True
        inverter_turned = item.get("charging_is_negative") is True

        def power(key: str, source: Mapping[str, Any] = item, turned: bool = False):
            return self._input(
                source.get(key), "power", now, f"{role} {key[:-7]}", turned
            )

        def optional(key: str, source: Mapping[str, Any] = item) -> Input | None:
            return power(key, source) if source.get(key) else None

        nothing = Input(f"{role} inverter", 0.0)
        meter = power("meter_entity", turned=meter_turned)
        fresh = meter.age_s is None or meter.age_s <= 60
        mean = self._quarters[role].add(now, seconds, meter.value if fresh else None)
        phases = []
        for number, phase in enumerate(form.phases_of(item), 1):
            has_inverter = not paper and phase.get("inverter_entity")
            phases.append(
                PhaseSnapshot(
                    power("meter_entity", phase, meter_turned),
                    (
                        power("inverter_entity", phase, inverter_turned)
                        if has_inverter
                        else Input(f"{role} inverter phase {number}", 0.0)
                    ),
                    optional("car_entity", phase),
                )
            )
        private = []
        for battery in form.private_of(item):
            label = battery.get("name") or "private battery"
            private.append(
                PrivateSnapshot(
                    self._input(
                        battery.get("level_entity"), "level", now, f"level {label}"
                    ),
                    self._input(
                        battery.get("power_entity"),
                        "power",
                        now,
                        f"power {label}",
                        battery.get("charging_is_negative") is True,
                    ),
                    self._off(battery.get("working_entity")),
                )
            )
        return HouseSnapshot(
            meter_w=meter,
            inverter_w=(
                nothing if paper else power("inverter_entity", turned=inverter_turned)
            ),
            inverter_off=not paper and self._off(item.get("inverter_online_entity")),
            solar_w=optional("solar_entity"),
            car_w=optional("car_entity"),
            car_planned=self._car_planned(role, item),
            month_peak_w=optional("month_peak_entity"),
            quarter_import_w=mean,
            private=tuple(private),
            phases=tuple(phases),
        )

    def _car_planned(self, role: str, item: Mapping[str, Any]) -> bool | None:
        """Return what a "ready by" plan for the second car says now, if there is one."""
        if role != "second" or not item.get("connection"):
            return None
        plans = (self._planner.data or {}).get("connection_cars") or {}
        plan = plans.get(item["connection"]) or {}
        return plan.get("charge") is True if plan.get("control") else None

    # -- prices -------------------------------------------------------------
    def _contracts(self, role: str, now: datetime) -> Contracts:
        item = self._block.get(role) or {}
        contracts = form.contracts_of(item)
        if not contracts and role == "first":
            return site_from_config(self._planner.config).main.contracts

        def reader(name: str | None, kind: str | None, age: timedelta | None):
            return read(self._hass, name, kind, age, now)

        found, _problems = connection_from_settings(
            {"key": role, "contracts": contracts}, reader, now
        )
        return found.contracts

    def _listed(self, now: datetime) -> list[Any]:
        """Return the exchange prices from now on."""
        data = self._planner.data or {}
        listed = self._planner.price_lists.parse_intervals(
            data.get("nordpool_prices_today"),
            data.get("nordpool_prices_tomorrow"),
            now,
            lambda _slot, price, _start: price,
        )
        return [slot for slot in listed if slot.end > now]

    def _prices(
        self,
        role: str,
        contracts: Contracts,
        raw: float | None,
        start: datetime,
        now: datetime,
    ) -> tuple[float | None, float | None]:
        """Return what buying and selling cost; not believable is missing."""
        data, lists = self._planner.data or {}, self._planner.price_lists
        lookup, cost = data.get("transport_cost_lookup"), data.get("transport_cost")
        transport = lists._transport(lookup, cost, start, now)
        low, high = form.price_range(self._block.get(role) or {})
        buy, sell = (
            price if price is not None and low <= price <= high else None
            for price in (
                contracts.buy_price(raw, transport, start),
                contracts.sell_price(raw, start),
            )
        )
        return buy, sell

    def grid_now(
        self, role: str, now: datetime
    ) -> tuple[float | None, float | None, float | None]:
        """Return the meter (W) of a house and its two prices, for its cost."""
        item = self._block.get(role) or {}
        turned = item.get("import_is_negative") is True
        meter = self._input(item.get("meter_entity"), "power", now, role, turned)
        fresh = meter.age_s is not None and meter.age_s <= 60
        raw = next((s.price for s in self._listed(now) if s.start <= now), None)
        prices = self._prices(role, self._contracts(role, now), raw, now, now)
        return (meter.value if fresh else None, *prices)

    def _slots(
        self, now: datetime, houses: Mapping[str, HouseSnapshot]
    ) -> tuple[Slot, ...]:
        """Return the price slots from now on, without holes."""
        listed = self._listed(now)
        step = timedelta(minutes=15 if listed else 60)
        stamp = now.timestamp() // step.total_seconds() * step.total_seconds()
        start = dt_util.utc_from_timestamp(stamp)
        until = listed[-1].end if listed else now
        if until - now < _LEAST_AHEAD:
            day = dt_util.as_local(now).date() + timedelta(days=2)
            until = dt_util.as_utc(dt_util.start_of_local_day(day))
        contracts = {role: self._contracts(role, now) for role in HOUSES}
        loads = {role: self._expected(role, now, houses[role]) for role in HOUSES}
        month = dt_util.as_local(now).month
        slots, place = [], 0
        while start < until:
            end = min(start + step, until)
            while place < len(listed) and listed[place].end <= start:
                place += 1
            raw = None
            if place < len(listed) and listed[place].start <= start:
                raw = listed[place].price
            sides = []
            for role in HOUSES:
                buy, sell = self._prices(role, contracts[role], raw, start, now)
                sides.append(HouseSlot(buy, sell, *loads[role](start, end)))
            other = dt_util.as_local(start).month != month
            slots.append(Slot(start, end, *sides, next_month=other))
            start = end
        return tuple(slots)

    def _expected(
        self, role: str, now: datetime, house: HouseSnapshot
    ) -> Callable[[datetime, datetime], tuple[float, float, float]]:
        """Return the expected use, sun and car (W) of a slot."""

        def value(source: Input | None) -> float:
            return 0.0 if source is None or source.value is None else source.value

        solar, car = max(0.0, value(house.solar_w)), max(0.0, value(house.car_w))
        use = value(house.meter_w) - value(house.inverter_w) + solar - car
        usual = forecast(self._use.get(role) or {}, now)
        smart = self._planner._smart_charging_planner
        sure = smart.setting(CONF_SMART_CHARGE_SOLAR_CONFIDENCE) / 100
        data = self._planner.data or {}
        plan = (data.get("car_ready_plan") or {}) if role == "first" else {}
        planned = (plan.get("slots") or {}) if plan.get("control") else None
        self._read_sun(role, now)

        def at(start: datetime, end: datetime) -> tuple[float, float, float]:
            if start <= now:
                return max(0.0, use), solar, car
            hours = (end - start).total_seconds() / 3600
            load = usual(start) * 1000 if usual else use
            sun = 0.0
            if house.solar_w is not None:
                kwh = smart._solar_kwh(start, end, self._sun[role])
                sun = kwh / hours * sure * 1000
            if planned is not None:
                later = planned.get(start, (0.0, 0.0))[0] * 1000
            else:
                later = car if start - now < _SOON else 0.0
            return max(0.0, load), max(0.0, sun), max(0.0, later)

        return at

    def _read_sun(self, role: str, now: datetime) -> None:
        """Keep the forecast per day; after midnight a sensor may still show the old."""
        item = self._block.get(role) or {}
        today = dt_util.as_local(now).date()
        known = self._sun[role]
        for old in [day for day in known if day < today]:
            del known[old]
        for day, key in (
            (today, "solar_today_entity"),
            (today + timedelta(days=1), "solar_tomorrow_entity"),
        ):
            found = read(self._hass, item.get(key), "energy", None, now)
            if found.value is None or found.measured_at is None:
                continue
            if dt_util.as_local(found.measured_at).date() == today:
                known[day] = max(0.0, found.value)

    def _left_value(self, slots: tuple[Slot, ...], settings: Settings) -> float:
        """Return what a kWh in the battery is worth after the last slot."""
        worth = weight = 0.0
        for role in HOUSES:
            rows = [getattr(slot, role) for slot in slots]
            paid = [row.buy for row in rows if row.buy is not None]
            if not paid:
                continue
            mean = max(50.0, fmean(row.load_w for row in rows))
            usual = median(paid)
            if role == "first" and self._usual:
                usual = median(self._usual)
            worth, weight = worth + usual * mean, weight + mean
        if not weight:
            return 0.0
        smart = self._planner._smart_charging_planner
        part = smart.setting(CONF_SMART_CHARGE_FUTURE_VALUE) / 100
        bank = settings.battery
        out = bank.battery_efficiency * bank.discharge_efficiency
        return max(0.0, (worth / weight * part - bank.wear_cost) * out)

    # -- history ------------------------------------------------------------
    def history_is_old(self, tick: float) -> bool:
        """Return whether the use of the past days must be read again."""
        last = self._read_at
        return last is None or tick - last >= _HISTORY.total_seconds()

    async def async_read_history(self, tick: float) -> None:
        """Read the use of both houses from the statistics. May fail: then later."""
        self._read_at, self.reading_history = tick, True
        try:
            smart = self._planner._smart_charging_planner
            now = dt_util.utcnow()
            wanted: dict[str, list[tuple[str, float]]] = {}
            for role in HOUSES:
                item = self._block.get(role) or {}
                meter = -1.0 if item.get("import_is_negative") is True else 1.0
                inverter = 1.0 if item.get("charging_is_negative") is True else -1.0
                rows = [("meter_entity", meter), ("inverter_entity", inverter)]
                if self._trial and role == "second":
                    rows.pop()
                rows += [("solar_entity", 1.0), ("car_entity", -1.0)]
                wanted[role] = [(item[k], sign) for k, sign in rows if item.get(k)]
            price = self._planner.config.get(CONF_CURRENT_PRICE_ENTITY)
            names = {name for rows in wanted.values() for name, _sign in rows}
            days = max(15.0, smart.setting(CONF_SMART_CHARGE_HISTORY_DAYS))
            found = await smart._async_read_statistics(
                names | ({price} if price else set()), now - timedelta(days=days), now
            )
            for role, rows in wanted.items():
                series = [(dict(found.get(name) or []), sign) for name, sign in rows]
                hours = set.intersection(*(set(s) for s, _ in series)) if series else ()
                self._use[role] = {
                    hour: sum(s[hour] * sign for s, sign in series) / 1000
                    for hour in hours
                }
            self._usual = self._usual_prices(found.get(price) or [], now)
        finally:
            self.reading_history = False

    def _usual_prices(
        self, rows: list[tuple[datetime, float]], now: datetime
    ) -> list[float]:
        contracts = self._contracts("first", now)
        result = []
        for hour, raw in rows:
            transport = self._planner._resolve_transport_cost(
                None, hour, reference_now=now
            )
            price = contracts.buy_price(raw, transport or 0.0, hour)
            if price is not None:
                result.append(price)
        return result

    # -- all of it ----------------------------------------------------------
    def snapshot(
        self,
        now: datetime,
        tick: float,
        seconds: float,
        settings: Settings,
        paper: Paper | None,
    ) -> Snapshot:
        """Return everything that is known now."""
        houses = {role: self._house(role, now, seconds) for role in HOUSES}
        slots = self._slots(now, houses)
        level = self.level(now)
        if paper is not None:
            percent = paper.kwh / settings.battery.capacity_kwh * 100
            level = Input("calculated level", percent)
        return Snapshot(
            now=now,
            tick_s=tick,
            level=level,
            slots=slots,
            left_value=self._left_value(slots, settings),
            first=houses["first"],
            second=houses["second"],
        )


# -- publishing -------------------------------------------------------------------
@dataclass
class Epoch:
    """One life of the targets: from a start, or a change, to the next."""

    start: Start
    shares: Shares
    memory: Memory = field(default_factory=Memory)
    # Per house the choice by hand in the set that ``memory`` is from.
    by_hand: dict[str, shared_hand.Choice] = field(default_factory=dict)
    paper: Paper | None = None
    paper_at: float | None = None
    last: TargetSet | None = None
    shown: TargetSet | None = None
    shown_at: float | None = None


class SharedTargets:
    """Publishes the targets of one planner."""

    def __init__(self, hass: HomeAssistant, entry: Any, planner: Any) -> None:
        self._hass, self._entry, self._planner = hass, entry, planner
        self._add: Callable | None = None
        self._on = self._busy = False
        self._block: dict[str, Any] | None = None
        self._settings: Settings | None = None
        self._lacking: list[str] = []
        self._reader: Reader | None = None
        self._epoch: Epoch | None = None
        self._clock = Clock()
        self._stop_clock: Callable[[], None] | None = None
        self._told: str | None = None
        self.sensor: TargetsSensor | TrialSensor | None = None
        self.hand = Hand(planner)
        self.balance = SharedBalance(hass, entry)
        # How the button and number platforms add an entity.
        self.adders: dict[str, Callable] = {}
        self._controls: list[Any] = []
        # The words of the page, the last set they tell, and what the view shows.
        self.page: shared_page.TwoHousesSensor | None = None
        self._set: tuple[Mapping[str, Any], datetime] | None = None
        self._shows: tuple[Any, ...] | None = None
        self._stop_page: Callable[[], None] | None = None
        self._costs: dict[str, shared_page.GridCost] = {}

    # -- life ---------------------------------------------------------------
    @property
    def mode(self) -> str:
        """Return off, trial or on."""
        return form.mode_of(self._block)

    def start(self, add_entities: Callable | None) -> None:
        """Begin; returns at once."""
        self._add, self._on = add_entities, True
        self._block = None
        # The planner writes the dashboard itself at its start.
        self._shows = shared_page.signature(self._entry)
        self.apply()

    def apply(self) -> None:
        """Follow the settings. Every change begins again with a safe time."""
        if not self._on:
            return
        self._follow_page()
        block = deepcopy(dict(targets_of(self._entry)))
        if block == self._block:
            self._tell_page()
            return
        before, self._block = self.mode if self._block is not None else None, block
        if self.mode != before:
            self._leave()
            self._clean_up()
        if self.mode == form.OFF:
            self._keep_balance()
            self._tell_page()
            return
        self._settings, self._lacking = form.settings_from(block)
        self._keep_balance()
        self._reader = Reader(self._hass, self._planner, block, self.mode == form.TRIAL)
        if self.sensor is None:
            kind = TrialSensor if self.mode == form.TRIAL else TargetsSensor
            self.sensor = kind(self._entry)
            if self._add is not None:
                self._add([self.sensor], False)
        self._take_hand(block)
        if self._stop_clock is None:
            self._stop_clock = async_track_time_interval(
                self._hass, self._on_time, timedelta(seconds=_TICK_S)
            )
        self._begin_again()
        self._on_time()

    def _keep_balance(self) -> None:
        """Begin a new account, or remove it. Its faults never reach the targets."""
        try:
            self.balance.apply(self.mode == form.ON, self._settings, self._add)
        except Exception:
            _LOGGER.exception("The balance between the houses could not begin")

    def _follow_page(self) -> None:
        """Keep the sensor of the page and the view as the settings now want them."""
        shows = shared_page.signature(self._entry)
        if shows != self._shows:
            self._shows = shows
            self._beside(
                async_setup_or_update_dashboard(self._hass, self._entry), "page"
            )
        block = targets_of(self._entry)
        wanted = shows is not None and shows[0] == "shared"
        if wanted and self.page is None:
            self.page = shared_page.TwoHousesSensor(self._entry)
            if self._add is not None:
                self._add([self.page], False)
            self._costs = {role: shared_page.GridCost() for role in HOUSES}
            self._stop_page = async_track_time_interval(
                self._hass, self._on_page_time, timedelta(seconds=_TICK_S)
            )
        elif not wanted:
            self._leave_page()
            registry = er.async_get(self._hass)
            unique_id = shared_page.TwoHousesSensor.unique_id_of(self._entry)
            if found := registry.async_get_entity_id("sensor", DOMAIN, unique_id):
                registry.async_remove(found)
        if not block:
            self._set = None

    def _leave_page(self, keep_id: bool = False) -> None:
        if self._stop_page is not None:
            self._stop_page()
        self._stop_page = None
        page, self.page = self.page, None
        if page is not None:
            page.withdraw(for_good=not keep_id)

    @callback
    def _on_page_time(self, _now: datetime | None = None) -> None:
        self._count_cost()
        self._tell_page()

    def _count_cost(self) -> None:
        """Count what the grid costs each house today; only the page shows it."""
        now = dt_util.utcnow()
        reader = Reader(self._hass, self._planner, self._block or {}, False)
        for role, cost in self._costs.items():
            try:
                found = reader.grid_now(role, now)
            except Exception:
                _LOGGER.debug("The cost of a house is not known", exc_info=True)
                found = (None, None, None)
            cost.follow(now, *found)

    def _tell_page(self) -> None:
        """Say in words what is so now. Never raises."""
        if self.page is None:
            return
        try:
            self.page.show(*self._page_words())
        except Exception:
            _LOGGER.warning("The page of the two houses is not told", exc_info=True)

    def _page_words(self) -> tuple[str, dict[str, str]]:
        mode, now = self.mode, dt_util.utcnow()
        names = {role: form.name_of(self._block, role) for role in HOUSES}
        waiting = values = None
        if self._epoch is not None:
            waits = self._epoch.start.waits(now.timestamp(), time.monotonic())
            waiting = waits and _waiting(*waits)
        if self._set is not None and now <= self._set[1]:
            values = self._set[0]
        words = {}
        for role in HOUSES:
            by_hand = []
            if mode == form.ON:
                if told := self.hand.words(role):
                    by_hand.append(told)
                if role == "first" and self.hand.not_followed:
                    by_hand.append(
                        "A force charge or typed sale from before is not followed: "
                        "press again."
                    )
            cost = shared_page.cost_words(
                self._hass, self._entry, role, self._costs.get(role)
            )
            words[role] = shared_page.house_words(
                names[role], mode, role, values, waiting, by_hand, cost
            )
        words["battery"] = words["balance"] = ""
        state = mode
        if mode == form.OFF:
            words["notice"] = (
                "Shared battery targets are off. After switching them off, wait "
                "3 minutes before another automation takes over."
            )
        else:
            level = self._level_words(values, now)
            words["battery"] = f"Shared battery: {level}"
            account = self.balance.account
            if mode == form.ON and account is not None and self._settings is not None:
                words["battery"] += "\n\n" + shared_page.round_trip_words(
                    self._settings.battery, account.round_trip.value
                )
            words["balance"] = shared_page.balance_words(self._hass, self._entry, names)
            words["notice"] = ""
        if mode == form.TRIAL:
            words["notice"] = "Choices by hand are not followed in a trial."
            for key in ("battery", "balance", "notice"):
                words[key] = f"{shared_page.TRIAL_WORDS}\n\n{words[key]}"
        elif mode == form.ON:
            words["notice"] = (
                "A choice by hand does not look at money, and ends at its level, "
                "its end time, with Stop and at every start."
            )
            if waiting:
                state = shared_page.STARTING
        return state, words

    def _level_words(self, values: Mapping[str, Any] | None, now: datetime) -> str:
        if self.mode == form.TRIAL:
            level = (values or {}).get("calculated_level")
            return "not known" if level is None else f"{level:.0f} % (calculated)"
        if self._reader is None:
            return "not known"
        level = self._reader.level(now)
        if level.value is None or (level.age_s is not None and level.age_s > 300):
            return "not measured"
        return f"{level.value:.0f} %"

    def _take_hand(self, block: Mapping[str, Any]) -> None:
        """Give the choices by hand their settings, and their buttons while on."""
        self.hand.settings = self._settings
        self.hand.names = {role: form.name_of(block, role) for role in HOUSES}
        if self.mode != form.ON:
            return
        if self._controls:
            for entity in self._controls:
                entity.take_name()
            return
        made = shared_hand.controls(self._entry, self.hand, self._on_time)
        for platform, entities in made.items():
            if add := self.adders.get(platform):
                self._controls += entities
                add(entities)

    def stop(self) -> None:
        """Be quiet. What was published ends by its own time."""
        self._on = False
        self.balance.stop()
        self._leave_page(keep_id=True)
        self._leave(keep_id=True)
        self._block = None

    def _leave(self, keep_id: bool = False) -> None:
        if self._stop_clock is not None:
            self._stop_clock()
        self._stop_clock = self._epoch = self._reader = None
        sensor, self.sensor = self.sensor, None
        if sensor is not None:
            sensor.withdraw(for_good=not keep_id)
        controls, self._controls = self._controls, []
        for entity in controls:
            entity.withdraw(for_good=not keep_id)
        # Nothing of them is kept: after a change of position they begin as new.
        self.hand.chosen.clear()
        self._set = None

    def _clean_up(self) -> None:
        """Remove the sensor of a position that is not in use, also from an old run."""
        registry = er.async_get(self._hass)
        for mode, kind in ((form.ON, TargetsSensor), (form.TRIAL, TrialSensor)):
            if mode != self.mode:
                unique_id = kind.unique_id_of(self._entry)
                found = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
                if found:
                    registry.async_remove(found)
        if self.mode == form.ON:
            return
        for platform, keys in (
            ("button", shared_hand.BUTTON_KEYS),
            ("number", shared_hand.NUMBER_KEYS),
        ):
            for key in keys:
                unique_id = shared_hand.unique_id_of(self._entry, key)
                found = registry.async_get_entity_id(platform, DOMAIN, unique_id)
                if found:
                    registry.async_remove(found)

    def _begin_again(self, set_back: bool = False) -> None:
        """Forget everything and be safe for a while; older results do not count."""
        end = self._hass.data.get(_ENDS, {}).get(self._entry.entry_id)
        now, tick = dt_util.utcnow().timestamp(), time.monotonic()
        shares = Shares(*form.sharing_of(self._block))
        self._epoch = Epoch(Start(now, tick, end, set_back), shares)
        self._clock = Clock((now, tick))
        # No choice by hand survives a start, a change or a jump of the clock.
        self.hand.begin_again()
        self._set = None

    # -- clock --------------------------------------------------------------
    @callback
    def _on_time(self, _now: datetime | None = None) -> None:
        """Look whether a new set is due. Never raises."""
        try:
            self._look()
        except Exception as err:
            self._tell(err)

    def _look(self) -> None:
        if self._epoch is None or self._reader is None:
            return
        now, tick = dt_util.utcnow(), time.monotonic()
        seconds, begins, set_back = self._clock.look(now.timestamp(), tick)
        if begins:
            self._begin_again(set_back)
        if self.sensor is not None:
            self.sensor.end_old(now)
        if self._busy:
            return  # one calculation at a time; one that hangs gives no new set
        self._busy = True
        reader = self._reader
        if reader.history_is_old(tick) and not reader.reading_history:
            self._beside(self._history(reader, tick), "history")
        self._beside(self._run(self._epoch, reader, now, tick, seconds), "targets")

    def _beside(self, work: Any, name: str) -> None:
        self._hass.async_create_background_task(work, f"{DOMAIN} shared {name}")

    async def _history(self, reader: Reader, tick: float) -> None:
        try:
            await reader.async_read_history(tick)
        except Exception:
            _LOGGER.debug("The use of the past days is not known", exc_info=True)

    async def _run(
        self, epoch: Epoch, reader: Reader, now: datetime, tick: float, seconds: float
    ) -> None:
        """Calculate beside everything else, and publish when it still counts."""
        try:
            settings = self._settings
            starting = epoch.start.waits(now.timestamp(), tick)
            memory, by_hand = epoch.memory, {}
            if settings is None:
                names = ", ".join(self._lacking)
                targets = replace(
                    safe_set(None, f"Not complete: {names}."),
                    missing=tuple(self._lacking),
                )
            else:
                if self.mode == form.TRIAL:
                    self._paper(epoch, reader, settings, now, tick)
                snapshot = reader.snapshot(now, tick, seconds, settings, epoch.paper)
                if self.mode == form.ON:
                    self.balance.follow(snapshot)
                    self.hand.follow(snapshot.level.value, snapshot.level.age_s)
                    by_hand = self._by_hand(epoch)
                    snapshot = _with_hand(snapshot, by_hand)
                targets, memory = await self._hass.async_add_executor_job(
                    epoch.shares.decide,
                    _decide,
                    snapshot,
                    settings,
                    Memory() if starting else memory,
                    reader.limits(now),
                )
            if epoch is not self._epoch:
                return  # a start, a change or a jump came between
            if time.monotonic() - tick > _TOO_LATE_S:
                return
            if starting:
                # Nothing of this answer is used, so nothing of it is remembered.
                reason = _waiting(*starting)
                targets = replace(
                    targets,
                    first=_all_zero(targets.first, reason),
                    second=_all_zero(targets.second, reason),
                )
            else:
                epoch.memory, epoch.by_hand = memory, by_hand
            epoch.last = targets
            self._told = None
            if self._publish(epoch, targets, now, tick) and not starting:
                epoch.shares.issued(tick)
        except Exception as err:
            self._tell(err)
        finally:
            self._busy = False

    def _by_hand(self, epoch: Epoch) -> dict[str, shared_hand.Choice]:
        """Return the choices to tell now.

        The decision keeps a choice that ended at its level as ended. So when the same
        is chosen again after an end, one set without a choice comes between.
        """
        before = epoch.by_hand
        return {
            role: choice
            for role, choice in self.hand.choices.items()
            if role not in before
            or before[role] is choice
            or _told(before[role]) != _told(choice)
        }

    def _paper(
        self,
        epoch: Epoch,
        reader: Reader,
        settings: Settings,
        now: datetime,
        tick: float,
    ) -> None:
        """Let the calculated battery of a trial go on. Only its start is measured."""
        if epoch.paper is None:
            level = reader.level(now)
            known = level.value is not None and 0 <= level.value <= 100
            if known and level.age_s is not None and level.age_s <= 300:
                capacity = settings.battery.capacity_kwh
                epoch.paper = Paper(capacity * level.value / 100)
        elif epoch.last is not None and epoch.paper_at is not None:
            hours = min(tick - epoch.paper_at, _VALID.total_seconds()) / 3600
            epoch.paper.go_on(hours, epoch.last, settings)
        epoch.paper_at = tick

    def _publish(
        self, epoch: Epoch, targets: TargetSet, now: datetime, tick: float
    ) -> bool:
        """Show a new set when it changed, or when it is time; return whether."""
        if self.sensor is None:
            return False
        if epoch.shown_at is not None:
            passed = tick - epoch.shown_at
            if passed < _TICK_S - 0.5:
                return False
            if passed < _EVERY_S - 0.5 and _same(targets, epoch.shown):
                return False
        last = self._hass.data.get(_NUMBER, 0)
        number = max(int(now.timestamp()), last + 1)
        self._hass.data[_NUMBER] = number
        names = {role: form.name_of(self._block, role) for role in HOUSES}
        shown = as_attributes(targets, names, number, now)
        if self.mode == form.TRIAL:
            level = None
            if epoch.paper is not None and self._settings is not None:
                share = epoch.paper.kwh / self._settings.battery.capacity_kwh
                level = round(share * 100, 1)
            shown = {"calculated_level": level, **shown}
        self._set = (shown, now + _VALID)
        if self.mode == form.TRIAL:
            shown = {"trial_set": json.dumps(shown, ensure_ascii=False)}
        self.sensor.publish(number, shown, now + _VALID)
        epoch.shown, epoch.shown_at = targets, tick
        ends = self._hass.data.setdefault(_ENDS, {})
        end, key = (now + _VALID).timestamp(), self._entry.entry_id
        ends[key] = max(ends.get(key, end), end)
        self._tell_page()
        return True

    def _tell(self, err: Exception) -> None:
        """Log a fault once, not at every tick."""
        if repr(err) != self._told:
            _LOGGER.warning("No new shared targets: %r", err, exc_info=err)
        self._told = repr(err)


def _same(one: TargetSet, other: TargetSet | None) -> bool:
    """Return whether two sets ask the same; the words and the forecast do not count."""
    if other is None or one.missing != other.missing:
        return False
    nothing = PlannedFlow(0.0, 0.0, 0.0)
    return all(
        replace(getattr(one, role), reason="", planned=nothing)
        == replace(getattr(other, role), reason="", planned=nothing)
        for role in HOUSES
    )
