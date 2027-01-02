"""The balance between two houses: whose money is in the battery, and who owes whom."""

from __future__ import annotations

import math
import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.electricity_planner.bank_account import (
    HouseFlow,
    PoolAccount,
    SharedAccount,
)
from custom_components.electricity_planner.shared_page import round_trip_words
from custom_components.electricity_planner.shared_types import (
    BatterySettings,
    HouseSettings,
    HouseSlot,
    HouseSnapshot,
    Input,
    Settings,
    Slot,
    Snapshot,
)

NOON = datetime(2026, 12, 15, 11, tzinfo=timezone.utc)
NOTHING = HouseFlow()


def near(value):
    return pytest.approx(value, abs=0.001)


def _account():
    return PoolAccount(0.89 * 0.965, 0.93, 0.02)


def _check(account):
    """What a house paid and did not take is owed, in the battery, or corrected."""
    for house, owed in zip(account.houses, (account.balance, -account.balance)):
        left = owed + house.in_pool + house.corrected
        assert house.paid_in - house.taken_out == pytest.approx(left, abs=1e-9)


def _do(account, house, **flow):
    flows = [NOTHING, NOTHING]
    flows[house] = HouseFlow(**flow)
    account.step(1.0, tuple(flows))
    _check(account)


def buys(account, house, kwh, price):
    _do(account, house, charge_kwh=kwh, import_kwh=kwh, buy=price)


def takes(account, house, kwh):
    before = account.houses[house].taken_out
    _do(account, house, discharge_kwh=kwh)
    return account.houses[house].taken_out - before


A, B = 0, 1


# -- H11: the worked examples -----------------------------------------------------
def test_hx4_the_second_uses_what_the_first_bought():
    account = _account()
    buys(account, A, 10, 0.15)
    assert account.houses[A].paid_in == near(1.50)
    assert account.energy * 0.93 == near(7.987)
    assert takes(account, B, 5) == near(0.939)
    assert account.balance == near(0.939)
    assert takes(account, A, account.energy * 0.93) == near(0.561)
    assert account.balance == near(0.939)
    assert (account.energy, account.houses[A].in_pool) == (0, 0)


def test_hx5_both_paid():
    account = _account()
    buys(account, A, 10, 0.15)
    buys(account, B, 5, 0.30)
    assert account.energy * 0.93 == near(11.981)
    assert takes(account, B, 6) == near(1.502)
    assert account.balance == near(0.751)
    assert takes(account, A, 3) == near(0.751)
    assert account.balance == near(0.376)
    assert account.houses[A].in_pool == near(0.37321)


def test_hx6_own_sun_and_a_sale():
    account = _account()
    _do(account, A, charge_kwh=4, buy=0.4, sell=0.05)
    assert account.houses[A].paid_in == near(0.20)
    assert takes(account, B, 2) == near(0.125)
    assert account.balance == near(0.125)
    assert account.houses[B].wear == near(0.04)
    assert account.houses[A].wear == 0


def test_hx7_negative_prices_keep_their_sign():
    account = _account()
    buys(account, A, 10, -0.10)
    assert account.houses[A].paid_in == near(-1.00)
    assert takes(account, B, 5) == near(-0.626)
    assert account.balance == near(-0.626)


def test_hx7_no_money_in_the_pool_but_energy():
    account = _account()
    buys(account, A, 10, -0.10)
    buys(account, B, 5, 0.20)
    assert takes(account, A, 4) == near(0.0)
    assert account.balance == near(-0.334)


def test_hx8_the_days_add_up():
    account = _account()
    buys(account, A, 10, 0.15)
    assert takes(account, B, 2) == near(0.376)
    at_midnight = account.balance
    assert takes(account, B, 3) == near(0.563)
    assert at_midnight == near(0.376)
    assert account.balance == near(0.939)


def test_hx9_unknown_cost_comes_out_in_the_same_part():
    account = _account()
    buys(account, A, 5, None)
    buys(account, A, 5, 0.15)
    assert account.houses[A].in_unknown == 5
    assert takes(account, B, 4) == near(0.376)
    assert account.houses[B].out_unknown == near(2.0)
    assert account.balance == near(0.376)


