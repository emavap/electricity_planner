# flake8: noqa: F811
"""The account of two houses: an estimate since the last start, in memory only.

The history is in the statistics of Home Assistant.
"""

from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner import shared_plan as module
from custom_components.electricity_planner.bank_account import BankAccount
from custom_components.electricity_planner.joint_plan import SideFlow
from tests.test_connection_car import CAR, _enabled, cars
from tests.test_price_gap import WHOLE, here, ready, site
from tests.test_shared_plan import _own, _planner
from tests.test_smart_charging_setup import _setup

pytestmark = pytest.mark.usefixtures("unlocked")

WATT = {"unit_of_measurement": "W"}
FIELDS = ("bought_kwh", "sold_kwh", "into_battery_kwh", "from_battery_kwh", "known_h")


async def _again(here, **changes):
    """Load the settings again, with or without a change."""
    old = here.plan
    here.meter_one()
    if changes:
        data = {**here.entry.data, **changes}
        here.hass.config_entries.async_update_entry(here.entry, data=data)
    else:
        assert await here.hass.config_entries.async_reload(here.entry.entry_id)
    await here.hass.async_block_till_done(wait_background_tasks=True)
    here.coordinator = here.hass.data[c.DOMAIN][here.entry.entry_id]
    here.plan = here.coordinator.shared_plan
    assert here.plan is not old
    return here.plan


def _meter(here, watt="800"):
    here.hass.states.async_set("sensor.annex_meter", watt, WATT, force_update=True)


# -- the start ------------------------------------------------------------------
async def test_it_starts_at_zero_and_says_since_when(here):
    begun = dt_util.utcnow()
    result = await here.begin(WHOLE, known_cost=False)
    first = datetime.fromisoformat(result["counting_since"])
    assert begun <= first <= dt_util.utcnow()
    for _ in range(4):
        result = await here.next()
    assert datetime.fromisoformat(result["counting_since"]) == first
    assert result["since_start"]["annex"]["known_h"] > 0.03
    here.freezer.tick(50)
    plan = await _again(here)
    assert plan.counting_since > first and not plan.account.corrections
    assert all(not any(here.row(key).values()) for key in ("main", "annex"))
    result = await here.next()
    assert result["since_start"]["annex"]["known_h"] == pytest.approx(30 / 3600)
    assert "missing_h" not in result["since_start"]["annex"]


async def test_the_energy_at_the_start_has_an_unknown_cost(here):
    """Never zero and not the usual price. The plan works, and it is said."""
    own = _own(here.hass, "luna", "annex", "hold")
    result = await here.begin(WHOLE, own, known_cost=False)
    account, private = here.plan.account, here.plan.private["luna"]
    for one in (account, private):
        kwh, eur, unknown = one.whole()
        assert kwh > 1 and eur == 0 and unknown == pytest.approx(kwh)
    assert account.energy == pytest.approx(27, abs=0.1)  # the real level: 90 %
    assert result["problem"] is None and result["state"] == "active"
    assert result["battery_unknown_cost_kwh"] == pytest.approx(27, abs=0.1)
    result = await here.next()
    shown = result["since_start"]["main"]
    assert shown["from_battery_kwh"] > 0 and "house_eur" in shown["incomplete"]
    given = shown["from_battery_kwh"] / 0.8**0.5
    assert shown["house_unknown_kwh"] == pytest.approx(given, rel=0.1)


async def test_the_plan_is_the_same_whatever_the_energy_had_cost(here):
    """The cost is for the account alone; the plan looks at the level."""
    await here.begin(WHOLE, known_cost=False)
    plan = here.plan
    modes = []
    for cost in (None, 0.05, 0.9):
        plan.account.set_energy(0, None)
        plan.account.set_energy(20, cost)
        plan._plan = plan._plan_key = None
        plan._chosen = {}
        await here.next(0)
        modes.append((plan._plan.schedule, plan._plan.cost))
    assert modes[0] == modes[1] == modes[2]


