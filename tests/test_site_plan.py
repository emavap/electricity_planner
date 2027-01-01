"""Two houses on one battery, each with batteries of their own."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from itertools import product

import pytest

from custom_components.electricity_planner.bank_account import BankAccount
from custom_components.electricity_planner.joint_plan import (
    CHARGE,
    HOLD,
    SERVE,
    Bank,
    Inverter,
    optimize,
    possible_modes,
)
from custom_components.electricity_planner.site_plan import (
    CONTROLS,
    MAY_CHARGE,
    REST,
    SETPOINT,
    WATCH,
    Private,
    RestGuard,
    coarser,
    follow,
    plan_site,
    simulate_site,
)
from tests.test_joint_plan import BANK, FULL, _random_slots, _side, _slot

pytestmark = pytest.mark.usefixtures("unlocked")

OWN = Bank(10.0, 5.0, 100.0, 0.8, 0.02, 0.28)
PRIVATE = Private(0, OWN, Inverter(3.3, 4.4), REST)
START = datetime(2026, 12, 1, tzinfo=timezone.utc)
E = 1e-6


def _privates(rng, sides=2, most=2):
    return [
        Private(
            side,
            replace(OWN, capacity_kwh=rng.choice([5.0, 10.0])),
            Inverter(rng.uniform(1, 3.3), rng.uniform(1, 4.4)),
            rng.choice(CONTROLS),
            rng.random() < 0.15,
            rng.random() < 0.85,
            rng.random() < 0.85,
        )
        for side in range(sides)
        for _ in range(rng.randrange(most + 1))
    ]


def _check_safe(slot, step, before, privates):
    """No battery feeds another one, in no house and not between the houses."""
    for k, side in enumerate(slot.sides):
        here = [
            (p, step.private[n], before[n])
            for n, p in enumerate(privates)
            if p.side == k
        ]
        given = sum(flow.discharge_kw for _p, flow, _e in here)
        need = max(0.0, side.load_kw - side.solar_kw)
        shared = step.shared[k]
        # Whatever leaves a battery ends in the house behind that meter.
        assert given + shared.discharge_kw <= need + E
        if shared.grid_charge_kw > E:
            for private, flow, energy in here:
                if private.accepted or not private.working:
                    continue
                assert private.can_rest() or private.harmless(energy)
                if private.control == WATCH:  # its last 0.1 kWh
                    assert flow.discharge_kw * slot.hours <= 0.1
                else:
                    assert flow.discharge_kw <= E
        if any(flow.grid_charge_kw > E for _p, flow, _e in here):
            assert shared.discharge_kw <= E
        for private, flow, _energy in here:
            if not private.working or not private.known:
                assert flow.discharge_kw == flow.grid_charge_kw == 0
            if private.control in (WATCH, REST):
                assert flow.grid_charge_kw == 0


def test_no_battery_ever_feeds_another_one():
    """Random houses, batteries and wishes, also wishes that are not safe."""
    rng = random.Random(21)
    for _ in range(4000):
        (slot,) = _random_slots(rng, 1, hours=rng.choice([0.25, 1.0]))
        privates = _privates(rng)
        levels = [rng.uniform(0, p.bank.capacity_kwh) for p in privates]
        energy = rng.uniform(0, 30)
        step = simulate_site(
            energy,
            levels,
            [rng.choice((CHARGE, SERVE, HOLD)) for _ in range(2)],
            [rng.choice(p.modes()) for p in privates],
            slot,
            BANK,
            FULL,
            privates,
            rng.random() < 0.5,
        )
        _check_safe(slot, step, levels, privates)
        _check_balance(slot, step, energy, levels, privates)


def _check_balance(slot, step, energy, levels, privates):
    into = sum(f.grid_charge_kw + f.solar_charge_kw for f in step.shared)
    out = sum(f.discharge_kw for f in step.shared)
    assert into <= slot.max_charge_kw + E and out <= slot.max_discharge_kw + E
    way = BANK.efficiency**0.5
    assert step.energy - energy == pytest.approx((into * way - out / way) * slot.hours)
    for private, flow, was, now in zip(
        privates, step.private, levels, step.private_energy
    ):
        way = private.bank.efficiency**0.5
        moved = (flow.grid_charge_kw + flow.solar_charge_kw) * way
        moved -= flow.discharge_kw / way
        assert now - was == pytest.approx(moved * slot.hours, abs=1e-9)
        assert -E <= now <= private.bank.capacity_kwh + E
        assert flow.discharge_kw <= private.inverter.max_discharge_kw + E
    for k, side in enumerate(slot.sides):
        own = [f for p, f in zip(privates, step.private) if p.side == k]
        shared = step.shared[k]
        grid = side.load_kw + side.car_kw - side.solar_kw + FULL[k].standby_kw
        grid += shared.grid_charge_kw + shared.solar_charge_kw - shared.discharge_kw
        grid += sum(f.grid_charge_kw + f.solar_charge_kw - f.discharge_kw for f in own)
        assert shared.import_kw - shared.export_kw == pytest.approx(grid, abs=1e-6)


def test_the_costs_of_the_houses_add_up_to_the_meters():
    """Houses + what is in all batteries = what the meters cost + wear."""
    rng, day = random.Random(27), date(2026, 12, 1)
    privates = [replace(PRIVATE, side=k, control=SETPOINT) for k in (0, 1)]
    shared = BankAccount(("a", "b"))
    own = [BankAccount((key,)) for key in ("a", "b")]
    for account in (shared, *own):
        account.set_energy(4, 0.25)
    start, wear = 3 * 4 * 0.25, 0.0
    for slot in _random_slots(rng, 200):
        levels = [account.energy for account in own]
        plan = plan_site(shared.energy, levels, [slot], BANK, FULL, privates)
        step = simulate_site(
            shared.energy,
            levels,
            plan.modes,
            plan.private_modes,
            slot,
            BANK,
            FULL,
            privates,
            plan.private_first,
        )
        prices = [(side.buy_price, side.sell_price) for side in slot.sides]
        shared.step(day, 1.0, step.shared, prices, BANK.efficiency, 0.02)
        wear += sum(f.discharge_kw for f in step.shared) / BANK.efficiency**0.5 * 0.02
        for account, flow, price in zip(own, step.private, prices):
            account.step(day, 1.0, [flow], [price], OWN.efficiency, 0.02)
            wear += flow.discharge_kw / OWN.efficiency**0.5 * 0.02
        assert [a.energy for a in own] == pytest.approx(step.private_energy)
    rows = [r for a in (shared, *own) for r in a.totals("2026-12").values()]
    stock = sum(a.stock["all"][1] for a in (shared, *own))
    meters = sum(row["bought_eur"] - row["sold_eur"] for row in rows)
    houses = sum(row["house_eur"] for row in rows)
    assert houses + stock - start == pytest.approx(meters + wear, abs=1e-6)
    grid = sum(row["bought_kwh"] for row in rows[2:])
    assert grid == 0  # a private battery has no meter of its own


def test_every_plan_is_safe_in_every_slot():
    rng = random.Random(22)
    for _ in range(25):
        slots, privates = _random_slots(rng, 14), _privates(rng)
        levels = [rng.uniform(0, p.bank.capacity_kwh) for p in privates]
        energy = rng.uniform(0, 30)
        plan = plan_site(energy, levels, slots, BANK, FULL, privates)
        assert len(plan.schedule) == len(plan.private_schedule) == len(slots)
        for modes, own, slot in zip(plan.schedule, plan.private_schedule, slots):
            step = simulate_site(
                energy,
                levels,
                modes,
                own,
                slot,
                BANK,
                FULL,
                privates,
                plan.private_first,
            )
            _check_safe(slot, step, levels, privates)
            energy, levels = step.energy, list(step.private_energy)


def test_without_private_batteries_nothing_changes():
    rng = random.Random(23)
    for _ in range(10):
        slots, energy = _random_slots(rng, 16), rng.uniform(2, 28)
        site = plan_site(energy, (), slots, BANK, FULL)
        plain = optimize(energy, slots, BANK, FULL)
        assert (site.schedule, site.cost) == (plain.schedule, plain.cost)


def test_close_to_trying_everything():
    """Against every schedule of three slots of all batteries."""
    rng = random.Random(24)
    lost = []
    for _ in range(16):
        slots = [
            replace(s, max_charge_kw=7.4, max_discharge_kw=8.8)
            for s in _random_slots(rng, 3)
        ]
        control = rng.choice([WATCH, REST, SETPOINT])
        privates = [replace(PRIVATE, control=control)]
        energy, level = rng.uniform(4, 28), [rng.uniform(0, 10)]
        args = (slots, BANK, FULL, privates)
        found = plan_site(energy, level, slots, BANK, FULL, privates)
        ways = [
            [(m, (o,)) for m in possible_modes(s, BANK) for o in privates[0].modes()]
            for s in slots
        ]
        best = min(
            follow(energy, level, [w[0] for w in way], [w[1] for w in way], *args, f)[0]
            for way in product(*ways)
            for f in (True, False)
        )
        lost.append(found.cost - best)
    assert min(lost) > -1e-6
    assert max(lost) < 0.40 and sum(lost) / len(lost) < 0.08, lost


def test_more_control_costs_at_most_a_few_cents():
    """The batteries are planned one after the other, so this is not exact."""
    rng = random.Random(25)
    for _ in range(12):
        slots = _random_slots(rng, 12)
        energy, level = rng.uniform(4, 28), [rng.uniform(0, 10)]
        cost = [
            plan_site(
                energy, level, slots, BANK, FULL, [replace(PRIVATE, control=control)]
            ).cost
            for control in (WATCH, REST, SETPOINT)
        ]
        assert cost[1] <= cost[0] + 0.15 and cost[2] <= cost[1] + 0.15


# -- a battery that cannot be controlled ------------------------------------
def test_no_charge_behind_an_uncontrolled_battery_with_energy():
    cheap = _slot(_side(0.05), _side(0.06))
    watched = replace(PRIVATE, control=WATCH)
    for private, level, expected in (
        (watched, 6.0, HOLD),
        (watched, 0.5, CHARGE),  # empty: it can give nothing
        (replace(watched, accepted=True), 6.0, CHARGE),
        (replace(watched, working=False), 6.0, CHARGE),  # off, proven at rest
        (replace(watched, known=False), 0.5, HOLD),  # silent: it may do anything
        (replace(PRIVATE, control=REST, known=False), 6.0, HOLD),
        (PRIVATE, 6.0, CHARGE),
    ):
        plan = plan_site(10, [level], [cheap], BANK, FULL, [private])
        assert plan.modes[0] == expected, private
        assert plan.modes[1] == CHARGE  # the other house is free
        if private is PRIVATE:
            assert plan.private_modes == (HOLD,)


def test_the_sun_fills_the_private_battery_first_then_the_shared_one():
    slot = _slot(_side(0.3, 0.5, solar_kw=5.5), _side(0.3, 1.0))
    step = simulate_site(10, [5], (HOLD, SERVE), (SERVE,), slot, BANK, FULL, [PRIVATE])
    assert step.private[0].solar_charge_kw == pytest.approx(3.3)
    assert step.shared[0].solar_charge_kw == pytest.approx(1.7 - 0.018)
    full = simulate_site(10, [10], (HOLD, SERVE), (SERVE,), slot, BANK, FULL, [PRIVATE])
    assert full.private[0].solar_charge_kw == 0
    assert full.shared[0].solar_charge_kw == pytest.approx(3.7)
    assert full.shared[1].discharge_kw == pytest.approx(1.0)


def test_a_private_battery_frees_the_shared_one_for_the_other_house():
    """Too little shared power: with its own battery house 1 leaves more to house 2."""
    slot = _slot(_side(0.6, 3.0), _side(0.6, 3.0), discharge=3.0)
    args = ((SERVE, SERVE), (SERVE,), slot, BANK, FULL)
    alone = simulate_site(25, [], (SERVE, SERVE), (), slot, BANK, FULL, [])
    helped = simulate_site(25, [9.0], *args, [PRIVATE])
    assert [f.discharge_kw for f in alone.shared] == pytest.approx([1.5, 1.5])
    assert [f.discharge_kw for f in helped.shared] == pytest.approx([0.0, 3.0])
    assert helped.private[0].discharge_kw == pytest.approx(3.0)


def test_it_keeps_the_evening_in_mind():
    """A low price now, a high one later: the private battery waits when it can."""
    slots = [_slot(_side(0.20, 2.0), _side(0.20, 0.0))] * 3
    slots += [_slot(_side(0.80, 4.0), _side(0.20, 0.0), discharge=1.0)] * 2
    level = [8.0]
    waits = plan_site(6.5, level, slots, BANK, FULL, [PRIVATE])
    assert waits.private_modes == (HOLD,)
    watched = replace(PRIVATE, control=WATCH)
    assert plan_site(6.5, level, slots, BANK, FULL, [watched]).cost > waits.cost + 1


def test_a_private_battery_goes_on_without_the_shared_inverter():
    gone = _side(0.6, 2.0, usable=False)
    later = _slot(_side(0.3, 2.0), _side(0.3, 0.0))
    for control in CONTROLS:
        private = replace(PRIVATE, control=control)
        slots = [_slot(gone, _side(0.6, 1.0)), later, later]
        plan = plan_site(20, [5.0], slots, BANK, FULL, [private])
        assert plan.private_modes == (SERVE,) and plan.modes[0] == HOLD
        step = simulate_site(
            20, [5.0], plan.modes, plan.private_modes, slots[0], BANK, FULL, [private]
        )
        assert step.private[0].discharge_kw == pytest.approx(2.0)


def test_a_private_battery_buys_only_when_it_may():
    slots = [_slot(_side(0.05, 0.5), _side(0.05, 0.0))] * 2
    slots += [_slot(_side(0.80, 5.0), _side(0.80, 5.0))] * 4
    for control in CONTROLS:
        private = replace(PRIVATE, control=control)
        plan = plan_site(6, [1.0], slots, BANK, FULL, [private])
        bought = plan.private_schedule[0] == (CHARGE,)
        assert not bought or control in (MAY_CHARGE, SETPOINT)
    assert bought


def test_quarters_are_joined_without_losing_time_or_money():
    rng = random.Random(26)
    slots = _random_slots(rng, 100, hours=0.25)
    slots[0] = replace(slots[0], hours=0.1)
    joined = coarser(slots)
    assert sum(count for count, _slot in joined) == 100
    assert sum(s.hours for _c, s in joined) == pytest.approx(
        sum(s.hours for s in slots)
    )
    assert [s for _c, s in joined[:8]] == slots[:8] and len(joined) < 35
    whole = _random_slots(rng, 20)
    assert [s for _c, s in coarser(whole)] == whole


# -- proof of rest ----------------------------------------------------------
def _guard(values, asked=True, step=10):
    guard, seen = RestGuard(), []
    for n, watt in enumerate(values):
        seen.append(guard.update(asked, watt, START + timedelta(seconds=n * step)))
    return seen


def test_a_charge_waits_until_the_battery_really_rests():
    assert _guard([900, 900, 50, 50, 50, 50, 50]) == [False] * 5 + [True] * 2
    assert not any(_guard([150] * 20))  # not quiet enough
    assert not any(_guard([0] * 20, asked=False))  # quiet by chance is no proof


def test_a_battery_that_starts_again_stops_the_charge_for_a_while():
    seen = _guard([0] * 4 + [900] * 8 + [0] * 100)
    assert seen[3] and seen[9] and not seen[10]
    assert not any(seen[10:99]) and seen[-1]


def test_silence_is_no_rest():
    assert _guard([0, 0, 0, 0, None, 0, 0, 0, 0]) == [False] * 3 + [True] + [
        False
    ] * 4 + [True]
