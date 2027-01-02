# flake8: noqa: F811
"""The sensors of the balance: only with the targets on, and right in the statistics."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.electricity_planner.bank_account import SharedAccount
from custom_components.electricity_planner.connection_sensors import SharedBalance
from tests.test_connection_lock import _entities, _planner, _start
from tests.test_shared_balance import HOUSE, REST, SETTINGS, _house, snap
from tests.test_shared_plan import site  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

NAME = "sensor.electricity_planner_shared_"
PER_HOUSE = ("paid_in", "taken_out", "wear", "in_unknown", "out_unknown", "gap")
ALL = {NAME + "balance"} | {
    f"{NAME}{role}_{field}" for role in ("first", "second") for field in PER_HOUSE
}
NAMED = replace(
    SETTINGS,
    first=replace(HOUSE, name="Front"),
    second=replace(HOUSE, name="Back"),
)


class Publisher:
    """What the publisher of the targets does with the hook."""

    def __init__(self, hass, freezer):
        self.hass, self.freezer, self.tick = hass, freezer, 0.0

    async def begin(self):
        self.entry = await _start(self.hass)
        self.hook = SharedBalance(self.hass, self.entry)
        return self

    async def on(self, settings=NAMED):
        add = _planner(self.hass, self.entry).meters.add_entities
        self.hook.apply(True, settings, add)
        await self.settle()

    async def off(self):
        self.hook.apply(False)
        await self.settle()

    async def settle(self):
        await self.hass.async_block_till_done(wait_background_tasks=True)

    async def reload(self):
        self.hook.stop()
        assert await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.settle()
        self.hook = SharedBalance(self.hass, self.entry)
        await self.on()

    def look(self, first=REST, second=REST, level=None, **more):
        self.hook.follow(snap(self.tick, first, second, level, **more))

    async def go(self, seconds, first=REST, second=REST, **more):
        """Let both houses go on like this."""
        self.look(first, second, **more)
        while seconds > 0:
            step = min(20, seconds)
            seconds -= step
            self.tick += step
            self.freezer.tick(step)
            self.look(first, second, **more)
        await self.settle()

    def value(self, name):
        return float(self.hass.states.get(NAME + name).state)

    def there(self):
        return {e for e in self.hass.states.async_entity_ids() if e.startswith(NAME)}


@pytest.fixture
async def houses(site, freezer):
    return await Publisher(site, freezer).begin()


BUYS = _house(2300, 2000)
USES = _house(-500, -1000)


async def test_they_exist_only_with_the_targets_on(houses):
    assert not houses.there()
    await houses.off()
    assert not houses.there()
    await houses.on()
    assert houses.there() == ALL
    assert all(houses.hass.states.get(one).state in ("0.0", "0") for one in ALL)
    await houses.off()
    assert not houses.there()
    assert not [
        one for one in _entities(houses.hass, houses.entry) if "_shared_" in one
    ]
    await houses.on()
    assert houses.there() == ALL


async def test_old_ones_go_when_it_starts_with_the_targets_off(houses):
    await houses.on()
    houses.hook.stop()
    assert await houses.hass.config_entries.async_reload(houses.entry.entry_id)
    await houses.settle()
    SharedBalance(houses.hass, houses.entry).apply(False)
    await houses.settle()
    assert not [
        one for one in _entities(houses.hass, houses.entry) if "_shared_" in one
    ]


async def test_off_before_they_are_added(houses):
    add = _planner(houses.hass, houses.entry).meters.add_entities
    houses.hook.apply(True, NAMED, add)
    houses.hook.apply(False)
    await houses.settle()
    assert not houses.there()


async def test_off_while_home_assistant_still_has_to_add_them(houses):
    late = []
    houses.hook.apply(True, NAMED, lambda sensors, _update: late.extend(sensors))
    houses.hook.apply(False)
    _planner(houses.hass, houses.entry).meters.add_entities(late, False)
    await houses.settle()
    assert len(late) == len(ALL) and not houses.there()


async def test_every_start_begins_a_new_account(houses):
    await houses.on()
    await houses.go(60, BUYS, USES)
    assert houses.value("first_paid_in") > 0
    before = houses.hass.states.get(NAME + "balance").attributes["last_reset"]
    await houses.on()
    assert houses.value("first_paid_in") == houses.value("balance") == 0
    after = houses.hass.states.get(NAME + "balance").attributes["last_reset"]
    assert datetime.fromisoformat(str(after)) > datetime.fromisoformat(str(before))


async def test_units_names_and_the_account(houses):
    begun = dt_util.utcnow()
    await houses.on()
    await houses.go(3600, BUYS, REST)
    await houses.go(3600, REST, USES)
    account = houses.hook.account
    for number, role in enumerate(("first", "second")):
        for field in PER_HOUSE:
            mine = getattr(account.houses[number], field)
            assert houses.value(f"{role}_{field}") == pytest.approx(mine, abs=1e-4)
    assert houses.value("first_paid_in") == pytest.approx(0.4)
    assert houses.value("second_wear") == pytest.approx(0.02)
    balance = houses.hass.states.get(NAME + "balance")
    assert float(balance.state) == pytest.approx(account.balance, abs=1e-5)
    assert float(balance.state) > 0.1  # the second house owes the first
    for role, owed in (("first", 1), ("second", -1)):
        left = owed * float(balance.state)
        left += balance.attributes[f"{role}_in_battery"]
        left += balance.attributes[f"{role}_corrections"]
        made = houses.value(f"{role}_paid_in") - houses.value(f"{role}_taken_out")
        assert made == pytest.approx(left, abs=5e-5)
    assert balance.attributes["unknown_cost_kwh"] == pytest.approx(
        account.unknown, abs=1e-4
    )
    for name, unit, kind in (
        ("balance", "EUR", "monetary"),
        ("first_paid_in", "EUR", "monetary"),
        ("second_out_unknown", "kWh", "energy"),
        ("second_gap", "h", "duration"),
    ):
        state = houses.hass.states.get(NAME + name).attributes
        assert (state["unit_of_measurement"], state["device_class"]) == (unit, kind)
        assert state["state_class"] == "total"
        assert datetime.fromisoformat(str(state["last_reset"])) >= begun
    shown = houses.hass.states.get(NAME + "second_gap").attributes["friendly_name"]
    assert "Back" in shown and "Front" not in shown


async def test_settings_that_are_not_complete_show_nothing(houses):
    await houses.on(None)
    assert {houses.hass.states.get(one).state for one in ALL} == {"unavailable"}
    await houses.on()
    assert houses.value("balance") == 0


async def test_an_error_in_the_account_stays_there(houses, monkeypatch, caplog):
    """H14, as far as the hook goes: nothing comes back and nothing is raised."""
    await houses.on()
    before = dict(_planner(houses.hass, houses.entry).data)

    def fail(*_args):
        raise RuntimeError("the account fails")

    with monkeypatch.context() as patch:
        patch.setattr(SharedAccount, "step", fail)
        await houses.go(60, BUYS, USES)
    assert caplog.text.count("The balance between the houses stops") == 1
    assert houses.hass.states.get(NAME + "balance").state == "unavailable"
    assert _planner(houses.hass, houses.entry).data == before
    await houses.on()
    await houses.go(60, BUYS, USES)
    assert houses.value("first_paid_in") > 0


@pytest.mark.parametrize("amount", [0, 1000, -1000])
async def test_the_first_house_does_not_notice_the_balance(houses, amount):
    planner = _planner(houses.hass, houses.entry)

    def first():
        return {
            s.entity_id: (s.state, dict(s.attributes))
            for s in houses.hass.states.async_all()
            if s.entity_id not in ALL
        }

    await planner.async_refresh()
    await houses.settle()
    before = first()
    await houses.on()
    houses.hook.account.balance = float(amount)
    houses.look(BUYS, USES)
    await planner.async_refresh()
    await houses.settle()
    assert houses.value("balance") == amount
    assert first() == before


# -- H13: the real recorder -------------------------------------------------------
async def _changes(hass, start, period, names):
    """What the card of Home Assistant shows per day or month."""
    await async_wait_recording_done(hass)
    moment = start
    # Day and month need whole hours. Home Assistant shows a day of 25 hours only after
    # its second one.
    while moment < start + timedelta(hours=3):
        do_adhoc_statistics(hass, start=moment)
        moment += timedelta(minutes=5)
    await async_wait_recording_done(hass)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        {NAME + name for name in names},
        period,
        None,
        {"change"},
    )
    return {
        name: [round(row["change"], 4) for row in found[NAME + name]] for name in names
    }


NAMES = ("first_paid_in", "second_taken_out", "balance", "first_gap")


@pytest.mark.parametrize(
    "midnight",
    [
        pytest.param(datetime(2026, 12, 16, tzinfo=timezone.utc), id="midnight"),
        pytest.param(datetime(2027, 1, 1, tzinfo=timezone.utc), id="month end"),
        pytest.param(datetime(2026, 3, 29, tzinfo=timezone.utc), id="23 hours"),
        pytest.param(datetime(2026, 10, 25, tzinfo=timezone.utc), id="25 hours"),
    ],
)
async def test_hx8_in_the_statistics(houses, midnight):
    """Paid in and a part used before midnight, the rest after it and a reload."""
    hass = houses.hass
    await hass.config.async_set_time_zone("Europe/Brussels")
    border = dt_util.start_of_local_day(midnight.date()).astimezone(timezone.utc)
    start = border - timedelta(hours=1)
    houses.freezer.move_to(start)
    await houses.on()
    await houses.go(1800, _house(5300, 5000))  # 2.5 kWh at 0.20
    await houses.go(1800, REST, USES)
    day_one = {name: houses.value(name) for name in NAMES}
    await houses.go(900, REST, USES)
    await houses.go(600, _house(None, 2000), REST)  # 10 minutes without a meter
    day_two = {name: houses.value(name) - day_one[name] for name in NAMES}
    await houses.reload()
    assert houses.value("first_paid_in") == 0
    await houses.go(600, _house(5300, 5000))
    for name in NAMES:
        day_two[name] += houses.value(name)
    assert day_one["first_paid_in"] == pytest.approx(0.5)
    assert day_one["balance"] > 0.05 and day_two["balance"] > 0.02
    assert day_two["first_gap"] == pytest.approx(1 / 6, abs=1e-3)
    period = (
        "month"
        if border.astimezone(dt_util.get_default_time_zone()).day == 1
        else "day"
    )
    changes = await _changes(hass, start, period, NAMES)
    for name in NAMES:
        # One update of 20 s around midnight may fall on the other day.
        one_update = {"first_paid_in": 0.006, "first_gap": 0.006}.get(name, 0.002)
        expected = [day_one[name], day_two[name]]
        assert changes[name] == pytest.approx(expected, abs=one_update), name
        assert sum(changes[name]) == pytest.approx(sum(expected), abs=2e-4), name