# -- nothing on the disk -----------------------------------------------------------
async def test_nothing_of_it_is_stored(here, hass_storage, monkeypatch):
    asked = []
    real = Store.__init__

    def made(store, hass, version, key, *args, **kwargs):
        asked.append(key)
        real(store, hass, version, key, *args, **kwargs)

    monkeypatch.setattr(Store, "__init__", made)
    car = {k: v for k, v in CAR.items() if k != "load_entity"}
    old = {"version": 1, "minor_version": 1, "data": {"account": {"keys": 5}}}
    await here.begin(WHOLE, extra=car)
    entry = here.entry.entry_id
    keys = [
        f"electricity_planner.{entry}.{name}"
        for name in ("shared_plan", "car_ready_annex")
    ]
    for key in keys:  # a file of an earlier test version
        hass_storage[key] = {**old, "key": key}
    before = {key: dict(hass_storage[key]) for key in keys}
    for _ in range(3):
        await here.next()
    await _again(here)
    assert (await here.next())["problem"] is None
    async_fire_time_changed(here.hass, dt_util.utcnow() + timedelta(hours=2))
    here.hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await here.hass.async_block_till_done(wait_background_tasks=True)
    assert {key: hass_storage[key] for key in keys} == before
    assert not [key for key in asked if "shared_plan" in key or "car_ready_" in key]
    assert [key for key in asked if key.endswith(".car_ready")]  # the first car's


# -- clocks ------------------------------------------------------------------------
@pytest.fixture
def clock(monkeypatch):
    """A clock that nobody can set, apart from the time of day."""

    class Clock:
        now = 1000.0

        def monotonic(self):
            return self.now

    made = Clock()
    monkeypatch.setattr(module, "time", made)
    return made


@pytest.mark.parametrize("jump", [-86400, -3600, -30, 20, 240, 3600, 86400 * 5])
async def test_a_clock_that_is_set_counts_only_the_real_time(here, clock, jump):
    await here.begin(WHOLE)
    _meter(here)
    clock.now += 30
    await here.next()
    before = here.row("annex")
    clock.now += 30
    here.freezer.tick(jump)
    here.hass.states.async_set("sensor.battery_soc_1", "90", force_update=True)
    _meter(here)
    await here.next(30)
    after = here.row("annex")
    gained = after["known_h"] - before["known_h"]
    assert gained == pytest.approx(30 / 3600)
    for _ in range(3):
        clock.now += 30
        await here.next(30)
    gained = here.row("annex")["known_h"] - before["known_h"]
    assert gained == pytest.approx(120 / 3600)


@pytest.mark.parametrize("step", [-10.0, 0.0, 301.0, 1e6])
async def test_a_step_that_is_negative_or_too_long_does_not_count(here, clock, step):
    await here.begin(WHOLE)
    clock.now += 30
    await here.next()
    before = here.row("annex")
    clock.now += step
    result = await here.next(30)
    assert here.row("annex") == before
    if step > 0:
        missing = result["since_start"]["annex"]["missing_h"]
        assert missing == pytest.approx(step / 3600, abs=0.001)
    clock.now += max(0.0, -step)  # back at the old point: still nothing twice
    await here.next(0)
    assert here.row("annex") == before
    clock.now += 30
    await here.next()
    gained = here.row("annex")["known_h"] - before["known_h"]
    assert gained == pytest.approx(30 / 3600)


# -- a silent meter ------------------------------------------------------------------
async def test_a_gap_of_a_meter_is_not_filled_in(here):
    await here.begin(WHOLE)
    _meter(here)
    await here.next()
    before = {key: here.row(key) for key in ("main", "annex")}
    for state in ("unavailable", "unavailable", "800", "800"):
        _meter(here, state)
        result = await here.next()
    gained = {
        key: here.row(key)["known_h"] - row["known_h"] for key, row in before.items()
    }
    assert gained["main"] == pytest.approx(120 / 3600)
    assert gained["annex"] == pytest.approx(30 / 3600)  # the last step alone
    paid = here.row("annex")["measured_eur"] - before["annex"]["measured_eur"]
    assert paid == pytest.approx(0.8 * 30 / 3600 * 0.6)
    missing = result["since_start"]["annex"]["missing_h"]
    assert missing == pytest.approx(90 / 3600, abs=0.001)
    assert "missing_h" not in result["since_start"]["main"]


