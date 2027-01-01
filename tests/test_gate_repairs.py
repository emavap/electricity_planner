# flake8: noqa: F811
"""The faults of the independent check of 1 January 2027: each stays repaired.

The tests of the checker are in here by meaning, with more situations around them.
"""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner.bank_account import UNKNOWN, BankAccount
from custom_components.electricity_planner.force_charge import (
    SLOTS,
    ForceCharge,
    car_guard_entity,
)
from custom_components.electricity_planner.joint_plan import (
    CHARGE,
    HOLD,
    SERVE,
    Bank,
    Inverter,
    JointSlot,
    SideSlot,
    simulate,
)
from custom_components.electricity_planner.site_plan import (
    MAY_CHARGE,
    REST,
    SETPOINT,
    WATCH,
    Private,
    follow,
    plan_site,
    simulate_site,
)
from tests.test_connection_car import _enabled, cars
from tests.test_price_gap import (  # noqa: F401
    DAY_NIGHT,
    FIXED,
    HOURLY,
    MONTHLY,
    WHOLE,
    here,
    ready,
    site,
)
from tests.test_shared_plan import _own
from tests.test_smart_charging_setup import _setup

E = 1e-9
BANK = Bank(30, 20, 95, 0.9, 0.0, 0.4)
OWN = Bank(10, 5, 100, 0.9, 0.0, 0.4)
UNIT = Inverter(6, 6, 0.075)
UNITS = (UNIT, UNIT)


def _side(buy, load, **more):
    sell = None if buy is None else 0.01
    return SideSlot(buy, sell, load, **{"grid_limit_kw": 5, **more})


def _slot(*sides, charge=6, discharge=6, hours=0.25):
    return JointSlot(hours, sides, charge, discharge)


def _flows(slot, modes, energy=12, units=UNITS):
    return simulate(energy, modes, slot, BANK, units)[1]


def _random_slot(rng, standby=True):
    sides = tuple(
        _side(
            rng.choice([None, rng.uniform(0.05, 0.6)]),
            rng.choice([rng.uniform(0, 2), rng.uniform(2, 8)]),
            solar_kw=rng.choice([0, 0, rng.uniform(0, 6)]),
            car_kw=rng.choice([0, 0, rng.uniform(0, 5)]),
            grid_limit_kw=rng.uniform(2, 6),
        )
        for _ in range(2)
    )
    return _slot(*sides, charge=rng.uniform(0, 8), discharge=rng.uniform(0, 9))


MODES = (CHARGE, SERVE, HOLD)


# -- 1: a breaker guard that appears after the start --------------------------
GUARD = c.LEGACY_CAR_GUARD_ENTITY
OTHER = "input_number.other_guard"


def _force_ends(config, states):
    """A forced car stands still for 31 minutes; the helpers appear after the start."""
    seen = {}
    force = ForceCharge(
        SimpleNamespace(
            config=config,
            data={"charger_limit": 1400},
            hass=SimpleNamespace(states=seen),
            _manual_override_manager=SimpleNamespace(
                slots={
                    SLOTS["car"]: {
                        "value": True,
                        "drew_power": True,
                        "seen_connected": True,
                    }
                }
            ),
        )
    )
    start = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
    for minutes in (0, 15, 30, 31):
        if force.record("car") is None:
            break
        force._update_car({"car_charging_power": 0}, start + timedelta(minutes=minutes))
        # Not there at the start.
        seen.update(
            {key: SimpleNamespace(state=value) for key, value in states.items()}
        )
    return force.record("car") is None


