"""Release 6.10.3: the start, the car's minimum, a new month, units and an old level."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.electricity_planner as integration
from custom_components.electricity_planner import explanation, month_peak
from custom_components.electricity_planner.binary_sensor import LowPriceBinarySensor
from custom_components.electricity_planner.entity_status import EntityStatusReporter
from custom_components.electricity_planner.helpers import extract_price_from_interval
from tools.offline_replay import reference as R
from tools.offline_replay.reference_scenarios import SCENARIOS
from tools.offline_replay.runtime import ENT, LOCAL_TZ, isolated_runtime

BATTERY, CAR = "battery_grid_charging", "car_grid_charging"
WATT, PERCENT = {"unit_of_measurement": "W"}, {"unit_of_measurement": "%"}


class House:
    """The real coordinator with sensors that are set by hand."""

    def __init__(self, run):
        self.run = run

    @property
    def coordinator(self):
        return self.run.coordinator

    def set(self, unit=None, **states):
        for name, value in states.items():
            default = PERCENT if name.startswith("soc") else WATT
            entity_id = getattr(ENT, name)
            self.run.hass.states.set(entity_id, value, unit or default)
            state = self.run.hass.states.get(entity_id)
            state.last_reported = state.last_updated = self.run.clock.now

    async def update(self, minutes=0.0):
        self.run.clock.set(self.run.clock.now + timedelta(minutes=minutes))
        data = await self.coordinator._async_update_data()
        self.coordinator.data = data
        return data

    def save(self):
        for store in list(R._PENDING.values()):
            store.flush()
        R._PENDING.clear()


@pytest.fixture
async def house():
    run = R.Run(SCENARIOS["force_charge"]())
    with isolated_runtime(run.clock), R._boundaries(run):
        await run.start_planner()
        house = House(run)
        house.set(soc_victron=44, soc_huawei=30, solar=0, house=600, car=0)
        house.set(grid=-600, current_price=0.05, monthly_peak=3100)
        house.set(highest_price=0.4, lowest_price=0.02, next_price=0.05)
        yield house


# -- 1. the start --------------------------------------------------------------

FILES = (
    "car_permissive_mode",
    "manual_overrides",
    "runtime_modes",
    "battery_charging_state",
    "energy_ledger",
    "car_ready",
)


@pytest.mark.parametrize("choice", ["never", "force"])
@pytest.mark.parametrize("file", FILES)
async def test_a_sensor_change_during_the_start_waits(house, monkeypatch, file, choice):
    await house.update()
    if choice == "never":
        await house.coordinator.async_set_manual_override("battery", False, None, "x")
    else:
        await house.coordinator.async_start_force_charge("battery", 90.0, None, "x")
    await house.update()
    house.save()
    ledger = next(name for name in R.MemoryStore.files if name.endswith("ledger"))
    before = json.loads(R.MemoryStore.files[ledger])
    assert before["ledger"]

    run, early = house.run, []
    made = []
    create = R.coordinator_module.ElectricityPlannerCoordinator.__init__

    def init(self, *args, **kwargs):
        create(self, *args, **kwargs)
        made.append(self)

    load = R.MemoryStore.async_load

    async def slow_load(store):
        # Reading a file gives way to other tasks; a sensor changes meanwhile.
        if store.key.endswith(file) and run.tracked:
            early.append(await made[-1]._async_update_data())
        if store._pending is not None:
            return json.loads(json.dumps(store._pending()))
        return await load(store)

    monkeypatch.setattr(
        R.coordinator_module.ElectricityPlannerCoordinator, "__init__", init
    )
    monkeypatch.setattr(R.MemoryStore, "async_load", slow_load)
    run.tracked = []
    await run.start_planner()
    assert early == []
    assert run.tracked, "after the start every change counts again"
    assert house.coordinator.ledger_keeper._ledger_status == "restored"
    house.save()
    data = await house.update()
    house.save()
    assert data[BATTERY] is (choice == "force")
    assert json.loads(R.MemoryStore.files[ledger])["ledger"] == before["ledger"]


async def test_the_setup_listens_only_after_the_first_update(monkeypatch):
    order = []

    class _Coordinator:
        _entity_unsub = None

        def __init__(self, _hass, _entry):
            pass

        async def async_initialize_persistent_state(self):
            order.append("files")

        async def async_config_entry_first_refresh(self):
            order.append("first update")

        def _setup_entity_listeners(self):
            order.append("listen")
            raise RuntimeError("the rest of the setup is not tested here")

    monkeypatch.setattr(integration, "ElectricityPlannerCoordinator", _Coordinator)
    entry = MockConfigEntry(
        domain=integration.DOMAIN, data={}, version=integration.CURRENT_VERSION
    )
    with pytest.raises(RuntimeError):
        await integration.async_setup_entry(SimpleNamespace(data={}), entry)
    assert order == ["files", "first update", "listen"]


# -- 2. the car's minimum ------------------------------------------------------


@pytest.fixture
async def lost(house):
    """The car may charge at this price; the main battery gives no level."""
    house.coordinator.config["min_car_charging_duration"] = 0
    house.set(soc_victron="unavailable", soc_huawei=60)
    await house.coordinator.async_start_force_charge("car", None, None, "x")
    return house


@pytest.mark.parametrize("small_battery", [60, "unavailable"])
async def test_no_minimum_for_the_car_without_room(lost, small_battery):
    lost.set(soc_huawei=small_battery)
    limit = lost.coordinator.decision_engine.grid_charge_limit(3100)
    lost.set(house=limit - 1300)
    data = await lost.update()
    assert data["main_battery_missing"]
    assert (data[CAR], data["charger_limit"], data["grid_setpoint"]) == (False, 0, 0)
    assert "There is no room" not in data["explanation"]["car_now"]
    # Just enough is not enough to start again, or it would switch all the time.
    lost.set(house=limit - 1450)
    assert not (await lost.update(1))[CAR]
    lost.set(house=limit - 1950)
    assert not (await lost.update(1))[CAR]
    # A short pause in the house load does not start it either.
    lost.set(house=limit - 1450)
    assert not (await lost.update(3))[CAR]
    lost.set(house=limit - 1950)
    data = await lost.update(1)
    assert not data[CAR] and data["car_room_is_back"]
    for _ in range(4):
        assert not (await lost.update(1))[CAR]
    data = await lost.update(1)
    assert data[CAR] and data["charger_limit"] == 1950
    lost.set(house=limit - 1450)
    data = await lost.update(1)
    assert data[CAR] and data["charger_limit"] == 1450


async def test_an_unknown_house_load_is_not_free_room(lost):
    lost.set(house="unavailable")
    data = await lost.update()
    assert (data[CAR], data["charger_limit"]) == (False, 0)


async def test_the_automatic_car_stops_as_well_and_the_page_says_why(house):
    house.set(soc_victron="unavailable", soc_huawei=60, house=9000)
    house.coordinator.config["average_threshold"] = None
    engine = house.coordinator.decision_engine
    data = {
        "current_price": 0.05,
        "highest_price": 0.4,
        "lowest_price": 0.02,
        "battery_soc": [{"entity_id": ENT.soc_huawei, "soc": 60}],
        "main_battery_missing": True,
        "house_consumption": 9000,
        "solar_production": 0,
        "has_min_charging_window": True,
        "average_threshold": 0.2,
    }
    decision = await engine.evaluate_charging_decision(data)
    assert (decision[CAR], decision["car_grid_import_allowed"]) == (False, False)
    assert decision["charger_limit"] == 0 and decision["car_no_room"]
    data["house_consumption"] = 500
    for _ in range(5):
        decision = await engine.evaluate_charging_decision(data)
        assert not decision[CAR]
        house.run.clock.set(house.run.clock.now + timedelta(minutes=1))
    decision = await engine.evaluate_charging_decision(data)
    assert decision[CAR] and decision["charger_limit"] >= 1400
    assert "car_no_room" not in decision


async def _room_for(lost, watts):
    limit = lost.coordinator.decision_engine.grid_charge_limit(3100)
    lost.set(house=limit - watts)


async def test_the_five_minutes_of_room_are_without_a_gap(lost):
    await _room_for(lost, 1000)
    assert not (await lost.update())[CAR]
    await _room_for(lost, 2200)
    assert not (await lost.update(1))[CAR]
    await lost.coordinator.async_stop_force_charge("car")
    lost.set(current_price=0.9)
    for _ in range(6):
        assert not (await lost.update(1))[CAR]
    await lost.coordinator.async_start_force_charge("car", None, None, "x")
    assert not (await lost.update(1))[CAR]


async def _waits_five_minutes(lost):
    """Room or permission has just come back: the five minutes start here."""
    for minute in range(5):
        assert not (await lost.update(1 if minute else 0.5))[CAR], minute
    assert (await lost.update(1))[CAR]


async def test_one_refused_look_starts_the_five_minutes_again(lost):
    """A high price, seen once, while the car waits for room."""
    await _room_for(lost, 1000)
    await lost.update()
    await _room_for(lost, 2200)
    for _ in range(4):
        assert not (await lost.update(1))[CAR]
    await lost.coordinator.async_stop_force_charge("car")
    lost.set(current_price=0.9)
    assert not (await lost.update(0.5))[CAR]
    await lost.coordinator.async_start_force_charge("car", None, None, "x")
    await _waits_five_minutes(lost)


async def test_a_force_waits_only_once_while_the_price_refuses_the_car(lost):
    """The automatic "no" of the same update does not count against the owner."""
    lost.set(current_price=0.9)
    await _room_for(lost, 1000)
    await lost.update()
    await _room_for(lost, 2200)
    await _waits_five_minutes(lost)


async def _automatic(lost):
    """The price allows the car; nothing is forced."""
    await lost.coordinator.async_stop_force_charge("car")
    lost.coordinator.config.update(price_threshold=0.5, use_average_threshold=False)
    lost.coordinator.decision_engine.refresh_settings(lost.coordinator.config)
    lost.set(current_price=0.01)
    await _room_for(lost, 1000)
    data = await lost.update()
    assert data.get("car_no_room"), data["car_grid_charging_reason"]
    await _room_for(lost, 2200)


@pytest.mark.parametrize("typed", [None, 0])
async def test_a_no_of_the_owner_starts_the_five_minutes_again(lost, typed):
    """The automatic decision still allows the car; what the owner says counts."""
    await _automatic(lost)
    for _ in range(4):
        assert not (await lost.update(1))[CAR]
    await lost.coordinator.async_set_manual_override(
        "car", False, None, "x", charger_limit=typed
    )
    assert not (await lost.update(0.5))[CAR]
    await lost.coordinator.async_clear_manual_override("car")
    if typed is not None:
        await lost.coordinator.async_clear_manual_override("charger_limit")
    await _waits_five_minutes(lost)


async def test_zero_typed_watts_start_the_five_minutes_again(lost):
    await _automatic(lost)
    for _ in range(4):
        assert not (await lost.update(1))[CAR]
    await lost.coordinator.async_set_manual_override(
        "charger_limit", None, None, "x", charger_limit=0
    )
    assert not (await lost.update(0.5))[CAR]
    await lost.coordinator.async_clear_manual_override("charger_limit")
    await _waits_five_minutes(lost)


async def test_never_charge_for_the_battery_does_not_hold_the_car(lost):
    """The battery's choice looks at the car again: waiting is not a "no"."""
    await _automatic(lost)
    await lost.coordinator.async_set_manual_override("battery", False, None, "x")
    await _waits_five_minutes(lost)


