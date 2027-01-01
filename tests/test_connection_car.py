"""Car ready by a time, for the car behind the second connection."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner import const as c
from tests.test_extra_connections import SECOND, _form, _pages
from tests.test_shared_plan import WITH, _planner, _update, site  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

pytestmark = pytest.mark.usefixtures("unlocked")

CAR = {
    "load_entity": "sensor.two_load",
    "car_entity": "sensor.two_car",
    "car_ready_connected_entity": "binary_sensor.two_plug",
    "car_ready_soc_entity": "sensor.two_soc",
    "car_ready_limit_entity": "sensor.two_limit",
    "car_ready_kwh_per_percent": 0.6,
    "max_car_power": 3700,
}


@pytest.fixture
def cars(site):  # noqa: F811
    watt = {"unit_of_measurement": "W"}
    site.states.async_set("sensor.two_load", "400", watt)
    site.states.async_set("sensor.two_car", "0", watt)
    site.states.async_set("binary_sensor.two_plug", "on")
    site.states.async_set("sensor.two_soc", "50")
    site.states.async_set("sensor.two_limit", "70")
    return site


async def _enabled(hass, **more):
    entry, coordinator = await _planner(hass, {**CAR, **more})
    await _update(hass, coordinator)
    ready_at = dt_util.as_local(dt_util.utcnow() + timedelta(hours=8))
    for domain, service, data in (
        ("time", "set_value", {"time": f"{ready_at:%H:%M}:00"}),
        ("switch", "turn_on", {}),
    ):
        slug = "car_ready_time" if domain == "time" else "car_ready_by"
        entity = f"{domain}.electricity_planner_annex_{slug}"
        data = {"entity_id": entity, **data}
        await hass.services.async_call(domain, service, data, blocking=True)
    await _update(hass, coordinator)
    await _update(hass, coordinator)
    return entry, coordinator


async def test_the_second_car_has_its_own_plan(cars):
    _, coordinator = await _enabled(cars)
    plan = coordinator.data["connection_cars"]["annex"]
    assert plan["control"] and plan["target_soc"] == 70
    assert plan["needed_kwh"] == pytest.approx(20 * 0.6)
    # Its own contract: 0.05 + 0.1 with VAT, for all of it.
    assert plan["estimated_cost_eur"] == pytest.approx(12 * 0.159, rel=0.03)
    state = cars.states.get("sensor.electricity_planner_annex_car_plan")
    assert state.state == plan["state"] and state.attributes["needed_kwh"] == 12
    # The first car keeps its own switch and plan.
    assert not coordinator.car_ready.enabled
    assert coordinator.data["car_ready_plan"]["state"] == "off"


async def test_the_shared_plan_counts_with_it(cars):
    _, coordinator = await _enabled(cars)
    plans = coordinator.shared_plan._car_plans(coordinator.data)
    assert set(plans) == {"annex"} and plans["annex"]
    slots = coordinator.connection_cars.plans["annex"]["slots"]
    # Limit 0.9 x 3000 W less the house: no slot plans more than that.
    assert 0 < max(grid for grid, _battery in slots.values()) <= 2.7


async def test_it_orders_nothing_and_does_not_touch_the_first(cars, freezer):
    entry, coordinator = await _enabled(cars)
    calls = []
    cars.bus.async_listen("call_service", lambda event: calls.append(event.data))
    await _update(cars, coordinator)
    assert calls == []
    own = ("connections", "shared_plan", "connection_cars")
    with_car = {k: repr(v) for k, v in coordinator.data.items() if k not in own}
    cars.config_entries.async_update_entry(
        entry, data={**entry.data, c.CONF_EXTRA_CONNECTIONS: [WITH]}
    )
    await cars.async_block_till_done(wait_background_tasks=True)
    without = cars.data[c.DOMAIN][entry.entry_id]
    await without.async_refresh()
    assert "sensor.electricity_planner_annex_car_plan" not in {
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(cars), entry.entry_id)
    }
    assert with_car == {k: repr(v) for k, v in without.data.items() if k not in own}


async def test_the_session_survives_a_restart(cars):
    entry, _ = await _enabled(cars)
    assert await cars.config_entries.async_reload(entry.entry_id)
    await cars.async_block_till_done(wait_background_tasks=True)
    again = cars.data[c.DOMAIN][entry.entry_id]
    assert again.connection_cars.planners["annex"].enabled
    assert not again.car_ready.enabled


async def test_an_error_there_stays_there(cars, monkeypatch):
    _, coordinator = await _enabled(cars)

    async def broken(*_args):
        raise ZeroDivisionError("broken")

    monkeypatch.setattr(coordinator.connection_cars, "_async_plan", broken)
    assert (await _update(cars, coordinator))["problem"] is None
    assert coordinator.connection_cars.plans == {}


async def test_a_plan_that_cannot_start_stops_nothing(cars, monkeypatch):
    _, coordinator = await _enabled(cars)
    others = coordinator.connection_cars

    def broken(*_args, **_kwargs):
        raise ZeroDivisionError("broken")

    with monkeypatch.context() as patch:
        patch.setattr(others, "_async_run", broken)
        assert others.start(coordinator.data) is others.plans
    assert (await _update(cars, coordinator))["problem"] is None
    assert others.plans["annex"]["control"]


async def test_the_page_of_the_second_car():
    flow = _pages(**{c.CONF_EXTRA_CONNECTIONS: [SECOND]})
    await flow.async_step_connections({"connection": "annex"})
    sensors = {"load_entity": "sensor.two_load", "car_entity": "sensor.two_car"}
    form = await flow.async_step_connection(_form(**sensors))
    assert form["step_id"] == "connection_car"
    page = {k: CAR[k] for k in CAR if k.startswith("car_ready") or k == "max_car_power"}
    form = await flow.async_step_connection_car(page)
    assert form["step_id"] == "contract"
    await flow.async_step_contract({**SECOND["contracts"][0]})
    (item,) = flow.data[c.CONF_EXTRA_CONNECTIONS]
    assert item["car_ready_soc_entity"] == "sensor.two_soc"
    assert item["max_car_power"] == 3700 and item["key"] == "annex"
