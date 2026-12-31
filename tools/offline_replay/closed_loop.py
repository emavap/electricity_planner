"""Closed-loop replay: the real planner drives a simulated battery.

Every step the production coordinator sees the states known at that moment and
returns a grid setpoint. The plant applies it the way the Victron ESS does:
the battery supplies or absorbs whatever keeps the grid at the setpoint, within
its power and energy limits. The next step sees the resulting battery level.

Household data are never part of the repository; pass them in as a file made
with :func:`Site.load`. ``synthetic_site`` builds invented data for the tests.
"""

from __future__ import annotations

import asyncio
import bisect
import importlib
import json
import math
import random
import types
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import fmean, median
from typing import Any

from custom_components.electricity_planner import charger_limit as charger_limit_module
from custom_components.electricity_planner import strategies as strategies_module

from .car_world import CAR_CONFIG
from .runtime import (
    ENT,
    LOCAL_TZ,
    NORDPOOL_AREA,
    FakeHass,
    ForbiddenServiceCall,
    SimClock,
    base_entity_config,
    build_coordinator,
    isolated_runtime,
)

SLOT = 900
PACKAGE = "custom_components.electricity_planner"


@dataclass
class Site:
    """Recorded (or invented) inputs on a regular grid of ``step`` seconds."""

    step: int
    start: int  # UTC timestamp of the first row
    house: list[float | None]  # W, without the car
    solar: list[float | None]  # W
    car: list[float | None]  # W
    prices: dict[int, float]  # raw €/kWh per 15 minutes (UTC start)
    config: dict[str, Any]
    # local date -> kWh, as the forecast sensor gave it before that day began;
    # missing days use the day before (a poor but honest forecast).
    forecasts: dict[str, float] = field(default_factory=dict)
    other_soc: list[float | None] | None = None
    # hourly history from before the replay, for the planner's statistics
    house_history: dict[int, float] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path) -> "Site":
        raw = json.loads(Path(path).read_text())
        raw["prices"] = {int(k): v for k, v in raw["prices"].items()}
        raw["house_history"] = {
            int(k): v for k, v in raw.get("house_history", {}).items()
        }
        return cls(**raw)

    def finer(self, step: int) -> "Site":
        """Return the same site with shorter steps, each value repeated.

        The live planner reacts within seconds. Long steps let the battery run past
        its reserve before the planner sees it.
        """
        times, rest = divmod(self.step, step)
        if rest:
            raise ValueError(f"{step} s does not divide {self.step} s")

        def repeat(values):
            return values and [v for v in values for _ in range(times)]

        return replace(
            self,
            step=step,
            house=repeat(self.house),
            solar=repeat(self.solar),
            car=repeat(self.car),
            other_soc=repeat(self.other_soc),
        )

    def row(self, t: int) -> int:
        return (t - self.start) // self.step

    def at(self, values: list[float | None], t: int) -> float | None:
        i = self.row(t)
        return values[i] if 0 <= i < len(values) else None


@dataclass(frozen=True)
class Plant:
    """Physical battery; measured values belong in the site file's config."""

    capacity_kwh: float = 30.0
    efficiency: float = 0.80  # round trip
    max_kw: float = 4.5
    minimum_soc: float = 5.0

    def step(
        self, energy: float, net_kw: float, setpoint_kw: float, hours: float
    ) -> tuple[float, float]:
        """Return (energy, grid kW) after keeping the grid near the setpoint."""
        one_way = self.efficiency**0.5
        want = setpoint_kw - net_kw  # AC power into the battery
        if want >= 0:
            room = max(0.0, self.capacity_kwh - energy) / one_way / hours
            power = min(want, self.max_kw, room)
            return energy + power * hours * one_way, net_kw + power
        floor = self.capacity_kwh * self.minimum_soc / 100
        available = max(0.0, energy - floor) * one_way / hours
        power = min(-want, self.max_kw, available)
        return energy - power * hours / one_way, net_kw - power


def _local(t: int) -> datetime:
    return datetime.fromtimestamp(t, LOCAL_TZ)


