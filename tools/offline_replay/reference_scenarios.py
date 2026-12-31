"""The input series of the reference replay. All household data are invented."""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import datetime
from datetime import time as clock_time
from datetime import timedelta
from typing import Any

from .car_world import CAR_CONFIG, CarWorld
from .closed_loop import LOCAL_TZ, SLOT, Site, synthetic_site
from .reference import Run, Scenario
from .runtime import ENT

# The settings of a normal installation, in round numbers.
CONFIG: dict[str, Any] = {
    **CAR_CONFIG,
    "price_threshold": 0.25,
    "use_average_threshold": True,
    "use_dynamic_threshold": True,
    "dynamic_threshold_confidence": 65.0,
    "very_low_price_threshold": 10.0,
    "max_soc_threshold": 40.0,
    "max_soc_threshold_sunny": 30.0,
    "max_soc_threshold_solar": 50.0,
    "sunny_forecast_threshold_kwh": 15.0,
    "soc_price_multiplier_max": 1.3,
    "soc_buffer_target": 40.0,
    "predictive_charging_min_soc": 30.0,
    "significant_solar_threshold": 1500.0,
    "min_car_charging_threshold": 100.0,
    "min_car_charging_duration": 2.0,
    "car_permissive_threshold_multiplier": 1.2,
    "car_use_battery_arbitrage": True,
    "car_ready_kwh_per_percent": 0.8,
    "arbitrage_mode_reserve_soc": 60.0,
    "arbitrage_mode_reserve_soc_sunny": 40.0,
    "arbitrage_mode_max_export_power": 4000.0,
    "arbitrage_mode_deadline_hour": 10.0,
    "max_inverter_power": 4400.0,
    "inverter_export_limit": 100.0,
    "inverter_export_deadband": 50.0,
    "inverter_derating_soc_bypass_threshold": 95.0,
    "solar_forecast_start_hour": 20,
    "phase_mode": "single_phase",
}
ORDINARY = {"smart_charge_enabled": False}

_TARIFF = "sensor.replay_tariff"

SCENARIOS: dict[str, Callable[[], Scenario]] = {}


def scenario(build: Callable[[], Scenario]) -> Callable[[], Scenario]:
    SCENARIOS[build.__name__] = build
    return build


def _day(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=LOCAL_TZ)


def _site(start: datetime, days: int, seed: int, shape: str = "winter") -> Site:
    """Invent a household with prices of a known shape."""
    midnight = start.replace(hour=0, minute=0)
    site = synthetic_site(midnight, days + 1, seed)
    site.config = {**site.config, **CONFIG}
    rnd = random.Random(seed)
    levels = {"winter": 0.13, "sunny": 0.07, "negative": 0.03, "flat": 0.10}
    for t in site.prices:
        local = datetime.fromtimestamp(t, LOCAL_TZ)
        hour = local.hour + local.minute / 60
        price = levels[shape]
        if shape != "flat":
            price -= 0.06 if hour < 6 else 0.0
            price += 0.07 if 17 <= hour < 21 else 0.0
            price += rnd.uniform(-0.004, 0.004)
        if shape == "sunny" and 10 <= hour < 16:
            price -= 0.05
        if shape == "negative" and 10 <= hour < 16:
            price = -0.35 + abs(hour - 13) * 0.08
        site.prices[t] = round(price, 5)
    peak = {"winter": 600, "sunny": 5500, "negative": 6500, "flat": 0}[shape]
    for i in range(len(site.solar)):
        local = datetime.fromtimestamp(site.start + i * site.step, LOCAL_TZ)
        hour = local.hour + local.minute / 60
        curve = max(0.0, 1 - ((hour - 13) / 5) ** 2)
        clouds = 0.35 if rnd.random() < 0.2 else 1.0
        site.solar[i] = round(peak * curve * clouds)
    return site


def _at(start: datetime, minutes: float) -> int:
    return int((start + timedelta(minutes=minutes)).timestamp())


