"""Try one own situation: copy this file, change the values, run it.

python3 -m tools.offline_replay.own_situation
"""

from __future__ import annotations

import logging
from typing import Any

from .reference import Run, Scenario, _expand, replay
from .reference_scenarios import _car, _day, _ready, _site

START = _day(2026, 6, 14, 9)  # local time


def seen(run: Run, states: dict[str, Any]) -> None:
    """Set what the sensors show; leave a line out to use the simulated value."""
    states["soc_victron"] = 50.0
    states["soc_huawei"] = 5.0 if run.minute < 30 else None  # None: unavailable
    states["house"] = 600.0
    states["solar"] = 3000.0
    # Meter, negative = import. Also: car, monthly_peak, forecast_today,
    # forecast_tomorrow, current_price.
    states["grid"] = 0.0


def build() -> Scenario:
    # Price shapes: winter, sunny, negative, flat. Raw EUR/kWh, before taxes.
    site = _site(START, 1, 1, "flat")
    for t in site.prices:
        site.prices[t] = 0.10
    return Scenario(
        "own",
        "",
        site,
        START,
        hours=1.5,
        step=60,
        config={"smart_charge_enabled": True},  # any planner setting
        states=seen,
        car=_car(START, 20, 600, 45.0),  # plugged in from minute 20 to 600, at 45%
        events=[(25, _ready("18:00"))],  # also: _override(...), _restart, _sell
    )


KEYS = (
    "battery_grid_charging",
    "battery_reserve_hold",
    "car_grid_charging",
    "charger_limit",
    "grid_setpoint",
    "feedin_solar",
    "inverter_derating_target",
    "battery.average_soc",
)


def show(scenario: Scenario) -> None:
    """Print every moment at which a decision changes, with the reasons."""
    result, _ = replay(scenario, entity_every=10**9)
    rows = {key: _expand(result["decisions"][key]) for key in KEYS}
    why = result["texts"]
    reasons = {
        key: _expand(why[key])
        for key in ("battery_grid_charging_reason", "car_grid_charging_reason")
    }
    before = None
    for i in range(result["steps"]):
        now = {key: rows[key][i] for key in KEYS}
        if now != before:
            print(f"minute {i * scenario.step / 60:g}: {now}")
            for text in reasons.values():
                print("   ", text[i])
        before = now
    print("errors:", result["final"]["errors"])


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    show(build())