async def test_a_look_without_a_price_starts_the_five_minutes_again(lost, monkeypatch):
    await _automatic(lost)
    for _ in range(4):
        assert not (await lost.update(1))[CAR]
    read = lost.coordinator._fetch_all_data

    async def without_price():
        return {**await read(), "current_price": None}

    with monkeypatch.context() as patch:
        patch.setattr(lost.coordinator, "_fetch_all_data", without_price)
        data = await lost.update(0.5)
    assert "No current price" in data["car_grid_charging_reason"]
    await _waits_five_minutes(lost)


async def test_one_look_without_room_starts_the_five_minutes_again(lost):
    await _room_for(lost, 1000)
    await lost.update()
    await _room_for(lost, 2200)
    for _ in range(4):
        assert not (await lost.update(1))[CAR]
    await _room_for(lost, 1850)
    assert not (await lost.update(0.5))[CAR]
    await _room_for(lost, 2200)
    await _waits_five_minutes(lost)


async def test_a_car_with_a_low_maximum_starts_again(lost):
    lost.coordinator.config["max_car_power"] = 1800
    lost.coordinator.decision_engine.refresh_settings(lost.coordinator.config)
    await _room_for(lost, 1000)
    assert not (await lost.update())[CAR]
    await _room_for(lost, 3000)
    for _ in range(5):
        data = await lost.update(1)
        assert not data[CAR]
    data = await lost.update(1)
    assert data[CAR] and data["charger_limit"] == 1800


