"""Tests of the pure cost optimizer."""

import time
from dataclasses import replace

import pytest

from custom_components.electricity_planner.smart_charge_optimizer import (
    SmartChargeParams,
    SmartChargeSlot,
    optimize,
    simulate_slot,
)

PARAMS = SmartChargeParams(30, 20, 100, 0.82, 0.02, 4.5, 4.256, 0.27)


def _slots(*runs, load=0.8, solar=0.0, hours=0.25):
    return [
        SmartChargeSlot(hours, price, 0.02, load, solar)
        for price, count in runs
        for _ in range(count)
    ]


def _with(slots, start, stop, **changes):
    return [
        replace(slot, **changes) if start <= index < stop else slot
        for index, slot in enumerate(slots)
    ]


def test_very_cheap_day_fills_the_battery():
    result = optimize(9, _slots((0.14, 40)), PARAMS)
    assert result.charge
    assert result.gain_per_kwh > -0.002
    assert result.target_soc > 90


def test_ordinary_price_does_not_charge_a_battery_above_reserve():
    assert not optimize(15, _slots((0.30, 96)), PARAMS).charge


def test_known_price_peak_justifies_an_ordinary_price():
    slots = _slots((0.30, 8), (0.65, 24))
    assert optimize(7, slots, PARAMS).charge


def test_small_price_difference_does_not_cover_the_losses():
    slots = _slots((0.30, 8), (0.34, 24))
    assert not optimize(9, slots, PARAMS).charge


def test_waits_for_the_cheaper_hours():
    result = optimize(20, _slots((0.20, 8), (0.12, 60)), PARAMS)
    assert not result.charge
    assert result.charge_slots[0] >= 8


def test_expected_sun_reduces_the_target():
    slots = _slots((0.17, 24), (0.30, 60))
    dark = optimize(9, slots, PARAMS)
    sunny = optimize(9, _with(slots, 30, 60, solar_kw=4.0), PARAMS)
    assert dark.target_soc > sunny.target_soc + 10


def test_solar_surplus_now_is_never_mixed_with_grid_charging():
    slots = _with(_slots((0.05, 40)), 0, 1, solar_kw=2.0)
    assert not optimize(9, slots, PARAMS).charge


def test_car_that_uses_the_whole_limit_blocks_charging():
    slots = _with(_slots((0.14, 40)), 0, 1, car_kw=4.0)
    assert not optimize(9, slots, PARAMS).charge


def test_maximum_level_is_respected():
    params = replace(PARAMS, max_soc=60)
    assert optimize(9, _slots((0.14, 40)), params).target_soc <= 60.01
    assert not optimize(18.5, _slots((0.14, 40)), params).charge


def test_reserve_is_refilled_at_an_ordinary_price_but_not_in_a_peak():
    assert optimize(3, _slots((0.28, 96), load=0.3), PARAMS).charge
    assert not optimize(3, _slots((0.60, 8), (0.28, 88)), PARAMS).charge


def test_house_load_comes_out_of_the_charging_power_on_a_large_connection():
    """The setpoint is total import, capped by the battery power."""
    params = replace(PARAMS, grid_limit_kw=7.2)
    slot = SmartChargeSlot(1.0, 0.1, 0.02, 3.0, 0.0)
    assert simulate_slot(10, True, slot, params)[1] == pytest.approx(1.5)


def test_an_emptier_battery_never_refuses_what_a_fuller_one_accepts():
    for hours in (6, 8, 11):
        slots = _slots((0.16, 4), (0.19, hours * 4 - 4))
        charges = [
            optimize(30 * soc / 100, slots, PARAMS).charge for soc in (6, 10, 15)
        ]
        assert charges == sorted(charges, reverse=True)


def test_house_never_uses_the_reserve():
    slot = SmartChargeSlot(1.0, 0.6, 0.02, 3.0, 0.0)
    assert simulate_slot(6.0, False, slot, PARAMS)[0] == 6.0


def test_negative_price_charges():
    assert optimize(20, _slots((-0.05, 8), (0.25, 60)), PARAMS).charge


@pytest.mark.parametrize("charge", [True, False])
@pytest.mark.parametrize("energy", [0.0, 1.5, 15.0, 29.9, 30.0])
@pytest.mark.parametrize("solar", [0.0, 0.9, 6.0])
def test_slot_keeps_energy_and_power_within_limits(charge, energy, solar):
    slot = SmartChargeSlot(0.25, 0.2, 0.02, 0.8, solar, 1.0)
    level, bought, _ = simulate_slot(energy, charge, slot, PARAMS)
    assert min(energy, 6.0) - 1e-9 <= level <= 30 + 1e-9
    assert 0 <= bought <= 4.5 * 0.25
    if bought:
        assert bought / 0.25 + max(0.0, 0.8 - solar) + 1.0 <= 4.256 + 1e-9


def test_plan_is_as_good_as_trying_every_combination():
    """Brute force over all on/off choices must not beat the optimizer's choice."""
    slots = _slots((0.22, 1), (0.15, 2), (0.45, 2), (0.20, 1), (0.50, 2), hours=1.0)
    params = replace(PARAMS, reserve_soc=5)
    one_way = params.efficiency**0.5

    def best(energy, index):
        if index == len(slots):
            return -max(0.0, energy - 1.5) * one_way * params.future_price
        costs = []
        for charge in (False, True):
            level, _, cost = simulate_slot(energy, charge, slots[index], params)
            costs.append(cost + best(level, index + 1))
        return min(costs)

    for energy in (1.5, 6.0, 12.0, 20.0, 28.0):
        result = optimize(energy, slots, params)
        level, _, cost = simulate_slot(energy, result.charge, slots[0], params)
        assert cost + best(level, 1) <= best(energy, 0) + 0.02


def test_two_days_of_quarter_hours_stay_fast():
    started = time.perf_counter()
    optimize(9, _slots((0.2, 100), (0.3, 92)), PARAMS)
    assert time.perf_counter() - started < 1.5


def test_no_slots_is_an_error():
    with pytest.raises(ValueError):
        optimize(9, [], PARAMS)