# -- connections -----------------------------------------------------------------------
def _totals_of(hass, entry):
    registry = er.async_get(hass)
    return {
        item.entity_id: item.unique_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if "_plan_" in item.unique_id
    }


async def test_a_connection_that_goes_and_comes_back_begins_at_zero(here):
    await here.begin(WHOLE)
    for _ in range(3):
        await here.next()
    ids = _totals_of(here.hass, here.entry)
    assert len(ids) == 14
    second = here.entry.data[c.CONF_EXTRA_CONNECTIONS]
    plan = await _again(here, **{c.CONF_EXTRA_CONNECTIONS: []})
    assert not plan.wanted and not _totals_of(here.hass, here.entry)
    plan = await _again(here, **{c.CONF_EXTRA_CONNECTIONS: second})
    assert _totals_of(here.hass, here.entry) == ids
    assert not any(here.row("annex").values())
    await here.next()
    assert here.row("annex")["known_h"] == pytest.approx(30 / 3600)


async def test_a_sensor_that_the_owner_renamed_stays_his(here):
    """Nothing is made again at a reload; only what has no use any more goes."""
    await here.begin(WHOLE)
    registry = er.async_get(here.hass)
    names = {}
    for number, entity in enumerate(_totals_of(here.hass, here.entry)):
        names[f"sensor.mine_{number}"] = registry.async_get(entity).unique_id
        registry.async_update_entity(entity, new_entity_id=f"sensor.mine_{number}")
    removed = []

    def look(event):
        if event.data["action"] == "remove":
            removed.append(event.data["entity_id"])

    here.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, look)
    await _again(here)
    assert _totals_of(here.hass, here.entry) == names and not removed
    (second,) = here.entry.data[c.CONF_EXTRA_CONNECTIONS]
    alone = {**second, "has_inverter": False}
    await _again(here, **{c.CONF_EXTRA_CONNECTIONS: [alone]})
    assert not _totals_of(here.hass, here.entry)


async def test_the_sensors_go_on_over_midnight(here):
    """The day changes, the total since the start does not begin again."""
    here.freezer.move_to(datetime(2026, 12, 15, 22, 58, tzinfo=timezone.utc))
    await here.begin(WHOLE)
    seen = []
    for _ in range(8):
        _meter(here)
        result = await here.next()
        state = here.hass.states.get(IDS["annex_real"]).state
        seen.append(None if state == "unknown" else float(state))
    values = [value for value in seen if value is not None]
    assert values == sorted(values) and values[-1] > 0.8 * 180 / 3600 * 0.6
    today = result["today"]["annex"]["known_h"]
    assert today < result["since_start"]["annex"]["known_h"] - 0.02


async def test_one_connection_has_no_such_sensors(ready):
    entry, _ = await _setup(ready)
    assert not _totals_of(ready, entry)


# -- within one run -----------------------------------------------------------------------
def test_more_days_than_are_kept_do_not_change_the_total():
    account = BankAccount(("a",))
    account.set_energy(100, 0.2)
    flow = SideFlow(0.0, 0.0, 0.1, 1.0, 0.0)
    first = datetime(2026, 1, 1).date()
    for number in range(100):
        day = first + timedelta(days=number)
        account.step(day, 1.0, [flow], [(0.3, 0.1)], 1.0, 0.0)
        total = account.totals("")["a"]
        assert total["bought_kwh"] == pytest.approx(number + 1)
        assert total["house_eur"] == pytest.approx((number + 1) * (0.3 + 0.02))
    assert len(account.days) == 62