class _Prices:
    """Nord Pool answers with the publication time of the day-ahead auction."""

    def __init__(self, prices: dict[int, float], publish: tuple[int, int]) -> None:
        self.prices = prices
        self.publish = publish
        self.days: dict[date, list[int]] = {}
        for t in sorted(prices):
            self.days.setdefault(_local(t).date(), []).append(t)

    def response_for(self, day: date, now: datetime) -> dict[str, Any] | None:
        local = now.astimezone(LOCAL_TZ)
        tomorrow = local.date() + timedelta(days=1)
        published = day <= local.date() or (
            day == tomorrow and (local.hour, local.minute) >= self.publish
        )
        if not published or day not in self.days:
            return None

        def iso(t: int) -> str:
            return datetime.fromtimestamp(t, timezone.utc).isoformat()

        return {
            NORDPOOL_AREA: [
                {
                    "start": iso(t),
                    "end": iso(t + SLOT),
                    "price": self.prices[t] * 1000,
                }
                for t in self.days[day]
            ]
        }


def buy_price(config: dict[str, Any], raw: float, t: int) -> float:
    """All-in import price, calculated independently of the integration."""
    when = _local(t)
    day = when.weekday() < 5 and 7 <= when.hour < 22
    grid = config["transport_cost_day"] if day else config["transport_cost_night"]
    fixed = sum(
        config[k]
        for k in (
            "energy_tax_accijns",
            "energy_tax_bijdrage",
            "energy_cost_gsc",
            "energy_cost_wkk",
        )
    )
    return (
        raw * config["price_adjustment_multiplier"]
        + config["price_adjustment_offset"]
        + grid
        + fixed
    ) * config["buy_vat_multiplier"]


def feedin_price(config: dict[str, Any], raw: float) -> float:
    return (
        raw * config["feedin_adjustment_multiplier"]
        + config["feedin_adjustment_offset"]
    )


def _daily_solar(site: Site) -> dict[date, float]:
    days: dict[date, float] = {}
    for i, watts in enumerate(site.solar):
        day = _local(site.start + i * site.step).date()
        days[day] = days.get(day, 0.0) + (watts or 0.0) * site.step / 3.6e6
    return days


@dataclass
class RunResult:
    rows: list[dict[str, Any]]
    end_kwh: float
    errors: list[str]