async def test_after_a_restart_the_car_waits_for_room_that_lasts(lost):
    await _room_for(lost, 3000)
    assert not (await lost.update())[CAR]
    for _ in range(4):
        assert not (await lost.update(1))[CAR]
    assert (await lost.update(1))[CAR]


async def test_three_phases_need_three_times_the_power(lost):
    phases = {f"phase_{n}": {"car_entity": f"sensor.car_{n}"} for n in (1, 2, 3)}
    config = {**lost.coordinator.config, "phase_mode": "three_phase", "phases": phases}
    lost.coordinator.decision_engine.refresh_settings(config)
    limits = lost.coordinator.decision_engine._charger_limit
    limits._no_room = False
    assert limits._still_no_room(4100)
    assert limits._enough_to_start == 4700


@pytest.mark.parametrize("held_at_zero", [False, True])
async def test_the_meter_leaves_the_car_too_little(lost, held_at_zero):
    """The feedback of the meter comes last; it may not go below the minimum."""
    config = lost.coordinator.config
    config["grid_import_negative_feedback"] = True
    lost.coordinator.decision_engine.refresh_settings(config)
    limits = lost.coordinator.decision_engine._charger_limit
    limits._no_room = False
    await _room_for(lost, 2500)
    assert (await lost.update())[CAR]
    lost.set(car=2500, grid=-6500)
    seen = []
    if held_at_zero:
        lost.coordinator.grid_feedback.charger_limit = 0
    for _ in range(5):
        data = await lost.update(1)
        seen.append(data["charger_limit"])
        assert data["charger_limit"] == 0 or data["charger_limit"] >= 1400
        assert data[CAR] is (data["charger_limit"] > 0)
    # It does not come back within the five minutes.
    assert seen[seen.index(0) :] == [0] * (5 - seen.index(0))
    assert (data["grid_setpoint"], data["grid_components"]["car"]) == (0, 0)


