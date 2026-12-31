"""Release 6.9.2: a running car charge, fresh data and the reserve."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tools.offline_replay import car_world as cw
from tools.offline_replay.closed_loop import LOCAL_TZ, _Prices, synthetic_site
from tools.offline_replay.runtime import (
    ENT,
    FakeHass,
    SimClock,
    base_entity_config,
    build_coordinator,
    isolated_runtime,
)

# -- the price limit of the car --------------------------------------------------------

NOON = datetime(2026, 1, 14, 12, tzinfo=LOCAL_TZ)
LOCK = "car_charging_locked_threshold"


class _Store:
    def __init__(self, data=None):
        self.data = data
        self.saves = 0

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = dict(data)
        self.saves += 1


class _House:
    """The real coordinator, a cycle every 30 s, that can really be restarted.

    The price is dear by day and cheap at night: at noon it is above the 24-hour
    average, but below the fallback limit of 0.60.
    """

    def __init__(self, *, plugged, store=None, permissive=False, raw=None):
        site = synthetic_site(NOON.replace(hour=0), 2, 1)
        raw = raw or (lambda moment: 0.20 if 7 <= moment.hour < 23 else 0.05)
        prices = {t: raw(datetime.fromtimestamp(t, LOCAL_TZ)) for t in site.prices}
        self.config = {
            **base_entity_config(),
            **site.config,
            **cw.CAR_CONFIG,
            "battery_capacities": {ENT.soc_victron: 30.0, ENT.soc_huawei: 10.0},
            "price_threshold": 0.60,
            "use_average_threshold": True,
        }
        self.clock = SimClock(NOON.astimezone(timezone.utc))
        self.hass = FakeHass(_Prices(prices, (13, 0)), self.clock)
        self.prices, self.permissive = prices, permissive
        self.store = _Store(store)
        self.coordinator = None
        self.states = {cw.CONNECTED: "on" if plugged else "off"}

    async def start(self):
        self.coordinator = await build_coordinator(self.hass, self.config)
        self.coordinator._runtime_mode_manager.car_permissive_active = self.permissive
        self.coordinator._session_store = self.store
        try:
            await self.coordinator._async_load_sessions()
        except ValueError:
            pass  # damaged: the start itself keeps the file aside

    async def cycles(self, count, **states):
        """Return the data of ``count`` cycles."""
        self.states.update(states)
        result = []
        for _ in range(count):
            now = int(self.clock.now.timestamp())
            day = [v for v in self.prices.values()]
            slot = now - now % 900
            shown = {
                ENT.current_price: self.prices[slot],
                ENT.next_price: self.prices[slot + 900],
                ENT.highest_price: max(day),
                ENT.lowest_price: min(day),
                ENT.soc_victron: 60,
                ENT.soc_huawei: 60,
                ENT.solar: 0,
                ENT.house: 500,
                ENT.car: 0,
                ENT.grid: 0,
                ENT.monthly_peak: 0,
                ENT.forecast_today: 1,
                ENT.forecast_tomorrow: 1,
                **self.states,
            }
            for entity_id, value in shown.items():
                self.hass.states.set(entity_id, value)
            data = await self.coordinator._async_update_data()
            self.coordinator.data = data
            result.append(data)
            self.clock.set(self.clock.now + timedelta(seconds=30))
        return result


def _allowed(rows):
    return [row["car_grid_charging"] for row in rows]


@pytest.mark.parametrize("plugged", [False, True])
async def test_the_fallback_limit_is_not_kept_after_a_start(plugged):
    house = _House(plugged=plugged)
    with isolated_runtime(house.clock):
        await house.start()
        rows = await house.cycles(20)
    price, average = (
        rows[-1]["price_analysis"]["current_price"],
        rows[-1]["average_threshold"],
    )
    assert average < price < 0.60
    assert _allowed(rows)[0] and not any(_allowed(rows)[3:])
    assert all(row.get(LOCK) is None for row in rows)


async def test_a_start_below_the_average_keeps_the_average():
    house = _House(plugged=True, raw=lambda m: 0.05 if 11 <= m.hour < 17 else 0.20)
    with isolated_runtime(house.clock):
        await house.start()
        rows = await house.cycles(6)
        assert all(_allowed(rows))
        assert rows[0].get(LOCK) is None
        assert rows[-1][LOCK] == rows[-1]["average_threshold"]


async def test_average_stays_unknown(monkeypatch):
    house = _House(
        plugged=True, raw=lambda m: 0.05 if (m.hour, m.minute) < (12, 15) else 0.9
    )
    with isolated_runtime(house.clock):
        await house.start()
        monkeypatch.setattr(
            type(house.coordinator), "_calculate_average_threshold", lambda *_a: None
        )
        monkeypatch.setattr(
            type(house.coordinator), "_check_minimum_charging_window", lambda *_a: True
        )
        rows = await house.cycles(40)
    cheap, dear = rows[:29], rows[31:]
    assert all(_allowed(cheap)) and not any(_allowed(dear))
    assert all(row.get(LOCK) is None for row in rows)


def _session(limit, minutes=1.0):
    seen = NOON - timedelta(minutes=minutes)
    return {"car_charge": {"limit": limit, "charging_at": seen.isoformat()}}


async def test_a_restart_does_not_end_the_charge():
    """Also not when the prices and batteries appear only after some cycles."""
    house = _House(plugged=True, store=_session(0.70))
    house.config["price_threshold"] = 0.10
    with isolated_runtime(house.clock):
        for _ in range(2):
            await house.start()
            prices, house.hass.services._price_book = (
                house.hass.services._price_book,
                _Prices({}, (13, 0)),
            )
            missing = {
                ENT.current_price: "unavailable",
                ENT.soc_victron: "unavailable",
                cw.CONNECTED: "unavailable",
            }
            await house.cycles(2, **missing)
            house.hass.services._price_book = prices
            for entity_id in missing:
                del house.states[entity_id]
            house.coordinator._nordpool_service._cache.clear()
            rows = await house.cycles(20, **{cw.CONNECTED: "on", ENT.car: 3000})
            assert all(_allowed(rows))
            assert rows[-1][LOCK] == 0.70
            assert rows[-1]["price_analysis"]["current_price"] > max(
                0.10, rows[-1]["average_threshold"]
            )


async def test_permissive_mode_still_adds_its_margin():
    house = _House(plugged=True, permissive=True, raw=lambda m: 0.10)
    with isolated_runtime(house.clock):
        await house.start()
        rows = await house.cycles(10)
    assert all(_allowed(rows))
    assert rows[-1][LOCK] == rows[-1]["average_threshold"]


async def test_ready_by_does_not_leave_a_limit():
    house = _House(plugged=True, store=_session(0.70))
    with isolated_runtime(house.clock):
        await house.start()
        await house.coordinator.car_ready.async_set_enabled(True)
        rows = await house.cycles(6, **{cw.SOC: 50, cw.LIMIT: 90, cw.CHARGER: "on"})
        assert rows[-1]["car_ready_plan"]["control"]
        assert rows[-1].get(LOCK) is None
        assert house.store.data["car_charge"] is None
        await house.coordinator.car_ready.async_set_enabled(False)
        assert not any(_allowed(await house.cycles(6))[1:])


async def test_a_charge_on_sun_only_does_not_come_back_from_the_grid():
    sun = {ENT.solar: 6000, ENT.soc_victron: 100, ENT.soc_huawei: 100, ENT.car: 2000}
    house = _House(plugged=True)
    house.config["price_threshold"] = 0.10
    with isolated_runtime(house.clock):
        await house.start()
        rows = await house.cycles(8, **sun)
        assert rows[-1]["car_grid_charging"] and rows[-1]["car_solar_only"]
        await house.coordinator._async_save_sessions()
        assert house.store.data["car_charge"] is None
        await house.start()
        rows = await house.cycles(8)
        assert all(row["car_solar_only"] for row in rows)
        assert not any(row["car_grid_import_allowed"] for row in rows)


async def test_the_limit_holds_against_a_falling_average():
    house = _House(plugged=True, store=_session(0.70))
    with isolated_runtime(house.clock):
        await house.start()
        rows = await house.cycles(30)
    assert rows[-1]["average_threshold"] < 0.45 and rows[-1][LOCK] == 0.70
    assert all(_allowed(rows))


@pytest.mark.parametrize(("minutes", "goes_on"), [(29, True), (31, False), (-5, False)])
async def test_only_a_recent_charge_goes_on(minutes, goes_on):
    house = _House(plugged=True, store=_session(0.70, minutes))
    with isolated_runtime(house.clock):
        await house.start()
        rows = await house.cycles(8)
    assert _allowed(rows)[-1] is goes_on


async def test_a_car_unplugged_meanwhile_ends_the_old_charge():
    house = _House(plugged=False, store=_session(0.70))
    with isolated_runtime(house.clock):
        await house.start()
        rows = await house.cycles(8)
        assert not any(_allowed(rows)[3:])
        assert house.store.data["car_charge"] is None


async def test_a_charge_is_stored_with_few_writes_and_survives_a_fallen_average():
    house = _House(plugged=True, raw=lambda m: 0.05 if 11 <= m.hour < 17 else 0.20)
    with isolated_runtime(house.clock):
        await house.start()
        rows = await house.cycles(10)
        assert house.store.data["car_charge"] is None  # allowed, but no car draws
        rows = await house.cycles(120, **{ENT.car: 3000})
        assert house.store.data["car_charge"]["limit"] == rows[-1][LOCK]
        assert house.store.saves <= 15
        limit = rows[-1][LOCK]
        house.coordinator.data = None
        await house.start()
        assert (await house.cycles(3))[-1][LOCK] == limit


async def test_storage_of_6_9_0_is_read():
    old = {
        "previous_battery_grid_charging": True,
        "battery_grid_charging_changed_at": NOON.isoformat(),
        "battery_grid_charging_locked_threshold": 0.2,
        "grid_tracking_charger_limit": None,
        "grid_tracking_last_adjustment": None,
    }
    house = _House(plugged=True, store=old)
    with isolated_runtime(house.clock):
        await house.start()
        assert house.coordinator.battery_session.charging is True
        assert house.coordinator.car_session.from_grid is False
        await house.cycles(4)
        assert set(old) < set(house.store.data)


@pytest.mark.parametrize("broken", [1, {}, {"limit": "x"}, {"limit": 0.3}])
async def test_a_broken_stored_charge_is_ignored(broken):
    house = _House(plugged=True, store={"car_charge": broken})
    with isolated_runtime(house.clock):
        await house.start()
        assert house.coordinator.car_session.from_grid is False


@pytest.mark.parametrize(("age", "used"), [(1, True), (14, True), (16, False)])
async def test_only_a_fresh_sensor_price_replaces_a_missing_list(age, used):
    house = _House(plugged=False)
    now = house.clock.now.replace(minute=14)
    today = NOON.date()
    with isolated_runtime(house.clock):
        house.clock.set(now)
        house.hass.services._price_book.days.pop(today)
        house.clock.set(now.replace(hour=13))
        await house.start()
        original = house.hass.states.set

        def stamped(entity_id, value, attributes=None):
            original(entity_id, value, attributes)
            state = house.hass.states.get(entity_id)
            state.last_reported = house.clock.now - timedelta(minutes=age)

        house.hass.states.set = stamped
        data = (await house.cycles(1))[0]
    assert data["nordpool_prices_tomorrow"] and not data["nordpool_prices_today"]
    price = data["price_analysis"]["current_price"]
    assert (price is not None) is used


# -- the reserve for load peaks without a smart plan -----------------------------------


def _reserve_house(**config):
    house = _House(plugged=False)
    house.config.update(
        {"smart_charge_enabled": False, "smart_charge_reserve_soc": 20.0, **config}
    )
    return house


LOW = {ENT.soc_victron: 18, ENT.soc_huawei: 60}


@pytest.mark.parametrize("smart", [False, True])
async def test_the_reserve_counts_without_a_plan(smart):
    """Smart on has no plan here: the house history is missing."""
    house = _reserve_house(smart_charge_enabled=smart)
    with isolated_runtime(house.clock):
        await house.start()
        row = (await house.cycles(4, **LOW))[-1]
        assert not row["battery_grid_charging"]
        assert row["battery_reserve_hold"] and row["grid_setpoint"] == 500
        assert "keeping 20% for load peaks" in row["battery_grid_charging_reason"]
        # A peak above the import limit still comes from the battery.
        assert (await house.cycles(2, **{ENT.house: 6000}))[-1]["grid_setpoint"] == 3600
        # The same margin of one point as with a plan.
        row = (await house.cycles(2, **{ENT.house: 500, ENT.soc_victron: 20.5}))[-1]
        assert row["battery_reserve_hold"]
        row = (await house.cycles(2, **{ENT.soc_victron: 22}))[-1]
        assert not row.get("battery_reserve_hold") and row["grid_setpoint"] == 0


async def test_the_reserve_is_never_below_the_battery_minimum():
    house = _reserve_house(smart_charge_reserve_soc=0.0, min_soc_threshold=5.0)
    with isolated_runtime(house.clock):
        await house.start()
        assert not (await house.cycles(3, **LOW))[-1].get("battery_reserve_hold")


async def test_a_manual_charge_and_paid_hours_go_before_the_reserve():
    house = _reserve_house()
    with isolated_runtime(house.clock):
        await house.start()
        await house.cycles(3, **LOW)
        await house.coordinator.async_set_manual_override(
            "battery", True, timedelta(minutes=30), "test"
        )
        row = (await house.cycles(1))[-1]
        assert row["battery_grid_charging"] and row["grid_setpoint"] == 3600
    house = _House(plugged=False, raw=lambda m: -0.5)
    house.config["smart_charge_enabled"] = False
    with isolated_runtime(house.clock):
        await house.start()
        row = (await house.cycles(3, **LOW))[-1]
        assert row["negative_buy_mode_active"] and row["battery_grid_charging"]
        assert not row.get("battery_reserve_hold") and row["grid_setpoint"] == 3600


async def test_an_unknown_main_battery_keeps_no_reserve():
    house = _reserve_house()
    with isolated_runtime(house.clock):
        await house.start()
        row = (
            await house.cycles(
                3, **{ENT.soc_victron: "unavailable", ENT.soc_huawei: 10}
            )
        )[-1]
        assert not row.get("battery_reserve_hold") and row["grid_setpoint"] == 0


async def test_never_charging_still_keeps_the_reserve():
    house = _reserve_house()
    with isolated_runtime(house.clock):
        await house.start()
        await house.coordinator.async_set_manual_override(
            "battery", False, timedelta(hours=9), "test"
        )
        row = (await house.cycles(3, **LOW))[-1]
        assert not row["battery_grid_charging"]
        assert row["battery_reserve_hold"] and row["grid_setpoint"] == 500
        row = (await house.cycles(2, **{ENT.soc_victron: 60}))[-1]
        assert not row["battery_reserve_hold"] and row["grid_setpoint"] == 0


# -- the emergency charge does not switch on and off -----------------------------------


async def test_an_emergency_charge_goes_on_for_three_points():
    house = _House(plugged=False, raw=lambda m: 0.9 if 11 <= m.hour < 14 else 0.1)
    house.config.update({"smart_charge_enabled": False, "emergency_soc_threshold": 5.0})
    levels = [7, 5, 5.5, 5, 6, 7.5, 8, 8.5, 8, 6, 5.5, 5]
    seen = []
    with isolated_runtime(house.clock):
        await house.start()
        for level in levels:
            low = {ENT.soc_victron: level, ENT.soc_huawei: level}
            seen.append((await house.cycles(1, **low))[-1]["battery_grid_charging"])
    #       7      5     5.5   5     6     7.5   8     8.5 and then only at 5 again
    assert seen == [False, True, True, True, True, True, True] + [False] * 4 + [True]


# -- the import limit does not follow a fresh peak -------------------------------------


async def _peak_limits(house, peak, count=1, **states):
    rows = await house.cycles(count, **{ENT.monthly_peak: peak, **states})
    return rows[-1]["monthly_grid_peak"]


async def test_a_fresh_peak_does_not_raise_the_limit():
    house = _House(plugged=False)
    with isolated_runtime(house.clock):
        await house.start()
        assert await _peak_limits(house, 4200) == 4200
        assert await _peak_limits(house, 4800) == 4200
        house.clock.set(house.clock.now + timedelta(hours=6))
        # Rises again: the waiting starts again.
        assert await _peak_limits(house, 6900) == 4200
        house.clock.set(house.clock.now + timedelta(hours=11, minutes=55))
        await house.start()
        assert await _peak_limits(house, 6900) == 4200  # also after a restart
        house.clock.set(house.clock.now + timedelta(minutes=6))
        assert await _peak_limits(house, 6900) == 6900


async def test_an_unknown_peak_changes_nothing():
    house = _House(plugged=False)
    with isolated_runtime(house.clock):
        await house.start()
        assert await _peak_limits(house, 4200) == 4200
        assert await _peak_limits(house, "unavailable") is None
        assert await _peak_limits(house, 4200) == 4200


@pytest.mark.parametrize("stored", [None, 3, {}, {"applied": "x", "seen": 1}])
async def test_the_first_peak_counts_without_a_stored_one(stored):
    house = _House(plugged=False, store={"month_peak": stored})
    with isolated_runtime(house.clock):
        await house.start()
        assert await _peak_limits(house, 4800) == 4800


async def test_the_peak_brake_never_waits_above_the_connection():
    house = _House(plugged=True)
    house.config["max_grid_power"] = 5200
    with isolated_runtime(house.clock):
        await house.start()
        row = (await house.cycles(1, **{ENT.monthly_peak: 7000}))[-1]
    assert row["car_peak_limit_threshold"] == pytest.approx(5200 * 1.05)


class _Peak:
    """The month peak alone, on any date."""

    def __init__(self, coordinator, clock):
        self.coordinator, self.clock = coordinator, clock

    def at(self, day, hour, value, month=1, minute=0):
        moment = datetime(2026, month, day, hour, minute, tzinfo=LOCAL_TZ)
        self.clock.set(moment.astimezone(timezone.utc))
        return self.coordinator.month_peak.settle(value)


@pytest.fixture
async def peak():
    house = _House(plugged=False)
    with isolated_runtime(house.clock):
        await house.start()
        yield _Peak(house.coordinator, house.clock)


@pytest.mark.parametrize("false", [0, 0.0, 300])
async def test_a_false_low_reading_does_not_lower_the_limit(peak, false):
    assert peak.at(14, 12, 4800) == 4800
    assert peak.at(14, 13, false) == 4800
    assert peak.at(14, 14, 4800) == 4800  # and no twelve hours of waiting


async def test_a_sensor_that_starts_with_zero_is_not_the_first_peak(peak):
    assert peak.at(14, 12, 0) == 0
    assert peak.at(14, 12, 4800, minute=1) == 4800


async def test_a_false_high_reading_is_forgotten(peak):
    assert peak.at(14, 12, 4200) == 4200
    assert peak.at(14, 13, 9000) == 4200
    assert peak.at(14, 14, 0) == 4200
    assert peak.at(14, 15, 4200) == 4200
    assert peak.at(16, 12, 4200) == 4200


@pytest.mark.parametrize("last", [4800, 4900])
async def test_the_new_month_starts_low(peak, last):
    """Also when the sensor shows the old month for some minutes."""
    assert peak.at(31, 23, 4800) == 4800
    assert peak.at(1, 0, last, month=2) is None  # the base limit
    assert peak.at(1, 0, 250, month=2, minute=2) == 250
    assert peak.at(1, 1, 0, month=2) == 250
    assert peak.at(1, 18, 3900, month=2) == 250
    assert peak.at(2, 7, 3900, month=2) == 3900


async def test_a_missing_reading_gives_the_base_limit_and_keeps_the_peak(peak):
    assert peak.at(14, 12, 4800) == 4800
    assert peak.at(14, 13, None) is None
    assert peak.at(14, 14, 4800) == 4800  # no twelve hours of waiting


async def test_a_missing_reading_does_not_keep_the_old_month(peak):
    assert peak.at(31, 23, 4800) == 4800
    assert peak.at(1, 3, None, month=2) is None
    assert peak.at(1, 4, 250, month=2) == 250


@pytest.mark.parametrize(("month", "day", "expected"), [(1, 31, 4800), (2, 1, 250)])
async def test_a_restart_knows_the_month(peak, month, day, expected):
    assert peak.at(31, 20, 4800) == 4800
    stored = peak.coordinator.month_peak.to_store()
    house = _House(plugged=False, store={"month_peak": stored})
    await house.start()
    new = _Peak(house.coordinator, peak.clock)
    assert new.at(day, 22, 250, month=month) == expected


@pytest.mark.parametrize("smart", [False, True])
async def test_an_error_in_the_reserve_does_not_stop_the_planner(smart, monkeypatch):
    house = _reserve_house(smart_charge_enabled=smart)
    with isolated_runtime(house.clock):
        await house.start()
        planner = type(house.coordinator._smart_charging_planner)

        def broken(*_args):
            raise ValueError("injected")

        monkeypatch.setattr(planner, "_house_load", broken)
        row = (await house.cycles(3, **LOW))[-1]
        assert row["price_analysis"]["current_price"] is not None
        assert not row.get("battery_reserve_hold") and row["grid_setpoint"] == 0
        monkeypatch.undo()
        assert (await house.cycles(2))[-1]["battery_reserve_hold"]