async def run(
    site: Site,
    start: datetime,
    end: datetime,
    *,
    plant: Plant = Plant(),
    start_soc: float = 50.0,
    monthly_peak_w: float = 0.0,
    publish: tuple[int, int] = (13, 0),
    overrides: dict[str, Any] | None = None,
    perfect_forecast: bool = False,
    policy: str = "planner",
    outages: list[tuple[int, int, str]] | None = None,
    plant_car_w: float = 7400.0,
    constants: dict[str, Any] | None = None,
    world: Any = None,
) -> RunResult:
    """Drive the coordinator from ``start`` to ``end``; ``policy`` "none" never buys.

    ``outages`` is a list of (from, to, input) with input one of ``ENT``'s names;
    the state reads "unavailable" during that time. ``constants`` changes module
    constants of the integration for this run, e.g.
    ``{"smart_charging._START_TOLERANCE": 0.0}``. ``world`` is a
    :class:`~tools.offline_replay.car_world.CarWorld`: a car that follows the
    planner instead of the recorded car.
    """
    t, stop = int(start.timestamp()), int(end.timestamp())
    clock = SimClock(start)
    hass = FakeHass(_Prices(site.prices, publish), clock)
    config = {**base_entity_config(), **site.config, **(overrides or {})}
    if world is not None:
        config.update(CAR_CONFIG)
    config["battery_capacities"] = {
        ENT.soc_victron: plant.capacity_kwh,
        ENT.soc_huawei: 10.0,
    }
    solar_days = _daily_solar(site)
    hourly_prices: dict[int, list[float]] = {}
    for when, value in site.prices.items():
        hourly_prices.setdefault(when - when % 3600, []).append(value)
    price_rows = [(k, fmean(v)) for k, v in sorted(hourly_prices.items())]
    house_hours: dict[int, list[float]] = {
        k: [v] for k, v in site.house_history.items()
    }
    for i, watts in enumerate(site.house):
        when = site.start + i * site.step
        if watts is not None:
            house_hours.setdefault(when - when % 3600, []).append(watts)
    house_rows = [(k, fmean(v)) for k, v in sorted(house_hours.items())]
    price_keys = [k for k, _ in price_rows]
    house_keys = [k for k, _ in house_rows]

    async def statistics(_self, _ids, since: datetime, until: datetime):
        """Only completed hours before the simulated moment, like the recorder."""

        def cut(rows, keys):
            low = bisect.bisect_left(keys, since.timestamp())
            high = bisect.bisect_right(keys, until.timestamp() - 3600)
            return [
                (datetime.fromtimestamp(k, timezone.utc), v) for k, v in rows[low:high]
            ]

        return {
            ENT.current_price: cut(price_rows, price_keys),
            ENT.house: cut(house_rows, house_keys),
        }

    def forecast(day: date) -> float:
        if perfect_forecast:
            return solar_days.get(day, 0.0)
        known = site.forecasts.get(day.isoformat())
        if known is not None:
            return known
        today = clock.now.astimezone(LOCAL_TZ).date()
        return solar_days.get(min(day, today) - timedelta(days=1), 0.0)

    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    energy = plant.capacity_kwh * start_soc / 100
    peak, month = monthly_peak_w, None
    quarter: list[float] = []
    hours = site.step / 3600
    # The charger obeys the planner's limit; what it could not take waits.
    car_limit, car_waiting = plant_car_w, 0.0
    saved_time = strategies_module.time
    saved_car_gap = charger_limit_module._LONGEST_GAP
    saved_gap = strategies_module.SolarPriorityStrategy.MAX_SAMPLE_GAP_SECONDS
    replaced = []
    for name, value in (constants or {}).items():
        module_name, attribute = name.rsplit(".", 1)
        module = importlib.import_module(f"{PACKAGE}.{module_name}")
        replaced.append((module, attribute, getattr(module, attribute)))
        setattr(module, attribute, value)
    with isolated_runtime(clock):
        strategies_module.time = types.SimpleNamespace(
            monotonic=lambda: clock.now.timestamp()
        )
        # One sample per step instead of one per 10 s: sustained sun is seen
        # after one step.
        strategies_module.SolarPriorityStrategy.MAX_SAMPLE_GAP_SECONDS = site.step * 1.5
        charger_limit_module._LONGEST_GAP = timedelta(seconds=site.step * 1.5)
        try:
            coordinator = await build_coordinator(hass, config)
            planner = coordinator._smart_charging_planner
            planner._async_read_statistics = types.MethodType(statistics, planner)
            while t < stop:
                slot = t - t % SLOT
                house, solar = site.at(site.house, t), site.at(site.solar, t)
                raw = site.prices.get(slot)
                if house is None or solar is None or raw is None:
                    t += site.step
                    continue
                car_waiting += (site.at(site.car, t) or 0.0) * hours
                car = min(car_waiting / hours, car_limit, plant_car_w)
                car_waiting -= car * hours
                if world is not None:
                    car = world.watts
                local = _local(t)
                if local.month != month:
                    if month is not None:
                        peak = 0.0
                    month = local.month
                clock.set(datetime.fromtimestamp(t + 5, timezone.utc))
                before = lambda values, now: (  # noqa: E731
                    v if (v := site.at(values, t - site.step)) is not None else now
                )
                day_prices = [
                    site.prices[x]
                    for x in hass.services._price_book.days.get(local.date(), [])
                ]
                soc = energy / plant.capacity_kwh * 100
                other = site.at(site.other_soc, t) if site.other_soc else 10.0
                seen_house = before(site.house, house)
                seen_solar = before(site.solar, solar)
                states = {
                    ENT.current_price: raw,
                    ENT.next_price: site.prices.get(slot + SLOT, raw),
                    ENT.highest_price: max(day_prices),
                    ENT.lowest_price: min(day_prices),
                    ENT.soc_victron: round(soc * 2) / 2,
                    ENT.soc_huawei: other,
                    ENT.solar: seen_solar,
                    ENT.house: seen_house,
                    ENT.car: car,
                    ENT.grid: rows[-1]["grid_kw"] * 1000 if rows else 0.0,
                    ENT.monthly_peak: peak,
                    ENT.forecast_today: round(forecast(local.date()), 3),
                    ENT.forecast_tomorrow: round(
                        forecast(local.date() + timedelta(days=1)), 3
                    ),
                }
                for since, until, name in outages or []:
                    if since <= t < until:
                        states[getattr(ENT, name)] = "unavailable"
                for entity_id, value in states.items():
                    unit = {"unit_of_measurement": "%"} if "soc" in entity_id else None
                    hass.states.set(entity_id, value, unit)
                if world is not None:
                    # The planner's meter convention: import is negative.
                    imported = rows[-1]["grid_kw"] * 1000 if rows else 0.0
                    hass.states.set(ENT.grid, -imported)
                    await world.before(hass, coordinator, t)
                if policy == "none":
                    data = {"grid_setpoint": car}
                else:
                    try:
                        data = await coordinator._async_update_data()
                    except Exception as err:  # reported with the result
                        errors.append(f"{local.isoformat()}: {err}")
                        data = {"grid_setpoint": 0}
                    coordinator.data = data
                setpoint = float(data.get("grid_setpoint") or 0)
                # No permission stops the charger; 6 A is the least it can do.
                car_limit = float(data.get("charger_limit") or 0)
                car_limit = max(1400.0, car_limit) if car_limit > 0 else 0.0
                if world is not None:
                    car = world.step(t, data, hours)
                net = (house + car - solar) / 1000
                previous = energy
                energy, grid = plant.step(energy, net, setpoint / 1000, hours)
                curtailed = 0.0
                if grid < 0 and not data.get("feedin_solar", True):
                    curtailed, grid = -grid, 0.0
                quarter.append(grid)
                if (t + site.step) % SLOT == 0:
                    peak = max(peak, fmean(quarter) * 1000)
                    quarter = []
                plan = data.get("smart_charge_plan") or {}
                buy = buy_price(site.config, raw, t)
                rows.append(
                    {
                        "t": t,
                        "soc": energy / plant.capacity_kwh * 100,
                        "grid_kw": grid,
                        "battery_kwh": energy - previous,
                        "setpoint": setpoint,
                        "car_kw": car / 1000,
                        "car_waiting_kwh": car_waiting / 1000,
                        "charge": bool(data.get("battery_grid_charging")),
                        "hold": bool(data.get("battery_reserve_hold")),
                        "smart": bool(plan.get("available")),
                        "limit": data.get("grid_setpoint_reason"),
                        "reason": data.get("battery_grid_charging_reason"),
                        "buy": buy,
                        "usual": plan.get("usual_price"),
                        "seen_buy": (data.get("price_analysis") or {}).get(
                            "current_price"
                        ),
                        "peak": peak,
                        "cost": (
                            grid * buy
                            if grid > 0
                            else grid * feedin_price(site.config, raw)
                        )
                        * hours,
                        "curtailed": curtailed * hours,
                    }
                )
                t += site.step
        finally:
            for module, attribute, value in replaced:
                setattr(module, attribute, value)
            strategies_module.time = saved_time
            strategies_module.SolarPriorityStrategy.MAX_SAMPLE_GAP_SECONDS = saved_gap
            charger_limit_module._LONGEST_GAP = saved_car_gap
    if hass.services.forbidden_calls:
        raise ForbiddenServiceCall(str(hass.services.forbidden_calls))
    return RunResult(rows, energy, errors)