@pytest.mark.parametrize(
    ("config", "states", "ends"),
    [
        ({}, {GUARD: "0"}, False),  # inherited, it appears later
        ({}, {GUARD: "-1"}, True),  # the guard is open
        ({}, {}, True),  # there is no guard at all
        ({c.CONF_CAR_GUARD_ENTITY: None}, {GUARD: "0"}, True),  # switched off
        ({c.CONF_CAR_GUARD_ENTITY: ""}, {GUARD: "0"}, True),
        ({c.CONF_CAR_GUARD_ENTITY: OTHER}, {GUARD: "0", OTHER: "-1"}, True),
        ({c.CONF_CAR_GUARD_ENTITY: OTHER}, {GUARD: "-1", OTHER: "0"}, False),
    ],
)
def test_a_late_guard_holds_a_forced_charge(config, states, ends):
    assert _force_ends(config, states) is ends


async def _car_form(hass, entry):
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    handler = flow._progress[result["flow_id"]]
    form = await handler.async_step_car_ready()
    shown = {
        str(key): (key.description or {}).get("suggested_value")
        for key in form["data_schema"].schema
    }
    return handler, shown[c.CONF_CAR_GUARD_ENTITY]


async def test_saving_the_settings_does_not_switch_off_a_guard_that_is_not_there_yet(
    ready,
):
    """An empty field that nobody could fill is no choice."""
    entry, coordinator = await _setup(ready)
    assert car_guard_entity(coordinator.config) == GUARD
    handler, shown = await _car_form(ready, entry)
    assert shown is None  # it does not exist, so it is not offered either
    saved = (await handler.async_step_car_ready({}))["data"]
    assert c.CONF_CAR_GUARD_ENTITY not in saved
    assert car_guard_entity(saved) == GUARD


async def test_a_guard_that_came_later_is_shown_and_can_be_cleared(ready):
    entry, _ = await _setup(ready)
    ready.states.async_set(GUARD, "0")
    handler, shown = await _car_form(ready, entry)
    assert shown == GUARD
    saved = (await handler.async_step_car_ready({}))["data"]
    assert saved[c.CONF_CAR_GUARD_ENTITY] is None
    assert car_guard_entity(saved) is None
    handler, _ = await _car_form(ready, entry)
    chosen = {c.CONF_CAR_GUARD_ENTITY: OTHER}
    saved = (await handler.async_step_car_ready(chosen))["data"]
    assert car_guard_entity(saved) == OTHER


# -- 2: load peaks come first --------------------------------------------------
@pytest.mark.parametrize("place", [0, 1])
@pytest.mark.parametrize("price", [None, 0.05])
def test_the_only_peak_comes_before_ordinary_service(place, price):
    """The dear house is served with what the peak of the other one leaves."""
    units = (Inverter(6, 6),) * 2
    sides = [_side(0.5, 3), _side(0.5, 3)]
    sides[place] = _side(price, 6)
    modes = [SERVE, SERVE]
    modes[place] = HOLD
    flows = _flows(_slot(*sides, discharge=3), modes, units=units)
    assert flows[place].import_kw == 5 and flows[place].short_kw == 0
    assert flows[place].discharge_kw == pytest.approx(1)
    assert flows[1 - place].discharge_kw == pytest.approx(2)


def test_a_peak_comes_first_with_little_energy_too():
    """Below the reserve only the peak is served, above it the peak counts first."""
    units = (Inverter(6, 6),) * 2
    slot = _slot(_side(0.5, 3), _side(None, 6))
    flows = _flows(slot, (SERVE, HOLD), 5, units)
    assert [f.discharge_kw for f in flows] == pytest.approx([0, 1])
    # 0.5 kWh above the reserve of 6 kWh: 1.897 kW for a quarter of an hour.
    flows = _flows(slot, (SERVE, HOLD), 6.5, units)
    assert sum(f.discharge_kw for f in flows) == pytest.approx(0.5 / 0.25 * 0.9**0.5)
    assert flows[1].import_kw == 5


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ((0.05, 7), (None, 9), (2.0, 1.0)),  # a known price before none
        ((0.50, 7), (0.30, 9), (2.0, 1.0)),  # then the higher price
        ((0.30, 8), (0.30, 9), (1.5, 1.5)),  # equal: equal parts
        ((None, 8), (None, 9), (1.5, 1.5)),
    ],
)
def test_the_priority_of_two_peaks_is_fixed(turned, first, second, expected):
    """Never by the order of the settings; what stays is reported."""
    units = (Inverter(6, 6),) * 2
    step = -1 if turned else 1
    sides = (_side(*first), _side(*second))[::step]
    for modes in ((HOLD, HOLD), (CHARGE, CHARGE), (SERVE, SERVE)):
        flows = _flows(_slot(*sides, discharge=3), modes, units=units)[::step]
        assert [f.discharge_kw for f in flows] == pytest.approx(expected)
        for flow, load, given in zip(flows, (first[1], second[1]), expected):
            assert flow.short_kw == pytest.approx(load - given - 5)
            assert flow.grid_charge_kw == 0


