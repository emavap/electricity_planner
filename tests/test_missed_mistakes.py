"""Decisions and safeguards that the reference replay does not reach.

Each test catches a mistake that was planted in the code and went unnoticed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from custom_components.electricity_planner.decision_engine import ChargingDecisionEngine
from custom_components.electricity_planner.energy_ledger import EnergyOrigin
from custom_components.electricity_planner.strategies import (
    _bridge_energy_check,
    evaluate_forecast_deferral,
)
from tools.offline_replay import reference
from tools.offline_replay.reference import MemoryStore, Run, Scenario
from tools.offline_replay.reference_scenarios import CONFIG, ORDINARY, _day, _site
from tools.offline_replay.runtime import ENT, isolated_runtime

START = _day(2026, 1, 14, 9)
NOW = datetime(2026, 1, 14, 8, tzinfo=timezone.utc)


def _with_planner(probe: Callable[[Run], Any], stored: dict | None = None) -> Any:
    """Start the integration on simulated time and look inside it."""
    run = Run(Scenario("probe", "", _site(START, 1, 1), START, 1, config=ORDINARY))

    async def go() -> Any:
        if stored is not None:
            key = "electricity_planner.reference.energy_ledger"
            await MemoryStore(None, 1, key).async_save(stored)
        await run.start_planner()
        result = probe(run)
        return await result if hasattr(result, "__await__") else result

    with isolated_runtime(run.clock), reference._boundaries(run):
        return asyncio.run(go())


def _levels(victron: float, luna: float, capacity: float = 30.0) -> dict[str, Any]:
    return {
        "battery_details": [
            {"entity_id": ENT.soc_victron, "soc": victron, "capacity": capacity},
            {"entity_id": ENT.soc_huawei, "soc": luna, "capacity": 10.0},
        ]
    }


def _lots(coordinator: Any) -> dict[str, float]:
    found = coordinator.ledger_keeper.energy_ledger.summary()["energy_by_origin"]
    return {str(k): v for k, v in found.items() if v}


def test_another_battery_size_makes_all_stored_energy_unknown():
    def probe(run: Run) -> Any:
        planner = run.coordinator
        planner.ledger_keeper._reconcile_energy_ledger(_levels(50, 50))
        planner.ledger_keeper.energy_ledger.add(EnergyOrigin.SOLAR, 1.0)
        planner.ledger_keeper._reconcile_energy_ledger(_levels(50, 50, capacity=20.0))
        return planner.ledger_keeper.energy_ledger_status, _lots(planner)

    status, lots = _with_planner(probe)
    assert status == "inventory_changed"
    assert lots == {"unknown": 15.0}


@pytest.mark.parametrize(("planned", "applied"), [(True, False), (False, True)])
def test_no_origin_when_plan_and_command_disagree(planned, applied):
    def probe(run: Run) -> Any:
        run.coordinator.ledger_keeper._record_ledger_charge_intent(
            {"price_analysis": {"raw_current_price": 0.1}},
            {"battery_grid_charging": applied},
            planned,
            set(),
        )
        return run.coordinator.ledger_keeper._ledger_charge_intent

    assert _with_planner(probe) is None


def test_a_damaged_ledger_file_starts_without_trusted_energy():
    stored = {
        "ledger": "damaged",
        "observed_energy_kwh": 19.0,
        "observed_at": NOW.isoformat(),
        "inventory": [[ENT.soc_huawei, 10.0], [ENT.soc_victron, 30.0]],
    }
    planner = _with_planner(lambda run: run.coordinator, stored)
    assert planner.ledger_keeper.energy_ledger_status == "invalid_storage"
    assert planner.ledger_keeper.energy_ledger_initialized is False


@pytest.mark.parametrize("level", [-1, 101, None])
def test_an_impossible_level_of_the_main_battery_gives_no_plan(level):
    battery = _with_planner(
        lambda run: run.coordinator._smart_charging_planner._battery(_levels(level, 50))
    )
    assert battery is None


def test_no_help_for_the_car_without_the_main_battery():
    def probe(run: Run) -> bool:
        run.coordinator.car_ready.use_battery = True
        run.hass.states.set(ENT.soc_victron, 80)
        return run.coordinator.car_ready._battery_can_help(_levels(None, 50), NOW)

    assert _with_planner(probe) is False


def test_the_cars_own_limit_counts_when_its_level_is_unknown():
    needed = _with_planner(lambda run: run.coordinator.car_ready._needed(None, 70.0))
    assert needed == pytest.approx((70 - 20) * CONFIG["car_ready_kwh_per_percent"])


def test_the_last_price_without_an_end_lasts_as_long_as_the_others():
    first = NOW - timedelta(hours=2)
    rows = [
        {"start": (first + timedelta(hours=i)).isoformat(), "price": 100.0 + i}
        for i in range(3)
    ]

    def current(minutes: int) -> Any:
        return _with_planner(
            lambda run: run.coordinator.price_lists.summary(
                {"BE": rows}, None, [], 0.0, NOW + timedelta(minutes=minutes)
            )
        )["raw_current_price"]

    assert current(30) == pytest.approx(0.102)
    assert current(61) is None


# -- waiting for a cheaper window --------------------------------------------
def _waiting(slot_price: float) -> str | None:
    later = NOW + timedelta(hours=1)
    context = {
        "now": NOW,
        "price_analysis": {"very_low_price": False},
        "battery_analysis": {"average_soc": 60.0, "min_soc": 60.0},
        "power_analysis": {"house_consumption": 300.0},
        "battery_soc_readings": [{"entity_id": "a", "soc": 60.0}],
        "battery_capacities": {"a": 10.0},
        "battery_forecast_prices": [(later, later + timedelta(hours=2), slot_price)],
    }
    return evaluate_forecast_deferral(
        context, current_price=0.05, effective_threshold=0.2, emergency_threshold=5.0
    )


def test_waiting_needs_a_whole_cent_of_difference():
    # 15% of 0.05 is less than a cent; the cent decides.
    assert _waiting(0.042) is None
    assert _waiting(0.039) is not None


@pytest.mark.parametrize(
    "missing", ["battery_soc_readings", "battery_capacities", "power_analysis"]
)
def test_waiting_needs_every_battery_value(missing):
    context: dict[str, Any] = {
        "battery_soc_readings": [{"entity_id": "a", "soc": 60.0}],
        "battery_capacities": {"a": 10.0},
        "power_analysis": {"house_consumption": 300.0},
    }
    assert _bridge_energy_check(context, 1.0, 5.0) is not None
    context[missing] = None if missing != "battery_soc_readings" else []
    assert _bridge_energy_check(context, 1.0, 5.0) is None


# -- manual setpoint, limits and derating ------------------------------------
@pytest.fixture
def engine() -> ChargingDecisionEngine:
    return ChargingDecisionEngine(None, dict(CONFIG))


@pytest.mark.parametrize(
    ("battery", "car", "limit", "expected"),
    [
        (True, False, 2000, (3000, 0)),
        (False, True, 2000, (0, 3000)),
        (True, True, 2000, (1000, 2000)),
        (True, True, 5000, (0, 3000)),
    ],
)
def test_a_manual_setpoint_is_split_over_battery_and_car(
    engine, battery, car, limit, expected
):
    parts = engine._normalize_grid_components(
        {
            "grid_setpoint": 3000,
            "battery_grid_charging": battery,
            "car_grid_charging": car,
            "charger_limit": limit,
        }
    )
    assert (parts["battery"], parts["car"]) == expected


def test_a_setting_below_its_minimum_becomes_the_default():
    from custom_components.electricity_planner.const import (
        DEFAULT_MIN_CAR_CHARGING_DURATION,
    )

    wrong = ChargingDecisionEngine(None, {**CONFIG, "min_car_charging_duration": -3})
    assert wrong._settings.min_car_charging_duration == (
        DEFAULT_MIN_CAR_CHARGING_DURATION
    )


@pytest.mark.parametrize(
    ("previous", "expected"), [(None, 3100), (2000, 3100), (3500, 3500)]
)
def test_a_limited_inverter_opens_at_once_when_the_site_imports(
    engine, previous, expected
):
    result = engine._calculate_inverter_derating_target(
        {
            "feedin_solar": False,
            "solar_production": 2000.0,
            "house_consumption": 1500.0,
            "grid_power": -1000.0,  # import
            "previous_inverter_derating_target": previous,
            "inverter_derating_grid_power_history": [{"grid_power": -1000.0}],
            "inverter_derating_evaluated_at": NOW,
            "battery_analysis": {"average_soc": 99.0},
        }
    )
    assert result["inverter_derating_target"] == expected