def run_sync(*args: Any, **kwargs: Any) -> RunResult:
    return asyncio.run(run(*args, **kwargs))


def score(
    result: RunResult, site: Site, plant: Plant = Plant(), start_soc: float = 50.0
) -> dict[str, float]:
    """Money and wear of one run; energy left in the battery is valued."""
    rows, hours = result.rows, site.step / 3600
    one_way = plant.efficiency**0.5
    stored = result.end_kwh - plant.capacity_kwh * start_soc / 100
    value = stored * one_way * median(r["buy"] for r in rows)
    quarters: dict[int, list[float]] = {}
    for r in rows:
        quarters.setdefault(r["t"] - r["t"] % SLOT, []).append(r["grid_kw"])
    starts = sum(b["charge"] and not a["charge"] for a, b in zip(rows, rows[1:]))
    return {
        "eur": round(sum(r["cost"] for r in rows) - value, 2),
        "import_kwh": round(sum(max(0, r["grid_kw"]) for r in rows) * hours, 1),
        "export_kwh": round(sum(max(0, -r["grid_kw"]) for r in rows) * hours, 1),
        "peak_kw": round(max(fmean(v) for v in quarters.values()), 2),
        "cycles": round(
            sum(max(0, -r["battery_kwh"]) for r in rows) / plant.capacity_kwh, 1
        ),
        "charge_starts": starts,
        "charge_hours": round(sum(r["charge"] for r in rows) * hours, 1),
        "hold_hours": round(sum(r["hold"] for r in rows) * hours, 1),
        "car_short_kwh": round(rows[-1]["car_waiting_kwh"], 1),
        "errors": len(result.errors),
    }