def test_every_peak_that_can_be_covered_is_covered():
    """Random houses, every pair of modes: nothing is left that could be taken over."""
    rng, peaks, short = random.Random(41), 0, 0
    for _ in range(3000):
        slot, energy = _random_slot(rng), rng.uniform(0, 30)
        modes = [rng.choice(MODES) for _ in range(2)]
        flows = _flows(slot, modes, energy)
        need = []
        for side in slot.sides:
            house = max(0, side.load_kw - side.solar_kw)
            meter = side.load_kw - side.solar_kw + side.car_kw + 0.075
            above = max(0, meter - side.grid_limit_kw)
            need.append(min(house, UNIT.max_discharge_kw, above))
        possible = max(0, energy - 1.5) / 0.25 * 0.9**0.5
        possible = min(possible, slot.max_discharge_kw)
        given = [min(f.discharge_kw, n) for f, n in zip(flows, need)]
        assert sum(given) >= min(sum(need), possible) - 1e-6
        for side, flow in zip(slot.sides, flows):
            above = max(0, flow.import_kw - side.grid_limit_kw)
            assert flow.short_kw == pytest.approx(above, abs=1e-8)
        peaks += sum(need) > 0
        short += any(f.short_kw for f in flows)
    assert peaks > 500 and short > 200


def test_a_peak_without_a_price_never_buys_through_the_other_meter():
    """Also when it is only the own use of the inverter that goes over the limit."""
    for load in (4.95, 6, 9):
        slot = _slot(_side(0.01, 0.5), _side(None, load))
        flows = _flows(slot, (CHARGE, HOLD))
        assert flows[0].grid_charge_kw == 0 and flows[1].discharge_kw > 0
        plan = plan_site(3, [], [slot] * 4, BANK, UNITS)
        for step in follow(
            3, [], plan.schedule, [()] * 4, [slot] * 4, BANK, UNITS, [], True
        )[1]:
            assert (
                step.shared[0].grid_charge_kw == 0 or step.shared[1].discharge_kw == 0
            )


@pytest.mark.parametrize("control", [WATCH, REST, SETPOINT])
@pytest.mark.parametrize("wish", [SERVE, HOLD])
def test_a_private_battery_first_takes_the_peak_of_its_own_house(control, wish):
    """Otherwise the shared one spends its power there, and the other peak stays."""
    private = Private(0, OWN, Inverter(3, 3), control)
    slot = _slot(_side(0.5, 7), _side(0.1, 7), discharge=2.1)
    args = (slot, BANK, UNITS, [private])
    for first in (True, False):
        step = simulate_site(12, [8], (HOLD, HOLD), (wish,), *args, first)
        assert [f.short_kw for f in step.shared] == [0, 0]
        assert step.shared[1].import_kw == 5
    # Empty: then it is really too much, and it is said.
    step = simulate_site(12, [0.5], (HOLD, HOLD), (wish,), *args, False)
    assert sum(f.short_kw for f in step.shared) == pytest.approx(2 * 2.075 - 2.1)


