"""Regressions for the faults found in the 26 December 2026 review (v6.7.16).

All of them fail on v6.7.15, except the control cases that guard against
over-correction (a real grid session continues, ``inf`` price, unregistered
service, a Nord Pool that cannot be set up).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceNotFound, ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
)

import custom_components.electricity_planner as integration
from custom_components.electricity_planner import (
    decision_engine as decision_engine_module,
)
from custom_components.electricity_planner import nordpool_service, number
from custom_components.electricity_planner.const import (
    CONF_ARBITRAGE_DEGRADATION_COST,
    CONF_ARBITRAGE_MINIMUM_PROFIT,
    CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
    CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
    CONF_GRID_POWER_ENTITY,
    CONF_MONTHLY_GRID_PEAK_ENTITY,
    CONF_NORDPOOL_CONFIG_ENTRY,
    CONF_PHASE_MODE,
    CONF_PRICE_THRESHOLD,
    CONF_USE_AVERAGE_THRESHOLD,
    DOMAIN,
    PHASE_MODE_THREE,
)
from custom_components.electricity_planner.decision_engine import (
    ChargingDecisionEngine,
)
from custom_components.electricity_planner.energy_ledger import EnergyOrigin
from custom_components.electricity_planner.sensor import NordPoolPricesSensor
from tests.test_coordinator import (
    FakeHass,
    _all_in,
    _base_config,
    _create_coordinator,
    _full_fleet,
    _grid_intent,
    _ledger_coordinator,
    _movable_time,
    _solar_intent,
    _three_phase_config,
)
from tests.test_nordpool_sensor import FakeCoordinator

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


class _State:
    def __init__(self, state, attributes=None):
        self.state = str(state)
        self.attributes = attributes or {}


@pytest.fixture
def site(monkeypatch):
    """Return a coordinator factory fed by plain states, plus its clock."""
    clock = _movable_time(monkeypatch, NOW)
    hass = FakeHass()

    def set_state(entity_id, value):
        hass.states._states[entity_id] = _State(
            value,
            {"unit_of_measurement": "%" if "soc" in entity_id else "W"},
        )

    for entity_id, value in {
        "sensor.current_price": 0.10,
        "sensor.highest_price": 0.40,
        "sensor.lowest_price": 0.05,
        "sensor.next_price": 0.10,
        "sensor.battery_soc_1": 30,
        "sensor.battery_soc_2": 30,
        "sensor.solar_production": 0,
        "sensor.house_consumption": 500,
        "sensor.car_power": 0,
        "sensor.grid": -500,
        "sensor.peak": 4000,
    }.items():
        set_state(entity_id, value)

    def build(**overrides):
        config = _base_config()
        config.update(
            {
                CONF_GRID_POWER_ENTITY: "sensor.grid",
                CONF_MONTHLY_GRID_PEAK_ENTITY: "sensor.peak",
                CONF_PRICE_THRESHOLD: 0.15,
            }
        )
        config.update(overrides)
        return _create_coordinator(hass, config, monkeypatch)

    return SimpleNamespace(hass=hass, set=set_state, build=build, clock=clock)


async def _refresh(coordinator):
    coordinator.data = await coordinator._async_update_data()
    return coordinator.data


# --- safety -----------------------------------------------------------------


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
async def test_non_finite_price_fails_closed(site, bad):
    """``nan > threshold`` is False, so a NaN price passed the price guard."""
    site.set("sensor.current_price", bad)
    data = await _refresh(site.build())

    assert data["battery_grid_charging"] is False
    assert data["car_grid_charging"] is False
    assert data["grid_setpoint"] == 0
    assert data["charger_limit"] == 0


@pytest.mark.parametrize("bad", ["nan", "inf"])
async def test_non_finite_peak_does_not_abort_the_update(site, bad):
    """A NaN peak must mean "no peak known", not a failed coordinator refresh."""
    site.set("sensor.peak", bad)
    data = await _refresh(site.build())

    # 90% of the default 2500 W base, i.e. the conservative cap.
    assert 0 < data["grid_setpoint"] <= 2250


async def test_missing_house_load_is_not_solar_surplus(site):
    """A house-load dropout must not turn all PV into car-available surplus."""
    site.set("sensor.current_price", 0.35)
    site.set("sensor.battery_soc_1", 80)
    site.set("sensor.battery_soc_2", 80)
    site.set("sensor.solar_production", 3000)
    site.set("sensor.house_consumption", "unavailable")
    data = await _refresh(site.build())

    assert data["solar_surplus"] == 0
    assert data["car_grid_charging"] is False
    assert data["charger_limit"] == 0


async def test_three_phase_missing_load_is_not_solar_surplus(site):
    """One missing phase load understates the total and inflates the surplus."""
    config = _three_phase_config()
    for entity_id, value in {
        "sensor.solar_l1": 3000,
        "sensor.solar_l2": 0,
        "sensor.solar_l3": 0,
        "sensor.load_l1": 200,
        "sensor.load_l2": "unavailable",
        "sensor.load_l3": 200,
        "sensor.car_l2": 0,
    }.items():
        site.set(entity_id, value)
    data = await _refresh(site.build(**config))

    assert data["solar_surplus"] == 0


async def test_car_grid_allowance_respects_the_connection_limit(site):
    """A high monthly peak must not lift the EV cap over max_grid_power."""
    site.set("sensor.peak", 12000)
    site.set("sensor.battery_soc_1", 80)
    site.set("sensor.battery_soc_2", 80)
    coordinator = site.build(max_grid_power=6000, max_car_power=11000)
    coordinator._check_minimum_charging_window = lambda *a, **k: True
    data = await _refresh(coordinator)

    assert data["car_grid_import_allowed"] is True
    assert data["charger_limit"] == 6000


async def test_disabled_battery_is_not_charged_by_negative_buy_without_soc(site):
    """The manual stop must also hold when the SOC sensors are unavailable."""
    engine = ChargingDecisionEngine(None, {})
    ctx_data = {
        "negative_buy_mode_active": True,
        "negative_buy_import_power": 7400,
        "battery_grid_charging": False,
        "monthly_grid_peak": 4000,
    }
    result = engine._calculate_grid_setpoint({}, {"average_soc": None}, {}, ctx_data, 0)

    assert result["grid_setpoint"] == 0


async def test_ev_feedback_does_not_average_across_a_p1_outage(site):
    """The last P1 sample was stretched over the outage and acted upon."""
    site.set("sensor.battery_soc_1", 80)
    site.set("sensor.battery_soc_2", 80)
    site.set("sensor.car_power", 2000)
    coordinator = site.build(grid_import_negative_feedback=True)
    coordinator._check_minimum_charging_window = lambda *a, **k: True
    await _refresh(coordinator)
    site.set("sensor.grid", "unavailable")
    for _ in range(10):
        site.clock["value"] += timedelta(seconds=30)
        data = await _refresh(coordinator)
        assert data["grid_tracking_average_power"] is None

    # A complete window of new samples is needed before acting again.
    site.set("sensor.grid", -500)
    averages = []
    for _ in range(8):
        site.clock["value"] += timedelta(seconds=30)
        averages.append((await _refresh(coordinator))["grid_tracking_average_power"])
    assert averages[0] is None
    assert averages[-1] == pytest.approx(-500)


# --- car session rules ------------------------------------------------------


async def test_solar_only_session_does_not_bypass_the_minimum_window(site):
    """Solar-only charging is not a grid session that may simply continue."""
    site.set("sensor.battery_soc_1", 80)
    site.set("sensor.battery_soc_2", 80)
    site.set("sensor.solar_production", 3000)
    coordinator = site.build()
    coordinator._check_minimum_charging_window = lambda *a, **k: False

    for _ in range(3):
        data = await _refresh(coordinator)
        assert data["car_grid_charging"] is True
        assert data["car_solar_only"] is True
        assert data["car_grid_import_allowed"] is False
        site.clock["value"] += timedelta(seconds=30)


async def test_grid_session_still_continues_without_a_new_window(site):
    """The fix must not weaken the hysteresis of a real grid session."""
    site.set("sensor.battery_soc_1", 80)
    site.set("sensor.battery_soc_2", 80)
    coordinator = site.build()
    coordinator._check_minimum_charging_window = lambda *a, **k: True
    assert (await _refresh(coordinator))["car_grid_import_allowed"] is True

    coordinator._check_minimum_charging_window = lambda *a, **k: False
    site.clock["value"] += timedelta(seconds=30)
    assert (await _refresh(coordinator))["car_grid_import_allowed"] is True


async def test_three_phase_keeps_the_locked_car_threshold(site):
    """The lock was written to a throw-away copy in three-phase mode."""
    config = _three_phase_config()
    for phase in ("l1", "l2", "l3"):
        site.set(f"sensor.solar_{phase}", 0)
        site.set(f"sensor.load_{phase}", 200)
    site.set("sensor.car_l2", 0)
    coordinator = site.build(**config)
    assert coordinator.config[CONF_PHASE_MODE] == PHASE_MODE_THREE
    coordinator._check_minimum_charging_window = lambda *a, **k: True
    data = await _refresh(coordinator)

    assert data["car_grid_import_allowed"] is True
    assert data["car_charging_locked_threshold"] == pytest.approx(0.15)


# --- energy ledger ----------------------------------------------------------


def _replay_charge(coordinator, clock, record, *, power_w, minutes, period_s, step):
    """Charge a 20 kWh fleet at ``power_w`` with a SOC sensor of ``step`` percent."""
    soc = 50.0
    for _ in range(int(minutes * 60 / period_s) + 1):
        shown = int(soc / step + 1e-9) * step
        coordinator.ledger_keeper._reconcile_energy_ledger(
            {"battery_details": _full_fleet(shown)}
        )
        record()
        clock["value"] += timedelta(seconds=period_s)
        soc += power_w / 1000 * period_s / 3600 / 20 * 100


@pytest.mark.parametrize("period_s", [10, 30])
def test_ledger_credits_a_command_repeated_every_refresh(monkeypatch, period_s):
    """Re-issuing one command must not restart the time it is credited for."""
    clock = _movable_time(monkeypatch, NOW)
    config = _base_config()
    config["max_battery_power"] = 3000
    coordinator = _ledger_coordinator(FakeHass(), monkeypatch, config)
    _replay_charge(
        coordinator,
        clock,
        lambda: _grid_intent(coordinator, 0.05),
        power_w=3000,
        minutes=60,
        period_s=period_s,
        step=1,
    )

    lots = coordinator.ledger_keeper.energy_ledger.lots
    assert lots[-1].origin is EnergyOrigin.GRID
    assert lots[-1].buy_cost_eur_per_kwh == pytest.approx(_all_in(0.05))
    grid = sum(lot.energy_kwh for lot in lots if lot.origin is EnergyOrigin.GRID)
    assert grid == pytest.approx(3.0, abs=0.21)


def test_ledger_prices_a_step_spanning_two_prices_at_the_dearer_one(monkeypatch):
    """The split inside one SOC step is unknown, so never understate its cost."""
    clock = _movable_time(monkeypatch, NOW)
    coordinator = _ledger_coordinator(FakeHass(), monkeypatch)
    coordinator.ledger_keeper._reconcile_energy_ledger(
        {"battery_details": _full_fleet(50)}
    )
    for price in (0.20, 0.20, 0.05, 0.05):
        _grid_intent(coordinator, price)
        clock["value"] += timedelta(seconds=30)
        coordinator.ledger_keeper._reconcile_energy_ledger(
            {"battery_details": _full_fleet(50 if price > 0.1 else 50.2)}
        )

    lots = [
        lot
        for lot in coordinator.ledger_keeper.energy_ledger.lots
        if lot.origin is EnergyOrigin.GRID
    ]
    assert lots
    assert lots[0].buy_cost_eur_per_kwh == pytest.approx(_all_in(0.20))


def test_ledger_does_not_credit_solar_for_time_under_a_grid_command(monkeypatch):
    """A change of source restarts the credited time."""
    clock = _movable_time(monkeypatch, NOW)
    config = _base_config()
    config["max_battery_power"] = 3000
    coordinator = _ledger_coordinator(FakeHass(), monkeypatch, config)
    coordinator.ledger_keeper._reconcile_energy_ledger(
        {"battery_details": _full_fleet(50)}
    )
    for _ in range(4):
        _grid_intent(coordinator, 0.05)
        clock["value"] += timedelta(seconds=30)
        coordinator.ledger_keeper._reconcile_energy_ledger(
            {"battery_details": _full_fleet(50)}
        )
    for _ in range(2):
        _solar_intent(coordinator, 3000)
        clock["value"] += timedelta(seconds=30)
        soc = 50 if _ == 0 else 51
        coordinator.ledger_keeper._reconcile_energy_ledger(
            {"battery_details": _full_fleet(soc)}
        )

    solar = sum(
        lot.energy_kwh
        for lot in coordinator.ledger_keeper.energy_ledger.lots
        if lot.origin is EnergyOrigin.SOLAR
    )
    # One minute of 3 kW solar with the 25% tolerance, not three minutes.
    assert solar == pytest.approx(3.0 * 60 / 3600 * 1.25)


def test_ledger_prices_later_steps_at_their_own_price(monkeypatch):
    """The dearer price covers one SOC step, not the rest of the session."""
    clock = _movable_time(monkeypatch, NOW)
    config = _base_config()
    config["max_battery_power"] = 3000
    coordinator = _ledger_coordinator(FakeHass(), monkeypatch, config)
    soc = 50.0
    for tick in range(80):
        coordinator.ledger_keeper._reconcile_energy_ledger(
            {"battery_details": _full_fleet(int(soc))}
        )
        # The decision is recorded slightly after the observation.
        clock["value"] += timedelta(milliseconds=5)
        _grid_intent(coordinator, 0.20 if tick < 20 else 0.05)
        clock["value"] += timedelta(seconds=30)
        soc += 3.0 * 30 / 3600 / 20 * 100

    costs = [
        lot.buy_cost_eur_per_kwh
        for lot in coordinator.ledger_keeper.energy_ledger.lots
        if lot.origin is EnergyOrigin.GRID
    ]
    assert costs == [pytest.approx(_all_in(0.20)), pytest.approx(_all_in(0.05))]


# --- startup and outages ----------------------------------------------------


async def test_planner_loads_when_nord_pool_cannot(
    hass, enable_custom_integrations, monkeypatch
):
    """A broken Nord Pool must not take the fail-safe outputs down with it."""
    mock_integration(
        hass, MockModule("nordpool", requirements=["planner-test-missing==0"])
    )
    hass.config.skip_pip = False
    monkeypatch.setattr(
        "homeassistant.requirements.pkg_util.is_installed",
        lambda requirement: "planner-test-missing" not in requirement,
    )
    monkeypatch.setattr(
        "homeassistant.requirements.pkg_util.install_package", lambda *a, **kw: False
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**_base_config(), CONF_NORDPOOL_CONFIG_ENTRY: "np"},
        version=integration.CURRENT_VERSION,
    )
    entry.add_to_hass(hass)

    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "error",
    [
        ServiceNotFound("nordpool", "get_prices_for_date"),
        ServiceValidationError("entry not loaded"),
    ],
)
async def test_unready_nord_pool_does_not_stall_the_refresh(site, monkeypatch, error):
    """In-call retries cannot help here; the next refresh is the retry."""
    sleeps = AsyncMock()
    monkeypatch.setattr(nordpool_service.asyncio, "sleep", sleeps)
    coordinator = site.build(**{CONF_NORDPOOL_CONFIG_ENTRY: "np"})
    call = AsyncMock(side_effect=error)
    site.hass.services.async_call = call

    assert await coordinator._fetch_nordpool_prices("np", "today") is None
    sleeps.assert_not_awaited()
    assert call.await_count == 1

    # The very next refresh recovers.
    call.side_effect = None
    call.return_value = {"BE": [{"start": NOW.isoformat(), "price": 100.0}]}
    assert await coordinator._fetch_nordpool_prices("np", "today")


async def test_all_soc_sensors_unavailable_is_reported_as_such(site):
    """The reason claimed that no batteries were configured at all."""
    site.set("sensor.battery_soc_1", "unavailable")
    site.set("sensor.battery_soc_2", "unavailable")
    data = await _refresh(site.build())

    assert data["battery_grid_charging"] is False
    assert data["battery_analysis"]["batteries_count"] == 2
    assert "unavailable" in data["battery_grid_charging_reason"].lower()


async def test_outage_is_logged_once_not_every_refresh(site, caplog):
    site.set("sensor.battery_soc_1", "unavailable")
    site.set("sensor.current_price", "unavailable")
    coordinator = site.build()
    for _ in range(5):
        await _refresh(coordinator)
        site.clock["value"] += timedelta(seconds=10)

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert sum("sensor.battery_soc_1 is unavailable" in m for m in warnings) == 1
    assert sum("Critical price data unavailable" in m for m in warnings) == 1

    # A second outage after recovery is reported again.
    site.set("sensor.battery_soc_1", 30)
    await _refresh(coordinator)
    site.set("sensor.battery_soc_1", "unavailable")
    caplog.clear()
    await _refresh(coordinator)
    assert "sensor.battery_soc_1 is unavailable" in caplog.text


async def test_failed_first_refresh_leaves_no_listener_behind(monkeypatch):
    """Home Assistant retries setup, so each failure leaked a live coordinator."""
    unsub_calls = []

    class _Coordinator:
        def __init__(self, _hass, _entry):
            self._entity_unsub = lambda: unsub_calls.append(1)

        async def async_initialize_persistent_state(self):
            return None

        async def async_config_entry_first_refresh(self):
            raise RuntimeError("not ready")

    monkeypatch.setattr(integration, "ElectricityPlannerCoordinator", _Coordinator)
    entry = MockConfigEntry(domain=DOMAIN, data={}, version=integration.CURRENT_VERSION)
    with pytest.raises(RuntimeError):
        await integration.async_setup_entry(FakeHass(), entry)

    assert unsub_calls == [1]


# --- options ----------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
        CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
        CONF_ARBITRAGE_DEGRADATION_COST,
        CONF_ARBITRAGE_MINIMUM_PROFIT,
    ],
)
async def test_every_live_number_updates_without_a_reload(hass, key):
    """Home Assistant runs update listeners before the number applies its value."""
    assert key in number._LIVE_NUMBER_OPTION_KEYS
    entry = MockConfigEntry(domain=DOMAIN, data={key: 0.5}, options={})
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        config={key: 0.5},
        decision_engine=SimpleNamespace(refresh_settings=lambda config: None),
        async_request_refresh=AsyncMock(),
    )
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    reload = AsyncMock()
    hass.config_entries.async_reload = reload
    entry.add_update_listener(integration.async_reload_entry)

    hass.config_entries.async_update_entry(entry, options={key: 0.6})
    await hass.async_block_till_done()

    reload.assert_not_awaited()
    assert coordinator.config[key] == 0.6


# --- prices -----------------------------------------------------------------


def _day_prices(day, prices):
    """Quarter-hour prices for one Brussels day, DST-aware (92/96/100 slots)."""
    tz = ZoneInfo("Europe/Brussels")
    start = datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(timezone.utc)
    next_day = day + timedelta(days=1)
    end = datetime(next_day.year, next_day.month, next_day.day, tzinfo=tz)
    slots = []
    while start < end:
        slot_end = start + timedelta(minutes=15)
        slots.append(
            {
                "start": start.isoformat(),
                "end": slot_end.isoformat(),
                "price": prices(start.astimezone(tz).hour),
            }
        )
        start = slot_end
    return {"BE": slots}


def test_average_threshold_works_on_the_23_hour_day(site):
    """The short day can never hold 24h, so its past was thrown away."""
    old_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Brussels"))
    try:
        # 11:00 on 28 March 2027; tomorrow is not published yet.
        site.clock["value"] = datetime(2027, 3, 28, 9, 0, tzinfo=timezone.utc)
        day = site.clock["value"].date()
        prices = _day_prices(day, lambda hour: 300.0 if hour >= 11 else 50.0)
        assert len(prices["BE"]) == 92
        coordinator = site.build(
            **{CONF_USE_AVERAGE_THRESHOLD: True, "buy_vat_multiplier": 1.0}
        )
        for _ in range(3):
            average = coordinator._calculate_average_threshold(prices, None, [])
    finally:
        dt_util.set_default_time_zone(old_tz)

    expected = sum(slot["price"] for slot in prices["BE"]) / 92 / 1000
    assert average == pytest.approx(expected, abs=1e-4)
    assert coordinator._average_threshold_enabled is True


# --- recorder load ----------------------------------------------------------


def test_price_attributes_are_stable_between_refreshes(monkeypatch):
    """Identical prices must not write a new 14 kB recorder row each refresh."""
    clock = _movable_time(monkeypatch, NOW)
    prices = _day_prices(NOW.date(), lambda hour: 100.0 + hour)
    coordinator = FakeCoordinator({"nordpool_prices_today": prices})
    sensor = NordPoolPricesSensor(
        coordinator, MockConfigEntry(domain=DOMAIN, data={}, entry_id="e")
    )
    seen = set()
    for minute in range(10):
        clock["value"] = NOW + timedelta(minutes=minute)
        # A refresh always publishes a new dict; the price service hands out a
        # new but equal object whenever its five-minute cache expires.
        fresh = json.loads(json.dumps(prices)) if minute == 5 else prices
        prices = fresh
        coordinator.data = {
            "nordpool_prices_today": fresh,
            "transport_cost_lookup": [],
        }
        seen.add(json.dumps(sensor.extra_state_attributes, sort_keys=True))
    assert len(seen) == 1

    # The window still moves on.
    clock["value"] = NOW + timedelta(minutes=16)
    coordinator.data = {"nordpool_prices_today": prices}
    seen.add(json.dumps(sensor.extra_state_attributes, sort_keys=True))
    assert len(seen) == 2


async def test_cycle_context_is_not_copied_without_debug_logging(site, monkeypatch):
    """Deep-copying the forecast for an unused log line took half the update."""
    calls = []
    monkeypatch.setattr(
        decision_engine_module, "asdict", lambda ctx: calls.append(1) or {}
    )
    monkeypatch.setattr(decision_engine_module._LOGGER, "level", logging.INFO)
    decision_engine_module._LOGGER._cache.clear()
    await _refresh(site.build())

    assert not calls


# --- inverter derating ------------------------------------------------------


def _simulate_derating(pv_available, house, seconds, period=10):
    """Close the loop: the inverter follows the target within one period."""
    engine = ChargingDecisionEngine(None, {})
    history, target, since, produced = [], None, None, []
    previous_grid = None
    solar = pv_available
    for tick in range(0, seconds, period):
        now = NOW + timedelta(seconds=tick)
        grid = solar - house  # raw P1: positive = export
        history = [
            sample
            for sample in history + [{"timestamp": now, "grid_power": grid}]
            if now - sample["timestamp"] <= timedelta(minutes=3)
        ]
        decision = engine._calculate_inverter_derating_target(
            {
                "feedin_solar": False,
                "battery_analysis": {"average_soc": 98},
                "house_consumption": house,
                "solar_production": solar,
                "grid_power": grid,
                "previous_grid_power": previous_grid,
                "previous_inverter_derating_target": target,
                "previous_inverter_derating_unreached_since": since,
                "inverter_derating_evaluated_at": now,
                "inverter_derating_grid_power_history": history,
            }
        )
        target = decision["inverter_derating_target"]
        since = decision["inverter_derating_unreached_since"]
        previous_grid = grid
        solar = min(pv_available, target)
        produced.append(solar)
    return produced


def test_derating_does_not_wind_down_below_the_house_load():
    """The 3-minute average kept cutting PV after the export had stopped."""
    produced = _simulate_derating(pv_available=3000, house=800, seconds=600)

    # Curtailed to house + 80 W export, never to zero.
    assert min(produced) >= 800
    assert produced[-1] == pytest.approx(880, abs=45)