SYNTHETIC_CONFIG: dict[str, Any] = {
    # Round, invented numbers; same keys as an installed configuration.
    "price_adjustment_multiplier": 1.0,
    "price_adjustment_offset": 0.005,
    "feedin_adjustment_multiplier": 1.0,
    "feedin_adjustment_offset": -0.01,
    "buy_vat_multiplier": 1.06,
    "transport_cost_day": 0.06,
    "transport_cost_night": 0.05,
    "energy_tax_accijns": 0.05,
    "energy_tax_bijdrage": 0.002,
    "energy_cost_gsc": 0.012,
    "energy_cost_wkk": 0.004,
    "base_grid_setpoint": 4000.0,
    "max_battery_power": 4500.0,
    "max_grid_power": 7400.0,
    "max_car_power": 7400.0,
    "min_soc_threshold": 5.0,
    "emergency_soc_threshold": 5.0,
    "feedin_price_threshold": 0.01,
    "negative_buy_threshold": -0.01,
    "smart_charge_enabled": True,
    "smart_charge_efficiency": 80.0,
}


def synthetic_site(
    start: datetime, days: int, seed: int = 1, *, history_days: int = 15, **config: Any
) -> Site:
    """Invent a household: day/night prices, spikes, sun, a load and a car."""
    rnd = random.Random(seed)
    first = int(start.timestamp()) - history_days * 86400
    first -= first % 3600
    rows = (days + history_days) * 96 + 4  # one hour more for a 25-hour day
    level, spread = rnd.uniform(0.04, 0.16), rnd.uniform(0.01, 0.10)
    sunny = rnd.uniform(0, 4000)
    house, solar, car, prices = [], [], [], {}
    noise = cloud = factor = 0.0
    car_until = -1
    for i in range(rows + 192):
        t = first + i * SLOT
        hour = _local(t).hour + _local(t).minute / 60
        if i % 96 == 0:
            cloud, factor = rnd.random(), rnd.choice((0.3, 1.0, 1.0, 1.0, 2.5))
        noise = 0.8 * noise + rnd.gauss(0, 0.004)
        shape = -math.cos((hour - 3) / 24 * 2 * math.pi)
        evening = 1.2 if 17 <= hour < 21 else 0.0
        sun = max(0.0, math.sin((hour - 7) / 12 * math.pi)) * cloud
        prices[t] = round(
            level
            + spread * factor * (shape + evening)
            - sun * sunny / 4000 * 0.09
            + noise,
            5,
        )
        if i >= rows:
            continue
        load = 350 + 500 * evening + (rnd.random() < 0.05) * rnd.uniform(500, 4000)
        house.append(round(load + rnd.uniform(0, 300)))
        solar.append(round(sun * sunny))
        if 18 <= hour < 22 and rnd.random() < 0.01:
            car_until = i + rnd.randint(4, 24)
        car.append(3500.0 if i < car_until else 0.0)
    return Site(SLOT, first, house, solar, car, prices, {**SYNTHETIC_CONFIG, **config})