# -- 3: the own use of the inverters -------------------------------------------
@pytest.mark.parametrize("place", [0, 1])
def test_a_charge_leaves_room_for_the_own_use(place):
    sides, modes = [_side(0.4, 1), _side(0.4, 1)], [HOLD, HOLD]
    sides[place], modes[place] = _side(0.05, 1), CHARGE
    flow = _flows(_slot(*sides), modes, 6)[place]
    assert flow.grid_charge_kw == pytest.approx(3.925) and flow.import_kw == 5


@pytest.mark.parametrize("place", [0, 1])
@pytest.mark.parametrize("price", [None, 0.3])
def test_a_peak_counts_the_own_use(place, price):
    sides = [_side(0.15, 1), _side(0.15, 1)]
    sides[place] = _side(price, 5.5)
    flow = _flows(_slot(*sides), (HOLD, HOLD))[place]
    assert flow.discharge_kw == pytest.approx(0.575) and flow.import_kw == 5


@pytest.mark.parametrize("standby", [0.0, 0.05])
@pytest.mark.parametrize("first", [True, False])
def test_a_private_charge_leaves_room_for_every_inverter(standby, first):
    """Its own one and the shared one stand behind the same meter."""
    private = Private(1, OWN, Inverter(6, 6, standby), SETPOINT)
    slot = _slot(_side(0.4, 1), _side(0.05, 1))
    step = simulate_site(
        12, [1], (HOLD, HOLD), (CHARGE,), slot, BANK, UNITS, [private], first
    )
    assert step.private[0].grid_charge_kw == pytest.approx(3.925 - standby)
    assert step.shared[1].import_kw == 5 and step.shared[1].discharge_kw == 0
    # And a peak: together they take over all of it.
    slot = _slot(_side(0.4, 1), _side(0.05, 5.5))
    step = simulate_site(
        12, [5], (HOLD, HOLD), (HOLD,), slot, BANK, UNITS, [private], first
    )
    given = step.private[0].discharge_kw + step.shared[1].discharge_kw
    assert given == pytest.approx(0.575 + standby)
    assert step.shared[1].import_kw == pytest.approx(5)


def test_no_charge_ever_passes_the_limit_of_its_meter():
    """Random houses with private batteries and standby use everywhere."""
    rng, charges = random.Random(42), 0
    for _ in range(3000):
        slot = _random_slot(rng)
        privates = [
            Private(
                side,
                OWN,
                Inverter(rng.uniform(1, 6), rng.uniform(1, 6), rng.choice([0, 0.05])),
                rng.choice([WATCH, REST, MAY_CHARGE]),
            )
            for side in range(2)
            if rng.random() < 0.7
        ]
        levels = [rng.uniform(0, 10) for _ in privates]
        step = simulate_site(
            rng.uniform(0, 30),
            levels,
            [rng.choice(MODES) for _ in range(2)],
            [rng.choice(p.modes()) for p in privates],
            slot,
            BANK,
            UNITS,
            privates,
            rng.random() < 0.5,
        )
        for k, (side, flow) in enumerate(zip(slot.sides, step.shared)):
            own = [(p, f) for p, f in zip(privates, step.private) if p.side == k]
            bought = flow.grid_charge_kw + sum(f.grid_charge_kw for _p, f in own)
            if bought > 1e-6:
                assert flow.import_kw <= side.grid_limit_kw + E
                charges += 1
            # One meter: everything behind it, added up once.
            through = side.load_kw + side.car_kw - side.solar_kw + 0.075
            through += sum(p.inverter.standby_kw for p, _f in own)
            for f in (flow, *(f for _p, f in own)):
                through += f.grid_charge_kw + f.solar_charge_kw - f.discharge_kw
            assert flow.import_kw == pytest.approx(max(0, through), abs=1e-8)
            assert flow.export_kw == pytest.approx(max(0, -through), abs=1e-8)
            # No battery feeds a car.
            house = max(0, side.load_kw - side.solar_kw)
            given = flow.discharge_kw + sum(f.discharge_kw for _p, f in own)
            assert given <= house + 1e-8
    assert charges > 300