async def test_typed_car_power_stays_behind_the_room(lost):
    limits = lost.coordinator.decision_engine._charger_limit
    limits._no_room = False
    await _room_for(lost, 3000)
    await lost.coordinator.async_set_manual_override(
        "car", True, None, "x", charger_limit=1000
    )
    data = await lost.update()
    # Typed by hand counts as typed, also below the usual minimum ...
    assert data[CAR] and data["charger_limit"] == 1000
    await _room_for(lost, 900)
    data = await lost.update(1)
    # ... but never without room.
    assert (data[CAR], data["charger_limit"]) == (False, 0)


# -- 3. a new month ------------------------------------------------------------


@pytest.fixture
def local_time():
    before = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(LOCAL_TZ)
    yield
    dt_util.set_default_time_zone(before)


@pytest.fixture
def peak(monkeypatch, local_time):
    clock = SimpleNamespace(now=None)
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock.now)
    peaks = SimpleNamespace(peak=month_peak.MonthPeak())

    def at(text, value):
        moment = datetime.fromisoformat(text).replace(tzinfo=LOCAL_TZ)
        clock.now = moment.astimezone(timezone.utc)
        return peaks.peak.settle(value)

    peaks.at = at
    return peaks


def _december(peak, value=5200):
    assert peak.at("2026-12-31 22:00", value) == value


@pytest.mark.parametrize("reset", ["00:05", "00:31", "03:00", "11:00", "23:50"])
def test_new_year_with_a_late_meter(peak, reset):
    _december(peak)
    for hour in range(24):
        for minute in (0, 29, 31):
            time = f"{hour:02d}:{minute:02d}"
            if time >= reset:
                break
            assert peak.at(f"2027-01-01 {time}", 5200) is None, time
    assert peak.at(f"2027-01-01 {reset}", 500) == 500
    assert peak.at("2027-01-02 12:00", 500) == 500


def test_a_late_higher_report_of_december_does_not_count(peak):
    _december(peak, 7600)
    assert peak.at("2027-01-01 00:31", 8200) is None
    assert peak.at("2027-01-01 00:32", 500) == 500
    assert peak.at("2027-01-01 18:00", 500) == 500


def test_a_december_rise_that_waits_does_not_settle_in_january(peak):
    _december(peak)
    assert peak.at("2026-12-31 23:00", 6000) == 5200
    for hour in (1, 11, 13, 23):
        assert peak.at(f"2027-01-01 {hour:02d}:00", 6000) is None
    assert peak.at("2027-01-01 23:30", 300) == 300


def test_a_zero_after_a_restart_does_not_let_december_back(peak):
    _december(peak)
    assert peak.at("2027-01-01 01:00", 0) == 0
    restarted = month_peak.MonthPeak()
    restarted.restore(json.loads(json.dumps(peak.peak.to_store())))
    peak.peak = restarted
    for text in ("2027-01-01 01:01", "2027-01-01 14:00", "2027-01-02 14:00"):
        assert peak.at(text, 5200) == 0
    assert peak.at("2027-01-02 15:00", 2100) == 0
    # The second, different reading: from now on the old value is a value like any other.
    assert peak.at("2027-01-02 16:00", 5200) == 0
    assert peak.at("2027-01-03 04:01", 5200) == 5200


def _restart(peak):
    restarted = month_peak.MonthPeak()
    restarted.restore(json.loads(json.dumps(peak.peak.to_store())))
    peak.peak = restarted


@pytest.mark.parametrize("restarts", [False, True])
def test_a_real_peak_equal_to_the_old_one_counts(peak, restarts):
    _december(peak)
    assert peak.at("2027-01-01 01:00", 0) == 0
    for text, value in (
        ("2027-01-05 18:00", 0),
        ("2027-01-06 05:59", 0),
        ("2027-01-06 06:01", 5200),
    ):
        if restarts:
            _restart(peak)
        assert peak.at(text, 5200) == value, text


_EQUAL_LATE = [
    ("01-01 00:01", None, None),
    ("01-01 01:00", 5200, None),
    ("01-01 09:00", 0, 0),
    ("01-01 10:00", 5200, 0),
    ("01-02 08:59", 5200, 0),
    ("01-02 09:00", 5200, 0),
    ("01-02 20:59", 5200, 0),
    ("01-02 21:00", 5200, 5200),
    ("01-31 20:00", 5200, 5200),
]
_EQUAL_EARLY = [
    ("01-01 00:00", 0, 0),
    ("01-01 01:00", 5200, 0),
    ("01-01 23:59", 5200, 0),
    ("01-02 00:00", 5200, 0),
    ("01-02 12:00", 5200, 5200),
]


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("readings", [_EQUAL_LATE, _EQUAL_EARLY])
def test_a_real_peak_equal_to_the_old_one_is_doubted_for_a_day(
    peak, readings, restarts
):
    """Also when it never changes: a day of doubt, then the usual waiting time."""
    _december(peak)
    for text, value, applied in readings:
        if restarts:
            _restart(peak)
        assert peak.at(f"2027-{text}", value) == applied, text


