"""Late prices after a restart, judged for every grid connection by itself."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electricity_planner import const as c
from tests.test_connection_car import CAR
from tests.test_coordinator import _base_config
from tests.test_extra_connections import SECOND
from tests.test_shared_plan import INVERTER, _update, site  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

pytestmark = pytest.mark.usefixtures("unlocked")

# 21:07 in Brussels; the exchange is cheap from 01:30 to 05:30.
START = datetime(2026, 12, 15, 20, 7, tzinfo=timezone.utc)
STEP = 20
MAIN_CAR = {
    "car_ready_connected_entity": "binary_sensor.one_plug",
    "car_ready_soc_entity": "sensor.one_soc",
    "car_ready_limit_entity": "sensor.one_limit",
    "car_ready_kwh_per_percent": 0.6,
}
HOURLY = {"type": "dynamic", "multiplier": 1.0, "offset": 0.0, "grid_day": 0.1}
MONTHLY = {"type": "monthly", "price_entity": "sensor.two_price", "grid_day": 0.1}
WHOLE = {"type": "sensor", "price_entity": "sensor.two_price"}
DAY_NIGHT = {"type": "day_night", "day": 0.3, "night": 0.1, "grid_day": 0.1}


class Houses:
    """Two houses, each with a car to be ready at 07:00."""

    def __init__(self, hass, freezer):
        self.hass, self.freezer = hass, freezer
        self.entry = None
        self.list_from = START  # None: the exchange list never comes

    @property
    def coordinator(self):
        return self.hass.data[c.DOMAIN][self.entry.entry_id]

    async def prices(self, _coordinator, _entry, day):
        if self.list_from is None or dt_util.utcnow() < self.list_from:
            return None
        first = dt_util.start_of_local_day() + timedelta(days=day == "tomorrow")
        rows = []
        for number in range(96):
            start = first + timedelta(minutes=15 * number)
            cheap = time(1, 30) <= start.time() < time(5, 30)
            end = start + timedelta(minutes=15)
            price = 50.0 if cheap else 400.0
            rows.append(
                {"start": start.isoformat(), "end": end.isoformat(), "price": price}
            )
        return {"BE": rows}

    async def begin(self, contract, **extra):
        second = {**SECOND, **CAR, "contracts": [contract], **extra}
        self.entry = MockConfigEntry(
            domain=c.DOMAIN,
            title="Electricity Planner",
            version=24,
            data={
                **_base_config(),
                **MAIN_CAR,
                c.CONF_NORDPOOL_CONFIG_ENTRY: "nordpool",
                c.CONF_EXTRA_CONNECTIONS: [second],
                c.CONF_BATTERY_CAPACITIES: {
                    "sensor.battery_soc_1": 30,
                    "sensor.battery_soc_2": 10,
                },
            },
        )
        self.entry.add_to_hass(self.hass)
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done(wait_background_tasks=True)
        for planner in self.planners:
            await planner.async_set_ready_time(time(7))
            await planner.async_set_enabled(True)
        await self.run(1)

    @property
    def planners(self):
        coordinator = self.coordinator
        return coordinator.car_ready, coordinator.connection_cars.planners["annex"]

    @property
    def plans(self):
        coordinator = self.coordinator
        return (
            coordinator.data["car_ready_plan"],
            coordinator.connection_cars.plans["annex"],
        )

    def price_two(self, value):
        unit = {"unit_of_measurement": "EUR/kWh"}
        self.hass.states.async_set("sensor.two_price", value, unit)

    async def restart(self, list_after=0):
        """Restart; the exchange list comes after this many seconds, or never."""
        later = None if list_after is None else timedelta(seconds=list_after)
        self.list_from = None if later is None else dt_util.utcnow() + later
        assert await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.hass.async_block_till_done(wait_background_tasks=True)

    async def not_started(self, number):
        """Store the session of a car as one whose charge has not begun yet."""
        planner = self.planners[number]
        planner._charging, planner._changed_at = False, None
        await planner.async_save()

    async def run(self, minutes, price_two_after=None):
        """Return (seconds, first car charges, second car charges) per update."""
        rows = []
        for number in range(int(minutes * 60 / STEP)):
            passed = number * STEP
            if price_two_after is not None and passed >= price_two_after:
                self.price_two("0.30")
            freezer = self.freezer if number else None
            await _update(self.hass, self.coordinator, freezer, STEP)
            one, two = self.plans
            rows.append((passed, one["charge"], two["charge"]))
        return rows


def _on(rows, car):
    return [row[0] for row in rows if row[car]]


@pytest.fixture
async def houses(freezer, site, monkeypatch):  # noqa: F811
    await site.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(START)
    here = Houses(site, freezer)

    async def prices(coordinator, entry, day):
        return await here.prices(coordinator, entry, day)

    monkeypatch.setattr(
        "custom_components.electricity_planner.coordinator."
        "ElectricityPlannerCoordinator._fetch_nordpool_prices",
        prices,
    )
    watt = {"unit_of_measurement": "W"}
    site.states.async_set("sensor.two_load", "400", watt)
    site.states.async_set("sensor.two_car", "0", watt)
    for name in ("one", "two"):
        site.states.async_set(f"binary_sensor.{name}_plug", "on")
        site.states.async_set(f"sensor.{name}_soc", "60")
        site.states.async_set(f"sensor.{name}_limit", "70")
    here.price_two("0.30")
    return here


# -- one connection late -----------------------------------------------------------------
async def test_only_the_second_house_is_late(houses):
    await houses.begin(WHOLE)
    windows = houses.plans[0]["planned_windows"]
    houses.price_two("unavailable")
    await houses.not_started(1)
    await houses.restart()
    rows = await houses.run(2)
    one, two = houses.plans
    assert "prices" in two["reason"] and two["state"] == "waiting"
    assert one["reason"].startswith("Cheaper from 01:30")
    rows = [*rows, *await houses.run(3, price_two_after=0)]
    assert _on(rows[:6], 2) == []
    assert houses.plans[1]["charge"]  # one price for all hours: no reason to wait
    assert _on(rows, 1) == [] and houses.plans[0]["planned_windows"] == windows


@pytest.mark.parametrize("contract", [MONTHLY, WHOLE, DAY_NIGHT])
async def test_only_the_first_house_is_late(houses, contract):
    """The price of the second house does not come from the exchange list."""
    await houses.begin(contract)
    before = houses.plans
    await houses.restart(120)
    first = await houses.run(1)
    one, two = houses.plans
    assert "prices" in one["reason"] and one["state"] == "waiting"
    assert two["reason"] == before[1]["reason"] and two["state"] == before[1]["state"]
    assert two["charge"] is before[1]["charge"]
    assert two["planned_windows"] == before[1]["planned_windows"]
    rows = [*first, *await houses.run(8)]
    assert _on(rows, 1) == []
    assert {row[2] for row in rows} == {before[1]["charge"]}
    assert houses.plans[0]["planned_windows"] == before[0]["planned_windows"]


# -- both late ---------------------------------------------------------------------------
async def test_both_late_wait_and_keep_their_plans(houses):
    await houses.begin(HOURLY)
    before = [plan["planned_windows"] for plan in houses.plans]
    await houses.restart(120)
    rows = await houses.run(1)
    assert all("prices" in plan["reason"] for plan in houses.plans)
    rows += await houses.run(8)
    assert _on(rows, 1) == [] and _on(rows, 2) == []
    assert [plan["planned_windows"] for plan in houses.plans] == before


async def test_each_waits_for_its_own_price(houses):
    """The list comes after one minute, the price of the second house never."""
    await houses.begin(WHOLE)
    houses.price_two("unavailable")
    await houses.not_started(1)
    await houses.restart(60)
    rows = await houses.run(7)
    assert _on(rows, 1) == []
    assert 300 <= _on(rows, 2)[0] <= 300 + STEP
    assert houses.plans[1]["reason"].startswith("No prices known: charging now")
    assert houses.plans[0]["reason"].startswith("Cheaper from 01:30")


# -- later than five minutes -------------------------------------------------------------
async def test_first_house_later_than_five_minutes(houses):
    await houses.begin(DAY_NIGHT)
    windows = houses.plans[1]["planned_windows"]
    await houses.restart(420)
    rows = await houses.run(9)
    on = _on(rows, 1)
    assert 300 <= on[0] <= 300 + STEP and on[-1] < 420 + STEP
    assert _on(rows, 2) == [] and houses.plans[1]["planned_windows"] == windows
    assert not houses.planners[1]._blind_start


async def test_both_later_than_five_minutes(houses):
    await houses.begin(HOURLY)
    await houses.restart(420)
    rows = await houses.run(9)
    for car in (1, 2):
        on = _on(rows, car)
        assert 300 <= on[0] <= 300 + STEP and on[-1] < 420 + STEP
    assert all(p["reason"].startswith("Cheaper from 01:30") for p in houses.plans)


# -- without a price list ----------------------------------------------------------------
async def test_a_house_that_needs_no_price_list_never_starts_blind(houses):
    """The exchange list never comes; the night rate begins at 22:00."""
    await houses.begin(DAY_NIGHT)
    await houses.restart(None)
    rows = await houses.run(7)
    assert 300 <= _on(rows, 1)[0] <= 300 + STEP
    assert _on(rows, 2) == []
    two = houses.plans[1]
    assert two["reason"].startswith("Cheaper from 22:00")
    houses.freezer.move_to(START + timedelta(minutes=54))
    await houses.run(1)
    assert houses.plans[1]["charge"]


async def test_a_coming_hourly_contract_still_needs_the_list(houses):
    """Half of the night is unknown: that is no price list of its own."""
    today = {**DAY_NIGHT, "last_day": "2026-12-15"}
    following = {**HOURLY, "first_day": "2026-12-16"}
    await houses.begin(today, contracts=[today, following])
    await houses.restart(120)
    rows = await houses.run(1)
    assert "prices" in houses.plans[1]["reason"]
    rows += await houses.run(4)
    assert _on(rows, 2) == []


# -- two restarts close together ---------------------------------------------------------
async def test_the_wait_begins_again_with_the_second_restart(houses):
    await houses.begin(HOURLY)
    await houses.restart(None)
    assert not any(row[1] or row[2] for row in await houses.run(4))
    await houses.restart(None)
    rows = await houses.run(6)
    for car in (1, 2):
        assert 300 <= _on(rows, car)[0] <= 300 + STEP


async def test_a_blind_start_is_remembered_for_its_own_car_only(houses):
    await houses.begin(DAY_NIGHT)
    await houses.restart(None)
    await houses.run(6)
    await houses.restart(60)
    one, two = houses.planners
    assert one._blind_start and not two._blind_start
    rows = await houses.run(3)
    # It goes on until the prices are there, and is then judged again.
    assert _on(rows, 1) == [0, 20, 40] and _on(rows, 2) == []
    assert houses.plans[0]["reason"].startswith("Cheaper from 01:30")


# -- a running charge --------------------------------------------------------------------
async def test_a_running_charge_goes_on_while_the_other_house_is_late(houses):
    """First the monthly house charges, then the hourly one."""
    await houses.begin(MONTHLY)
    assert houses.plans[1]["charge"] and not houses.plans[0]["charge"]
    await houses.restart(400)
    rows = await houses.run(8)
    assert all(row[2] for row in rows)
    assert 300 <= _on(rows, 1)[0] <= 300 + STEP

    houses.freezer.move_to(START + timedelta(hours=5))  # 02:07
    await houses.run(1)
    assert houses.plans[0]["charge"]
    houses.price_two("unavailable")
    await houses.restart()
    rows = await houses.run(7)
    assert all(row[1] for row in rows)
    # The second car is only watched, and its session starts again with Home Assistant. So
    # without prices its plan waits the five minutes that a car without a charge waits.
    assert 300 <= _on(rows, 2)[0] <= 300 + STEP


async def test_with_the_shared_plan_the_cars_decide_the_same(houses):
    """The shared plan runs beside both cars and changes neither."""
    contract = {**MONTHLY}
    await houses.begin(contract, **INVERTER)
    assert houses.coordinator.shared_plan.wanted
    await houses.restart(120)
    rows = await houses.run(5)
    assert _on(rows, 1) == [] and all(row[2] for row in rows)