def test_each_part_needs_only_its_own_price():
    """C5: load 0.5, sun 1.5, charge 2.0, so the meter takes 1.0."""
    for prices, paid in (((0.30, None), 0.30), ((None, 0.05), 0.05)):
        account = _account()
        buy, sell = prices
        _do(account, A, charge_kwh=2.0, import_kwh=1.0, buy=buy, sell=sell)
        assert account.houses[A].paid_in == near(paid)
        assert account.houses[A].in_unknown == near(1.0)
        assert account.unknown == near(1.0 * 0.89 * 0.965)


def test_a_price_of_zero_is_known():
    account = _account()
    buys(account, A, 5, 0.0)
    _do(account, A, charge_kwh=5, sell=0.0)
    assert account.houses[A].in_unknown == account.unknown == 0
    assert takes(account, B, 3) == 0 and account.houses[B].out_unknown == 0


def test_a_lower_level_is_a_correction_that_nobody_owes():
    account = _account()
    buys(account, A, 10, 0.15)
    buys(account, B, 5, 0.10)
    buys(account, B, 5, None)
    unknown = account.unknown
    account.set_energy(account.energy * 0.75)
    _check(account)
    assert [house.corrected for house in account.houses] == [near(0.375), near(0.125)]
    assert account.unknown == pytest.approx(unknown * 0.75)
    assert account.balance == 0
    account.set_energy(0)
    _check(account)
    assert [house.in_pool for house in account.houses] == [0, 0]


def test_a_higher_level_is_unknown_cost():
    account = _account()
    account.set_energy(6)
    assert (account.energy, account.unknown) == (6, 6)
    buys(account, A, 10, 0.15)
    account.set_energy(account.energy + 2)
    assert account.unknown == pytest.approx(8)
    assert account.houses[A].paid_in == near(1.5)


def test_more_than_was_booked_has_an_unknown_cost():
    account = _account()
    buys(account, A, 1, 0.15)
    assert takes(account, B, 2) == near(0.15)
    assert account.houses[B].out_unknown == near(2 - 0.7987)
    assert account.energy == 0


def test_without_a_measurement_nothing_is_booked():
    account = _account()
    buys(account, A, 10, 0.15)
    account.step(0.25, (None, HouseFlow(discharge_kwh=1)))
    assert account.houses[A].gap == 0.25 and account.houses[B].gap == 0
    assert account.houses[A].paid_in == near(1.5) and account.balance == near(0.188)


# -- H12: at random ---------------------------------------------------------------
def test_at_random_the_books_always_agree():
    rng = random.Random(71)
    zero_money = 0
    for _ in range(10_000):
        account = _account()
        in_unknown = [0.0, 0.0]
        paid = [0.0, 0.0]
        for _ in range(rng.randint(3, 15)):
            if rng.random() < 0.15:
                level = rng.choice(
                    [0, account.energy * rng.random(), rng.uniform(0, 30)]
                )
                account.set_energy(level)
                _check(account)
                continue
            flows = []
            for house in (A, B):
                if rng.random() < 0.1:
                    flows.append(None)
                    continue
                charge = rng.choice([0, 0, 1, rng.uniform(0, 5)])
                imported = rng.choice([0, 1, rng.uniform(0, 5)])
                buy, sell = (
                    rng.choice([None, 0.0, 0.2, -0.2, rng.uniform(-0.5, 1)])
                    for _ in range(2)
                )
                out = 0 if charge else rng.choice([0, 1, rng.uniform(0, 8)])
                flows.append(HouseFlow(charge, out, imported, buy, sell))
                bought = min(charge, imported)
                for kwh, price in ((bought, buy), (charge - bought, sell)):
                    if price is None:
                        in_unknown[house] += kwh
                    else:
                        paid[house] += kwh * price
            account.step(0.1, tuple(flows))
            _check(account)
            money = sum(house.in_pool for house in account.houses)
            zero_money += account.energy > 0.1 and abs(money) < 1e-12
            for house in (A, B):
                mine = account.houses[house]
                assert all(math.isfinite(value) for value in vars(mine).values())
                assert mine.in_unknown == pytest.approx(in_unknown[house], abs=1e-9)
                assert mine.paid_in == pytest.approx(paid[house], abs=1e-9)
            assert math.isfinite(account.balance)
            assert -1e-9 <= account.unknown <= account.energy + 1e-9
    assert zero_money > 100  # that case was really there