@pytest.mark.usefixtures("unlocked")
@pytest.mark.parametrize("standby", [0, 500])
async def test_the_car_of_the_second_house_leaves_room_for_the_inverter(cars, standby):
    """Limit 0.9 x 3000 W, 600 W house as usual: the rest, less the own use."""
    _, coordinator = await _enabled(cars, standby_power=standby)
    slots = coordinator.connection_cars.plans["annex"]["slots"]
    most = max(grid for grid, _battery in slots.values())
    assert most == pytest.approx(2.7 - 0.6 - standby / 1000, abs=0.011)


# -- 4: one meter ---------------------------------------------------------------
DAY = date(2026, 1, 1)


@pytest.mark.parametrize(
    ("solar", "car", "bought", "sold"),
    [(3, 2, 0, 0), (3, 1, 0, 0.25), (3, 3, 0.25, 0), (0, 2, 0.75, 0)],
)
def test_the_sun_and_the_car_meet_before_the_meter(solar, car, bought, sold):
    """1 kW house for a quarter; only the difference is bought or sold."""
    units = (Inverter(6, 6),) * 2
    two = _side(0.4, 1, solar_kw=solar, car_kw=car, grid_limit_kw=9)
    two = replace(two, sell_price=0.05)
    slot = _slot(_side(0.15, 1), two, charge=0, discharge=0)
    account = BankAccount(("one", "two"))
    flows = _flows(slot, (HOLD, HOLD), units=units)
    account.step(DAY, 0.25, flows, [(0.15, 0.01), (0.4, 0.05)], 0.9, 0)
    row = account.totals("2026")["two"]
    assert (row["bought_kwh"], row["sold_kwh"]) == pytest.approx((bought, sold))
    assert row["house_eur"] == pytest.approx(bought * 0.4 - sold * 0.05)


def test_sun_that_the_car_takes_does_not_also_fill_a_battery():
    """3 kW sun, 1 kW house, 1.5 kW car: 0.5 kW less the own use is left."""
    private = Private(0, OWN, Inverter(3, 3), REST)
    slot = _slot(_side(0.3, 1, solar_kw=3, car_kw=1.5), _side(0.3, 1))
    flows = _flows(slot, (HOLD, HOLD))
    assert flows[0].solar_charge_kw == pytest.approx(0.425)
    step = simulate_site(12, [5], (HOLD, HOLD), (SERVE,), slot, BANK, UNITS, [private])
    assert step.private[0].solar_charge_kw == pytest.approx(0.425)
    assert step.shared[0].import_kw == step.shared[0].export_kw == pytest.approx(0)


# -- the whole planner ----------------------------------------------------------
LOCAL = "Europe/Brussels"


def _later(here, quarters):
    """Return the planned modes per quarter from now."""
    return here.plan._plan.schedule[quarters]


# -- 5: a missing quarter -------------------------------------------------------
def _without(here, *gone):
    """Take quarters of today out of the exchange list."""
    original = here.prices

    async def hole(*args):
        rows = await original(*args)
        if rows and args[-1] == "today":
            rows["BE"] = [r for n, r in enumerate(rows["BE"]) if n not in gone]
        return rows

    here.prices = hole


@pytest.mark.parametrize("gone", [(64,), (61, 64, 65), (62, 63, 64, 65, 66, 67, 68)])
async def test_a_missing_quarter_rests_and_the_later_ones_count(here, gone):
    """15:07: quarter 60 runs. Both houses are hourly, so both miss it."""
    _without(here, *gone)
    result = await here.begin(HOURLY)
    assert result["problem"] is None and result["state"] == "active"
    slots = here.seen[-1]
    assert len(slots) == 36 + 96  # to the end of tomorrow
    for number, slot in enumerate(slots):
        known = all(side.buy_price is not None for side in slot.sides)
        assert known == (number + 60 not in gone)
        if not known:
            assert _later(here, number) == (HOLD, HOLD)
    after = max(gone) - 60 + 1
    assert SERVE in _later(here, after) and SERVE in _later(here, 0)


