"""Smart grid charging inside the coordinator, with its safeguards."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.electricity_planner as integration
from custom_components.electricity_planner import (
    number,
    smart_charging,
    strategies,
    switch,
)
from custom_components.electricity_planner.const import (
    CONF_BATTERY_CAPACITIES,
    CONF_MAX_SOC_THRESHOLD,
    CONF_MAX_SOC_THRESHOLD_SOLAR,
    CONF_MIN_SOC_THRESHOLD,
    CONF_NORDPOOL_CONFIG_ENTRY,
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_SMART_CHARGE_ENABLED,
    CONF_SMART_CHARGE_MAX_SOC,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
    CONF_SOLAR_FORECAST_TODAY_ENTITY,
    CONF_TRANSPORT_COST_DAY,
    DOMAIN,
    PHASE_MODE_THREE,
    SMART_CHARGE_DEFAULTS,
    SMART_CHARGE_LIMITS,
)
from tests.test_release_6_7_16 import NOW, _refresh, site  # noqa: F401

CHEAP, USUAL = 20.0, 150.0  # €/MWh


@pytest.fixture
def smart(site, monkeypatch):  # noqa: F811
    """A site with prices, history and forecasts; everything can be changed."""
    world = SimpleNamespace(
        site=site,
        prices=lambda start: CHEAP if start < NOW + timedelta(hours=5) else USUAL,
        history=USUAL / 1000,
        hours=14 * 24,
    )
    site.set("sensor.solar_today", 0)
    site.set("sensor.solar_tomorrow", 0)
    site.set("sensor.battery_soc_1", 45)
    site.set("sensor.battery_soc_2", 5)

    async def prices(_self, _entry, day):
        first = NOW.replace(hour=0) + timedelta(days=day == "tomorrow")
        return {
            "BE": [
                {
                    "start": (first + timedelta(minutes=15 * i)).isoformat(),
                    "end": (first + timedelta(minutes=15 * (i + 1))).isoformat(),
                    "price": world.prices(first + timedelta(minutes=15 * i)),
                }
                for i in range(96)
            ]
        }

    async def statistics(_self, entity_ids, start, end):
        world.reads = getattr(world, "reads", 0) + 1
        now = site.clock.now if hasattr(site.clock, "now") else NOW
        now = now() if callable(now) else now
        hours = [now - timedelta(hours=h) for h in range(world.hours, 0, -1)]
        return {
            entity: [
                (hour, 600.0 if "consumption" in entity else world.history)
                for hour in hours
            ]
            for entity in entity_ids
        }

    monkeypatch.setattr(
        "custom_components.electricity_planner.coordinator."
        "ElectricityPlannerCoordinator._fetch_nordpool_prices",
        prices,
    )
    monkeypatch.setattr(
        smart_charging.SmartChargingPlanner, "_async_read_statistics", statistics
    )

    def build(**overrides):
        config = {
            CONF_SMART_CHARGE_ENABLED: True,
            CONF_NORDPOOL_CONFIG_ENTRY: "nordpool",
            CONF_TRANSPORT_COST_DAY: 0.05,
            CONF_SOLAR_FORECAST_TODAY_ENTITY: "sensor.solar_today",
            CONF_SOLAR_FORECAST_ENTITY_TOMORROW: "sensor.solar_tomorrow",
            CONF_BATTERY_CAPACITIES: {
                "sensor.battery_soc_1": 30,
                "sensor.battery_soc_2": 10,
            },
            CONF_MAX_SOC_THRESHOLD: 30,
            CONF_MIN_SOC_THRESHOLD: 5,
        }
        config.update(overrides)
        return site.build(**config)

    world.build = build
    return world


async def test_very_cheap_day_charges_above_the_ordinary_limit(smart):
    data = await _refresh(smart.build())
    assert data["smart_charge_plan"]["available"], data["smart_charge_plan"]
    assert data["battery_grid_charging"] is True
    assert data["battery_grid_charging_reason"].startswith("Smart: charging pays")
    assert data["smart_charge_plan"]["target_soc"] > 80
    assert data["grid_setpoint"] > 0


async def test_switched_off_keeps_the_ordinary_rules(smart):
    data = await _refresh(smart.build(**{CONF_SMART_CHARGE_ENABLED: False}))
    assert data["battery_grid_charging"] is False
    assert "threshold" in data["battery_grid_charging_reason"]
    assert not hasattr(smart, "reads")


async def test_ordinary_price_does_not_charge_even_when_the_old_rule_would(smart):
    smart.prices = lambda start: USUAL
    data = await _refresh(smart.build(**{CONF_MAX_SOC_THRESHOLD: 90}))
    assert data["smart_charge_plan"]["available"]
    assert data["battery_grid_charging"] is False
    assert data["battery_grid_charging_reason"].startswith("Smart:")


async def test_waits_for_the_cheaper_night(smart):
    smart.prices = lambda start: 60.0 if start < NOW + timedelta(hours=8) else -50.0
    data = await _refresh(smart.build())
    assert data["battery_grid_charging"] is False
    assert "waiting for a better moment" in data["battery_grid_charging_reason"]


@pytest.mark.parametrize(
    "entity", ["sensor.battery_soc_1", "sensor.house_consumption", "sensor.solar_today"]
)
async def test_missing_reading_falls_back_to_the_ordinary_rules(smart, entity):
    smart.site.hass.states._states.pop(entity)
    data = await _refresh(smart.build())
    assert data["smart_charge_plan"]["available"] is False
    assert "ordinary rules" in data["smart_charge_plan"]["reason"]
    assert not data["battery_grid_charging_reason"].startswith("Smart:")


async def test_missing_main_battery_never_plans_with_the_small_one(smart):
    coordinator = smart.build()
    smart.site.hass.states._states.pop("sensor.battery_soc_1")
    plan = (await _refresh(coordinator))["smart_charge_plan"]
    assert plan["available"] is False
    assert "hold" not in plan


async def test_too_little_history_falls_back(smart):
    smart.hours = 100
    data = await _refresh(smart.build())
    assert "price history" in data["smart_charge_plan"]["reason"]


async def test_recorder_failure_falls_back(smart, monkeypatch):
    monkeypatch.setattr(
        smart_charging.SmartChargingPlanner,
        "_async_read_statistics",
        AsyncMock(side_effect=RuntimeError("recorder")),
    )
    data = await _refresh(smart.build())
    assert data["smart_charge_plan"]["available"] is False


async def test_internal_error_never_stops_the_planner(smart, monkeypatch):
    monkeypatch.setattr(
        smart_charging, "optimize", lambda *_: (_ for _ in ()).throw(ValueError("x"))
    )
    data = await _refresh(smart.build())
    assert data["smart_charge_plan"]["available"] is False
    assert "battery_grid_charging" in data


async def test_gap_in_the_prices_is_not_bridged(smart):
    def prices(start):
        return None if start == NOW + timedelta(minutes=45) else CHEAP

    smart.prices = prices
    data = await _refresh(smart.build())
    assert data["smart_charge_plan"]["available"] is False


async def test_decision_is_made_once_per_slot(smart, monkeypatch):
    calls = []
    real = smart_charging.optimize
    monkeypatch.setattr(
        smart_charging, "optimize", lambda *a: calls.append(1) or real(*a)
    )
    coordinator = smart.build()
    for _ in range(3):
        await _refresh(coordinator)
    assert len(calls) == 1
    coordinator.config[CONF_SMART_CHARGE_MAX_SOC] = 80
    await _refresh(coordinator)
    assert len(calls) == 2
    assert smart.reads == 1


async def test_maximum_stops_charging_and_a_dip_does_not_restart_it(smart):
    coordinator = smart.build(**{CONF_SMART_CHARGE_MAX_SOC: 60})
    assert (await _refresh(coordinator))["battery_grid_charging"] is True
    smart.site.set("sensor.battery_soc_1", 60)
    assert (await _refresh(coordinator))["battery_grid_charging"] is False
    smart.site.set("sensor.battery_soc_1", 59)
    assert (await _refresh(coordinator))["battery_grid_charging"] is False


async def test_does_not_start_for_the_last_few_percent(smart):
    smart.site.set("sensor.battery_soc_1", 98)
    data = await _refresh(smart.build())
    assert data["battery_grid_charging"] is False
    assert "full enough" in data["battery_grid_charging_reason"]


async def test_only_sustained_solar_stops_charging(smart, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(strategies.time, "monotonic", lambda: clock.now)
    coordinator = smart.build(**{CONF_MAX_SOC_THRESHOLD_SOLAR: 90})

    async def step(solar):
        clock.now += 10
        smart.site.set("sensor.solar_production", solar)
        return await _refresh(coordinator)

    # Clouds around the threshold: the setpoint must not jump on every update.
    seen = {(await step(watts))["battery_grid_charging"] for watts in (1400, 1700) * 6}
    assert seen == {True}
    for _ in range(8):
        data = await step(4000)
    assert data["battery_grid_charging"] is False
    assert "solar" in data["battery_grid_charging_reason"]


async def test_steady_sun_changes_the_decision_only_once(smart, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(strategies.time, "monotonic", lambda: clock.now)
    coordinator = smart.build(
        **{CONF_MAX_SOC_THRESHOLD: 70, CONF_MAX_SOC_THRESHOLD_SOLAR: 90}
    )
    smart.site.set("sensor.solar_production", 3000)
    decisions = []
    for _ in range(60):
        clock.now += 10
        decisions.append((await _refresh(coordinator))["battery_grid_charging"])
    assert decisions[0] is True
    assert decisions[-1] is False
    assert sum(a != b for a, b in zip(decisions, decisions[1:])) == 1


async def test_car_leaves_room_for_the_house_while_the_reserve_is_held(smart):
    smart.prices = lambda start: (
        USUAL * 3 if start < NOW + timedelta(hours=6) else USUAL
    )
    smart.site.set("sensor.battery_soc_1", 20)
    smart.site.set("sensor.house_consumption", 1500)
    smart.site.set("sensor.car_power", 3600)
    coordinator = smart.build()
    coordinator._manual_override_manager.slots["car_grid_charging"] = {
        "value": True,
        "reason": "car",
        "set_at": NOW,
        "expires_at": None,
    }
    data = await _refresh(coordinator)
    assert data["battery_reserve_hold"] is True
    assert data["charger_limit"] == 2100
    # The car follows its new limit; car and house then fit under the limit.
    assert data["grid_setpoint"] == 3600


async def test_hold_uses_the_last_and_then_the_usual_load(smart):
    smart.prices = lambda start: (
        USUAL * 3 if start < NOW + timedelta(hours=6) else USUAL
    )
    smart.site.set("sensor.battery_soc_1", 20)
    smart.site.set("sensor.house_consumption", 1200)
    coordinator = smart.build()
    assert (await _refresh(coordinator))["grid_setpoint"] == 1200
    smart.site.hass.states._states.pop("sensor.house_consumption")
    assert (await _refresh(coordinator))["grid_setpoint"] == 1200
    planner = coordinator._smart_charging_planner
    planner._load_reading = (1200.0, NOW - timedelta(minutes=5))
    # An old reading does not count, the usual load of this hour does.
    usual = planner._load_profile(NOW)(NOW) * 1000
    data = await _refresh(coordinator)
    assert data["battery_reserve_hold"] is True
    assert data["smart_charge_plan"]["hold_load_w"] == usual
    planner._load_history = []
    data = await _refresh(coordinator)
    assert data["battery_reserve_hold"] is False
    assert data["grid_setpoint"] == 0


async def test_load_peak_at_the_decision_does_not_block_charging(smart):
    smart.site.set("sensor.house_consumption", 5800)
    data = await _refresh(smart.build())
    assert data["battery_grid_charging"] is True
    assert data["grid_setpoint"] <= 3600


async def test_yesterdays_total_does_not_replace_the_stored_forecast(smart):
    coordinator = smart.build()
    planner = coordinator._smart_charging_planner
    planner._forecasts = {NOW.date(): (3.0, NOW - timedelta(minutes=10))}
    state = smart.site.hass.states._states["sensor.solar_today"]
    state.state = "35"
    state.last_updated = NOW - timedelta(days=1)
    assert (await planner._async_solar(NOW))[NOW.date()] == 3.0
    state.last_updated = NOW
    assert (await planner._async_solar(NOW))[NOW.date()] == 35.0


async def test_three_phase_adds_the_load_history_of_all_phases(smart):
    phases = {
        f"phase_{n}": {CONF_PHASE_CONSUMPTION_ENTITY: f"sensor.consumption_{n}"}
        for n in (1, 2, 3)
    }
    coordinator = smart.build(phase_mode=PHASE_MODE_THREE, phases=phases)
    planner = coordinator._smart_charging_planner
    await planner._async_refresh_statistics(NOW)
    assert planner._load_profile(NOW)(NOW) == pytest.approx(1.8)


async def test_missing_statistics_name_the_sensor(smart, monkeypatch):
    real = smart_charging.SmartChargingPlanner._async_read_statistics

    async def partly(self, entity_ids, start, end):
        rows = await real(self, entity_ids, start, end)
        return {**rows, "sensor.house_consumption": []}

    monkeypatch.setattr(
        smart_charging.SmartChargingPlanner, "_async_read_statistics", partly
    )
    plan = (await _refresh(smart.build()))["smart_charge_plan"]
    assert "sensor.house_consumption" in plan["reason"]


async def test_reserve_lets_the_grid_supply_the_house_below_the_limit(smart):
    smart.prices = lambda start: (
        USUAL * 3 if start < NOW + timedelta(hours=6) else USUAL
    )
    coordinator = smart.build()
    smart.site.set("sensor.battery_soc_1", 20)
    smart.site.set("sensor.house_consumption", 1210)
    data = await _refresh(coordinator)
    assert data["battery_grid_charging"] is False
    assert data["battery_reserve_hold"] is True
    assert "load peaks" in data["battery_grid_charging_reason"]
    assert data["grid_setpoint"] == 1200

    # A cooking peak: import stays at the limit, the battery covers the rest.
    smart.site.set("sensor.house_consumption", 5800)
    assert (await _refresh(coordinator))["grid_setpoint"] == 3600


async def test_reserve_hold_has_hysteresis_and_ends_above_it(smart):
    smart.prices = lambda start: (
        USUAL * 3 if start < NOW + timedelta(hours=6) else USUAL
    )
    coordinator = smart.build()
    for soc, hold in ((20.5, False), (20, True), (20.5, True), (21.5, False)):
        smart.site.set("sensor.battery_soc_1", soc)
        data = await _refresh(coordinator)
        assert data["battery_reserve_hold"] is hold, soc
    assert data["grid_setpoint"] == 0


async def test_manual_stop_keeps_the_reserve_hold(smart):
    """The grid feeds the house at the reserve."""
    smart.prices = lambda start: USUAL
    smart.site.set("sensor.battery_soc_1", 15)
    coordinator = smart.build()
    coordinator._manual_override_manager.slots["battery_grid_charging"] = {
        "value": False,
        "reason": "stop",
        "set_at": NOW,
        "expires_at": None,
    }
    data = await _refresh(coordinator)
    assert data["battery_grid_charging"] is False
    assert data["battery_reserve_hold"] is True
    assert data["grid_setpoint"] > 0


async def test_manual_stop_wins(smart):
    coordinator = smart.build()
    coordinator._manual_override_manager.slots["battery_grid_charging"] = {
        "value": False,
        "reason": "stop",
        "set_at": NOW,
        "expires_at": None,
    }
    data = await _refresh(coordinator)
    assert data["battery_grid_charging"] is False
    assert data["grid_setpoint"] == 0


async def test_import_stays_within_the_peak_limit(smart):
    smart.site.set("sensor.car_power", 1500)
    data = await _refresh(smart.build())
    assert 0 < data["grid_setpoint"] <= 3600


@pytest.mark.parametrize("key", [CONF_SMART_CHARGE_ENABLED, *SMART_CHARGE_DEFAULTS])
def test_every_setting_is_live_and_kept(key):
    assert key in integration.LIVE_UPDATE_OPTIONS
    assert key in number._LIVE_NUMBER_OPTION_KEYS


@pytest.mark.parametrize("key", SMART_CHARGE_DEFAULTS)
def test_defaults_are_within_their_limits(key):
    low, high = SMART_CHARGE_LIMITS[key][:2]
    assert low <= SMART_CHARGE_DEFAULTS[key] <= high


@pytest.mark.parametrize(
    "value, used", [("nan", 100), (None, 100), (500, 100), (5, 20)]
)
def test_unusable_setting_is_replaced_or_limited(smart, value, used):
    coordinator = smart.build(**{CONF_SMART_CHARGE_MAX_SOC: value})
    assert coordinator.smart_charge_setting(CONF_SMART_CHARGE_MAX_SOC) == used


def _entity_world(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, title="Electricity Planner", data={}, options={"keep": 1}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        config={"keep": 1},
        data={"smart_charge_plan": {"enabled": True, "reason": "r"}},
        async_request_refresh=AsyncMock(),
        smart_charge_setting=lambda key: SMART_CHARGE_DEFAULTS[key],
    )
    return entry, coordinator


async def test_switch_and_number_save_without_losing_options(hass):
    entry, coordinator = _entity_world(hass)
    toggle = switch.SmartChargingSwitch(coordinator, entry)
    toggle.hass = hass
    assert toggle.is_on is False
    await toggle.async_turn_on()
    assert toggle.is_on is True
    assert toggle.entity_id == "switch.electricity_planner_smart_grid_charging"
    assert toggle.extra_state_attributes == {"reason": "r"}

    setting = number.SmartChargeNumber(coordinator, entry, CONF_SMART_CHARGE_MAX_SOC)
    setting.hass = hass
    await setting.async_set_native_value(80)
    assert dict(entry.options) == {
        "keep": 1,
        CONF_SMART_CHARGE_ENABLED: True,
        CONF_SMART_CHARGE_MAX_SOC: 80,
    }
    with pytest.raises(HomeAssistantError):
        await setting.async_set_native_value(101)
    await toggle.async_turn_off()
    assert entry.options[CONF_SMART_CHARGE_ENABLED] is False


def test_forecast_is_spread_over_daylight_without_loss(smart):
    planner = smart.build()._smart_charging_planner
    day = datetime(2026, 12, 27, tzinfo=timezone.utc)
    total = sum(
        planner._solar_kwh(
            day + timedelta(minutes=15 * i),
            day + timedelta(minutes=15 * (i + 1)),
            {day.date(): 8.0},
        )
        for i in range(92)
    )
    assert total == pytest.approx(8.0, abs=0.01)