# -- from the snapshots -----------------------------------------------------------
HOUSE = HouseSettings("first house", 5000, 9000, 5000, 3000, 3000)
SETTINGS = Settings(HOUSE, HOUSE, BatterySettings(30, 10, 20, 95, 6000, 6000))


def _house(meter, inverter, meter_age=5.0, inverter_age=5.0):
    return HouseSnapshot(
        Input("meter", meter, meter_age), Input("inverter", inverter, inverter_age)
    )


def snap(tick, first, second, level=50.0, age=0.0, prices=((0.2, 0.05), (0.3, 0.04))):
    slot = Slot(NOON, NOON + timedelta(hours=1), *(HouseSlot(*p, 300) for p in prices))
    return Snapshot(NOON, tick, Input("level", level, age), (slot,), 0.1, first, second)


REST = _house(300, 0)


def _run(*snapshots):
    account = SharedAccount(SETTINGS)
    for snapshot in snapshots:
        account.follow(snapshot)
        _check(account)
    return account


def test_a_snapshot_is_booked_until_the_next_one():
    first, second = _house(2300, 2000), _house(-500, -1000)
    account = _run(snap(100, first, second), snap(136, REST, REST))
    a, b = account.houses
    assert a.paid_in == pytest.approx(0.02 * 0.2)
    assert a.wear == 0 and b.wear == pytest.approx(0.01 * 0.02)
    assert b.out_unknown > 0.0099 and account.balance > 0
    assert account.unknown == pytest.approx(15, abs=0.02)
    assert a.gap == b.gap == 0


def test_the_start_has_an_unknown_cost_also_when_the_level_comes_later():
    assert _run(snap(0, REST, REST)).unknown == 15
    late = _run(snap(0, REST, REST, None), snap(20, REST, REST, 40.0, 100.0))
    assert late.unknown == late.energy == 12


@pytest.mark.parametrize(
    "silent",
    [
        _house(None, 2000),
        _house(2300, None),
        _house(2300, 2000, meter_age=61),
        _house(2300, 2000, inverter_age=181),
    ],
)
def test_a_silent_sensor_is_a_gap_of_that_house_alone(silent):
    other = _house(2300, 2000)
    account = _run(snap(0, silent, other), snap(36, REST, REST))
    a, b = account.houses
    assert (a.gap, a.paid_in, b.gap) == (0.01, 0, 0)
    assert b.paid_in == pytest.approx(0.02 * 0.3)


def test_standing_still_is_a_gap_of_both():
    busy = _house(2300, 2000)
    account = _run(snap(0, busy, busy), snap(61, REST, REST))
    assert [house.paid_in for house in account.houses] == [0, 0]
    assert [house.gap for house in account.houses] == [61 / 3600] * 2


def test_without_any_price_slot_the_cost_is_unknown():
    busy = snap(0, _house(2300, 2000), REST)
    none = Snapshot(busy.now, 0, busy.level, (), 0.1, busy.first, busy.second)
    account = _run(none, snap(36, REST, REST))
    assert account.houses[A].in_unknown == pytest.approx(0.02)


def test_rounding_of_the_level_is_no_correction():
    account = _run(snap(0, REST, REST), snap(20, REST, REST, 49.0))
    assert account.energy == 15
    account.follow(snap(40, REST, REST, 48.9))
    assert account.energy == pytest.approx(14.67)


def test_a_level_from_before_the_last_step_is_no_correction():
    old = snap(20, REST, REST, 40.0, age=30.0)
    account = _run(snap(0, REST, REST), old)
    assert account.energy == 15
    account.follow(snap(40, REST, REST, 40.0, age=10.0))
    assert account.energy == 12