@pytest.mark.parametrize("restarts", [False, True])
def test_the_doubt_ends_with_a_reading_every_minute(peak, restarts):
    _december(peak)
    assert peak.at("2027-01-01 00:00", 0) == 0
    for minute in range(1, 40 * 60):
        if restarts and minute % 97 == 0:
            _restart(peak)
        day, rest = divmod(minute, 24 * 60)
        text = f"2027-01-{1 + day:02d} {rest // 60:02d}:{rest % 60:02d}"
        assert peak.at(text, 5200) == (5200 if minute >= 36 * 60 else 0), text
        assert peak.peak.doubts() is (minute < 24 * 60), text


def test_two_old_values_in_turns_are_doubted_for_a_day_together(peak):
    _december(peak)
    assert peak.at("2026-12-31 23:00", 6000) == 5200
    assert peak.at("2027-01-01 01:00", 0) == 0
    for hour in range(2, 25):
        day, rest = divmod(hour, 24)
        value = 6000 if hour % 2 else 5200
        assert peak.at(f"2027-01-{1 + day:02d} {rest:02d}:00", value) == 0
    assert peak.at("2027-01-02 01:00", 6000) == 0
    assert peak.at("2027-01-02 13:00", 6000) == 6000


async def test_the_page_says_that_the_peak_is_doubted(house, local_time):
    house.set(monthly_peak=5200)
    house.run.clock.set(datetime(2026, 12, 31, 23, 58, tzinfo=LOCAL_TZ))
    await house.update()
    house.set(monthly_peak=0)
    assert (await house.update(4))["explanation"]["warning"] is None
    house.set(monthly_peak=5200)
    page = (await house.update(1))["explanation"]
    assert page["warning"] == "The month peak is exactly that of last month"
    assert page["warning_action"] == (
        "It may be an old reading. If it stays, it counts 36 hours after the meter "
        "started again."
    )
    page = (await house.update(24 * 60))["explanation"]
    assert page["warning"] != "The month peak is exactly that of last month"


def test_a_meter_that_never_shows_a_lower_peak(peak):
    """The starting value counts all month, and the page says it."""
    _december(peak)
    assert not peak.peak.waits()
    for text in ("01 00:31", "01 11:59", "01 12:00", "02 12:00", "20 12:00"):
        assert peak.at(f"2027-01-{text}", 5200) is None
        assert peak.peak.waits() is (text not in ("01 00:31", "01 11:59")), text
    assert peak.at("2027-01-21 12:00", 5900) is None
    assert peak.at("2027-01-29 12:00", 5900) is None
    assert peak.at("2027-02-01 00:20", 300) == 300
    assert not peak.peak.waits()


def test_a_lower_value_of_december_does_not_stay(peak):
    """A wrong proof gives way to every better one."""
    _december(peak)
    assert peak.at("2027-01-01 00:10", 5100) == 5100
    assert peak.at("2027-01-01 00:20", 5200) == 5100
    assert peak.at("2027-01-01 15:00", 5200) == 5100
    assert peak.at("2027-01-01 15:15", 300) == 300
    assert peak.at("2027-01-01 15:20", 5200) == 300


@pytest.mark.parametrize("value", [5200, 300])
def test_without_a_known_month_the_first_day_proves_nothing(peak, value):
    """First start, or a lost file, on the first of the month."""
    assert peak.at("2027-01-01 00:10", 5200) is None
    assert peak.at("2027-01-01 00:31", 5200) is None
    assert peak.at("2027-01-01 23:00", value) == (None if value == 5200 else 300)


def test_without_a_known_month_a_later_day_counts(peak):
    assert peak.at("2027-01-02 00:01", 3300) == 3300


_NIGHT = [
    ("2026-12-31 23:29", 5200, 5200),
    ("2026-12-31 23:59", 5200, 5200),
    ("2027-01-01 00:00", 5200, None),
    ("2027-01-01 00:01", None, None),
    ("2027-01-01 00:14", 5200, None),
    ("2027-01-01 00:31", 5200, None),
    ("2027-01-01 03:00", 0, 0),
    ("2027-01-01 03:01", 5200, 0),
    ("2027-01-01 03:16", 700, 0),
    ("2027-01-01 15:17", 700, 700),
]


@pytest.mark.parametrize("restart", range(-1, len(_NIGHT)))
def test_new_year_with_a_restart_before_every_reading(peak, restart):
    for index, (text, measured, applied) in enumerate(_NIGHT):
        if index == restart or restart == -1:
            _restart(peak)
        assert peak.at(text, measured) == applied, text