async def test_the_missing_quarter_is_the_present_one(here):
    """Rest now, with a reason, and a plan for the rest of the day."""
    _without(here, 60)
    result = await here.begin(HOURLY)
    assert set(result["modes"].values()) == {HOLD} and result["state"] == "resting"
    assert result["problem"] == ("no price known for main; no price known for Annex")
    assert result["next_change"]["at"].startswith("2026-12-15T15:15")
    level, before = here.plan.account.energy, here.row("main")
    await here.next()
    assert here.plan.account.energy == level
    after = here.row("main")
    assert after["bought_unknown_kwh"] > before["bought_unknown_kwh"]
    assert after["bought_eur"] == before["bought_eur"]
    while dt_util.utcnow().minute < 15:
        result = await here.next()
    assert result["problem"] is None and set(result["modes"].values()) == {SERVE}


async def test_holes_do_not_count_as_known_hours(here):
    """One hour before a hole and a half after it is less than two hours."""
    here.listed = (0, 17.5)
    _without(here, *range(64, 68))
    result = await here.begin(HOURLY)
    assert result["problem"] == "fewer than two hours of prices are known"


# -- 6: a price that changes ----------------------------------------------------
async def test_a_changed_amount_gives_one_new_plan(here):
    await here.begin(WHOLE)
    for _ in range(3):
        await here.next()
    assert len(here.seen) == 1  # nothing changed
    for number, price in enumerate(("0.035", "0.60", "0.61")):
        here.price_two(price)
        for _ in range(2):
            await here.next()
        assert len(here.seen) == 2 + number
        assert here.seen[-1][0].sides[1].buy_price == pytest.approx(float(price))


async def test_a_changed_amount_later_in_the_list_counts_too(here):
    await here.begin(FIXED)
    original, selling = here.prices, []

    async def other(*args):
        rows = await original(*args)
        if selling and args[-1] == "tomorrow":
            rows["BE"][40]["price"] = 410.0
        return rows

    here.prices = other
    await here.next()
    assert len(here.seen) == 1
    selling.append(True)
    await here.next()
    await here.next()
    assert len(here.seen) == 2


async def test_the_list_of_tomorrow_gives_a_new_plan_at_once(here):
    """It did not wait for a price that was missing: the plan only became longer."""
    here.listed = (0, 24)
    await here.begin(FIXED)
    here.listed = (0, 48)
    await here.next()
    assert [len(slots) for slots in here.seen] == [36, 132]


# -- 7: midnight, month, year, and the change of the clock ------------------------
def _by_utc(here, price):
    """An exchange list of whole local days, also of 23 and 25 hours."""
    sizes = []

    async def prices(_coordinator, _entry, day):
        first = dt_util.now().date() + timedelta(days=day == "tomorrow")
        start, end = (
            dt_util.as_utc(dt_util.start_of_local_day(first + timedelta(days=n)))
            for n in (0, 1)
        )
        rows = []
        while start < end:
            after = start + timedelta(minutes=15)
            value = {"start": start.isoformat(), "end": after.isoformat()}
            rows.append({**value, "price": price(start)})
            start = after
        sizes.append(len(rows))
        return {"BE": rows}

    here.prices = prices
    return sizes


MIDNIGHTS = {
    "day": datetime(2026, 12, 15, 23, tzinfo=timezone.utc),
    "month": datetime(2026, 11, 30, 23, tzinfo=timezone.utc),
    "year": datetime(2026, 12, 31, 23, tzinfo=timezone.utc),
    "before the spring change": datetime(2026, 3, 28, 23, tzinfo=timezone.utc),
    "after the spring change": datetime(2026, 3, 29, 22, tzinfo=timezone.utc),
    "before the autumn change": datetime(2026, 10, 24, 22, tzinfo=timezone.utc),
    "after the autumn change": datetime(2026, 10, 25, 23, tzinfo=timezone.utc),
}