def _car(
    start: datetime, plug: float, unplug: float, soc: float = 45.0, **options: Any
) -> Callable[[], CarWorld]:
    return lambda: CarWorld(
        soc, [(_at(start, plug), _at(start, unplug))], limit=80.0, **options
    )


async def _buy_negative(run: Run) -> None:
    await run.coordinator.async_set_negative_buy_mode(reason="reference")


async def _sell(run: Run) -> None:
    await run.coordinator.async_set_arbitrage_mode(reason="reference")


async def _permissive(run: Run) -> None:
    await run.coordinator.async_set_car_permissive_mode(reason="reference")


def _restart(run: Run) -> Any:
    return run.restart()


def _ready(at: str, battery: bool = True) -> Callable[[Run], Any]:
    async def switch_on(run: Run) -> None:
        await run.coordinator.car_ready.async_set_ready_time(
            clock_time.fromisoformat(at)
        )
        await run.coordinator.car_ready.async_set_enabled(True)
        await run.coordinator.car_ready.async_set_use_battery(battery)

    return switch_on


def _override(target: str, value: bool | None, minutes: float, **numbers: Any) -> Any:
    async def apply(run: Run) -> None:
        await run.coordinator.async_set_manual_override(
            target, value, timedelta(minutes=minutes), "reference", **numbers
        )

    return apply


async def _clear_overrides(run: Run) -> None:
    await run.coordinator.async_clear_manual_override()


# -- ordinary days ---------------------------------------------------------
@scenario
def winter_smart() -> Scenario:
    start = _day(2026, 1, 13, 18)
    return Scenario(
        "winter_smart",
        "Two dark days, smart charging, car plugged in for one evening and night",
        _site(start, 3, 11),
        start,
        42,
        step=120,
        soc=35,
        car=_car(start, 60, 900),
        events=[(0, _buy_negative)],
    )


@scenario
def winter_rules() -> Scenario:
    start = _day(2026, 1, 13, 18)
    return Scenario(
        "winter_rules",
        "The same winter evening and night with the ordinary rules",
        _site(start, 2, 11),
        start,
        20,
        config=ORDINARY,
        soc=22,
        car=_car(start, 60, 900),
        events=[(0, _buy_negative)],
    )


@scenario
def sunny_smart() -> Scenario:
    start = _day(2026, 5, 19, 5)
    return Scenario(
        "sunny_smart",
        "Sunny day, car at home in the afternoon, battery fills with sun",
        _site(start, 2, 5, "sunny"),
        start,
        20,
        soc=25,
        car=_car(start, 300, 1100),
        events=[(0, _buy_negative)],
    )


@scenario
def sunny_rules() -> Scenario:
    start = _day(2026, 5, 19, 5)
    return Scenario(
        "sunny_rules",
        "Sunny day with the ordinary rules, permissive car mode and a sunny limit",
        _site(start, 2, 6, "sunny"),
        start,
        20,
        config=ORDINARY,
        soc=26,
        car=_car(start, 200, 1100),
        events=[(0, _permissive)],
    )


@scenario
def negative_prices() -> Scenario:
    start = _day(2026, 6, 14, 7)
    return Scenario(
        "negative_prices",
        "Negative prices at noon: paid import, no feed-in, inverter limited",
        _site(start, 2, 7, "negative"),
        start,
        12,
        soc=60,
        car=_car(start, 330, 900),
        events=[(0, _buy_negative)],
    )


@scenario
def negative_prices_full_battery() -> Scenario:
    start = _day(2026, 6, 14, 9)
    return Scenario(
        "negative_prices_full_battery",
        "Feed-in blocked with full batteries: the inverter limit has to work",
        _site(start, 2, 8, "negative"),
        start,
        8,
        config={"negative_buy_threshold": -0.5},
        step=30,
        soc=99,
        states=lambda run, s: s.update(soc_huawei=100.0),
    )


