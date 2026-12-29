"""Release 6.9.1: the small battery alone, and the price limit of the car."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.electricity_planner.decision_engine import ChargingDecisionEngine

MAIN, SMALL = "sensor.main_soc", "sensor.small_soc"
CONFIG = {
    "battery_soc_entities": [MAIN, SMALL],
    "battery_capacities": {MAIN: 30.0, SMALL: 10.0},
    "emergency_soc_threshold": 5.0,
    "price_threshold": 0.25,
}


async def _battery(levels, *, missing, price=0.40, config=None, **extra):
    engine = ChargingDecisionEngine(MagicMock(), {**CONFIG, **(config or {})})
    return await engine.evaluate_charging_decision(
        {
            "current_price": price,
            "highest_price": 0.50,
            "lowest_price": 0.01,
            "next_price": price,
            "battery_soc": [
                {"entity_id": entity, "soc": level} for entity, level in levels.items()
            ],
            "main_battery_missing": missing,
            "house_consumption": 900,
            "solar_production": 0,
            "solar_surplus": 0,
            "car_charging_power": 0,
            **extra,
        }
    )


@pytest.mark.parametrize("small", [0.0, 3.0, 5.0, 6.0, 20.0])
@pytest.mark.parametrize("price", [0.02, 0.40])
async def test_small_battery_alone_never_starts_grid_charging(small, price):
    result = await _battery({SMALL: small}, missing=True, price=price)
    assert result["battery_grid_charging"] is False
    assert result["grid_setpoint"] == 0
    assert "Main battery level unavailable" in result["battery_grid_charging_reason"]


async def test_emergency_with_both_readings_stays():
    result = await _battery({MAIN: 5.0, SMALL: 5.0}, missing=False)
    assert result["battery_grid_charging"] is True
    assert "Emergency charge" in result["battery_grid_charging_reason"]


async def test_lost_small_battery_keeps_the_emergency_charge():
    result = await _battery({MAIN: 4.0}, missing=False)
    assert result["battery_grid_charging"] is True


async def test_buying_in_paid_hours_needs_no_battery_level():
    result = await _battery(
        {SMALL: 5.0},
        missing=True,
        negative_buy_mode_enabled=True,
        negative_buy_mode_active=True,
        negative_buy_import_power=4000,
    )
    assert result["battery_grid_charging"] is True
    assert result["grid_setpoint"] > 0


async def test_without_capacities_there_is_no_main_battery():
    result = await _battery(
        {SMALL: 5.0}, missing=True, config={"battery_capacities": {}}
    )
    assert result["battery_grid_charging"] is True