@pytest.mark.parametrize(
    "bad",
    [
        {"rose_at": "2026-02-31T02:00:00+00:00"},
        {"rose_at": 5},
        {"applied": float("nan")},
        {"month": None},
        {"old": [None]},
        {"old": 5},
    ],
)
def test_a_damaged_month_peak_is_not_taken_over(peak, bad):
    stored = {"applied": 1, "seen": 1, "rose_at": None, "month": "2026-12", **bad}
    with pytest.raises((TypeError, ValueError)):
        peak.peak.restore(stored)
    assert peak.peak.applied is None


def test_an_older_version_reads_the_same_file(peak):
    _december(peak)
    stored = peak.peak.to_store()
    assert set(stored) == {"applied", "seen", "rose_at", "month"}


async def test_the_import_limit_on_new_year(house):
    house.set(monthly_peak=6900)
    house.run.clock.set(datetime(2026, 12, 31, 22, tzinfo=LOCAL_TZ))
    base = house.coordinator.decision_engine.grid_charge_limit(None)

    async def limit():
        data = await house.update()
        return house.coordinator.decision_engine.grid_charge_limit(
            data["monthly_grid_peak"]
        )

    assert await limit() > base
    for day, hour, minute in ((31, 23, 31), (1, 0, 5), (1, 0, 31), (1, 9, 0)):
        moment = datetime(2026 + (day == 1), 12 if day == 31 else 1, day, hour, minute)
        house.run.clock.set(moment.replace(tzinfo=LOCAL_TZ))
        assert await limit() == base, moment


# -- 4. units and signs --------------------------------------------------------


@pytest.mark.parametrize("name", ["house", "solar", "car", "grid", "monthly_peak"])
async def test_kilowatts_are_the_same_as_watts(house, name):
    values = {"house": 2500, "solar": 3000, "car": 1800, "grid": -2400}
    house.set(**values)
    watts = deepcopy(await house.update())
    value = {**values, "monthly_peak": 3100}[name]
    house.set({"unit_of_measurement": "kW"}, **{name: value / 1000})
    kilowatts = await house.update()
    for key in (
        "house_consumption",
        "solar_production",
        "solar_surplus",
        "car_charging_power",
        "grid_power",
        "monthly_grid_peak",
        "charger_limit",
        "grid_setpoint",
    ):
        assert kilowatts[key] == watts[key], key


@pytest.mark.parametrize(
    ("name", "value", "unit"),
    [
        ("house", -4000, WATT),
        ("house", 4, {}),
        ("house", 4, {"unit_of_measurement": "kWh"}),
        ("solar", 4000, {"friendly_name": "no unit"}),
        ("solar", -4000, WATT),
    ],
)
async def test_an_impossible_reading_is_no_sun_surplus(
    house, caplog, name, value, unit
):
    house.set(house=500, solar=3000 if name == "house" else 0)
    house.set(unit or {"friendly_name": "no unit"}, **{name: value})
    data = await house.update()
    assert data["solar_surplus"] == 0
    await house.update()
    assert caplog.text.count("is not used") == 1


def _watts(value, unit="W", signed=False):
    state = SimpleNamespace(attributes={"unit_of_measurement": unit})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _id: state))
    reporter = EntityStatusReporter(SimpleNamespace(hass=hass))
    return reporter.as_watts("sensor.x", value, signed)


def test_watts():
    assert _watts(1.5, "kW") == 1500 and _watts(0.002, "MW") == 2000
    assert _watts(-1.5, "kW", signed=True) == -1500
    assert _watts(-1.5, "kW") is None
    assert _watts(-3.0) == 0  # a sensor at rest
    assert _watts(5.0, None) is None and _watts(5.0, None, signed=True) is None
    assert _watts(None) is None
    assert _watts(1234.56) == 1234.56


# -- 5. an old battery level ---------------------------------------------------


async def _force(house):
    await house.coordinator.async_start_force_charge("battery", 90.0, None, "x")
    return await house.update()


async def _hours(house, hours):
    """Update every minute; return the last result and the energy that went in."""
    kwh = 0.0
    for _ in range(round(hours * 60)):
        data = await house.update(1)
        if not data[BATTERY]:
            break
        kwh += 3.0 / 60
    return data, kwh


async def _charging(house):
    """Three kilowatts go into the battery, "never charge" waits behind the force."""
    await house.update()
    await house.coordinator.async_set_manual_override("battery", False, None, "x")
    house.set(grid=-3600, house=600)
    assert (await _force(house))[BATTERY]
    capacities = house.coordinator.config["battery_capacities"]
    return max(capacities.values())


