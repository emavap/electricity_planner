"""Smart grid charging with a real recorder and a full config entry setup."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner import dashboard
from tests.test_coordinator import _base_config

PRICE, LOAD = "sensor.current_price", "sensor.house_consumption"


@pytest.fixture
def ready(recorder_mock, enable_custom_integrations, hass, monkeypatch):
    async def prices(_self, _entry, day):
        first = dt_util.start_of_local_day() + timedelta(days=day == "tomorrow")
        return {
            "BE": [
                {
                    "start": (first + timedelta(minutes=15 * i)).isoformat(),
                    "end": (first + timedelta(minutes=15 * (i + 1))).isoformat(),
                    "price": 20.0,
                }
                for i in range(96)
            ]
        }

    monkeypatch.setattr(
        "custom_components.electricity_planner.coordinator."
        "ElectricityPlannerCoordinator._fetch_nordpool_prices",
        prices,
    )
    for entity_id, value, unit in (
        (PRICE, 0.02, "EUR/kWh"),
        ("sensor.highest_price", 0.4, "EUR/kWh"),
        ("sensor.lowest_price", 0.02, "EUR/kWh"),
        ("sensor.next_price", 0.02, "EUR/kWh"),
        ("sensor.battery_soc_1", 45, "%"),
        ("sensor.battery_soc_2", 40, "%"),
        ("sensor.solar_production", 0, "W"),
        (LOAD, 600, "W"),
        ("sensor.car_power", 0, "W"),
        ("sensor.solar_today", 0, "kWh"),
        ("sensor.solar_tomorrow", 0, "kWh"),
    ):
        hass.states.async_set(entity_id, value, {"unit_of_measurement": unit})
    return hass


async def _import(hass, entity_id, mean, unit, unit_class):
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    async_import_statistics(
        hass,
        {
            "has_sum": False,
            "mean_type": StatisticMeanType.ARITHMETIC,
            "name": None,
            "source": "recorder",
            "statistic_id": entity_id,
            "unit_of_measurement": unit,
            "unit_class": unit_class,
        },
        [
            {"start": now - timedelta(hours=hour), "mean": mean}
            for hour in range(15 * 24, 0, -1)
        ],
    )
    await get_instance(hass).async_block_till_done()


async def _setup(hass, title="Electricity Planner"):
    data = {
        **_base_config(),
        c.CONF_SMART_CHARGE_ENABLED: True,
        c.CONF_NORDPOOL_CONFIG_ENTRY: "nordpool",
        c.CONF_TRANSPORT_COST_DAY: 0.05,
        c.CONF_SOLAR_FORECAST_TODAY_ENTITY: "sensor.solar_today",
        c.CONF_SOLAR_FORECAST_ENTITY_TOMORROW: "sensor.solar_tomorrow",
        c.CONF_BATTERY_CAPACITIES: {
            "sensor.battery_soc_1": 30,
            "sensor.battery_soc_2": 10,
        },
    }
    entry = MockConfigEntry(domain=c.DOMAIN, title=title, data=data, version=24)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry, hass.data[c.DOMAIN][entry.entry_id]


async def test_real_statistics_give_a_plan(ready):
    await _import(ready, PRICE, 0.15, "EUR/kWh", None)
    # Stored in kW while the sensor reports W: the recorder converts it.
    await _import(ready, LOAD, 0.6, "kW", "power")
    _, coordinator = await _setup(ready)
    assert coordinator.data["smart_charge_plan"]["available"], coordinator.data[
        "smart_charge_plan"
    ]
    now = dt_util.utcnow()
    assert coordinator._smart_charging_planner._load_profile(now)(now) == pytest.approx(
        0.6
    )
    assert ready.states.get("switch.electricity_planner_smart_grid_charging").state == (
        "on"
    )
    for key in c.SMART_CHARGE_DEFAULTS:
        assert ready.states.get(f"number.electricity_planner_{key}") is not None


async def test_dashboard_controls_follow_another_title(ready):
    entry, _ = await _setup(ready, "Energie Thuis")
    entities = dashboard._build_entity_map(ready, entry)
    template = Path(dashboard.__file__).with_name("dashboard_template.yaml").read_text()
    result = dashboard._apply_replacements(
        template, dashboard._build_replacements(entry, entities)
    )
    used = set(re.findall(r"\b(?:number|switch)\.[a-z0-9_]+", result))
    assert not {entity for entity in used if "electricity_planner" in entity}
