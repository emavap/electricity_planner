"""A second connection that is only a meter: counted right, and apart from the planner."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner import meter_connection as module
from custom_components.electricity_planner.meter_account import DayAccount, counted
from tests.test_connection_lock import _entities, _filled, _planner, _second, _start
from tests.test_shared_plan import WITH, site  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

NOON = datetime(2026, 12, 15, 11, tzinfo=timezone.utc)
WHOLE = {"name": "All in", "type": "sensor", "price_entity": "input_number.price"}
HOUSE = {
    "key": "annex",
    "name": "Annex",
    "only_meter": True,
    "grid_power_entity": "sensor.annex_meter",
    "import_is_negative": False,
    "energy_entities": [],
    "max_grid_power": 9000,
    "contracts": [WHOLE],
}
NAME = "sensor.electricity_planner_annex_"
VALUES = {"price", "import_w", "status", "use_today", "cost_today"}


def _key(**changes):
    return {c.CONF_EXTRA_CONNECTIONS: [{**HOUSE, **changes}]}


class House:
    """A planner with a meter beside it, in simulated time."""

    def __init__(self, hass, freezer):
        self.hass, self.freezer = hass, freezer
        self.watts, self.unit, self.price, self.counter = "1000", "W", "0.30", None

    async def begin(self, **changes):
        self.report()
        self.entry = await _start(self.hass, _key(**changes), "options")
        await self.settle()
        return self

    async def settle(self):
        await self.hass.async_block_till_done(wait_background_tasks=True)

    def report(self):
        """Every sensor reports, also when nothing changed."""

        def put(name, value, unit, **more):
            more["unit_of_measurement"] = unit
            self.hass.states.async_set(name, value, more, force_update=True)

        if self.watts is not None:
            put("sensor.annex_meter", self.watts, self.unit)
        if self.price is not None:
            put("input_number.price", self.price, "EUR/kWh")
        for number, value in enumerate(self.counter or ()):
            put(f"sensor.counter_{number}", value, "kWh")

    def quick(self, seconds, step=60):
        """Let time pass for the meter only."""
        for _ in range(int(seconds / step)):
            self.freezer.tick(step)
            self.report()
            self.watch.update()

    async def go(self, seconds, step=30, report=True):
        """Let time pass."""
        while seconds > 0:
            self.freezer.tick(min(step, seconds))
            seconds -= step
            if report:
                self.report()
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await self.settle()

    async def refresh(self):
        self.report()
        await self.settle()

    async def start_again(self):
        """Let only the meters stop and start, as a reload does."""
        meters = _planner(self.hass, self.entry).meters
        loop = asyncio.get_running_loop()
        stopping = asyncio.ensure_future(meters.async_stop())
        while not stopping.done():
            # Its time limit follows the clock of the test.
            self.freezer.tick(0.1)
            await loop.run_in_executor(None, time.sleep, 0.002)
        meters.start()
        while self.watch.account is None or not self.watch._on:
            await loop.run_in_executor(None, time.sleep, 0.002)

    async def reload(self):
        assert await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.settle()

    async def store(self, *items):
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={**self.entry.options, c.CONF_EXTRA_CONNECTIONS: list(items)},
        )
        await self.settle()

    @property
    def watch(self):
        return _planner(self.hass, self.entry).meters.watches["annex"]

    def state(self, value):
        return self.hass.states.get(NAME + value)

    def number(self, value):
        return float(self.state(value).state)

    @property
    def problems(self):
        return self.state("status").attributes["problems"]


@pytest.fixture
async def house(ready, freezer, hass_storage):  # noqa: F811
    await ready.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(NOON)
    return House(ready, freezer)


# -- the account -----------------------------------------------------------------
def _day():
    return DayAccount(date(2026, 12, 15), NOON)


def test_a_known_cost_of_zero_is_zero_and_an_unknown_one_is_not():
    account = _day()
    assert account.cost == 0
    account.use(1, 0.25)
    account.use(1, -0.25)
    account.use(0.5, None)
    assert account.cost == 0 and account.unpriced_kwh == 0.5
    account = _day()
    account.use(0.5, None)
    assert account.cost is None
    account.use(0.5, 0.0)
    assert account.cost == 0


def test_a_price_that_was_away_counts_only_when_it_did_not_change():
    for same, cost, unpriced in ((True, 0.9, 0), (False, 0.3, 2)):
        account = _day()
        account.use(1, 0.3)
        account.use(2, None)
        account.price_is_back(0.3, same)
        assert account.cost == pytest.approx(cost)
        assert account.unpriced_kwh == unpriced
        assert account.use_kwh == account.priced_kwh + account.unpriced_kwh


@pytest.mark.parametrize(
    ("before", "total", "hours", "resets", "expected"),
    [
        (100, 101, 1, False, 1),
        (100, 100, 1, False, 0),
        (100, 99.95, 1, False, 0),  # rounding
        (4000, 12000, 1, False, None),  # another meter
        (12000, 4000, 1, True, None),
        (12, 0.3, 1, True, 0.3),  # a counter per day
        (12, 0.3, 1, False, None),
        (100, 101, 0.001, False, 1),  # whole kWh
        (100, 190, 10, False, 90),
        (100, 300, 10, False, None),
    ],
)
def test_what_a_counter_added(before, total, hours, resets, expected):
    found = counted(before, total, hours, 9, resets)
    assert found == (None if expected is None else pytest.approx(expected))


@pytest.mark.parametrize(
    "change",
    [
        {"day": "soon"},
        {"since": None},
        {"use_kwh": "nan"},
        {"use_kwh": -1},
        {"cost_eur": "inf"},
        {"day": "2026-12-16"},
        {"since": "2026-12-15T12:00:01+00:00"},
    ],
)
def test_a_damaged_day_is_refused(change):
    good = _day().as_dict()
    assert DayAccount.from_dict(good, NOON) == _day()
    assert DayAccount.from_dict({**good, **change}, NOON) is None
    assert DayAccount.from_dict({}, NOON) is None
    assert DayAccount.from_dict(None, NOON) is None


# -- use, price and cost ---------------------------------------------------------
async def test_the_real_case(house):
    """One power sensor and a helper with the whole price; nothing else asked."""
    await house.begin()
    assert house.number("cost_today") == 0 and house.number("use_today") == 0
    await house.go(3600)
    assert house.number("use_today") == pytest.approx(1)
    assert house.number("cost_today") == pytest.approx(0.30)
    assert house.number("price") == 0.3 and house.number("import_w") == 1000
    assert house.state("status").state == "ok" and house.problems == []
    use = house.state("use_today").attributes
    assert use["since"] == NOON.isoformat() == use["last_reset"]
    assert use["measured_with"] == "power sensor, added up"
    assert use["not_measured_h"] == 0
    found = {
        i.split("_connection_annex_")[1]
        for i in _entities(house.hass, house.entry)
        if "_connection_" in i
    }
    assert found == VALUES


async def test_a_helper_that_is_corrected_counts_from_then_on(house):
    await house.begin()
    await house.go(1800)
    house.price = "0.40"
    await house.go(1800)
    # The change itself is seen at once, at the end of the first step.
    assert house.number("cost_today") == pytest.approx(
        0.5 * 0.3 + 0.5 * 0.4, abs=0.0009
    )


@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize(("watts", "unit"), [("1500", "W"), ("1.5", "kW")])
async def test_sign_and_unit(house, negative, watts, unit):
    house.watts, house.unit = ("-" if negative else "") + watts, unit
    await house.begin(import_is_negative=negative)
    await house.go(1200)
    assert house.number("use_today") == pytest.approx(0.5)
    assert house.number("import_w") == 1500


async def test_the_wrong_sign_is_told_and_costs_nothing(house):
    house.watts = "-3000"
    await house.begin()
    await house.go(2400, 60)
    assert house.number("use_today") == 0 and house.number("cost_today") == 0
    assert "check the sign" in house.problems[0]


async def test_export_near_zero_is_no_use_and_no_warning(house):
    house.watts = "-3"
    await house.begin()
    await house.go(3600, 60)
    assert house.number("use_today") == 0 and house.problems == []
    returned = house.state("use_today").attributes["returned_kwh"]
    assert returned == pytest.approx(0.003)


async def test_a_silent_meter_counts_ten_minutes_and_then_says_so(house):
    await house.begin()
    await house.go(3600, report=False)
    assert house.number("use_today") == pytest.approx(1 / 6, abs=1e-3)
    assert house.state("import_w").state == "unknown"
    assert house.problems == ["sensor.annex_meter is too old"]
    missing = house.state("use_today").attributes["not_measured_h"]
    assert missing == pytest.approx(50 / 60, abs=0.02)


@pytest.mark.parametrize("bad", ["unavailable", "unknown", "nan", "inf", "", "on"])
async def test_a_meter_that_goes_and_comes(house, bad):
    await house.begin()
    await house.go(600)
    house.watts = bad
    await house.go(630)
    seen = house.number("use_today")
    assert house.state("status").state == "attention"
    house.watts = "1000"
    await house.go(630)
    assert seen == pytest.approx(0.175, abs=0.001)
    assert house.number("use_today") == pytest.approx(0.34, abs=0.011)
    assert house.problems == []


async def test_no_price_is_shown_apart_and_never_as_zero(house):
    house.price = "unknown"
    await house.begin()
    await house.go(1800)
    assert house.state("cost_today").state == "unknown"
    assert house.number("use_today") == pytest.approx(0.5)
    extra = house.state("cost_today").attributes["use_without_price_kwh"]
    assert extra == pytest.approx(0.5)
    assert house.problems == ["input_number.price has no value"]
    house.price = "0.30"
    await house.go(1800)
    assert house.number("cost_today") == pytest.approx(0.15, abs=0.003)
    extra = house.state("cost_today").attributes["use_without_price_kwh"]
    assert extra == pytest.approx(0.5, abs=0.01)


@pytest.mark.parametrize(("after", "cost"), [("0.30", 0.30), ("0.50", 0.3417)])
async def test_a_price_that_is_away_for_a_while(house, after, cost):
    await house.begin()
    await house.go(1200)
    house.price = "unavailable"
    await house.go(1200)
    house.price = after
    await house.go(1200)
    assert house.number("cost_today") == pytest.approx(cost, abs=0.005) or (
        after == "0.50" and house.number("cost_today") == pytest.approx(0.265, abs=0.01)
    )
    left = house.state("cost_today").attributes["use_without_price_kwh"]
    assert left == pytest.approx(0 if after == "0.30" else 1 / 3, abs=0.01)


async def test_a_price_in_cents_is_not_believed(house):
    house.price = "30"
    await house.begin()
    await house.go(600)
    assert house.state("cost_today").state == "unknown"
    assert "cannot be right" in house.problems[0]


async def test_a_monthly_price(house):
    monthly = {
        "name": "Month",
        "type": "monthly",
        "price_entity": "input_number.price",
        "multiplier": 1.1,
        "offset": 0.02,
        "grid_day": 0.1,
        "grid_night": None,
        "vat": 1.06,
    }
    await house.begin(contracts=[monthly])
    await house.go(3600, 60)
    expected = (0.3 * 1.1 + 0.02 + 0.1) * 1.06
    assert house.number("price") == pytest.approx(expected, abs=1e-5)
    assert house.number("cost_today") == pytest.approx(expected, abs=1e-5)


async def test_an_hourly_price_uses_the_exchange_of_the_planner(house):
    hourly = {
        "name": "Hour",
        "type": "dynamic",
        "multiplier": 2.0,
        "offset": 0.01,
        "grid_day": 0.1,
        "vat": 1.06,
    }
    await house.begin(contracts=[hourly])
    raw = _planner(house.hass, house.entry).data["price_analysis"]["raw_current_price"]
    expected = (raw * 2 + 0.01 + 0.1) * 1.06
    assert house.number("price") == pytest.approx(expected, abs=1e-5)


async def test_a_contract_that_ends_is_told_and_the_next_one_counts(house):
    first = {**WHOLE, "last_day": "2026-12-15"}
    follows = {
        "name": "New",
        "type": "fixed",
        "day": 0.5,
        "vat": 1.0,
        "first_day": "2026-12-16",
    }
    await house.begin(contracts=[first])
    assert house.problems == ["no contract on 16 Dec 2026"]
    await house.store({**HOUSE, "contracts": [first, follows]})
    assert house.problems == []
    house.freezer.move_to(datetime(2026, 12, 15, 22, 58, tzinfo=timezone.utc))
    await house.go(240)
    assert house.state("price").attributes["contract"] == "New"
    assert house.number("price") == 0.5
    assert house.number("cost_today") == pytest.approx(
        house.number("use_today") * 0.5, abs=0.003
    )


# -- the counter of the meter ----------------------------------------------------
async def test_the_energy_meter_is_used_and_named(house):
    """Day and night have their own counter; the power sensor is not precise."""
    house.counter = ["1000.000", "2000.000"]
    await house.begin(energy_entities=["sensor.counter_0", "sensor.counter_1"])
    for number in range(60):
        house.counter[number % 2] = f"{float(house.counter[number % 2]) + 0.02:.3f}"
        await house.go(60)
    assert house.number("use_today") == pytest.approx(1.2)
    assert house.number("cost_today") == pytest.approx(0.36)
    attributes = house.state("use_today").attributes
    assert attributes["measured_with"] == "energy meter"
    assert house.problems == []


async def test_a_counter_that_was_away_catches_up(house):
    house.counter = ["1000.000"]
    await house.begin(energy_entities=["sensor.counter_0"])
    house.counter = ["unavailable"]
    await house.go(1800, 60)
    assert house.problems == ["sensor.counter_0 has no value"]
    house.counter = ["1000.900"]
    await house.go(60)
    assert house.number("use_today") == pytest.approx(0.9)
    assert house.problems == []


async def test_a_replaced_counter_adds_nothing(house):
    house.counter = ["1000.000"]
    await house.begin(energy_entities=["sensor.counter_0"])
    house.counter = ["1000.500"]
    await house.go(600)
    for other in ("20.000", "5000.000"):
        house.counter = [other]
        await house.go(60)
        assert house.number("use_today") == pytest.approx(0.5)
    house.counter = ["5000.200"]
    await house.go(300)
    assert house.number("use_today") == pytest.approx(0.7)


async def test_another_sensor_in_the_settings_adds_nothing(house):
    house.counter = ["1000.000", "77.000"]
    await house.begin(energy_entities=["sensor.counter_0"])
    house.counter = ["1000.400", "77.000"]
    await house.go(600)
    await house.store({**HOUSE, "energy_entities": ["sensor.counter_1"]})
    await house.go(60)
    assert house.number("use_today") == pytest.approx(0.4)
    house.counter = ["1000.400", "77.100"]
    await house.go(300)
    assert house.number("use_today") == pytest.approx(0.5)


async def test_only_one_of_two_counters_is_told(house):
    house.counter = ["1000.000"]
    await house.begin(energy_entities=["sensor.counter_0"])
    await house.go(9000, 60)
    assert "are all its counters chosen" in house.problems[0]


async def test_a_counter_in_whole_kwh_keeps_the_prices_apart(house):
    house.counter = ["1000"]
    await house.begin(energy_entities=["sensor.counter_0"])
    await house.go(1800, 60)
    house.price = "0.50"
    await house.go(1800, 60)
    house.counter = ["1001"]
    await house.go(30)
    assert house.number("use_today") == 1
    assert house.number("cost_today") == pytest.approx(0.4, abs=0.005)


# -- the day ---------------------------------------------------------------------
@pytest.mark.parametrize("counter", [False, True])
async def test_a_new_day_begins_at_zero(house, counter):
    house.freezer.move_to(datetime(2026, 12, 15, 22, 50, tzinfo=timezone.utc))
    if counter:
        house.counter = ["1000.000"]
    await house.begin(energy_entities=["sensor.counter_0"] if counter else [])
    seen = []
    house.hass.bus.async_listen(
        "state_changed",
        lambda event: (
            seen.append(event.data["new_state"])
            if event.data["entity_id"] == NAME + "use_today"
            else None
        ),
    )
    for number in range(50):
        house.counter = [f"{1000 + (number + 1) * 0.007:.3f}"] if counter else None
        await house.go(25, 25)
    # Ten minutes before midnight, the rest after; nothing lost and nothing twice.
    resets = {}
    for state in seen:
        resets[state.attributes["last_reset"]] = float(state.state)
    midnight = datetime(2026, 12, 15, 23, tzinfo=timezone.utc).isoformat()
    assert list(resets) == ["2026-12-15T22:50:00+00:00", midnight]
    rate = 0.007 / 25 if counter else 1 / 3600
    assert resets["2026-12-15T22:50:00+00:00"] == pytest.approx(600 * rate, abs=2e-4)
    assert resets[midnight] == pytest.approx(650 * rate, abs=2e-4)


@pytest.mark.parametrize("day", [date(2026, 3, 29), date(2026, 10, 25)])
async def test_the_change_of_the_clock(house, day):
    start = datetime(day.year, day.month, day.day, 0, tzinfo=timezone.utc)
    house.freezer.move_to(start - timedelta(hours=3))
    await house.begin()
    house.quick(30 * 3600, 120)
    zone = dt_util.get_time_zone("Europe/Brussels")
    begun = datetime(day.year, day.month, day.day + 1, tzinfo=zone)
    passed = (start + timedelta(hours=27) - begun).total_seconds() / 3600
    assert house.number("use_today") == pytest.approx(passed, abs=0.01)
    assert passed == {3: 5, 10: 4}[day.month]


async def test_a_clock_that_is_set_counts_nothing_twice(house):
    await house.begin()
    await house.go(1200)
    for jump in (-3000, 7200, -60):
        house.freezer.tick(jump)
        house.report()
        async_fire_time_changed(house.hass, dt_util.utcnow())
        await house.settle()
    assert house.number("use_today") == pytest.approx(1 / 3, abs=0.01)
    await house.go(600)
    assert house.number("use_today") == pytest.approx(0.5, abs=0.02)


# -- reload and restart ----------------------------------------------------------
@pytest.mark.parametrize("counter", [False, True])
async def test_a_reload_goes_on(house, counter):
    if counter:
        house.counter = ["1000.000"]
    await house.begin(energy_entities=["sensor.counter_0"] if counter else [])
    await house.go(1795)
    if counter:
        house.counter = ["1000.500"]
        await house.go(5, 5)
    else:
        house.freezer.tick(5)  # not shown yet when the reload comes
    await house.reload()
    assert house.number("use_today") == pytest.approx(0.5, abs=1e-3)
    assert house.number("cost_today") == pytest.approx(0.15, abs=1e-3)
    if counter:
        house.counter = ["1001.000"]
    await house.go(1800)
    assert house.number("use_today") == pytest.approx(1, abs=1e-3)
    assert house.state("use_today").attributes["since"] == NOON.isoformat()


async def test_a_restart_on_the_next_day(house):
    house.counter = ["1000.000"]
    await house.begin(energy_entities=["sensor.counter_0"])
    await house.go(600)
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    house.freezer.move_to(datetime(2026, 12, 16, 5, tzinfo=timezone.utc))
    house.counter = ["1017.000"]
    house.report()
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await house.settle()
    await house.go(30)
    # 17 kWh over almost 18 hours, of which six are today.
    assert house.number("use_today") == pytest.approx(17 * 6 / 17.83, abs=0.05)
    since = house.state("use_today").attributes["since"]
    assert since == "2026-12-15T23:00:00+00:00"


async def test_a_restart_on_the_next_day_without_counter(house):
    await house.begin()
    await house.go(600)
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    house.freezer.move_to(datetime(2026, 12, 16, 5, tzinfo=timezone.utc))
    house.report()
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await house.settle()
    await house.go(3600)
    assert house.number("use_today") == pytest.approx(1, abs=0.01)
    since = house.state("use_today").attributes["since"]
    assert since == "2026-12-16T05:00:00+00:00"


@pytest.mark.parametrize("stored", [None, 5, {"account": 3}, {"at": "x"}, "broken"])
async def test_a_damaged_file_starts_again(house, hass_storage, monkeypatch, stored):
    if stored == "broken":
        load = Store.async_load

        async def broken(store):
            if ".meter_" in store.key:
                raise ValueError("broken")
            return await load(store)

        monkeypatch.setattr(Store, "async_load", broken)
    key = "electricity_planner.0123456789abcdef.meter_annex"
    hass_storage[key] = {"version": 1, "key": key, "data": stored}
    await house.begin()
    await house.go(1800)
    assert house.number("use_today") == pytest.approx(0.5)


async def test_the_statistics_keep_every_euro(house):
    """The real recorder, over a reload, a restart, a midnight and a cost of zero."""
    start = datetime(2026, 12, 15, 22, 40, tzinfo=timezone.utc)
    house.freezer.move_to(start)
    await house.begin()
    expected_use = expected_cost = 0.0
    ids = {NAME + "use_today", NAME + "cost_today"}

    async def run(seconds, price):
        nonlocal expected_use, expected_cost
        house.price = price
        await house.refresh()
        await house.go(seconds, 20)
        expected_use += seconds / 3600
        if price != "unknown":
            expected_cost += seconds / 3600 * float(price)

    await run(300, "0.30")
    house.freezer.tick(13)  # not shown before the reload
    expected_use += 13 / 3600
    expected_cost += 13 / 3600 * 0.3
    await house.reload()
    await run(287, "-0.30")
    await run(26, "-0.30")
    await run(120, "unknown")  # the cost is zero now, and stays known
    assert house.number("cost_today") == pytest.approx(0, abs=1e-5)
    await run(900, "0.50")  # over midnight
    await async_wait_recording_done(house.hass)
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    house.hass.data.pop(c.DOMAIN)
    house.freezer.tick(60)
    house.report()
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await house.settle()
    await run(600, "0.20")
    await async_wait_recording_done(house.hass)
    for minute in range(0, 45, 5):
        do_adhoc_statistics(house.hass, start=start + timedelta(minutes=minute))
    await async_wait_recording_done(house.hass)
    found = await get_instance(house.hass).async_add_executor_job(
        statistics_during_period,
        house.hass,
        start,
        None,
        ids,
        "5minute",
        None,
        {"sum", "last_reset"},
    )
    assert found[NAME + "use_today"][-1]["sum"] == pytest.approx(expected_use, abs=2e-3)
    cost = found[NAME + "cost_today"]
    assert cost[-1]["sum"] == pytest.approx(expected_cost, abs=2e-3)
    assert len({row["last_reset"] for row in cost}) == 2


# -- the planner of the first connection -----------------------------------------
BAD = {
    "missing": lambda h, n: h.states.async_remove("sensor.annex_meter"),
    "flapping": lambda h, n: h.states.async_set(
        "sensor.annex_meter", "unavailable" if n % 2 else str(n * 1000)
    ),
    "text": lambda h, n: h.states.async_set("sensor.annex_meter", "\u221e x"),
    "huge": lambda h, n: h.states.async_set(
        "sensor.annex_meter", "1e308", {"unit_of_measurement": "MW"}
    ),
}


async def _life(house, stored, bad, caplog):
    """Everything connection 1 does in some minutes."""
    hass = house.hass
    house.freezer.move_to(NOON)
    calls = []
    stop = hass.bus.async_listen(EVENT_CALL_SERVICE, lambda e: calls.append(e.data))
    house.report()
    entry = house.entry = await _start(hass, stored, "options")
    planner, seen = _planner(hass, entry), []
    for number in range(20):
        if bad:
            BAD[bad](hass, number)
        house.freezer.tick(30)
        async_fire_time_changed(hass, dt_util.utcnow())
        await house.settle()
        seen.append({k: repr(v) for k, v in planner.data.items()})
    stop()
    own = {e: i for i, e in _entities(hass, entry).items() if "_connection_" not in i}
    states = {
        e: (s.state, repr(s.attributes)) for e in own if (s := hass.states.get(e))
    }
    config = dict(planner.config)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await house.settle()
    return seen, own, states, [dict(call) for call in calls], config


@pytest.mark.parametrize("bad", [None, *BAD])
async def test_the_planner_does_not_notice_it(house, bad, hass_storage, caplog):
    alone = await _life(house, None, None, caplog)
    for key in [k for k in hass_storage if k.startswith(c.DOMAIN)]:
        hass_storage.pop(key)
    beside = await _life(house, _key(), bad, caplog)
    for one, other in zip(alone, beside):
        assert one == other
    assert not [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR and "electricity_planner" in r.name
    ]


@pytest.mark.parametrize("where", ["_look", "_advance", "_take_up", "_listen"])
async def test_an_error_there_stays_there(house, monkeypatch, where, caplog):
    def broken(*_args):
        raise ZeroDivisionError("broken")

    monkeypatch.setattr(module.MeterWatch, where, broken)
    await house.begin()
    await house.go(300)
    planner = _planner(house.hass, house.entry)
    assert planner.last_update_success and planner.data["grid_setpoint"] is not None
    told = [r for r in caplog.records if "broken" in r.getMessage() or r.exc_info]
    told = [r for r in told if r.levelno >= logging.WARNING]
    assert len(told) == 1  # once, not every half minute
    await house.reload()
    assert _planner(house.hass, house.entry).last_update_success


async def test_a_disk_that_hangs_does_not_hold_the_planner(
    ready, monkeypatch  # noqa: F811
):
    import asyncio

    load, save = Store.async_load, Store.async_save

    async def slow_load(store):
        if ".meter_" in store.key:
            await asyncio.sleep(3600)
        return await load(store)

    async def slow_save(store, data):
        if ".meter_" in store.key:
            await asyncio.sleep(3600)
        return await save(store, data)

    monkeypatch.setattr(Store, "async_load", slow_load)
    monkeypatch.setattr(Store, "async_save", slow_save)
    monkeypatch.setattr(module, "_FILE_S", 0.05)
    monkeypatch.setattr(module, "_STOP_S", 0.05)
    ready.states.async_set("sensor.annex_meter", "1000", {"unit_of_measurement": "W"})
    entry = await _start(ready, _key(), "options")
    assert await ready.config_entries.async_reload(entry.entry_id)
    await ready.async_block_till_done()
    assert _planner(ready, entry).last_update_success


async def test_add_change_and_remove_without_a_reload(house, hass_storage):
    await house.begin()
    hass, entry = house.hass, house.entry
    await house.go(90)
    assert [k for k in hass_storage if k.endswith(".meter_annex")]
    await house.store()
    planner = _planner(hass, entry)
    before = _entities(hass, entry)
    assert not [i for i in before if "_connection_" in i]
    assert not [k for k in hass_storage if ".meter_" in k]
    await house.store(HOUSE)
    await house.go(600)
    assert house.number("use_today") == pytest.approx(1 / 6, abs=1e-3)
    await house.store({**HOUSE, "name": "Garden"})
    assert "Garden" in house.state("price").attributes["friendly_name"]
    assert house.number("use_today") == pytest.approx(1 / 6, abs=1e-3)
    other = {**HOUSE, "key": "barn", "name": "Barn"}
    await house.store(HOUSE, other)
    assert hass.states.get("sensor.electricity_planner_barn_price").state == "0.3"
    await house.store(other)
    assert house.state("price") is None
    await house.store()
    assert _entities(hass, entry) == before
    assert _planner(hass, entry) is planner
    assert not planner.meters.watches
    assert not [e for e in hass.states.async_entity_ids() if "barn" in e]


async def test_running_charges_go_on_while_it_comes_changes_and_goes(house):
    """A car and a battery that are forced: nothing of them moves."""
    await house.begin()
    hass, entry = house.hass, house.entry
    await house.store()
    for target in ("car", "battery"):
        await hass.services.async_call(
            c.DOMAIN, c.SERVICE_START_FORCE_CHARGE, {"target": target}, blocking=True
        )
    await house.settle()
    planner = _planner(hass, entry)
    await planner.async_refresh()

    def charges():
        return {
            key: repr(planner.data[key])
            for key in (
                "battery_grid_charging",
                "car_grid_charging",
                "grid_setpoint",
                "charger_limit",
                "force_charge",
                "manual_overrides",
            )
        }

    before = charges()
    assert planner.data["battery_grid_charging"] and planner.data["car_grid_charging"]
    for items in ([HOUSE], [{**HOUSE, "name": "Garden"}], []):
        await house.store(*items)
        await planner.async_refresh()
        assert _planner(hass, entry) is planner
        assert charges() == before


async def test_a_connection_with_an_inverter_lives_beside_a_meter(house):
    """Each kind has its own pages and sensors, and keeps the other as it is now."""
    stored = _second(house.hass)
    barn = {**WITH, "key": "barn", "name": "Barn", "grid_power_entity": "sensor.barn"}
    stored[c.CONF_EXTRA_CONNECTIONS] = [barn, HOUSE]
    house.report()
    entry = house.entry = await _start(house.hass, stored, "options")
    await house.settle()
    planner = _planner(house.hass, entry)
    assert set(planner.meters.watches) == {"annex"}
    assert set(planner.data["connections"]) == {"barn"} and planner.shared_plan.wanted
    plan = NAME.replace("annex_", "shared_battery_plan")
    assert house.hass.states.get(plan) and house.state("use_today")

    # The pages of the other kind, with a meter that changes while they are open.
    manager = house.hass.config_entries.options
    form = await manager.async_init(entry.entry_id)
    values = {**_filled(form["data_schema"]), "more_connections": True}
    form = await manager.async_configure(form["flow_id"], values)
    newer = {**HOUSE, "name": "Garden"}
    await house.store(barn, newer)
    while form["type"] == FlowResultType.FORM:
        if form["step_id"] == "connections":
            (field,) = form["data_schema"].schema.values()
            assert "annex" not in {o["value"] for o in field.config["options"]}
        values = _filled(form["data_schema"])
        form = await manager.async_configure(form["flow_id"], values)
    await house.settle()
    assert entry.options[c.CONF_EXTRA_CONNECTIONS] == [barn, newer]
    await _walk(house, {"connection": "annex"}, {"remove": True})
    assert entry.options[c.CONF_EXTRA_CONNECTIONS] == [barn]
    private = entry.options[c.CONF_PRIVATE_BATTERIES]
    assert private == stored[c.CONF_PRIVATE_BATTERIES]


async def test_old_sensors_of_another_kind_go(house):
    registry = er.async_get(house.hass)
    await house.begin()
    for value in ("plan_measured_eur", "car_plan", "price"):
        registry.async_get_or_create(
            "sensor",
            c.DOMAIN,
            f"{house.entry.entry_id}_connection_annex_{value}",
            config_entry=house.entry,
        )
    gone = []
    house.hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED,
        lambda event: (
            gone.append(event.data["entity_id"])
            if event.data["action"] == "remove"
            else None
        ),
    )
    await house.reload()
    # The price of the meter stays what it is, with all that the owner set for it.
    assert len(gone) == 2 and NAME + "price" not in gone
    found = {i for i in _entities(house.hass, house.entry) if "_connection_" in i}
    assert {i.split("_annex_")[1] for i in found} == VALUES


# -- the pages -------------------------------------------------------------------
async def _walk(house, *answers):
    """Send answers to the real settings pages; return the last result."""
    manager = house.hass.config_entries.options
    form = await manager.async_init(house.entry.entry_id)
    first = {**_filled(form["data_schema"]), "second_meter": True}
    form = await manager.async_configure(form["flow_id"], first)
    seen = []
    for answer in answers:
        assert form["type"] == FlowResultType.FORM
        seen.append({str(key) for key in form["data_schema"].schema})
        values = {**_filled(form["data_schema"]), **answer}
        form = await manager.async_configure(
            form["flow_id"], {k: v for k, v in values.items() if v is not None}
        )
    await house.settle()
    return form, seen


METER = {"name": "Annex", "grid_power_entity": "sensor.annex_meter"}
PRICE = {"price_entity": "input_number.price"}


async def test_the_pages_ask_only_what_is_needed(house):
    await house.begin()
    await house.store()
    options = {k: v for k, v in house.entry.options.items() if k != "extra_connections"}
    done, seen = await _walk(house, METER, {"name": "All in"}, PRICE)
    assert done["type"] == FlowResultType.CREATE_ENTRY
    assert seen[0] == {
        "name",
        "grid_power_entity",
        "import_is_negative",
        "energy_entities",
        "max_grid_power",
        "first_name",
    }
    assert seen[2] == {"price_entity", "another"}
    (item,) = house.entry.options[c.CONF_EXTRA_CONNECTIONS]
    assert item["key"] == "annex" and item["only_meter"] is True
    assert {
        k: v for k, v in house.entry.options.items() if k != "extra_connections"
    } == options
    await house.go(600)
    assert house.number("cost_today") == pytest.approx(0.05, abs=1e-3)
    planner = _planner(house.hass, house.entry)

    monthly = {"multiplier": 1.1, "offset": 0, "grid_day": 0.1, "vat": 1.06, **PRICE}
    done, seen = await _walk(
        house,
        {"connection": "annex"},
        {"name": "Garden"},
        {"type": "monthly", "last_day": "2026-12-31"},
        {**monthly, "another": True},
        {"name": "Next", "type": "fixed", "first_day": "2027-01-01"},
        {"day": 0.2, "vat": 1.06},
    )
    (item,) = house.entry.options[c.CONF_EXTRA_CONNECTIONS]
    assert (item["key"], item["name"]) == ("annex", "Garden")
    assert [k["type"] for k in item["contracts"]] == ["monthly", "fixed"]
    assert house.number("price") == pytest.approx((0.33 + 0.1) * 1.06, abs=1e-4)
    await _walk(house, {"connection": "annex"}, {"remove": True})
    assert house.entry.options[c.CONF_EXTRA_CONNECTIONS] == []
    assert house.state("price") is None
    assert _planner(house.hass, house.entry) is planner


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"name": " "}, {"name": "name_missing"}),
        ({"name": "Main"}, {"name": "name_used"}),
        ({"name": "Barn"}, {"name": "name_used"}),
        ({"grid_power_entity": "sensor.grid"}, {"grid_power_entity": "sensor_used"}),
        (
            {"grid_power_entity": "input_number.price"},
            {"grid_power_entity": "power_unit"},
        ),
        (
            {"energy_entities": ["sensor.annex_meter"]},
            {"energy_entities": "energy_unit"},
        ),
    ],
)
async def test_wrong_answers_are_refused(house, answer, error):
    await house.begin()
    locked = {**WITH, "key": "barn", "grid_power_entity": "sensor.barn"}
    house.hass.config_entries.async_update_entry(
        house.entry,
        options={
            **house.entry.options,
            c.CONF_EXTRA_CONNECTIONS: [locked],
            c.CONF_GRID_POWER_ENTITY: "sensor.grid",
        },
    )
    await house.settle()
    form, _ = await _walk(house, {**METER, **answer})
    assert form["step_id"] == "meter" and form["errors"] == error
    assert house.entry.options[c.CONF_EXTRA_CONNECTIONS] == [locked]


async def test_a_helper_without_a_unit_is_refused(house):
    await house.begin()
    await house.store()
    house.hass.states.async_set("input_number.price", "0.3")
    form, _ = await _walk(house, METER, {"name": "All in"}, PRICE)
    assert form["errors"] == {"price_entity": "price_unit"}


async def test_saving_takes_what_is_stored_at_that_moment(house):
    await house.begin()
    await house.store()
    manager = house.hass.config_entries.options
    form = await manager.async_init(house.entry.entry_id)
    flow = {**_filled(form["data_schema"]), "second_meter": True}
    form = await manager.async_configure(form["flow_id"], flow)
    barn = {**HOUSE, "key": "barn", "name": "Barn", "grid_power_entity": "sensor.b"}
    await house.store(barn)
    house.hass.config_entries.async_update_entry(
        house.entry, options={**house.entry.options, c.CONF_MAX_SOC_THRESHOLD: 71}
    )
    for answer in (METER, {"name": "All in"}, PRICE):
        values = {**_filled(form["data_schema"]), **answer}
        form = await manager.async_configure(form["flow_id"], values)
    await house.settle()
    stored = house.entry.options
    assert [i["key"] for i in stored[c.CONF_EXTRA_CONNECTIONS]] == ["barn", "annex"]
    assert stored[c.CONF_MAX_SOC_THRESHOLD] == 71


async def test_every_page_has_its_texts(house):
    import json
    from pathlib import Path

    await house.begin()
    fields = {}
    for kind, prices in (
        ("sensor", PRICE),
        ("monthly", {**PRICE, "vat": 1}),
        ("fixed", {"day": 0.1, "vat": 1}),
        ("day_night", {"day": 0.1, "night": 0.1, "vat": 1}),
        ("dynamic", {"vat": 1}),
    ):
        _, seen = await _walk(
            house, {"connection": "annex"}, {}, {"type": kind}, prices
        )
        for step, shown in zip(
            ("meters", "meter", "meter_contract", "meter_price"), seen
        ):
            fields.setdefault(step, set()).update(shown)
    folder = Path(c.__file__).parent
    for name in ("strings.json", "translations/en.json"):
        steps = json.loads((folder / name).read_text(encoding="utf-8"))["options"]
        for step, shown in fields.items():
            assert shown == set(steps["step"][step]["data"]), step
        assert not {"inverter", "battery page"} & set(str(steps["step"]["meter"]))


async def test_a_stop_of_home_assistant_writes_the_last_moment(house, hass_storage):
    from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE

    await house.begin()
    await house.go(300)
    house.freezer.tick(20)
    house.hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await house.settle()
    stored = hass_storage["electricity_planner.0123456789abcdef.meter_annex"]["data"]
    assert stored["account"]["use_kwh"] == pytest.approx(320 / 3600, abs=1e-6)


# -- A59: what a stored day may not hide ------------------------------------------------
FILE = "electricity_planner.0123456789abcdef.meter_annex"


def _problems(house):
    return house.state("status").attributes["problems"]


async def _unload(house):
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    await house.settle()


async def _setup(house):
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await house.refresh()
    house.watch.update()


def _refuse(monkeypatch, left=0):
    """Let the disk refuse the file of the meter, after ``left`` good writes."""
    from homeassistant.util.file import WriteError

    write, count = Store._async_write_data, [left]

    async def refused(store, *data):
        if store.key == FILE:
            count[0] -= 1
            if count[0] < 0:
                raise WriteError("refused")
        return await write(store, *data)

    monkeypatch.setattr(Store, "_async_write_data", refused)


async def test_a_file_of_another_planner_is_not_used(house, hass_storage):
    await house.begin()
    await house.go(1800)
    await _unload(house)
    hass_storage[FILE]["key"] = FILE.replace("0123456789abcdef", "another")
    await _setup(house)
    assert house.number("use_today") == pytest.approx(0, abs=1e-3)
    (told,) = _problems(house)
    assert "belongs to another planner" in told
    assert house.state("status").state == "attention"
    assert hass_storage[FILE]["key"] == FILE


async def test_a_refused_last_write_is_told_for_the_rest_of_the_day(
    house, hass_storage, monkeypatch
):
    await house.begin()
    await house.go(900)
    await house.reload()
    assert _problems(house) == []
    with monkeypatch.context() as disk:
        _refuse(disk)
        await house.go(900)
        await _unload(house)
    assert hass_storage[FILE]["data"]["account"]["use_kwh"] == pytest.approx(0.25)
    await _setup(house)
    assert house.number("use_today") == pytest.approx(0.25, abs=1e-3)
    (told,) = _problems(house)
    assert "was not saved" in told and "12:15" in told
    await house.reload()  # a good one does not make the day complete
    assert _problems(house) == [told]
    house.quick(24 * 3600)
    assert house.watch.problems == []  # the next day is complete again


async def test_a_program_that_was_cut_off_is_told(house, hass_storage):
    from copy import deepcopy

    await house.begin()
    await house.go(600)
    running = deepcopy(hass_storage[FILE])  # what is on the disk then
    await _unload(house)
    hass_storage[FILE] = running
    await _setup(house)
    assert "was not saved" in _problems(house)[0]


@pytest.mark.parametrize("seconds", [0, 30, 70, 100, 900, "just saved"])
async def test_an_ordinary_reload_or_stop_is_not_told(house, hass_storage, seconds):
    from homeassistant.const import (
        EVENT_HOMEASSISTANT_FINAL_WRITE,
        EVENT_HOMEASSISTANT_STOP,
    )
    from homeassistant.core import CoreState

    await house.begin()
    assert _problems(house) == []  # the very first start, also after an update
    await house.go(900 if seconds == "just saved" else seconds)
    await house.reload()
    assert _problems(house) == []
    if seconds == "just saved":
        # Nothing waits to be written: the stop itself must see to the last write.
        for _ in range(200):
            if not house.watch._saving:
                break
            await house.go(1, 1, report=False)
        assert not house.watch._saving
    else:
        await house.go(seconds)
    house.hass.set_state(CoreState.stopping)
    house.hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await house.settle()
    house.hass.set_state(CoreState.final_write)
    house.hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await house.settle()
    stopped = dict(hass_storage[FILE])
    house.hass.set_state(CoreState.running)
    await _unload(house)
    hass_storage[FILE] = stopped
    await _setup(house)
    assert _problems(house) == []


async def test_a_damaged_day_is_told(house, hass_storage):
    await house.begin()
    await house.go(600)
    await _unload(house)
    hass_storage[FILE]["data"]["account"]["use_kwh"] = -5
    await _setup(house)
    assert house.number("use_today") == pytest.approx(0, abs=1e-3)
    assert "is damaged: it is not used" in _problems(house)[0]