async def test_an_old_level_pauses_a_forced_charge(house):
    capacity = await _charging(house)
    data, kwh = await _hours(house, 6)
    assert kwh == pytest.approx(0.1 * capacity, abs=0.11)
    assert (data[BATTERY], data["grid_setpoint"]) == (False, 0)
    page = data["explanation"]
    assert page["why"] == (
        "Your forced charge is paused: the battery level is old. "
        "It did not move while the battery charged."
    )
    assert page["next"] == "Goes on when the battery level moves again"
    assert "Until then nothing is bought for the battery." in page["next_detail"]
    assert not (await house.update(60))[BATTERY]
    house.set(soc_victron=46)
    data = await house.update(1)
    assert data[BATTERY] and data["grid_setpoint"] > 0


async def test_without_a_meter_the_asked_power_counts(house):
    await _charging(house)
    house.set(grid="unavailable")
    data, kwh = await _hours(house, 6)
    assert not data[BATTERY] and kwh > 0


async def test_a_restart_does_not_forget_the_old_level(house):
    await _charging(house)
    data, first = await _hours(house, 0.7)
    assert data[BATTERY]
    await asyncio.sleep(0)  # the write is a task of its own
    house.save()
    await house.run.start_planner()
    data, second = await _hours(house, 6)
    assert not data[BATTERY]
    capacity = max(house.coordinator.config["battery_capacities"].values())
    # The part since the last write is counted twice at most: a fifth.
    assert first + second <= 0.12 * capacity + 0.11
    await asyncio.sleep(0)
    house.save()
    await house.run.start_planner()
    for _ in range(3):
        data = await house.update(1)
        assert (data[BATTERY], data["grid_setpoint"]) == (False, 0)
    house.set(soc_victron=46)
    assert (await house.update(1))[BATTERY]


async def test_the_power_of_the_car_is_not_the_battery(house):
    """Not known what the car takes: only what was asked for the battery counts."""
    force = house.coordinator.force
    data = await house.update()
    house.coordinator.config["car_charging_power_entity"] = ENT.car
    data.update(grid_power=-3600, house_consumption=600, solar_production=0)
    data["car_charging_power"] = None
    assert force._battery_power(data) is None
    house.coordinator.data = {"grid_setpoint": 3600, "grid_components": {"battery": 0}}
    record, now = {}, house.run.clock.now
    for minute in range(600):
        moment = now + timedelta(minutes=minute)
        assert not force._level_is_old(record, 44.0, data, moment)[0]


async def test_what_the_other_battery_takes_does_not_count(house):
    await _charging(house)
    small = house.coordinator.config["battery_capacities"][ENT.soc_huawei]
    level = 30.0
    for _ in range(120):
        level += 2.8 / 60 / small * 100
        house.set(soc_huawei=min(100, round(level)))
        data = await house.update(1)
        if level < 100:
            assert data[BATTERY], level


async def test_a_slow_charge_near_full_goes_on(house):
    """Near full a level may stand still for three hours at 400 W."""
    await _charging(house)
    house.set(soc_victron=89, grid=-1000)
    data, _ = await _hours(house, 3)
    assert data[BATTERY]


async def test_a_level_that_moves_goes_on(house):
    await _charging(house)
    for step in range(20):
        house.set(soc_victron=45 + step)
        assert (await _hours(house, 0.5))[0][BATTERY]


# -- 6. the texts --------------------------------------------------------------

spoken = pytest.mark.usefixtures("local_time")

EVENING = datetime(2026, 12, 30, 23, 0, tzinfo=LOCAL_TZ)


def _explain(monkeypatch, prices=None, **data):
    monkeypatch.setattr(
        explanation.dt_util, "utcnow", lambda: EVENING.astimezone(timezone.utc)
    )
    planner = SimpleNamespace(
        schedule={"rows": [], "prices": prices} if prices else None,
        setting=lambda _key: 100.0,
    )
    coordinator = SimpleNamespace(
        config={},
        car_ready=SimpleNamespace(
            enabled=False, _state=lambda _k: None, _reading=lambda _k: None
        ),
        _smart_charging_planner=planner,
        smart_charge_setting=lambda _key: 100.0,
    )
    plan = {
        "enabled": True,
        "available": True,
        "charge": False,
        "battery_soc": 47.0,
        "planned_slots": 0,
        "known_until": "2027-01-01T00:00:00+01:00",
        **data.pop("plan", {}),
    }
    return explanation.PlanExplainer(coordinator).build(
        {
            "price_analysis": {"data_available": True, "current_price": 0.21},
            "smart_charge_plan": plan,
            "grid_power": -2400,
            "solar_production": 0,
            "house_consumption": 900,
            **data,
        }
    )


def _prices(cheapest, with_losses, dearest_hour, dearest):
    return dict(
        cheapest=cheapest,
        with_losses=with_losses,
        dearest_hour=dearest_hour,
        dearest=dearest,
    )


@spoken
def test_no_charge_with_the_reason_in_numbers(monkeypatch):
    out = _explain(monkeypatch, _prices(0.188, 0.26, 0.236, 0.239))
    assert out["next"] == "No grid charging until 24:00 tomorrow"
    assert out["next_detail"] == (
        "Cheapest power 19 cent, with losses and wear 26 cent. Dearest hour 24 cent."
    )


