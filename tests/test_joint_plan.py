"""The shared plan: power limits, transfers, sharing, account and forecast."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from itertools import product

import pytest

from custom_components.electricity_planner.bank_account import BankAccount
from custom_components.electricity_planner.bank_limits import LimitFollower
from custom_components.electricity_planner.joint_plan import (
    CHARGE,
    HOLD,
    SERVE,
    Bank,
    Inverter,
    JointSlot,
    SideSlot,
    optimize,
    optimize_apart,
    pays,
    possible_modes,
    simulate,
)
from custom_components.electricity_planner.load_forecast import forecast

BANK = Bank(30.0, 20.0, 90.0, 0.82, 0.02, 0.28)
FULL = (Inverter(3.7, 4.4, 0.018), Inverter(3.7, 4.4, 0.018))
START = datetime(2026, 12, 1, tzinfo=timezone.utc)
E = 1e-6


def _side(buy, load=0.5, **extra):
    return SideSlot(buy, 0.05, load, **{"grid_limit_kw": 5.0, **extra})


def _slot(*sides, charge=7.4, discharge=8.8, hours=1.0):
    return JointSlot(hours, sides, charge, discharge)


def _random_slots(rng, count, sides=2, hours=1.0):
    slots = []
    for _ in range(count):
        slots.append(
            JointSlot(
                hours,
                tuple(
                    SideSlot(
                        rng.uniform(0.05, 0.9),
                        rng.uniform(-0.05, 0.3),
                        rng.choice([0, rng.uniform(0, 1), rng.uniform(0, 8)]),
                        rng.choice([0, 0, rng.uniform(0, 5)]),
                        rng.choice([0, 0, 3.7]),
                        rng.uniform(1.5, 5.2),
                        rng.uniform(2, 5),
                        rng.choice([0, 4.8]),
                    )
                    for _ in range(sides)
                ),
                rng.choice([7.4, 3.7, rng.uniform(0, 7.4), 0.0]),
                rng.choice([8.8, 6.0, rng.uniform(0, 8.8), 0.0]),
            )
        )
    return slots


# -- one slot ---------------------------------------------------------------
def test_limits_and_energy_hold_in_every_situation():
    """Random situations, every pair of modes, also with a limit of nothing."""
    rng = random.Random(1)
    one_way = BANK.efficiency**0.5
    for _ in range(1500):
        (slot,) = _random_slots(rng, 1, hours=rng.choice([0.25, 1.0]))
        energy = rng.uniform(0, BANK.capacity_kwh)
        for modes in product((CHARGE, SERVE, HOLD), repeat=2):
            after, flows, _cost = simulate(energy, modes, slot, BANK, FULL)
            charge = sum(f.grid_charge_kw + f.solar_charge_kw for f in flows)
            out = sum(f.discharge_kw for f in flows)
            assert charge <= slot.max_charge_kw + E
            assert out <= slot.max_discharge_kw + E
            assert -E <= after <= BANK.capacity_kwh + E
            moved = (charge * one_way - out / one_way) * slot.hours
            assert after - energy == pytest.approx(moved, abs=1e-6)
            over = [
                max(0, min(s.load_kw - s.solar_kw, need - s.grid_limit_kw))
                for s, inverter in zip(slot.sides, FULL)
                for need in (s.load_kw - s.solar_kw + s.car_kw + inverter.standby_kw,)
            ]
            if out > sum(over) + E and energy <= 6:
                assert moved >= -E - sum(over) / one_way  # only peaks below 20 %
            if energy <= 1.5:
                assert moved >= -E  # empty: only passing through
            for n, m in ((0, 1), (1, 0)):
                if flows[n].grid_charge_kw > E and flows[m].discharge_kw > E:
                    if modes[m] != SERVE:  # a peak
                        here, there = (slot.sides[k].buy_price for k in (n, m))
                        assert pays(here, there, BANK)
            for side, inverter, flow, mode in zip(slot.sides, FULL, flows, modes):
                assert flow.discharge_kw <= inverter.max_discharge_kw + E
                into = flow.grid_charge_kw + flow.solar_charge_kw
                assert into <= inverter.max_charge_kw + E
                assert min(flow.grid_charge_kw, flow.discharge_kw) <= E
                assert (
                    flow.discharge_kw <= E
                    or mode == SERVE
                    or over[flows.index(flow)] > 0
                )
                assert flow.grid_charge_kw <= E or mode == CHARGE
                balance = side.load_kw + side.car_kw + into + inverter.standby_kw
                balance -= side.solar_kw + flow.discharge_kw
                assert flow.import_kw - flow.export_kw == pytest.approx(balance)
                if flow.grid_charge_kw > E:
                    # The whole meter, with the own use of the inverter.
                    assert flow.import_kw <= side.grid_limit_kw + E
                assert min(flow.import_kw, flow.export_kw) == 0  # one meter
                assert flow.short_kw == pytest.approx(
                    max(0, flow.import_kw - side.grid_limit_kw)
                )
                assert flow.export_kw <= max(0, side.solar_kw - side.load_kw) + E


def test_the_reserve_takes_over_a_load_peak_in_every_mode():
    house = _side(0.3, 6.0, grid_limit_kw=3.0)
    slot = _slot(house, _side(0.3, 0.5), hours=0.25)
    for mode in (SERVE, HOLD, CHARGE):
        after, flows, _cost = simulate(5.0, (mode, HOLD), slot, BANK, FULL)
        assert flows[0].import_kw == pytest.approx(3.0)
        assert flows[1].discharge_kw == 0
        assert after < 5.0
    # Not below empty, and not when the battery may give nothing.
    assert simulate(1.5, (HOLD, HOLD), slot, BANK, FULL)[0] == 1.5
    stop = replace(slot, max_discharge_kw=0.0)
    assert simulate(5.0, (HOLD, HOLD), stop, BANK, FULL)[0] == 5.0


def test_both_inverters_give_full_power_together():
    slot = _slot(_side(0.5, 5.0), _side(0.4, 6.0))
    _after, flows, _cost = simulate(25, (SERVE, SERVE), slot, BANK, FULL)
    assert [f.discharge_kw for f in flows] == pytest.approx([4.4, 4.4])


def test_the_dearest_house_comes_first_and_equal_prices_share():
    dear = _slot(_side(0.3, 4.0), _side(0.5, 4.0), discharge=6.0)
    flows = simulate(25, (SERVE, SERVE), dear, BANK, FULL)[1]
    assert [f.discharge_kw for f in flows] == pytest.approx([2.0, 4.0])
    equal = _slot(_side(0.4, 1.0), _side(0.4, 4.4), discharge=4.0)
    flows = simulate(25, (SERVE, SERVE), equal, BANK, FULL)[1]
    assert [f.discharge_kw for f in flows] == pytest.approx([1.0, 3.0])


def test_the_cheapest_connection_charges_first():
    slot = _slot(_side(0.3), _side(0.2), charge=4.0)
    flows = simulate(10, (CHARGE, CHARGE), slot, BANK, FULL)[1]
    assert [f.grid_charge_kw for f in flows] == pytest.approx([0.3, 3.7])


def test_a_transfer_needs_losses_and_margin():
    least = 0.30 / 0.82 + 0.02
    assert not pays(0.30, least, BANK)
    for use, possible in ((least - 0.001, False), (least + 0.001, True)):
        modes = possible_modes(_slot(_side(0.30), _side(use)), BANK)
        assert ((CHARGE, SERVE) in modes) is possible
        assert (SERVE, CHARGE) not in modes


def test_no_mode_that_the_battery_forbids():
    slot = _slot(_side(0.1), _side(0.9))
    assert not any(
        CHARGE in m for m in possible_modes(replace(slot, max_charge_kw=0), BANK)
    )
    stop = replace(slot, max_charge_kw=0, max_discharge_kw=0)
    assert possible_modes(stop, BANK) == [(HOLD, HOLD)]


# -- the plan ---------------------------------------------------------------
def _follow(energy, schedule, slots, bank=BANK, inverters=FULL):
    cost = 0.0
    for modes, slot in zip(schedule, slots):
        energy, _flows, more = simulate(energy, modes, slot, bank, inverters)
        short = max(0, bank.capacity_kwh * bank.reserve_soc / 100 - energy)
        cost += more + short * slot.hours * 0.02
    return cost - energy * bank.future_price * bank.efficiency**0.5


def test_as_good_as_trying_everything():
    """Against every possible schedule of four slots; the energy grid is coarse."""
    rng = random.Random(5)
    lost = []
    for _ in range(25):
        slots, energy = _random_slots(rng, 4), rng.uniform(4, 28)
        options = [possible_modes(slot, BANK) for slot in slots]
        best = min(_follow(energy, way, slots) for way in product(*options))
        lost.append(
            _follow(energy, optimize(energy, slots, BANK, FULL).schedule, slots) - best
        )
    assert min(lost) > -1e-6
    assert max(lost) < 0.10 and sum(lost) / len(lost) < 0.02


def test_every_planned_slot_is_allowed():
    rng = random.Random(8)
    for _ in range(12):
        slots = _random_slots(rng, 24)
        plan = optimize(rng.uniform(0, 30), slots, BANK, FULL)
        for modes, slot in zip(plan.schedule, slots):
            assert modes in possible_modes(slot, BANK)


def test_an_empty_second_house_changes_nothing():
    """With nothing on the second connection it decides like one connection."""
    rng = random.Random(3)
    for _ in range(12):
        alone = _random_slots(rng, 18, sides=1)
        nothing = SideSlot(0.4, 0.0, 0.0, grid_limit_kw=0.0)
        both = [replace(slot, sides=(slot.sides[0], nothing)) for slot in alone]
        energy = rng.uniform(3, 28)
        one = optimize(energy, alone, BANK, FULL[:1])
        two = optimize(energy, both, BANK, (FULL[0], Inverter(0.0, 0.0)))
        assert _follow(
            energy, [m[:1] for m in two.schedule], alone, BANK, FULL[:1]
        ) == (
            pytest.approx(
                _follow(energy, one.schedule, alone, BANK, FULL[:1]), abs=0.06
            )
        )
        assert one.energy == pytest.approx(two.energy, abs=1.5)


def test_moves_cheap_energy_to_the_dear_house():
    slots = [_slot(_side(0.35, 1.5), _side(0.95, 1.5)) for _ in range(3)]
    plan = optimize(6.0, slots, BANK, FULL)
    assert plan.modes == (CHARGE, SERVE)
    apart = optimize_apart((3.0, 3.0), slots, BANK, FULL)
    assert apart.modes[1] != CHARGE


def test_equal_choices_do_not_alternate():
    """At the price where serving is worth as much as keeping, small changes of the
    price must not switch the battery on and off; a large one must."""
    level = 0.33 + BANK.wear_cost / BANK.efficiency**0.5
    bank = replace(BANK, future_price=0.33)
    rng = random.Random(2)

    def plan(price, before):
        slot = _slot(_side(price), _side(price), hours=0.25)
        return optimize(15.0, [slot], bank, FULL, before).modes

    for first in ((SERVE, SERVE), (HOLD, HOLD)):
        before = first
        for _ in range(60):
            before = plan(level + rng.uniform(-0.01, 0.01), before)
            assert before == first
    assert plan(level + 0.2, (HOLD, HOLD)) == (SERVE, SERVE)
    assert plan(level - 0.05, (SERVE, SERVE)) == (HOLD, HOLD)


@pytest.mark.parametrize("sides", [1, 2, 3])
def test_any_number_of_connections(sides):
    rng = random.Random(4)
    slots = _random_slots(rng, 6, sides=sides)
    plan = optimize(15, slots, BANK, FULL[:1] * sides)
    assert len(plan.modes) == sides and len(plan.schedule) == 6


# -- limits that change -----------------------------------------------------
def _minutes(follower, values, highest=8800, step=0.5, start=START):
    seen = []
    for n, value in enumerate(values):
        seen.append(
            follower.update(value, highest, start + timedelta(minutes=n * step))
        )
    return seen


def test_a_lower_limit_counts_at_once_a_higher_one_in_steps():
    seen = _minutes(LimitFollower(), [8800] * 4 + [3000] * 4 + [8800] * 40)
    assert seen[4:8] == [3000] * 4
    rising = seen[8:]
    assert rising[:4] == [3000] * 4  # two minutes of waiting
    steps = [b - a for a, b in zip(rising, rising[1:])]
    assert min(steps) >= 0 and max(steps) <= 8800 * 0.1 * 0.5 + 1
    assert rising[-1] == 8800


def test_a_limit_that_jumps_up_and_down_does_not_move_the_power():
    seen = _minutes(LimitFollower(), [8800, 3000] + [8800, 3000] * 60)
    assert set(seen[1:]) == {3000}


def test_a_silent_limit_stops_and_comes_back():
    seen = _minutes(LimitFollower(), [8800, 8800, None, None] + [8800] * 30)
    assert seen[2:4] == [0, 0] and seen[-1] == 8800


def test_the_plan_expects_the_mean_limit():
    follower = LimitFollower()
    _minutes(follower, [8800, 4400] * 720, step=1)
    assert follower.expected() == pytest.approx(6600, rel=0.05)
    # A single short drop hardly changes what is expected.
    calm = LimitFollower()
    _minutes(calm, [8800] * 600 + [0] * 6, step=1)
    assert calm.expected() > 8500


def test_a_sudden_drop_during_a_running_plan():
    """The modes stay, the power follows, and never exceeds the live limit."""
    slots = [_slot(_side(0.9, 4.0), _side(0.8, 4.0), hours=0.25) for _ in range(8)]
    plan = optimize(27, slots, BANK, FULL)
    assert plan.modes == (SERVE, SERVE)
    follower, energy, given = LimitFollower(), 27.0, []
    for n in range(40):
        live = 8800 if n < 10 else 2500 if n < 20 else 0 if n < 22 else 8800
        limit = follower.update(live, 8800, START + timedelta(seconds=30 * n)) / 1000
        now = replace(slots[0], hours=1 / 120, max_discharge_kw=limit)
        energy, flows, _cost = simulate(energy, plan.modes, now, BANK, FULL)
        given.append(sum(f.discharge_kw for f in flows))
        assert given[-1] <= live / 1000 + E
    assert given[9] == pytest.approx(8.0) and given[10] == pytest.approx(2.5)
    assert given[21] == 0 and 0 < given[30] < given[39]


# -- sharing and the account ------------------------------------------------
def test_apart_no_connection_uses_more_than_it_has():
    rng = random.Random(6)
    keys = ("a", "b")
    for _ in range(15):
        account = BankAccount(keys, sharing=False)
        account.set_energy(rng.uniform(0, 20), 0.3)
        slots = _random_slots(rng, 10)
        for slot in slots:
            energies = [account.energy_of(key) for key in keys]
            plan = optimize_apart(energies, [slot], BANK, FULL)
            flows = []
            for n in range(2):
                own = replace(BANK, capacity_kwh=15.0)
                part = JointSlot(
                    slot.hours,
                    (slot.sides[n],),
                    slot.max_charge_kw / 2,
                    slot.max_discharge_kw / 2,
                )
                flows.append(
                    simulate(energies[n], (plan.modes[n],), part, own, FULL[:1])[1][0]
                )
            before = dict(zip(keys, energies))
            prices = [(s.buy_price, s.sell_price) for s in slot.sides]
            account.step(date(2026, 12, 1), slot.hours, flows, prices, 0.82, 0.02)
            for key, flow in zip(keys, flows):
                into = flow.grid_charge_kw + flow.solar_charge_kw
                expected = before[key] + slot.hours * (
                    into * 0.82**0.5 - flow.discharge_kw / 0.82**0.5
                )
                assert account.energy_of(key) == pytest.approx(expected, abs=1e-6)
                assert account.energy_of(key) >= -E


@pytest.mark.parametrize("sharing", [True, False])
def test_the_account_adds_up(sharing):
    """Costs of the houses + what is in the battery = what the meters cost + wear."""
    rng = random.Random(9)
    account = BankAccount(("a", "b"), sharing)
    account.set_energy(12, 0.25)
    first = sum(eur for _kwh, eur in account.stock.values())
    level, wear = 12.0, 0.0
    for slot in _random_slots(rng, 200):
        modes = rng.choice(possible_modes(slot, BANK))
        if not sharing:
            # This follows one common level, so only the first one may move it.
            modes = (CHARGE if CHARGE in modes else HOLD, HOLD)
            sides = [replace(side, grid_limit_kw=99.0) for side in slot.sides]
            slot = replace(slot, sides=tuple(sides), max_discharge_kw=0.0)
        prices = [(s.buy_price, s.sell_price) for s in slot.sides]
        level, flows, _cost = simulate(level, modes, slot, BANK, FULL)
        wear += sum(f.discharge_kw for f in flows) / 0.82**0.5 * 0.02
        account.step(date(2026, 12, 1), 1.0, flows, prices, 0.82, 0.02)
        assert account.energy == pytest.approx(level, abs=1e-6)
    rows = account.totals("2026-12").values()
    meters = sum(row["bought_eur"] - row["sold_eur"] for row in rows)
    stock = sum(eur for _kwh, eur in account.stock.values())
    houses = sum(row["house_eur"] for row in rows)
    assert houses + stock - first == pytest.approx(meters + wear, abs=1e-6)


def test_the_served_house_pays_what_the_energy_cost():
    account = BankAccount(("a", "b"))
    slot = _slot(_side(0.30, 0.0), _side(0.90, 0.0))
    flows = simulate(6, (CHARGE, HOLD), slot, BANK, (Inverter(2, 2), Inverter(2, 2)))[1]
    day = date(2026, 12, 1)
    account.step(day, 1.0, flows, [(0.30, 0), (0.90, 0)], 0.82, 0.0)
    slot = _slot(_side(0.30, 0.0), _side(0.90, 1.64))
    flows = simulate(9, (HOLD, SERVE), slot, BANK, (Inverter(2, 2), Inverter(2, 2)))[1]
    account.step(day, 1.0, flows, [(0.30, 0), (0.90, 0)], 0.82, 0.0)
    totals = account.totals("2026-12-01")
    assert totals["a"]["house_eur"] == pytest.approx(0)
    assert totals["b"]["house_eur"] == pytest.approx(0.60)  # 2 kWh at 0.30


def test_a_corrected_level_keeps_the_cost_per_kwh():
    account = BankAccount(("a", "b"))
    account.set_energy(10, 0.3)
    account.set_energy(5, 0.9)
    assert account.stock["all"] == pytest.approx([5, 1.5])
    account.set_energy(6, 0.9)
    assert account.stock["all"] == pytest.approx([6, 2.4])


# -- expected use -----------------------------------------------------------
def _days(kw_per_day):
    return {
        START + timedelta(days=d, hours=h): kw
        for d, kw in enumerate(kw_per_day)
        for h in range(24)
    }


def test_the_forecast_follows_a_sudden_change_within_hours():
    history = _days([0.2] * 10)
    now = START + timedelta(days=10, hours=3)
    for h in range(3):
        history[START + timedelta(days=10, hours=h)] = 1.0
    at = forecast(history, now)
    assert at(now) == pytest.approx(0.8)  # four times the usual, the most it follows
    assert 0.2 < at(now + timedelta(hours=12)) < at(now + timedelta(hours=3))
    assert forecast(_days([0.2] * 10), START + timedelta(days=10))(now) == (
        pytest.approx(0.2)
    )


def test_new_days_count_most():
    at = forecast(_days([2.0] * 7 + [0.1] * 4), START + timedelta(days=11))
    assert at(START + timedelta(days=11, hours=9)) < 1.0


def test_the_forecast_needs_only_some_history():
    assert forecast({}, START) is None
    assert forecast({START: 0.7}, START + timedelta(hours=5))(START) == 0.7
    old = {START: 0.7}
    assert forecast(old, START + timedelta(days=60)) is None


# -- two equal houses -------------------------------------------------------
def _turned(slot):
    return replace(slot, sides=slot.sides[::-1])


def test_no_connection_is_a_small_extra():
    """With the houses exchanged everything is exchanged, and costs the same."""
    rng = random.Random(12)
    for _ in range(300):
        (slot,) = _random_slots(rng, 1)
        energy = rng.uniform(0, 30)
        for modes in product((CHARGE, SERVE, HOLD), repeat=2):
            one = simulate(energy, modes, slot, BANK, FULL)
            two = simulate(energy, modes[::-1], _turned(slot), BANK, FULL)
            assert two[0] == pytest.approx(one[0]) and two[2] == pytest.approx(one[2])
            for a, b in zip(one[1], two[1][::-1]):
                assert a.import_kw == pytest.approx(b.import_kw)
                assert a.discharge_kw == pytest.approx(b.discharge_kw)
    for _ in range(8):
        slots, energy = _random_slots(rng, 16), rng.uniform(3, 28)
        plan = optimize(energy, slots, BANK, FULL)
        turned = optimize(energy, [_turned(slot) for slot in slots], BANK, FULL)
        assert turned.cost == pytest.approx(plan.cost, abs=0.02)


def test_equal_prices_in_the_same_peak_are_shared_equally():
    """Too little for both: each gets half, whatever the order of the houses."""
    for discharge, loads in ((6.0, (4.0, 4.0)), (6.0, (4.4, 3.2)), (3.0, (2.0, 4.0))):
        sides = [_side(0.6, load) for load in loads]
        slot = _slot(*sides, discharge=discharge)
        flows = simulate(28, (SERVE, SERVE), slot, BANK, FULL)[1]
        half = discharge / 2
        assert [f.discharge_kw for f in flows] == pytest.approx([half, half])


def test_a_lost_connection_does_nothing_and_the_other_goes_on():
    gone = _side(0.9, 5.0, solar_kw=1.0, grid_limit_kw=2.0, usable=False)
    for order in (1, -1):
        slot = _slot(*(gone, _side(0.5, 3.0))[::order])
        lost = 0 if order == 1 else 1
        for modes in possible_modes(slot, BANK):
            assert modes[lost] == HOLD
            flow = simulate(20, modes, slot, BANK, FULL)[1][lost]
            assert flow.discharge_kw == flow.grid_charge_kw == flow.solar_charge_kw == 0
        assert optimize(20, [slot], BANK, FULL).modes[1 - lost] == SERVE


def test_no_charge_where_another_battery_would_feed_it():
    slot = _slot(_side(0.05, may_charge=False), _side(0.06))
    assert all(modes[0] != CHARGE for modes in possible_modes(slot, BANK))
    assert optimize(10, [slot], BANK, FULL).modes == (HOLD, CHARGE)
    flows = simulate(10, (CHARGE, CHARGE), slot, BANK, FULL)[1]
    assert flows[0].grid_charge_kw == 0


def test_the_sun_of_one_house_serves_the_other():
    slot = _slot(_side(0.35, 0.5, solar_kw=3.5), _side(0.35, 2.0), hours=1.0)
    plan = optimize(12, [slot], replace(BANK, future_price=0.25), FULL)
    assert plan.modes[1] == SERVE
    flows = simulate(12, plan.modes, slot, BANK, FULL)[1]
    assert flows[0].solar_charge_kw == pytest.approx(3.0 - 0.018)
    assert flows[1].discharge_kw == pytest.approx(2.0)


def test_two_cars_never_push_a_charge_over_the_limit():
    slot = _slot(*(_side(0.10, 0.5, car_kw=3.7, grid_limit_kw=5.0),) * 2)
    flows = simulate(10, (CHARGE, CHARGE), slot, BANK, FULL)[1]
    assert [f.import_kw for f in flows] == pytest.approx([5.0, 5.0])


def test_the_whole_evening_is_fair_at_the_same_price():
    """Too little power for hours: no house gets it all because it was first."""
    prices = (0.45, 0.60, 0.62, 0.55, 0.42)
    slots = [
        _slot(_side(p, 3.0), _side(p + 0.001, 3.0), charge=3.7, discharge=3.0)
        for p in prices
    ]
    for before in (None, (SERVE, HOLD), (HOLD, SERVE)):
        energy, given, modes = 22.0, [0.0, 0.0], before
        for n in range(len(slots)):
            modes = optimize(energy, slots[n:], BANK, FULL, modes).modes
            energy, flows, _cost = simulate(energy, modes, slots[n], BANK, FULL)
            given = [g + f.discharge_kw for g, f in zip(given, flows)]
        assert given[0] == pytest.approx(given[1]) and given[0] > 4
