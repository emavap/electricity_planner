"""Defects found in the review of 6.9.0, each proven by a test that fails.

``strict=True``: the commit that repairs a defect must remove its marker.
Repairs change decisions, so they never go together with moving code.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from tools.offline_replay.reference import Run, Scenario, _expand, replay
from tools.offline_replay.reference_scenarios import (
    ORDINARY,
    _car,
    _override,
    _restart,
    _site,
)
from tools.offline_replay.closed_loop import LOCAL_TZ, SLOT


def defect(number: str, text: str):
    return pytest.mark.xfail(
        strict=True, raises=AssertionError, reason=f"{number}: {text}"
    )


def _run(scenario: Scenario) -> dict[str, list[Any]]:
    result, _run_ = replay(scenario, entity_every=10**9)
    assert result["final"]["errors"] == []
    return {key: _expand(runs) for key, runs in result["decisions"].items()}


def _flat(start: datetime, price: Any, **options: Any) -> Scenario:
    """A site without sun and with chosen raw prices."""
    site = _site(start, 2, 3)
    for t in site.prices:
        site.prices[t] = price(datetime.fromtimestamp(t, LOCAL_TZ))
    site.house = [400.0] * len(site.house)
    site.solar = [0.0] * len(site.solar)
    values = {"hours": 1.0, "soc": 60.0, **options}
    return Scenario("defect", "", site, start, **values)


MORNING = datetime(2026, 1, 14, 9, tzinfo=LOCAL_TZ)


def _above_average(local: datetime) -> float:
    """All-in 0.24 during the day: below the setting 0.25, above the average."""
    return 0.10 if 7 <= local.hour < 23 else 0.0


@defect("B1", "after a restart the car keeps the fallback price limit all session")
def test_restart_does_not_raise_the_price_limit_of_the_car():
    scenario = _flat(
        MORNING, _above_average, config=ORDINARY, car=_car(MORNING, 0, 600)
    )
    seen = _run(scenario)
    # The average limit counts from the third update on and is below the price.
    assert seen["average_threshold_active"][-1] is True
    assert seen["price.price_threshold"][-1] < seen["price.current_price"][-1]
    assert seen["car_grid_charging"][-1] is False


@defect("B2", "without the main battery's level, the small battery decides")
def test_small_battery_never_starts_a_charge_of_the_main_battery():
    scenario = _flat(
        MORNING,
        lambda local: 0.30,  # dear: only the emergency rule can start a charge
        config=ORDINARY,
        soc=90.0,
        states=lambda run, s: s.update(soc_huawei=3.0),
        outages=[(10, 60, ("soc_victron",))],
    )
    seen = _run(scenario)
    assert not any(seen["battery_grid_charging"][:10])
    assert seen["main_battery_missing"][-1] is True
    # The grid setpoint charges the main battery, which was 90% full.
    assert max(seen["grid_setpoint"]) == 0


@defect("B3", "a manual setpoint equal to the automatic one is ignored")
def test_manual_setpoint_of_zero_is_kept_when_the_battery_is_forced_on():
    scenario = _flat(
        MORNING,
        lambda local: 0.30,
        config=ORDINARY,
        events=[(10, _override("battery", True, 120, grid_setpoint=0))],
    )
    seen = _run(scenario)
    assert seen["overrides"][-1] == ["battery_grid_charging", "grid_setpoint"]
    assert set(seen["grid_setpoint"][12:]) == {0}


@defect("B4", "a price list without the present slot hides a valid price sensor")
def test_price_sensor_counts_when_todays_list_is_missing():
    scenario = _flat(
        datetime(2026, 1, 14, 14, tzinfo=LOCAL_TZ),
        lambda local: 0.0,
        config=ORDINARY,
        soc=3.0,  # emergency: must charge at any price
    )
    today = scenario.start.date()
    original = Run.start_planner

    async def without_today(self: Run) -> None:
        # Only the answer of the service lacks today; the sensors work.
        self.prices.days = {d: v for d, v in self.prices.days.items() if d != today}
        await original(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Run, "start_planner", without_today)
        # The sensors keep the price of the day, see ``states``.
        seen = _run(
            replace(
                scenario,
                states=lambda run, s: s.update(highest_price=0.0, lowest_price=0.0),
            )
        )
    assert seen["price.current_price"][-1] is not None
    assert seen["battery_grid_charging"][-1] is True


@defect("B5", "a restart ends a running car charge near the end of the cheap hours")
def test_restart_continues_a_running_car_charge():
    def price(local: datetime) -> float:
        return 0.0 if 2 <= local.hour < 6 else 0.2

    start = datetime(2026, 1, 14, 3, tzinfo=LOCAL_TZ)
    options = {"config": ORDINARY, "hours": 2.5, "car": _car(start, 0, 600)}
    calm = _run(_flat(start, price, **options))
    restarted = _run(_flat(start, price, events=[(90, _restart)], **options))
    assert calm["car_grid_charging"][80] and calm["car_grid_charging"][-1]
    # 04:30: the price stays low for 90 more minutes, less than the two hours
    # that only a new session needs.
    assert restarted["car_grid_charging"][-1] is True


@defect("B6", "after midnight yesterday's sun forecast still counts as today's")
def test_ordinary_rules_ignore_yesterdays_forecast_after_midnight():
    start = datetime(2026, 1, 14, 22, tzinfo=LOCAL_TZ)

    def forecast(run: Run, states: dict[str, Any]) -> None:
        # Yesterday 2 kWh, today 30 kWh; the sensors roll over at 00:20.
        rolled = run.minute >= 140
        states.update(
            forecast_today=30.0 if rolled else 2.0,
            forecast_tomorrow=1.0 if rolled else 30.0,
        )

    seen = _run(_flat(start, lambda _l: 0.1, config=ORDINARY, hours=3, states=forecast))
    assert seen["sunny_day_active"][60] is True
    assert seen["sunny_day_active"][-1] is True
    assert all(seen["sunny_day_active"])


def test_the_probes_themselves_are_sound():
    """Without the fault the same probes behave."""
    seen = _run(
        _flat(
            MORNING,
            lambda local: 0.30,
            config=ORDINARY,
            soc=90.0,
            states=lambda run, s: s.update(soc_huawei=3.0),
        )
    )
    assert max(seen["grid_setpoint"]) == 0
    assert SLOT == 900 and timedelta(seconds=SLOT) == timedelta(minutes=15)