def _days_of(here, midnight):
    """Return the rows of the day before and the day after."""
    days = here.plan.account.days
    dates = [
        dt_util.as_local(midnight + timedelta(seconds=s)).date().isoformat()
        for s in (-1, 0)
    ]
    return [{key: dict(row) for key, row in days.get(day, {}).items()} for day in dates]


@pytest.mark.parametrize("name", MIDNIGHTS)
async def test_a_step_over_midnight_is_divided(here, name):
    """25 s before and 5 s after it; kWh and euro, each with the price of its time."""
    midnight = MIDNIGHTS[name]
    here.freezer.move_to(midnight - timedelta(seconds=55))
    _by_utc(here, lambda start: 100.0 if start < midnight else 300.0)
    last = dt_util.as_local(midnight - timedelta(seconds=1)).date()
    old = {**FIXED, "day": 0.5, "last_day": last.isoformat()}
    new = {**FIXED, "day": 0.9}
    new["first_day"] = (last + timedelta(days=1)).isoformat()
    await here.begin(old, extra={"contracts": [old, new]})
    main = [here.seen[-1][n].sides[0].buy_price for n in (0, 1)]
    assert main[1] > main[0] + 0.1
    before, nothing = _days_of(here, midnight)
    assert before and not nothing
    await here.next()
    ended, begun = _days_of(here, midnight)
    for key, kw, paid in (("main", 0.7, main), ("annex", 0.8, (0.6, 1.0))):
        past = ended[key]["measured_eur"] - before[key]["measured_eur"]
        assert past == pytest.approx(kw * 25 / 3600 * paid[0])
        assert begun[key]["measured_eur"] == pytest.approx(kw * 5 / 3600 * paid[1])
        assert not any(begun[key][field] for field in UNKNOWN.values())
    # The plan on paper: five times as long before midnight as after it.
    for key in ("main", "annex"):
        for field in ("bought_kwh", "from_battery_kwh"):
            past = ended[key][field] - before[key][field]
            assert past == pytest.approx(5 * begun[key][field])
        bought = begun[key]["bought_kwh"] + begun[key]["from_battery_kwh"]
        assert bought > 0


@pytest.mark.parametrize("missing", ["before", "after"])
async def test_kwh_without_a_price_go_to_their_own_year(here, missing):
    """Only the part without a price is unknown."""
    midnight = MIDNIGHTS["year"]
    here.freezer.move_to(midnight - timedelta(seconds=55))
    contract = (
        {**FIXED, "first_day": "2027-01-01"}
        if missing == "before"
        else {**FIXED, "last_day": "2026-12-31"}
    )
    await here.begin(contract)
    await here.next()
    ended, begun = (row["annex"] for row in _days_of(here, midnight))
    gone, good = (ended, begun) if missing == "before" else (begun, ended)
    seconds = 55 if missing == "before" else 5
    assert gone["measured_eur"] == 0
    assert gone["measured_unknown_kwh"] == pytest.approx(0.8 * seconds / 3600)
    assert good["measured_unknown_kwh"] == 0
    assert good["measured_eur"] == pytest.approx(0.8 * (60 - seconds) / 3600 * 0.6)


async def test_a_private_battery_is_booked_on_both_sides_of_midnight(
    here,
):
    midnight = MIDNIGHTS["year"]
    here.freezer.move_to(midnight - timedelta(seconds=55))
    await here.begin(FIXED, _own(here.hass, "luna", "annex", "hold"))
    plan = here.plan
    plan._plan = replace(plan._plan, modes=(HOLD, HOLD), private_modes=(SERVE,))
    days = plan.private["luna"].days
    before = days.get("2026-12-31", {}).get("annex", {}).get("from_battery_kwh", 0)
    await here.next()
    given = [days[day]["annex"]["from_battery_kwh"] for day in sorted(days)]
    assert sorted(days) == ["2026-12-31", "2027-01-01"]
    assert given[0] - before == pytest.approx(0.8 * 25 / 3600)
    assert given[1] == pytest.approx(0.8 * 5 / 3600)


