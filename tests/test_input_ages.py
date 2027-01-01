"""All inputs in one list, with their age."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner.input_ages import InputAges, inputs_of
from tests.test_extra_connections import SECOND, _setup
from tests.test_shared_plan import OWN
from tests.test_smart_charging_setup import ready  # noqa: F401

pytestmark = pytest.mark.usefixtures("unlocked")

WATT = {"unit_of_measurement": "W"}


def test_every_input_of_the_settings_is_in_the_list():
    """A new sensor setting must get an age, or say that it has none."""
    known = {i.use for i in inputs_of({k: "sensor.x" for k in _entity_settings()})}
    elsewhere = {
        # Not read in the present version, or no input at all.
        "solar_surplus_entity",
        "weather_entity",
        "solar_forecast_current_entity",
        "solar_forecast_next_entity",
        "solar_forecast_remaining_today_entity",
        "car_guard_entity",
    }
    assert _entity_settings() - known <= elsewhere


def _entity_settings():
    names = {
        value
        for name, value in vars(c).items()
        if name.startswith("CONF_") and isinstance(value, str)
    }
    phases = {v for n, v in vars(c).items() if n.startswith("CONF_PHASE_")}
    return {n for n in names if re.search(r"_entity$", n)} - phases


def test_connections_batteries_and_phases_are_in_it():
    private = {**OWN, "key": "luna", "connection": "annex", "level_entity": "sensor.l"}
    config = {
        c.CONF_BATTERY_SOC_ENTITIES: ["sensor.a", "sensor.b"],
        c.CONF_EXTRA_CONNECTIONS: [SECOND],
        c.CONF_PRIVATE_BATTERIES: [private],
        c.CONF_SHARED_BATTERY: {"fault_entity": "binary_sensor.f"},
        c.CONF_PHASE_MODE: c.PHASE_MODE_THREE,
        c.CONF_PHASES: {"phase_1": {c.CONF_PHASE_SOLAR_ENTITY: "sensor.sun"}},
    }
    found = {i.entity_id for i in inputs_of(config)}
    assert found >= {"sensor.a", "sensor.b", "sensor.annex_meter", "sensor.l"}
    assert found >= {"binary_sensor.f", "sensor.sun"}
    assert list(inputs_of({c.CONF_EXTRA_CONNECTIONS: "nonsense"})) == []


async def test_the_age_counts_from_the_last_report(hass, freezer):
    config = {c.CONF_GRID_POWER_ENTITY: "sensor.grid"}
    ages = InputAges(hass, config)
    hass.states.async_set("sensor.grid", "0", WATT)
    for _ in range(4):  # the same value, reported again
        freezer.tick(120)
        hass.states.async_set("sensor.grid", "0", WATT)
    assert ages.old(dt_util.utcnow()) == []
    freezer.tick(301)
    assert ages.too_old("sensor.grid", dt_util.utcnow())
    assert ages.old(dt_util.utcnow()) == ["sensor.grid (grid_power_entity): 5 min old"]
    assert not ages.too_old("sensor.unknown", dt_util.utcnow())


async def test_the_car_and_two_uses_follow_their_own_rule(hass, freezer):
    config = {
        c.CONF_GRID_POWER_ENTITY: "sensor.one",
        c.CONF_MONTHLY_GRID_PEAK_ENTITY: "sensor.one",
        c.CONF_CAR_READY_SOC_ENTITY: "sensor.car",
    }
    hass.states.async_set("sensor.one", "5", WATT)
    hass.states.async_set("sensor.car", "50")
    freezer.tick(timedelta(hours=3))
    ages, now = InputAges(hass, config), dt_util.utcnow()
    assert not ages.too_old("sensor.one", now)
    assert not ages.too_old("sensor.car", now)


@pytest.mark.parametrize("strict", [None, False, True])
async def test_an_old_input_counts_until_the_owner_says_so(
    ready, freezer, strict  # noqa: F811
):
    entry, coordinator = await _setup(ready)
    if strict is not None:
        coordinator.config[c.CONF_OLD_INPUTS_ARE_MISSING] = strict
    await coordinator.async_refresh()
    before = coordinator.data["house_consumption"]
    assert before is not None and "old_inputs" not in coordinator.data["entity_status"]
    freezer.tick(timedelta(minutes=6))
    await coordinator.async_refresh()
    assert coordinator.data["house_consumption"] == (None if strict else before)
    named = coordinator.data["entity_status"]["old_inputs"]
    assert any("house_consumption_entity" in text for text in named)
    # The levels may be older, and the prices stand for an hour.
    assert all("battery_soc" not in text and "price" not in text for text in named)
    from custom_components.electricity_planner.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    found = await async_get_config_entry_diagnostics(ready, entry)
    rows = {row["use"]: row for row in found["diagnostics"]["inputs"]}
    assert rows["house_consumption_entity"]["old"]
    assert rows["house_consumption_entity"]["max_age_s"] == 300
