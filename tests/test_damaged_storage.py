"""A damaged stored value is ignored with a log line; the planner always starts.

The cases of the stability review of 6.10.0: hand-edited or damaged files.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta

import pytest

from tools.offline_replay import reference as R
from tools.offline_replay.reference_scenarios import CONFIG, _day, _site
from tools.offline_replay.runtime import ENT, isolated_runtime

START = _day(2026, 1, 14, 9)
KEY = "electricity_planner.reference."
READINGS = {
    "soc_victron": 50.0,
    "soc_huawei": 20.0,
    "solar": 300.0,
    "house": 500.0,
    "car": 3000.0,
    "grid": -500.0,
    "monthly_peak": 3000.0,
    "forecast_today": 5.0,
    "forecast_tomorrow": 6.0,
    "current_price": 0.1,
    "highest_price": 0.2,
    "lowest_price": 0.05,
    "next_price": 0.1,
}


def _iso(hours):
    return (START + timedelta(hours=hours)).isoformat()


GOOD = {"target_soc": 90, "reason": "x", "set_at": _iso(-1), "expires_at": _iso(5)}
CAR = {"reason": "x", "set_at": _iso(-1), "expires_at": None}
NEVER = {"value": False, "reason": "never"}


def _force(**force):
    overrides = {"battery_grid_charging": NEVER}
    return {"manual_overrides": {"overrides": overrides, "force": force}}


def _overrides(overrides):
    return {"manual_overrides": {"overrides": overrides}}


def _state(**fields):
    return {
        "battery_charging_state": {
            "previous_battery_grid_charging": False,
            "battery_grid_charging_changed_at": None,
            **fields,
        }
    }


def _peak(**fields):
    return _state(
        month_peak={"applied": 3000, "seen": 4000, "month": "2026-01", **fields}
    )


def _without(key):
    return {name: value for name, value in GOOD.items() if name != key}


_NAIVE = (START - timedelta(minutes=5)).replace(tzinfo=None).isoformat()
_LAST = {"at": _iso(-1), "result": "reached", "target_soc": "x"}

# name: (stored files, is something damaged)
CASES = {
    "good force": (_force(battery=GOOD, car=CAR), False),
    "force: no end": (_force(battery={**GOOD, "expires_at": None}), True),
    "force: bad end": (_force(battery={**GOOD, "expires_at": "x"}), True),
    "force: no percentage": (_force(battery=_without("target_soc")), True),
    "force: percentage null": (_force(battery={**GOOD, "target_soc": None}), True),
    "force: percentage text": (_force(battery={**GOOD, "target_soc": "abc"}), True),
    "force: no start": (_force(car={"reason": "x"}), False),
    "force: choice text": (_force(choice="abc"), True),
    "force: choice list": (_force(choice=[]), True),
    "force: last list": (_force(last=[1]), True),
    "force: last text": (_force(last={"battery": "x"}), True),
    "force: last incomplete": (_force(last={"battery": {"at": _iso(-1)}}), True),
    "force: last odd soc": (_force(last={"battery": _LAST}), True),
    "force: list": ({"manual_overrides": {"overrides": {}, "force": [1]}}, False),
    "old true, no end": (
        _overrides({"battery_grid_charging": {"value": True, "set_at": _iso(-9)}}),
        False,
    ),
    "old car true": (_overrides({"car_grid_charging": {"value": True}}), False),
    "old false": (_overrides({"battery_grid_charging": {"value": False}}), False),
    "numbers text": (_overrides({"grid_setpoint": {"value": "abc"}}), True),
    "numbers null reason": (
        _overrides({"charger_limit": {"value": 1500, "reason": None}}),
        False,
    ),
    "overrides list": (_overrides([1]), False),
    "peak bad": (_peak(applied="x"), True),
    "peak bool": (_peak(applied=True, rose_at="x"), False),
    "peak naive": (_peak(rose_at="2026-01-13T09:00:00"), False),
    "peak future": (_peak(month="2027-01", rose_at=_iso(99)), False),
    "peak nan": (_peak(applied=float("nan")), True),
    "car charge naive": (
        _state(car_charge={"limit": 0.3, "charging_at": _NAIVE}),
        False,
    ),
    "car charge text": (
        _state(car_charge={"limit": "x", "charging_at": _iso(0)}),
        True,
    ),
    "car charge list": (_state(car_charge=[1]), False),
    "state list": ({"battery_charging_state": [1]}, False),
    "file of 6.9.1": (
        {
            **_overrides({"battery_grid_charging": NEVER}),
            **_state(battery_grid_charging_locked_threshold=0.22),
            "car_permissive_mode": {"enabled": False, "reason": "x"},
            "runtime_modes": {"modes": {}},
        },
        False,
    ),
}


def _start(files):
    """Start with these files; every update and every entity must work."""
    run = R.Run(R.Scenario("d", "", _site(START, 1, 1), START, 1, config=CONFIG))

    async def main():
        for name, content in files.items():
            R.MemoryStore.files[KEY + name] = json.dumps(content)
        await run.start_planner()
        for index in range(3):
            run.clock.set(START + timedelta(seconds=30 * index + 1))
            for name, value in READINGS.items():
                run.hass.states.set(getattr(ENT, name), value)
            data = await run.coordinator._async_update_data()
            run.coordinator.data = data
            for entity in run.entities:
                for name in ("available", "native_value", "is_on"):
                    getattr(entity, name, None)
                _ = entity.extra_state_attributes
            await asyncio.sleep(0)
        saved = R.MemoryStore.files.get(KEY + "manual_overrides")
        return data, json.loads(saved) if saved else None

    with isolated_runtime(run.clock), R._boundaries(run):
        return asyncio.run(main())


def test_all_cases_of_the_review_are_here():
    assert len(CASES) == 30


@pytest.mark.parametrize("name", CASES)
def test_the_planner_starts_with_a_damaged_file(name, caplog):
    files, damaged = CASES[name]
    with caplog.at_level(logging.WARNING, "custom_components.electricity_planner"):
        data, saved = _start(files)
    lines = [r for r in caplog.records if "damaged" in r.getMessage()]
    assert len(lines) == int(damaged), [r.getMessage() for r in lines]
    assert data["grid_setpoint"] is not None
    if "force" in files.get("manual_overrides", {}) and name != "force: list":
        # "Never charge" survives, whatever happens to the force.
        assert saved["overrides"]["battery_grid_charging"]["value"] is False
        running = data["force_charge"]
        assert running["battery_active"] is (name == "good force")
        if name != "good force":
            assert data["battery_grid_charging"] is False


def test_a_force_beside_a_damaged_value_goes_on(caplog):
    data, saved = _start(_force(battery=GOOD, choice="abc", last=[1]))
    assert data["force_charge"]["battery_target"] == 90
    # Written back clean, so the log line comes once.
    assert set(saved["force"]) == {"battery"}


def test_an_unexpected_error_drops_the_force_only(monkeypatch):
    from custom_components.electricity_planner.manual_overrides import (
        ManualOverrideManager,
    )

    def fail(_self, _stored, loaded):
        loaded["battery_grid_charging"] = {"value": True}
        raise ValueError("unexpected")

    monkeypatch.setattr(ManualOverrideManager, "_load_force", fail)
    data, _ = _start(_force(battery=GOOD))
    assert data["force_charge"]["state"] == "off"
    assert data["battery_grid_charging"] is False
