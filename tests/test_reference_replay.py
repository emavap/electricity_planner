"""Every decision equals the frozen reference (see docs/reference-replay.md).

A failure while moving code means that the move changed something. Never record
again to make it pass; only a separate commit that means to change a decision may.
"""

from __future__ import annotations

import copy

import pytest

from tools.offline_replay import reference
from tools.offline_replay.reference_scenarios import SCENARIOS


@pytest.mark.timeout(300)
@pytest.mark.parametrize("name", list(SCENARIOS))
def test_every_decision_equals_the_reference(name):
    result, _ = reference.replay(SCENARIOS[name]())
    lines = reference.differences(reference.load_reference(name), result)
    assert not lines, "\n" + "\n".join(lines[:40])


def test_every_reference_has_a_scenario():
    files = {p.name[: -len(".json.gz")] for p in reference.REFERENCE_DIR.glob("*.gz")}
    assert files == set(SCENARIOS)


def test_one_changed_value_is_noticed():
    old = reference.load_reference("no_prices_at_all")
    assert reference.differences(old, copy.deepcopy(old)) == []
    new = copy.deepcopy(old)
    new["decisions"]["grid_setpoint"][-1][1] += 1
    new["decisions"]["feedin_solar"][0][1] = 0  # equal to False, yet not the same
    lines = reference.differences(old, new)
    assert [line.split(":")[0] for line in lines] == [
        "decisions.feedin_solar",
        "decisions.grid_setpoint",
    ]


def test_the_references_contain_every_kind_of_decision():
    """A series that never does something proves nothing about it."""
    seen: dict[str, set[str]] = {}
    for name in SCENARIOS:
        stored = reference.load_reference(name)
        for key, runs in stored["decisions"].items():
            seen.setdefault(key, set()).update(str(value) for _, value in runs)
    for flag in (
        "battery_grid_charging",
        "battery_reserve_hold",
        "car_grid_charging",
        "car_solar_only",
        "car_peak_limited",
        "feedin_solar",
        "sunny_day_active",
        "main_battery_missing",
        "arbitrage_mode_active",
        "negative_buy_mode_active",
        "smart.available",
        "smart.charge",
        "car.charge",
        "inverter_derating_alarm",
    ):
        assert {"True", "False"} <= seen[flag], flag
    states = seen["car.state"]
    assert {"off", "waiting", "charging", "late", "done", "blocked"} <= states
    setpoints = {int(v) for v in seen["grid_setpoint"] if v != "None"}
    assert min(setpoints) < 0 < max(setpoints)