@scenario
def derating_matrix() -> Scenario:
    """Every state of both batteries, with feed-in blocked and allowed."""
    start = _day(2026, 6, 14, 6)
    site = _site(start, 1, 35, "flat")
    blocks = [
        (luna, victron, blocked)
        for luna in (100.0, 94.0, 60.0, None)
        for victron in (99.5, 50.0, None)
        for blocked in (True, False)
    ]
    begin = int(start.timestamp())
    for index, (_luna, _victron, blocked) in enumerate(blocks):
        for slot in (0, SLOT):
            site.prices[begin + index * 1800 + slot] = -0.03 if blocked else 0.06

    def both(run: Run, states: dict[str, Any]) -> None:
        luna, victron, _blocked = blocks[int(run.minute // 30)]
        states.update(soc_huawei=luna, soc_victron=victron)
        part = run.minute % 30
        sun = 1200.0 if 12 <= part < 14 else 4300.0  # one cloud per block
        house = 2600.0 if 20 <= part < 22 else 700.0
        # The inverter follows the last target; a battery with room takes 1.5 kW.
        target = (run.coordinator.data or {}).get("inverter_derating_target")
        solar = sun if target is None else min(sun, float(target))
        room = 1500.0 if victron is not None and victron < 99 else 0.0
        spare = solar - house
        states.update(solar=solar, house=house, grid=spare - min(max(spare, 0.0), room))

    return Scenario(
        "derating_matrix",
        "LUNA full, nearly full, not full, lost; Victron full, half, lost; "
        "feed-in blocked and allowed",
        site,
        start,
        len(blocks) / 2,
        step=30,
        states=both,
    )


@scenario
def derating_release() -> Scenario:
    """A limited inverter: raise it again, hold it, and lose its sensors."""
    start = _day(2026, 6, 14, 9)
    site = _site(start, 1, 36, "flat")
    for t in site.prices:
        site.prices[t] = -0.03
    # (minutes, house W, what the battery takes W, lost sensors)
    phases = [
        (15, 700, 0, ()),
        (15, 2000, 0, ()),  # more house: the site imports
        (15, 500, 0, ()),
        (30, 500, 9000, ()),  # the battery takes all: export stays low
        (4, 500, 9000, ()),
        (20, 500, -100, ()),  # export exactly inside the band
        (15, 500, 0, ()),
        (10, 900, 0, ("grid",)),
        (10, 5000, 0, ("grid",)),
        (10, 700, 0, ("solar",)),
        (10, 700, 0, ("solar", "house")),
        (10, 700, 0, ("house",)),
        (15, 700, 0, ()),
    ]

    def follow(run: Run, states: dict[str, Any]) -> None:
        minute = run.minute
        for length, house, takes, lost in phases:
            if minute < length:
                break
            minute -= length
        target = (run.coordinator.data or {}).get("inverter_derating_target")
        solar = 4300.0 if target is None else min(4300.0, float(target))
        spare = solar - house
        left = min(spare, 100.0) if takes < 0 else spare - min(max(spare, 0), takes)
        states.update(soc_huawei=100.0, soc_victron=99.0)
        states.update(solar=solar, house=float(house), grid=left)
        states.update({name: "unavailable" for name in lost})

    return Scenario(
        "derating_release",
        "Limited inverter: import, slow release, hold, lost sensors",
        site,
        start,
        sum(length for length, *_ in phases) / 60,
        config={"negative_buy_threshold": -0.5},
        step=30,
        states=follow,
    )


# -- selling ---------------------------------------------------------------
@scenario
def arbitrage_evening() -> Scenario:
    start = _day(2026, 5, 19, 8)
    return Scenario(
        "arbitrage_evening",
        "Battery paid to charge at noon, sold in the dear evening, car joins",
        _site(start, 2, 9, "negative"),
        start,
        15,
        soc=32,
        config={
            **ORDINARY,
            "arbitrage_mode_reserve_soc_sunny": 30.0,
            "max_soc_threshold_solar": 95.0,
        },
        car=_car(start, 620, 900),
        events=[(0, _sell), (0, _buy_negative)],
    )


# -- car -------------------------------------------------------------------
@scenario
def car_ready_night() -> Scenario:
    start = _day(2026, 1, 20, 17)
    return Scenario(
        "car_ready_night",
        "Ready by 07:00 with help of the house battery",
        _site(start, 2, 13),
        start,
        16,
        soc=80,
        car=_car(start, 30, 1000),
        events=[(0, _buy_negative), (40, _ready("07:00"))],
    )


@scenario
def car_ready_short() -> Scenario:
    start = _day(2026, 1, 20, 19)
    return Scenario(
        "car_ready_short",
        "Ready by a time that is too soon, silent car, charger off, unplugged",
        _site(start, 2, 14),
        start,
        10,
        soc=60,
        car=lambda: CarWorld(
            30.0,
            [(_at(start, 10), _at(start, 420))],
            limit=95.0,
            silent=[(_at(start, 100), _at(start, 300))],
            events=[
                (
                    _at(start, 330),
                    lambda world, _c: world.override.update(
                        {"input_boolean.replay_charger": "off"}
                    ),
                ),
                (_at(start, 350), lambda world, _c: world.override.clear()),
            ],
        ),
        events=[(20, _ready("22:30"))],
    )


@scenario
def car_ready_restart() -> Scenario:
    start = _day(2026, 1, 20, 21)
    return Scenario(
        "car_ready_restart",
        "Home Assistant restarts twice during a planned car charge",
        _site(start, 2, 15),
        start,
        11,
        soc=70,
        car=_car(start, 0, 700, 50.0),
        events=[(5, _ready("07:30")), (130, _restart), (260, _restart)],
    )


@scenario
def car_feedback() -> Scenario:
    start = _day(2026, 1, 13, 23)

    def noisy(run: Run, states: dict[str, Any]) -> None:
        # A load the planner does not see pushes the import over the target.
        if 60 <= run.minute < 110:
            states["grid"] -= 2500

    return Scenario(
        "car_feedback",
        "Live meter feedback lowers and releases the charger limit; one restart",
        _site(start, 2, 17),
        start,
        6,
        config={**ORDINARY, "grid_import_negative_feedback": True},
        step=30,
        soc=45,
        car=_car(start, 5, 400),
        states=noisy,
        events=[(95, _restart)],
        outages=[(200, 206, ("grid",)), (240, 243, ("car",))],
    )


# -- faults ----------------------------------------------------------------
@scenario
def missing_inputs() -> Scenario:
    start = _day(2026, 1, 13, 21)
    return Scenario(
        "missing_inputs",
        "Each sensor drops out in turn, short and long",
        _site(start, 2, 19),
        start,
        14,
        soc=30,
        car=_car(start, 0, 800),
        events=[(0, _buy_negative)],
        outages=[
            (30, 32, ("current_price",)),
            (60, 75, ("current_price", "highest_price", "lowest_price", "next_price")),
            (100, 102, ("house",)),
            (130, 150, ("house",)),
            (180, 200, ("car",)),
            (230, 250, ("grid", "solar")),
            (280, 300, ("monthly_peak",)),
            (330, 332, ("soc_victron",)),
            (360, 390, ("soc_victron",)),
            (420, 440, ("soc_huawei",)),
            (470, 500, ("soc_victron", "soc_huawei")),
            (540, 560, ("forecast_today", "forecast_tomorrow")),
        ],
    )


@scenario
def battery_lost_rules() -> Scenario:
    start = _day(2026, 1, 13, 21)
    return Scenario(
        "battery_lost_rules",
        "Main battery sensor lost with the ordinary rules, other battery low",
        _site(start, 2, 19),
        start,
        8,
        config=ORDINARY,
        soc=70,
        car=_car(start, 0, 400),
        states=lambda run, s: s.update(soc_huawei=4.0 if run.minute < 200 else 30.0),
        outages=[
            (60, 150, ("soc_victron",)),
            (240, 300, ("soc_victron",)),
            (330, 360, ("soc_victron", "soc_huawei")),
        ],
    )


@scenario
def missing_prices() -> Scenario:
    start = _day(2026, 1, 13, 11)
    site = _site(start, 2, 21)
    # The day after is published late and with a hole.
    hole = _at(_day(2026, 1, 14), 180)
    for t in range(hole, hole + 4 * SLOT, SLOT):
        site.prices.pop(t, None)
    return Scenario(
        "missing_prices",
        "Nord Pool does not answer for hours and tomorrow has a hole",
        site,
        start,
        22,
        step=120,
        soc=30,
        price_outages=[(60, 400), (760, 800)],
        outages=[(900, 960, ("current_price",))],
        events=[(300, _restart)],
        car=_car(start, 400, 1200),
    )


@scenario
def no_prices_at_all() -> Scenario:
    start = _day(2026, 1, 13, 11)
    prices = ("current_price", "highest_price", "lowest_price", "next_price")
    return Scenario(
        "no_prices_at_all",
        "No price from any source, then only the sensors, then everything",
        _site(start, 1, 22),
        start,
        5,
        soc=20,
        price_outages=[(0, 200)],
        outages=[(0, 100, prices)],
        car=_car(start, 0, 300),
    )


@scenario
def restarts() -> Scenario:
    start = _day(2026, 1, 13, 22)
    return Scenario(
        "restarts",
        "Four restarts: during charging, holding, an override and a car session",
        _site(start, 2, 23),
        start,
        11,
        config=ORDINARY,
        soc=18,
        car=_car(start, 0, 640),
        events=[
            (0, _buy_negative),
            (0, _sell),
            (70, _restart),
            (150, _override("battery", True, 90)),
            (180, _restart),
            (330, _restart),
            (331, _restart),
        ],
    )


@scenario
def no_history() -> Scenario:
    start = _day(2026, 1, 13, 20)
    return Scenario(
        "no_history",
        "A new installation: no statistics, so the ordinary rules decide",
        _site(start, 1, 24),
        start,
        8,
        soc=20,
        statistics=False,
        car=_car(start, 30, 400),
        events=[(60, _ready("06:00"))],
    )


# -- limits ----------------------------------------------------------------
@scenario
def month_end() -> Scenario:
    start = _day(2026, 1, 31, 20)
    return Scenario(
        "month_end",
        "Charging over the end of the month: the old peak stops counting",
        _site(start, 2, 25),
        start,
        10,
        soc=25,
        peak_w=6100,
        car=_car(start, 60, 560),
        events=[(0, _buy_negative)],
    )


@scenario
def peak_near() -> Scenario:
    start = _day(2026, 1, 13, 23)

    def loads(run: Run, states: dict[str, Any]) -> None:
        if 60 <= run.minute < 75 or 150 <= run.minute < 152:
            states["house"] += 6000
            states["grid"] -= 6000

    return Scenario(
        "peak_near",
        "House load jumps over the monthly peak while the car charges",
        _site(start, 1, 26),
        start,
        6,
        config=ORDINARY,
        step=30,
        soc=45,
        peak_w=4200,
        car=_car(start, 5, 340),
        states=loads,
    )


@scenario
def reserve_hold() -> Scenario:
    start = _day(2026, 1, 13, 15)
    return Scenario(
        "reserve_hold",
        "Battery at its peak reserve in the dear evening: the grid feeds the house",
        _site(start, 1, 27),
        start,
        8,
        soc=21,
        car=_car(start, 200, 460),
        config={"price_threshold": 0.4, "use_average_threshold": False},
    )


@scenario
def wait_for_cheaper() -> Scenario:
    start = _day(2026, 1, 13, 21)

    def level(run: Run, states: dict[str, Any]) -> None:
        # Just above and below the level from which waiting is allowed.
        full = 38.0 if run.minute % 40 < 25 else 24.0
        states.update(soc_victron=full, soc_huawei=36.0, house=450.0)
        if 100 <= run.minute < 130:
            states["house"] = 5000.0

    return Scenario(
        "wait_for_cheaper",
        "Price acceptable now, much cheaper within hours: wait, start, go on",
        _site(start, 1, 34),
        start,
        6,
        config={**ORDINARY, "price_threshold": 0.4, "use_average_threshold": False},
        states=level,
    )


# -- force charge and a doubtful level -------------------------------------
def _force(target: str, soc: float | None = None, hours: float | None = None) -> Any:
    async def start(run: Run) -> None:
        await run.coordinator.async_start_force_charge(
            target, soc, None if hours is None else timedelta(hours=hours), "reference"
        )

    return start


def _stop_force(target: str | None) -> Any:
    return lambda run: run.coordinator.async_stop_force_charge(target)


@scenario
def force_charge() -> Scenario:
    start = _day(2026, 1, 13, 16)
    return Scenario(
        "force_charge",
        "Battery forced to a percentage, with a car, 'never charge' behind it, "
        "restarts, a lost level, Stop, and one force that reaches its end",
        _site(start, 2, 37),
        start,
        18,
        soc=15,
        car=_car(start, 120, 800),
        events=[
            (
                5,
                lambda run: run.coordinator.async_set_manual_override(
                    "battery", False, None, "reference"
                ),
            ),
            (30, _force("battery", 45.0)),
            (100, _restart),
            (150, _force("car")),
            (200, _restart),
            (240, _stop_force("car")),
            (300, _stop_force("battery")),
            (360, _force("battery", 97.0, 2)),  # stopped by the time
            (600, _force("battery", 60.0)),
            (780, _force("car", None, 1)),
            (900, _force("battery", 100.0)),
        ],
        outages=[(60, 80, ("soc_victron",)), (640, 700, ("soc_victron",))],
    )


_SECOND = "sensor.replay_second_level"


def _second_level(name: str, about: str, smart: bool) -> Scenario:
    start = _day(2026, 1, 13, 22)

    def second(run: Run, states: dict[str, Any]) -> None:
        main = float(states["soc_victron"])
        off = 0.0
        if 60 <= run.minute < 130:
            off = 15.0  # wrong after 20 minutes
        elif 200 <= run.minute < 240:
            off = 40.0  # wrong after 2 minutes
        elif 330 <= run.minute < 420:
            off = 30.0  # during a force
        value: Any = min(100.0, main + off)
        if 105 <= run.minute < 118 or 380 <= run.minute < 470:
            value = "unavailable"  # the verdict lasts, but not for ever
        if 520 <= run.minute < 560:
            value, states["soc_victron"] = 22.0, 6.0  # both nearly empty
        states[_SECOND] = value

    return Scenario(
        name,
        about,
        _site(start, 2, 38),
        start,
        11,
        config={
            "smart_charge_enabled": smart,
            "battery_level_check_entity": _SECOND,
        },
        soc=20,
        car=_car(start, 90, 500),
        states=second,
        events=[(110, _restart), (300, _force("battery", 90.0)), (400, _restart)],
        outages=[(480, 510, ("soc_victron",))],
    )


@scenario
def second_level_smart() -> Scenario:
    return _second_level(
        "second_level_smart",
        "The second level of the main battery: apart, far apart, missing, both low",
        True,
    )


@scenario
def second_level_rules() -> Scenario:
    return _second_level(
        "second_level_rules", "The same with the ordinary rules", False
    )


@scenario
def daylight_saving() -> Scenario:
    start = _day(2026, 3, 28, 20)
    return Scenario(
        "daylight_saving",
        "Night of 23 hours, with a car plan",
        _site(start, 2, 28),
        start,
        14,
        step=120,
        soc=40,
        car=_car(start, 0, 800),
        events=[(10, _ready("06:30"))],
    )


# -- hand and other installations ------------------------------------------
@scenario
def overrides() -> Scenario:
    start = _day(2026, 5, 19, 9)
    return Scenario(
        "overrides",
        "Every manual override, alone and together, some expire",
        _site(start, 1, 29, "sunny"),
        start,
        14,
        soc=65,
        car=_car(start, 100, 800),
        config=ORDINARY,
        events=[
            (0, _sell),
            (20, _override("battery", True, 30)),
            (60, _override("battery", False, 30)),
            (110, _override("car", True, 40)),
            (160, _override("car", False, 30)),
            (200, _override("both", True, 30)),
            (240, _override("charger_limit", None, 30, charger_limit=2300)),
            (280, _override("grid_setpoint", None, 30, grid_setpoint=1200)),
            (320, _override("grid_setpoint", None, 30, grid_setpoint=-1500)),
            (360, _override("car", True, 30, charger_limit=3000, grid_setpoint=0)),
            (400, _override("both", True, 500, charger_limit=0, grid_setpoint=2500)),
            (430, _clear_overrides),
            (640, _override("battery", True, 40)),
            (700, _override("car", True, 60)),
        ],
    )


@scenario
def three_phase() -> Scenario:
    start = _day(2026, 5, 19, 6)
    phases = {
        f"phase_{n}": {
            "name": f"L{n}",
            "solar_entity": f"sensor.p{n}_solar",
            "consumption_entity": f"sensor.p{n}_house",
            **({"car_entity": "sensor.p1_car"} if n == 1 else {}),
            "battery_power_entity": f"sensor.p{n}_battery",
        }
        for n in (1, 2, 3)
    }

    def split(run: Run, states: dict[str, Any]) -> None:
        for n, share in ((1, 0.5), (2, 0.3), (3, 0.2)):
            states[f"sensor.p{n}_solar"] = round(states["solar"] * share, 1)
            states[f"sensor.p{n}_house"] = round(states["house"] * share, 1)
            states[f"sensor.p{n}_battery"] = 0
        states["sensor.p1_car"] = states["car"]
        if 300 <= run.minute < 310:
            states["sensor.p2_house"] = "unavailable"

    return Scenario(
        "three_phase",
        "Three phases with batteries on different phases",
        _site(start, 2, 30, "sunny"),
        start,
        20,
        soc=30,
        car=_car(start, 60, 1100),
        config={
            **ORDINARY,
            "phase_mode": "three_phase",
            "phases": phases,
            "battery_phase_assignments": {
                ENT.soc_victron: ["phase_1", "phase_2"],
                ENT.soc_huawei: ["phase_3"],
            },
        },
        states=split,
        events=[(200, _override("car", True, 30, charger_limit=4000))],
    )


@scenario
def no_battery_site() -> Scenario:
    start = _day(2026, 5, 19, 5)
    return Scenario(
        "no_battery_site",
        "Sun and a car, no battery at all; the meter tells the tariff",
        _site(start, 1, 33, "sunny"),
        start,
        18,
        config={
            "battery_soc_entities": [],
            "battery_capacities": {},
            "p1_tariff_entity": _TARIFF,
        },
        car=_car(start, 100, 1000),
        states=lambda run, s: s.update(
            {_TARIFF: "1" if 120 <= run.minute < 1000 else "2"}
        ),
        events=[(0, _buy_negative), (600, _ready("22:00"))],
    )


@scenario
def transport_sensor() -> Scenario:
    start = _day(2026, 1, 13, 14)
    site = _site(start, 1, 32)
    for key in list(site.config):
        if key.startswith(("transport_cost_", "energy_tax_", "energy_cost_")):
            del site.config[key]
    return Scenario(
        "transport_sensor",
        "Transport cost from a sensor instead of the built-in tariff",
        site,
        start,
        12,
        soc=28,
        config={**ORDINARY, "transport_cost_entity": "sensor.replay_transport"},
        car=_car(start, 200, 700),
        states=lambda run, s: s.update(
            {"sensor.replay_transport": 0.11 if run.minute < 480 else 0.09}
        ),
        outages=[(600, 620, ("sensor.replay_transport",))],
    )


@scenario
def static_threshold() -> Scenario:
    start = _day(2026, 1, 13, 14)
    config = {
        **ORDINARY,
        "use_dynamic_threshold": False,
        "use_average_threshold": False,
        "price_threshold": 0.28,
        "max_soc_threshold": 80.0,
        "emergency_soc_threshold": 15.0,
        "max_grid_power": 3000.0,
        "base_grid_setpoint": 2500.0,
    }
    return Scenario(
        "static_threshold",
        "Older settings: fixed price limit, no dynamic rule, weak connection",
        _site(start, 1, 31),
        start,
        16,
        soc=13,
        config=config,
        car=_car(start, 200, 900),
    )


# -- everything at once ----------------------------------------------------
def _scatter(seed: int, smart: bool, every: int = 5) -> Scenario:
    """Unrelated random values every few minutes: combinations no day has."""
    start = _day(2026, 6, 10, 0)
    rnd = random.Random(seed)
    site = _site(start, 2, seed, "negative")
    for t in site.prices:
        site.prices[t] = round(rnd.choice((-0.2, -0.05, 0, 0.05, 0.1, 0.2, 0.3)), 5)
        site.prices[t] += round(rnd.uniform(-0.03, 0.03), 5)
    if every != 5:  # close to the price limits, where the rules disagree
        for t in site.prices:
            site.prices[t] = round(rnd.uniform(-0.02, 0.12), 5)
    draws: dict[str, Any] = {}

    def draw(run: Run, states: dict[str, Any]) -> None:
        if run.minute % every == 0:
            draws.clear()
            draws.update(
                soc_victron=rnd.choice((3, 5, 12, 20, 21, 29, 31, 40, 42, 50, 61, 99)),
                soc_huawei=rnd.choice((0, 4, 25, 40, 49, 51, 90, 100)),
                solar=rnd.choice((0, 0, 40, 900, 1600, 3000, 7000)),
                house=rnd.choice((0, 250, 800, 2500, 7000)),
                car=rnd.choice((0, 0, 90, 1400, 3700, 7300)),
                grid=rnd.choice((-8000, -4300, -1000, -50, 0, 90, 160, 3000)),
                monthly_peak=rnd.choice((0, 2500, 4100, 9000)),
                forecast_today=rnd.choice((0, 8, 14.9, 15, 40)),
                forecast_tomorrow=rnd.choice((0, 8, 14.9, 15, 40)),
            )
            for name in list(draws):
                if rnd.random() < 0.02:
                    draws[name] = rnd.choice(("unavailable", "unknown", "nan"))
        states.update(draws)
        # The meter's own tariff: 1 is day, 2 is night; it also drops out.
        states[_TARIFF] = ("1", "2", "unavailable")[int(run.minute // 200) % 3]

    def switches(minute: int) -> Any:
        action = rnd.choice(
            (
                _buy_negative,
                _sell,
                _permissive,
                _restart,
                _ready("18:00"),
                _override("battery", True, 20),
                _override("battery", False, 20),
                _override("car", True, 20),
                _override("car", False, 20),
                _override("grid_setpoint", None, 20, grid_setpoint=700),
                _override("charger_limit", None, 20, charger_limit=1500),
                lambda run: run.coordinator.async_clear_arbitrage_mode(),
                lambda run: run.coordinator.async_clear_negative_buy_mode(),
                lambda run: run.coordinator.async_clear_car_permissive_mode(),
            )
        )
        return minute, action

    return Scenario(
        f"scatter_{'smart' if smart else 'rules'}_{seed}",
        "Random values and switches; not a real day",
        site,
        start,
        24,
        config={
            "smart_charge_enabled": smart,
            "grid_import_negative_feedback": seed % 2 == 0,
            **({"p1_tariff_entity": _TARIFF} if every != 5 else {}),
        },
        soc=40,
        car=_car(start, 100, 1300),
        states=draw,
        events=[switches(m) for m in range(7, 1440, 31)],
    )


for _seed, _smart in ((101, True), (102, False), (103, False), (104, True)):
    SCENARIOS[f"scatter_{'smart' if _smart else 'rules'}_{_seed}"] = (
        lambda seed=_seed, smart=_smart: _scatter(seed, smart)
    )
# Faster changes: what may switch off within minutes after switching on.
for _seed, _smart in ((105, False), (106, True)):
    SCENARIOS[f"scatter_{'smart' if _smart else 'rules'}_{_seed}"] = (
        lambda seed=_seed, smart=_smart: _scatter(seed, smart, 2)
    )