@pytest.mark.parametrize(
    ("change", "quarters"),
    [
        (datetime(2026, 3, 29, 1, tzinfo=timezone.utc), 92),
        (datetime(2026, 10, 25, 1, tzinfo=timezone.utc), 100),
    ],
)
@pytest.mark.parametrize("contract", [HOURLY, DAY_NIGHT, MONTHLY])
async def test_the_change_of_the_clock(here, change, quarters, contract):
    """A published list of 23 or 25 hours; every quarter once, each with its price."""
    here.freezer.move_to(change - timedelta(seconds=55))
    here.price_two("0.20")
    sizes = _by_utc(here, lambda start: 100.0 if start < change else 300.0)
    result = await here.begin(contract)
    assert result["problem"] is None and quarters in sizes
    slots = here.seen[-1]
    first = change - timedelta(minutes=15)
    end = dt_util.as_utc(
        dt_util.start_of_local_day(dt_util.as_local(change).date() + timedelta(days=2))
    )
    assert len(slots) == (end - first) / timedelta(minutes=15)
    main = [slots[n].sides[0].buy_price for n in (0, 1)]
    (before,) = (dict(d["main"]) for d in here.plan.account.days.values())
    await here.next()
    (after,) = (dict(d["main"]) for d in here.plan.account.days.values())
    paid = after["measured_eur"] - before["measured_eur"]
    expected = 0.7 / 3600 * (25 * main[0] + 5 * main[1])
    assert main[1] > main[0] and paid == pytest.approx(expected)


async def test_every_step_is_booked_with_the_price_of_its_quarter(here):
    """Not only at midnight: 20 s of the old hour stay at the old price."""
    change = datetime(2026, 12, 15, 15, tzinfo=timezone.utc)
    _by_utc(here, lambda start: 100.0 if start < change else 300.0)
    here.freezer.move_to(change - timedelta(seconds=50))
    await here.begin(FIXED)
    main = [here.seen[-1][n].sides[0].buy_price for n in (0, 1)]
    before = here.row("main")["measured_eur"]
    await here.next()
    paid = here.row("main")["measured_eur"] - before
    assert paid == pytest.approx(0.7 / 3600 * (20 * main[0] + 10 * main[1]))


# -- what is shown ----------------------------------------------------------------
async def test_a_peak_that_stays_is_shown(here):
    """The second house uses more than its limit, and the battery may give little."""
    result = await here.begin(WHOLE, max_discharge_power=500)
    assert "peak_short_w" not in result and result["problem"] is None
    watt = {"unit_of_measurement": "W"}
    here.hass.states.async_set("sensor.annex_meter", "4000", watt)
    result = await here.next()
    # The limit is 0.9 x the month peak of 3 kW; 18 W for the inverter.
    assert result["peak_short_w"] == {"annex": 4000 + 18 - 2700 - 500}
    assert "Annex uses more than its import limit" in result["problem"]
    await here.next()
    shown = here.hass.states.get("sensor.electricity_planner_shared_battery_plan")
    assert shown.attributes["peak_short_w"] == result["peak_short_w"]
    # Without any price there is no plan, but it is still said.
    here.listed = None
    here.price_two("unavailable")
    result = await here.next()
    assert result["state"] == "waiting" and result["peak_short_w"]["annex"] > 0
    here.hass.states.async_set("sensor.annex_meter", "800", watt)
    assert "peak_short_w" not in await here.next()


async def test_the_shared_plan_leaves_the_first_connection_as_it_was(
    here,
):
    """Only watching: the existing orders for the first inverter go on unchanged."""
    await here.begin(FIXED)
    assert here.plan.wanted and "main" in here.plan._members()
    await here.coordinator.async_set_manual_override(
        "both", None, timedelta(minutes=10), "test", grid_setpoint=-1250
    )
    await here.next()
    assert here.coordinator.data["grid_setpoint"] == -1250
