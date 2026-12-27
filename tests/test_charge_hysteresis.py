"""The ordinary rules must not switch grid charging on and off rapidly (v6.8.1)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.electricity_planner import strategies
from custom_components.electricity_planner.const import (
    CONF_MAX_SOC_THRESHOLD,
    CONF_MAX_SOC_THRESHOLD_SOLAR,
    CONF_MAX_SOC_THRESHOLD_SUNNY,
    CONF_PRICE_THRESHOLD,
    CONF_SMART_CHARGE_ENABLED,
    CONF_SUNNY_FORECAST_THRESHOLD_KWH,
)
from tests.test_smart_charging import _refresh, site, smart  # noqa: F401


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(strategies.time, "monotonic", lambda: value.now)
    return value


def _changes(decisions):
    return sum(a != b for a, b in zip(decisions, decisions[1:]))


async def _run_near_the_limit(smart, clock, cycles):  # noqa: F811
    """Price just inside the relaxed limit; the level follows the decision."""
    smart.prices = lambda start: 100.0
    smart.site.set("sensor.current_price", 0.1)
    coordinator = smart.build(
        **{
            CONF_SMART_CHARGE_ENABLED: False,
            CONF_MAX_SOC_THRESHOLD: 70,
            CONF_PRICE_THRESHOLD: 0.20,
        }
    )
    soc, decisions, levels = 30.0, [], []
    for _ in range(cycles):
        clock.now += 10
        for sensor in ("sensor.battery_soc_1", "sensor.battery_soc_2"):
            smart.site.set(sensor, round(soc * 2) / 2)
        decisions.append((await _refresh(coordinator))["battery_grid_charging"])
        levels.append(soc)
        soc += 0.035 if decisions[-1] else -0.008
    return decisions, levels


async def test_charge_near_the_price_limit_runs_once(smart, clock):  # noqa: F811
    decisions, levels = await _run_near_the_limit(smart, clock, 360)
    assert decisions[0] is True
    assert _changes(decisions) == 1
    stopped_at = levels[decisions.index(False)]
    assert 33 < stopped_at < 37


async def test_a_clearly_higher_price_still_stops_the_charge(
    smart, clock
):  # noqa: F811
    smart.prices = lambda start: 100.0
    smart.site.set("sensor.current_price", 0.1)
    smart.site.set("sensor.battery_soc_1", 30)
    smart.site.set("sensor.battery_soc_2", 30)
    coordinator = smart.build(
        **{
            CONF_SMART_CHARGE_ENABLED: False,
            CONF_MAX_SOC_THRESHOLD: 70,
            CONF_PRICE_THRESHOLD: 0.20,
        }
    )
    assert (await _refresh(coordinator))["battery_grid_charging"] is True
    smart.site.set("sensor.current_price", 0.14)
    smart.prices = lambda start: 140.0
    assert (await _refresh(coordinator))["battery_grid_charging"] is False


@pytest.mark.parametrize("forecast", [2, 30])
async def test_sustained_sun_stops_charging_once(smart, clock, forecast):  # noqa: F811
    smart.site.set("sensor.solar_production", 3000)
    smart.site.set("sensor.solar_today", forecast)
    smart.site.set("sensor.solar_tomorrow", forecast)
    coordinator = smart.build(
        **{
            CONF_SMART_CHARGE_ENABLED: False,
            CONF_MAX_SOC_THRESHOLD: 70,
            CONF_MAX_SOC_THRESHOLD_SUNNY: 50,
            CONF_MAX_SOC_THRESHOLD_SOLAR: 90,
            CONF_SUNNY_FORECAST_THRESHOLD_KWH: 15,
        }
    )
    decisions = []
    for _ in range(60):
        clock.now += 10
        decisions.append((await _refresh(coordinator))["battery_grid_charging"])
    assert decisions[0] is True
    assert decisions[-1] is False
    assert _changes(decisions) == 1


def test_exported_solar_still_counts_from_the_sunny_limit():
    """On a sunny day surplus counts from sunny limit - 10, not configured - 10."""
    settings = SimpleNamespace(
        significant_solar_threshold=3000,
        max_soc_threshold=40,
        max_soc_threshold_sunny=30,
    )

    def available(sunny):
        strategy = strategies.SolarPriorityStrategy()
        context = {
            "power_allocation": {"solar_for_batteries": 2400, "remaining_solar": 1600},
            "battery_analysis": {
                "average_soc": 28,
                "max_soc_threshold": 32,
                "sunny_day_grid_limit_active": sunny,
            },
            "settings": settings,
        }
        strategy.should_charge(context)
        return strategy._candidate_since is not None

    assert available(sunny=True)
    assert not available(sunny=False)