@pytest.mark.parametrize("seed", range(8))
async def test_within_a_run_it_never_goes_back_and_the_books_agree(here, clock, seed):
    """At random: prices, silent meters, clocks that are set, levels and long steps."""
    rng = random.Random(seed)
    own = _own(here.hass, "luna", "annex", rng.choice(["watch", "hold", "charge"]))
    here.listed = (0, 24)
    await here.begin(WHOLE, own, sharing=rng.random() < 0.5)
    plan, real = here.plan, 0.0
    bank = plan._coordinator._smart_charging_planner
    way = (bank.setting(c.CONF_SMART_CHARGE_EFFICIENCY) / 100) ** 0.5
    wear = bank.setting(c.CONF_SMART_CHARGE_WEAR_COST)
    accounts = [plan.account, *plan.private.values()]

    def sums():
        left = right = 0.0
        for account in accounts:
            left += account.whole()[1]
            right += account.corrected("")[1]
            for row in account.totals("").values():
                left += row["house_eur"]
                right += row["bought_eur"] - row["sold_eur"]
                right += row["from_battery_kwh"] / way * wear
        return left - right

    start, before = sums(), plan.account.totals("")
    for _ in range(60):
        here.price_two(rng.choice(["unavailable", "-0.30", "0.05", "0.70"]))
        _meter(here, rng.choice(["800", "3000", "-1500", "unavailable"]))
        if rng.random() < 0.2:
            level = str(rng.randint(5, 95))
            here.hass.states.async_set("sensor.luna_level", level)
        seconds = rng.choice([10, 30, 50, 50, 290, 400])
        real += seconds
        clock.now += seconds
        here.freezer.tick(rng.choice([0, 0, 0, 0, -3600, -40, 90, 7200]))
        result = await here.next(seconds)
        now = plan.account.totals("")
        for key, row in now.items():
            for field in FIELDS:
                assert row[field] >= before[key][field]
            assert row["known_h"] <= real / 3600 + 1e-9
            assert all(math.isfinite(value) for value in row.values())
        before = now
        assert sums() == pytest.approx(start, abs=1e-7)
        since = result.get("since_start", {})
        assert since.keys() == {"main", "annex"}


# -- the history in Home Assistant ----------------------------------------------------------
IDS = {
    "annex_bought": "sensor.electricity_planner_annex_plan_bought_kwh",
    "annex_real": "sensor.electricity_planner_annex_plan_measured_eur",
    "main_real": "sensor.electricity_planner_main_plan_measured_eur",
    "main_cost": "sensor.electricity_planner_main_plan_house_eur",
}


async def test_the_statistics_keep_the_totals_over_two_restarts(here):
    """With the real recorder: the sum is that of all runs, without jump or double.

    The money goes up and down: the second house also sells.
    """
    hass = here.hass
    start = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    here.freezer.move_to(start - timedelta(seconds=10))
    here.price_two("0.60")
    await here.begin(WHOLE)
    expected, states = dict.fromkeys(IDS, 0.0), {key: [] for key in IDS}
    fields = {
        "annex_bought": ("annex", "bought_kwh"),
        "annex_real": ("annex", "measured_eur"),
        "main_real": ("main", "measured_eur"),
        "main_cost": ("main", "house_eur"),
    }

    def total(key):
        connection, field = fields[key]
        row = here.plan._account_result()["since_start"][connection]
        return row.get(field) or 0.0

    resets = set()
    for run in range(3):
        for number in range(14):
            _meter(here, "1500" if (number + run) % 3 else "-4000")
            await here.next(45)
            for key, entity in IDS.items():
                state = hass.states.get(entity)
                if state.state not in ("unknown", "unavailable"):
                    states[key].append(float(state.state))
                    resets.add(state.attributes["last_reset"])
        # What the sensors show is one update behind: let them come level.
        await here.coordinator.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
        for key in IDS:
            expected[key] += total(key)
            shown = float(hass.states.get(IDS[key]).state)
            assert shown == pytest.approx(total(key), abs=2e-4)
        if run < 2:
            here.freezer.tick(70)
            await _again(here)
    assert len(resets) == 3
    assert any(b < a for a, b in zip(states["annex_real"], states["annex_real"][1:]))
    await async_wait_recording_done(hass)
    for minute in range(0, 45, 5):
        do_adhoc_statistics(hass, start=start + timedelta(minutes=minute))
    await async_wait_recording_done(hass)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        set(IDS.values()),
        "5minute",
        None,
        {"sum", "state", "last_reset"},
    )
    for key, entity in IDS.items():
        rows = found[entity]
        assert rows[-1]["sum"] == pytest.approx(expected[key], abs=6e-4), key
        assert len({row["last_reset"] for row in rows}) == 3
    sums = [row["sum"] for row in found[IDS["annex_bought"]]]
    assert sums == sorted(sums) and sums[0] >= 0
    steps = [b - a for a, b in zip(sums, sums[1:])]
    assert max(steps) < 1.6 * 300 / 3600  # no jump: never more than five minutes can be