def test_own_sun_while_the_meter_gives_to_the_grid():
    """All of it is sun, and both losses of putting in count."""
    account = _run(snap(0, _house(-900, 2000), REST), snap(36, REST, REST))
    assert account.houses[A].paid_in == pytest.approx(0.02 * 0.05)
    assert account.energy == pytest.approx(15 + 0.02 * 0.89 * 0.965, abs=1e-9)


# -- the measured round trip (only information) ---------------------------------------
SMALL = replace(SETTINGS, battery=replace(SETTINGS.battery, capacity_kwh=10.0))


class Real:
    """A battery of 10 kWh with losses of its own, seen through snapshots."""

    def __init__(self, into=0.88, out=0.9, level=20.0):
        self.into, self.out, self.level, self.tick = into, out, level, 0.0
        self.account = SharedAccount(SMALL)

    def go(self, hours, first, second=0.0, age=0.0, step=20):
        """Let both inverters go on (W, above zero is charging). None: silent."""
        for _ in range(round(hours * 3600 / step)):
            houses = (_house(500, first), _house(500, second))
            self.account.follow(snap(self.tick, *houses, self.level, age))
            self.tick += step
            for watt in (first or 0.0, second or 0.0):
                kwh = watt / 1000 * step / 3600
                stored = kwh * self.into if kwh > 0 else kwh / self.out
                self.level += stored * 10
        return self.account.round_trip.value

    def day(self, back=1.584):
        """3 kWh in by each house, and by default as much out as that gives."""
        self.go(1.5, 2000, 2000)
        return self.go(back, -1500, -1500)


@pytest.mark.parametrize(("into", "out"), [(0.88, 0.9), (0.7, 0.9), (0.97, 0.97)])
def test_the_measured_round_trip_is_that_of_the_battery(into, out):
    real = Real(into, out)
    given = 6 * into * out / 3
    assert real.day(given) is None  # 6 kWh in, less than one capacity
    for _ in range(3):
        value = real.day(given)
    # Only the change of the level, a small part, uses the losses of the settings.
    assert value == pytest.approx(into * out, abs=0.01)


def test_what_stayed_in_the_battery_is_no_loss():
    real = Real(0.89 * 0.965, 0.93)
    for _ in range(4):
        value = real.day(1.5)
    assert real.level > 30  # without the correction it would be 0.75
    assert value == pytest.approx(0.7987305, abs=0.003)


def test_a_large_change_of_the_level_gives_no_round_trip():
    real = Real(level=0.0)
    assert real.go(5.5, 1000, 1000) is None  # 11 kWh in, and all of it still there


@pytest.mark.parametrize("gap", ["inverter", "stood still"])
def test_a_gap_begins_the_round_trip_again(gap):
    real = Real()
    for _ in range(3):
        value = real.day()
    assert value is not None
    if gap == "inverter":
        real.go(0.01, 0.0, None)
    else:
        real.tick += 600
    assert real.go(0.1, 0.0) is None
    assert real.day() is None


def test_an_old_level_gives_no_round_trip():
    real = Real()
    for _ in range(4):
        real.go(1.5, 2000, 2000, age=100)
        assert real.go(1.584, -1500, -1500, age=100) is None


def test_what_came_before_the_first_fresh_level_does_not_count():
    real = Real()
    real.go(1.5, 2000, 2000, age=100)  # 6 kWh that no level belongs to
    assert real.day() is None
    assert real.day() == pytest.approx(0.792, abs=0.01)


def test_the_words_of_the_round_trip():
    bank = SETTINGS.battery
    assert round_trip_words(bank, 0.784) == (
        "Round trip: setting 80%, measured about 78% (information only)"
    )
    assert "not enough measured yet" in round_trip_words(bank, None)
    for odd in (1.0001, 1.3, 0.0, -0.2):
        told = round_trip_words(bank, odd)
        assert "not believable" in told and "about" not in told
