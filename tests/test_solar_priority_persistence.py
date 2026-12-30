"""Deterministic solar takeover regressions (no sleeps or wall-clock dependence)."""

from types import SimpleNamespace

import pytest

from custom_components.electricity_planner import strategies
from custom_components.electricity_planner.strategies import (
    SolarPriorityStrategy,
    StrategyManager,
)


@pytest.fixture
def clock(monkeypatch):
    value = [0.0]
    monkeypatch.setattr(strategies.time, "monotonic", lambda: value[0])
    return value


def context(watts=0, soc=35):
    return {
        "price_analysis": {"current_price": 0.16, "price_threshold": 0.15},
        "battery_analysis": {"average_soc": soc, "max_soc_threshold": 90},
        "power_allocation": {"solar_for_batteries": watts, "remaining_solar": 0},
        "config": {"significant_solar_threshold": 1500},
    }


@pytest.mark.parametrize("watts", [0, 1, 45, 142, 294, 557])
def test_weak_solar_never_vetoes_buffer(clock, watts):
    manager = StrategyManager()
    for t in range(0, 301, 10):
        clock[0] = t
        charge, reason = manager.evaluate(context(watts))
        assert charge, reason
        assert "buffer" in reason.lower()


def test_threshold_cloud_sequence(clock):
    manager = StrategyManager()
    # Interrupted entry restarts its full timer; 1200W release boundary is inclusive.
    sequence = [
        (0, 1500, True),
        (30, 1499, True),
        (40, 1500, True),
        (99, 1500, True),
        (100, 1500, False),
        (110, 1200, False),
        (120, 1199, False),
        (140, 1500, False),
        (150, 0, False),
        (179, 0, False),
        (180, 0, True),
        (190, 1500, True),
        (250, 1500, False),
    ]
    for t, watts, expected in sequence:
        clock[0] = t
        assert manager.evaluate(context(watts))[0] is expected, (t, watts)


@pytest.mark.parametrize("soc", [35, 85])
def test_near_full_tiny_leftovers_do_not_veto(clock, soc):
    strategy = SolarPriorityStrategy()
    c = context(0, soc)
    c["power_allocation"]["remaining_solar"] = 557
    for t in (0, 60, 120):
        clock[0] = t
        assert strategy.should_charge(c) == (False, "")
    c["power_allocation"]["remaining_solar"] = 1500
    clock[0] = 130
    strategy.should_charge(c)
    clock[0] = 190
    assert bool(strategy.should_charge(c)[1]) is (soc == 85)


@pytest.mark.parametrize("guard", ["price", "missing_soc", "emergency"])
def test_guards_immediate_and_reset_history(clock, guard):
    manager = StrategyManager()
    manager.evaluate(context(1500))
    clock[0] = 60
    assert not manager.evaluate(context(1500))[0]
    c = context(1500)
    if guard == "price":
        c["price_analysis"]["current_price"] = 0.50
    elif guard == "missing_soc":
        c["battery_analysis"]["average_soc"] = None
    else:
        c["battery_analysis"]["average_soc"] = 10
        c["price_analysis"]["current_price"] = 0.50
    clock[0] = 61
    assert manager.evaluate(c)[0] is (guard == "emergency")
    clock[0] = 62
    assert manager.evaluate(context(1500))[0]  # No stale veto on recovery.


def test_settings_precedence_gap_and_config_reset(clock):
    strategy = SolarPriorityStrategy()
    c = context(1500)
    c["settings"] = SimpleNamespace(significant_solar_threshold=2000)
    strategy.should_charge(c)
    clock[0] = 60
    assert not strategy.should_charge(c)[1]
    c["settings"].significant_solar_threshold = 1500
    strategy.should_charge(c)
    clock[0] = 120
    assert strategy.should_charge(c)[1]
    clock[0] = 211
    assert not strategy.should_charge(c)[1]


@pytest.mark.parametrize(
    "guard",
    [
        "full",
        "unavailable",
        "no_price",
        "main_battery",
        "export",
        "negative_buy",
        "solar_soc",
    ],
)
def test_outer_guards_clear_solar_history(clock, guard):
    from custom_components.electricity_planner.battery_charging import (
        BatteryChargingDecisionCalculator,
    )

    manager = StrategyManager()
    manager.evaluate(context(1500))
    clock[0] = 60
    assert not manager.evaluate(context(1500))[0]
    battery = {"batteries_count": 1, "batteries_available": True, "average_soc": 35}
    ctx = SimpleNamespace(
        arbitrage_mode_export_active=False,
        negative_buy_mode_active=False,
        has_price_data=True,
        main_battery_missing=guard == "main_battery",
    )
    power = {}
    if guard == "full":
        battery["batteries_full"] = True
    elif guard == "unavailable":
        battery["batteries_available"] = False
    elif guard == "no_price":
        ctx.has_price_data = False
    elif guard == "export":
        ctx.arbitrage_mode_export_active = True
        ctx.arbitrage_mode_export_power = 2000
    elif guard == "negative_buy":
        ctx.negative_buy_mode_active = True
        ctx.current_price = -0.1
    elif guard == "solar_soc":
        battery["average_soc"] = 85
        power = {"significant_solar_surplus": True, "solar_surplus": 1500}
    calc = BatteryChargingDecisionCalculator(
        SimpleNamespace(
            max_soc_threshold_solar=80,
            battery_capacities={"sensor.main": 30.0},
            emergency_soc_threshold=5.0,
        ),
        manager,
        {},
    )
    result = calc.decide({}, battery, {}, power, {}, ctx)
    assert result["battery_grid_charging"] is (guard == "negative_buy")
    clock[0] = 61
    assert manager.evaluate(context(1500))[0]


def test_manual_override_clears_solar_history(clock):
    from custom_components.electricity_planner.override_recalculator import (
        OverrideRecalculator,
    )

    manager = StrategyManager()
    manager.evaluate(context(1500))
    clock[0] = 60
    assert not manager.evaluate(context(1500))[0]

    # Stop immediately after the reset to isolate it from recalculation plumbing.
    class StopAfterReset(dict):
        def get(self, *args, **kwargs):
            raise RuntimeError("recalculation reached")

    calculator = OverrideRecalculator(SimpleNamespace(strategy_manager=manager))
    with pytest.raises(RuntimeError, match="recalculation reached"):
        calculator.recalculate_after_override(
            {}, StopAfterReset(), {"battery_grid_charging"}
        )
    clock[0] = 61
    assert manager.evaluate(context(1500))[0]


def test_incident_alternating_minor_solar_then_noon_ceiling(clock):
    manager = StrategyManager()
    for t, watts in enumerate([0, 45, 0, 142, 0, 294, 557, 0] * 3):
        clock[0] = t * 10
        assert manager.evaluate(context(watts))[0]
    c = context(45)
    c["price_analysis"]["current_price"] = 0.50
    clock[0] += 10
    charge, reason = manager.evaluate(c)
    assert not charge
    assert "exceeds" in reason
