"""The setpoint of the reserve hold: few changes, and the battery stays where it is.

The Victron stores every setpoint in its flash. The house load is invented: 16 hours,
one value per 30 seconds, with a heat pump, a fridge, cooking and small noise.
"""

from __future__ import annotations

import random
from datetime import timedelta

import pytest

from custom_components.electricity_planner import grid_setpoint
from tools.offline_replay.reference import Scenario, replay
from tools.offline_replay.reference_scenarios import ORDINARY, _day, _site


def _invented_load():
    rnd = random.Random(7)
    load, noise = [], 0.0
    for step in range(16 * 120):
        minute = step / 2
        noise = 0.9 * noise + rnd.gauss(0, 22)
        watts = 280 + noise
        watts += 90 if minute % 47 < 16 else 0  # fridge
        watts += 1100 + 60 * (minute % 5) if minute % 75 < 28 else 0  # heat pump
        if 330 <= minute < 370 or 700 <= minute < 760:  # a hob switches on and off
            watts += 1900 if step % 5 < 2 else 250
        if rnd.random() < 0.02:  # kettle, microwave
            watts += 1500
        load.append(max(80.0, round(watts, -1)))
    return load


LOAD = _invented_load()
START = _day(2026, 1, 14, 6)


@pytest.fixture
def follow(monkeypatch):
    """Return the setpoints for a list of loads, one every 30 seconds."""
    clock = [START]
    monkeypatch.setattr(grid_setpoint.dt_util, "utcnow", lambda: clock[0])
    calculator = grid_setpoint.GridSetpointCalculator(None, lambda _ctx: 0)

    def run(loads):
        result = []
        for load in loads:
            result.append(calculator._steady_hold(load))
            clock[0] += timedelta(seconds=30)
        return result

    return run


def _changes(values):
    return sum(a != b for a, b in zip(values, values[1:]))


def _drift(values, loads):
    """Return the lowest and highest energy (kWh) the battery gained."""
    total, seen = 0.0, [0.0]
    for value, load in zip(values, loads):
        total += (value - load) * 30 / 3.6e6
        seen.append(total)
    return min(seen), max(seen)


def test_a_whole_day_changes_seldom_and_does_not_move_the_battery(follow):
    assert len(LOAD) == 1920
    old = [round(load / 50) * 50 for load in LOAD]
    assert _changes(old) > 1000
    values = follow(LOAD)
    assert _changes(values) < 400
    low, high = _drift(values, LOAD)
    assert -0.3 < low and high < 0.3


def test_a_steady_small_difference_does_not_empty_the_battery(follow):
    loads = [200.0] * 10 + [390.0] * 1500
    values = follow(loads)
    assert values[-1] == 400
    assert _drift(values, loads)[0] > -0.1


def test_a_jump_counts_at_once_and_a_medium_change_after_two_minutes(follow):
    values = follow([400.0] * 6 + [900.0] * 6 + [3000.0] * 3)
    assert values == [400] * 6 + [900] * 6 + [3000] * 3
    assert follow([3500.0] * 5) == [3000, 3500, 3500, 3500, 3500]


def test_nothing_is_bought_when_the_sun_covers_the_house(follow):
    values = follow([150.0] * 2 + [0.0] * 6)
    assert values == [150] * 4 + [0] * 4


@pytest.mark.parametrize("never", [False, True], ids=["reserve", "never charge"])
@pytest.mark.parametrize("config", [{}, ORDINARY], ids=["smart", "rules"])
def test_whole_planner_on_a_whole_day(never, config):
    """Also in cheap hours, where the first calculation of an update would charge."""

    async def switch_on(run):
        await run.coordinator.async_set_manual_override("battery", False, None, "x")

    def states(run, values):
        step = int(run.minute * 2)
        values.update(house=LOAD[step], solar=0.0, soc_victron=19.0, soc_huawei=10.0)

    site = _site(START, 2, 3)
    for moment in site.prices:
        # Cheap now with "never charge"; otherwise it was only cheap last night.
        cheap = moment < START.timestamp() + (8 * 3600 if never else 0)
        site.prices[moment] = 0.03 if cheap else 0.9
    scenario = Scenario(
        "w",
        "",
        site,
        START,
        8,
        config=config,
        step=30,
        soc=19,
        states=states,
        events=[(0, switch_on)] if never else [],
    )
    result, _ = replay(scenario, entity_every=10**9)
    decisions = {
        key: [value for count, value in runs for _ in range(count)]
        for key, runs in result["decisions"].items()
    }
    assert result["final"]["errors"] == []
    held = decisions["battery_reserve_hold"]
    assert sum(map(bool, held)) > (950 if never else 800)
    assert max(decisions["grid_setpoint"]) <= 3600
    assert 20 < _changes(decisions["grid_setpoint"]) < 250