async def test_the_sensors_have_classes_that_go_together(here, caplog):
    await here.begin(WHOLE)
    await here.next()
    await here.next()
    for entity, unique in _totals_of(here.hass, here.entry).items():
        state = here.hass.states.get(entity)
        money = unique.endswith("_eur")
        assert state.attributes["state_class"] == "total"
        assert state.attributes["device_class"] == ("monetary" if money else "energy")
        assert state.attributes["unit_of_measurement"] == ("EUR" if money else "kWh")
        since = here.plan.counting_since.isoformat()
        assert dt_util.parse_datetime(
            state.attributes["last_reset"]
        ) == dt_util.parse_datetime(since)
    assert "state class" not in caplog.text and "device class" not in caplog.text


# -- choices of the owner ------------------------------------------------------------------------
async def test_the_choices_for_the_second_car_survive(cars):
    """Kept by the switch and the time themselves, over a reload of the settings."""
    entry, coordinator = await _enabled(cars)
    planner = coordinator.connection_cars.planners["annex"]
    assert planner.store is None and planner.enabled
    asked = planner.ready_at, planner.ready_time
    assert await cars.config_entries.async_reload(entry.entry_id)
    await cars.async_block_till_done(wait_background_tasks=True)
    again = cars.data[c.DOMAIN][entry.entry_id].connection_cars.planners["annex"]
    assert again is not planner and again.enabled
    assert (again.ready_at, again.ready_time) == asked
    switch = "switch.electricity_planner_annex_car_ready_by"
    await cars.services.async_call(
        "switch", "turn_off", {"entity_id": switch}, blocking=True
    )
    assert await cars.config_entries.async_reload(entry.entry_id)
    await cars.async_block_till_done(wait_background_tasks=True)
    again = cars.data[c.DOMAIN][entry.entry_id].connection_cars.planners["annex"]
    assert not again.enabled and again.ready_time == asked[1]


@pytest.mark.parametrize("extra", [{"ready_at": "soon"}, {}, None])
async def test_a_choice_without_its_moment_is_not_taken_over(cars, extra):
    switch = "switch.electricity_planner_annex_car_ready_by"
    at = "time.electricity_planner_annex_car_ready_time"
    mock_restore_cache_with_extra_data(
        cars, ((State(switch, "on"), extra), (State(at, "06:15:00"), None))
    )
    _, coordinator = await _planner(cars, CAR)
    planner = coordinator.connection_cars.planners["annex"]
    assert not planner.enabled and planner.ready_time == "06:15"


async def test_a_choice_survives_a_start_of_home_assistant(cars):
    switch = "switch.electricity_planner_annex_car_ready_by"
    moment = dt_util.utcnow() + timedelta(hours=6)
    mock_restore_cache_with_extra_data(
        cars, ((State(switch, "on"), {"ready_at": moment.isoformat()}),)
    )
    _, coordinator = await _planner(cars, CAR)
    planner = coordinator.connection_cars.planners["annex"]
    assert planner.enabled and planner.ready_at == moment