@spoken
def test_no_charge_with_one_price_list(monkeypatch):
    out = _explain(
        monkeypatch,
        _prices(0.188, 0.26, 0.2596, 0.2596),
        plan={"known_until": "2026-12-31T00:00:00+01:00"},
    )
    assert out["next"] == "No grid charging until 24:00 today"
    assert "wear 26.0 cent. Dearest hour almost the same." in out["next_detail"]


@spoken
def test_two_prices_that_look_the_same(monkeypatch):
    out = _explain(monkeypatch, _prices(0.188, 0.24002, 0.24001, 0.24001))
    assert out["next_detail"].endswith("24.0 cent. Dearest hour almost the same.")


@pytest.mark.parametrize(
    ("plan", "end"),
    [
        ({}, "With the expected sun and house use that saves nothing."),
        ({"battery_soc": 98.0}, "The battery is full enough."),
        ({"planned_slots": 1}, "Dearest hour 30 cent."),
    ],
)
@spoken
def test_a_dear_hour_is_never_given_as_the_reason_when_it_would_pay(
    monkeypatch, plan, end
):
    out = _explain(monkeypatch, _prices(0.10, 0.15, 0.30, 0.31), plan=plan)
    assert out["next_detail"].endswith(end)


@spoken
def test_no_numbers_known(monkeypatch):
    out = _explain(monkeypatch, plan={"known_until": None})
    assert out["next"] == "No grid charging planned"
    assert out["next_detail"] == "It does not pay with the prices known."


@pytest.mark.parametrize(
    ("setpoint", "expires", "why"),
    [
        (2400, "2026-12-31T00:30:00+00:00", "2.4 kW from the grid, until 01:30."),
        (2400, None, "2.4 kW from the grid."),
        (0, None, "no power from the grid."),
        (-1000, None, "1.0 kW to the grid."),
    ],
)
@spoken
def test_grid_power_set_by_hand(monkeypatch, setpoint, expires, why):
    out = _explain(
        monkeypatch,
        _prices(0.188, 0.26, 0.236, 0.239),
        grid_setpoint=setpoint,
        manual_overrides={"grid_setpoint": {"value": setpoint, "expires_at": expires}},
    )
    assert out["why"] == f"Set by hand: {why}"
    assert out["mode"] == "by_hand"
    assert out["next"].endswith("the planner decides again")


@spoken
def test_grid_power_set_by_hand_while_never_charge_is_on(monkeypatch):
    never = {"value": False, "expires_at": None}
    typed = {"value": 2400, "expires_at": "2026-12-31T00:30:00+00:00"}
    out = _explain(
        monkeypatch,
        grid_setpoint=2400,
        manual_overrides={BATTERY: never, "grid_setpoint": typed},
    )
    assert out["why"] == "Set by hand: 2.4 kW from the grid, until 01:30."
    # Afterwards the planner does not decide: "never charge" still counts.
    assert out["next"] == "No charging from the grid"


async def test_the_numbers_come_from_the_plan_itself(house):
    planner = house.coordinator._smart_charging_planner
    start = datetime(2026, 12, 30, 23, tzinfo=timezone.utc)
    slots = [
        (start + timedelta(minutes=15 * i), None, price, 0.0)
        for i, price in enumerate([0.20, 0.30, 0.20, 0.20, 0.24, 0.24, 0.24, 0.24])
    ]
    params = SimpleNamespace(wear_cost=0.02, efficiency=0.8)
    numbers = planner._price_summary(slots, params)
    assert numbers == {
        "cheapest": 0.20,
        "with_losses": pytest.approx(0.275),
        "dearest": 0.30,
        "dearest_hour": pytest.approx(0.24),
    }


# -- 7. small ones -------------------------------------------------------------


@pytest.mark.parametrize("bad", ["nan", float("nan"), "inf", float("-inf")])
def test_a_price_that_is_no_number(bad):
    assert extract_price_from_interval({"value": bad}) is None
    assert extract_price_from_interval({"value": bad, "price": "12.5"}) == 12.5


async def test_the_emergency_flag_follows_the_rule(house):
    from custom_components.electricity_planner.sensor import DecisionDiagnosticsSensor

    check = DecisionDiagnosticsSensor._check_emergency_override
    config = {"emergency_soc_threshold": 15}
    for level, active in ((14.9, True), (15, True), (15.1, False)):
        assert check(None, {"average_soc": level}, config) is active


def test_the_price_ratio_is_filled():
    sensor = LowPriceBinarySensor.__new__(LowPriceBinarySensor)
    for limit, ratio in ((0.05, 0.6), (0, None), (None, None)):
        price = {"current_price": 0.03, "price_threshold": limit}
        sensor.coordinator = SimpleNamespace(data={"price_analysis": price})
        assert sensor.extra_state_attributes["price_ratio"] == ratio
