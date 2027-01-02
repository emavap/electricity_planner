"""The publisher over restarts, late work, a trial, phases, cars and private batteries.

The decision is replaced here: these tests are about what it gets and what is shown.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.electricity_planner import shared_targets as module
from custom_components.electricity_planner.shared_types import (
    Memory,
    PhaseTarget,
    PlannedFlow,
)
from tests.test_connection_lock import _start
from tests.test_shared_targets import REAL, TRIAL, _block, _go, _report, clock  # noqa
from tests.test_smart_charging_setup import ready  # noqa: F401

# flake8: noqa: F811
BASE = (
    "name",
    "mode",
    "grid_target_w",
    "max_charge_w",
    "max_discharge_w",
    "short_w",
    "reason",
)


class Decision:
    """A decision that says what it is told to, and keeps what it got."""

    def __init__(self):
        self.seen = []
        self.charge = 0.0
        self.wait = None

    def __call__(self, snapshot, settings, memory):
        self.seen.append((snapshot, settings, memory))
        if self.wait is not None:
            self.wait.wait(10)
        targets = module.safe_set(settings, f"answer {len(self.seen)}")
        flow = PlannedFlow(0.0, self.charge, 0.0)
        first = replace(targets.first, mode="serve", planned=flow)
        if first.phases:
            phases = tuple(PhaseTarget(n, 2 * n, 3 * n) for n in (1, 2, 3))
            first = replace(first, phases=phases)
        return replace(targets, first=first), Memory()


@pytest.fixture
def decision(monkeypatch):
    made = Decision()
    monkeypatch.setattr(module, "_decide", made)
    return made


def _seen(hass):
    return hass.states.get(REAL).attributes


def _starting(hass):
    return "starting, until " in _seen(hass)["first_reason"]


async def _run(hass, block):
    entry = await _start(hass, {"shared_targets": block}, "options")
    return entry


def _set(hass, name, value, unit):
    hass.states.async_set(
        f"sensor.{name}",
        str(value),
        {"unit_of_measurement": unit},
        force_update=True,
    )


@pytest.mark.parametrize("what", ["reload", "edit"])
async def test_after_a_reload_or_a_change_it_starts_again(ready, clock, decision, what):
    entry = await _run(ready, _block())
    await _go(ready, clock, 200)
    assert not _starting(ready)
    before = ready.states.get(REAL).state
    if what == "reload":
        assert await ready.config_entries.async_reload(entry.entry_id)
    else:
        block = _block()
        block["battery"]["first_part"] = 0.3
        ready.config_entries.async_update_entry(
            entry, options={"shared_targets": block}
        )
    await ready.async_block_till_done(wait_background_tasks=True)
    await _go(ready, clock, 20)
    assert _starting(ready)
    assert _seen(ready)["first_mode"] == _seen(ready)["second_mode"] == "safe"
    assert int(ready.states.get(REAL).state) > int(before)
    await _go(ready, clock, 150)
    assert _starting(ready)
    await _go(ready, clock, 40)
    assert not _starting(ready)


@pytest.mark.parametrize("jump", [-300, 300])
async def test_a_jump_of_five_minutes_begins_again(
    ready, clock, decision, monkeypatch, jump
):
    await _run(ready, _block())
    await _go(ready, clock, 200)
    real = module.time.monotonic
    # Only the clock of the computer jumps; the other one goes on.
    monkeypatch.setattr(module.time, "monotonic", lambda: real() - jump)
    clock.tick(jump)
    await _go(ready, clock, 30)
    assert _starting(ready) is (jump > 0)
    if jump < 0:
        assert "clock was set back, waiting until" in _seen(ready)["first_reason"]
    assert _seen(ready)["first_mode"] == _seen(ready)["second_mode"] == "safe"


async def test_the_change_to_summer_time_is_no_jump(ready, freezer, decision):
    await ready.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(datetime(2027, 3, 28, 0, 55, tzinfo=timezone.utc))
    _report(ready)
    await _run(ready, _block())
    await _go(ready, freezer, 200)
    assert not _starting(ready)
    for _ in range(15):
        await _go(ready, freezer, 10)
        assert not _starting(ready)
    assert dt_util.now().hour == 3


async def _a_moment():
    """Let real time pass; asyncio.sleep() does not end on the clock of the test."""
    loop = asyncio.get_running_loop()
    for _ in range(3):
        await loop.run_in_executor(None, threading.Event().wait, 0.01)


async def _ticks(hass, freezer, seconds):
    """Go on without waiting for a calculation that does not end."""
    for _ in range(seconds // 10):
        freezer.tick(10)
        _report(hass)
        async_fire_time_changed(hass, dt_util.utcnow())
        await _a_moment()


async def test_a_hang_gives_no_new_set(ready, clock, decision):
    await _run(ready, _block())
    await _go(ready, clock, 200)
    decision.wait = threading.Event()
    await _ticks(ready, clock, 10)
    last, calls = ready.states.get(REAL), len(decision.seen)
    try:
        await _ticks(ready, clock, 90)
        assert ready.states.get(REAL) == last  # not changed, not made longer
        await _ticks(ready, clock, 100)
        assert ready.states.get(REAL).state == "unavailable"
        assert len(decision.seen) == calls  # one calculation at a time
    finally:
        decision.wait.set()
    decision.wait = None
    await ready.async_block_till_done(wait_background_tasks=True)
    assert ready.states.get(REAL).state == "unavailable"  # the answer was too old
    await _go(ready, clock, 20)
    assert ready.states.get(REAL).state != "unavailable"


async def test_an_answer_for_old_settings_is_not_published(ready, clock, decision):
    entry = await _run(ready, _block())
    await _go(ready, clock, 200)
    decision.wait = threading.Event()
    await _ticks(ready, clock, 10)
    old = f"answer {len(decision.seen)}"
    try:
        block = _block()
        block["first"]["name"] = "Other"
        ready.config_entries.async_update_entry(
            entry, options={"shared_targets": block}
        )
        await _a_moment()
    finally:
        decision.wait.set()
    decision.wait = None
    await ready.async_block_till_done(wait_background_tasks=True)
    state = ready.states.get(REAL)
    assert state.attributes.get("first_reason") != old
    await _go(ready, clock, 20)
    assert _seen(ready)["first_name"] == "Other" and _starting(ready)


async def test_what_the_decision_remembers_is_kept_only_after_the_start(
    ready, clock, decision
):
    await _run(ready, _block())
    await _go(ready, clock, 170)
    starting = [memory for _s, _c, memory in decision.seen]
    assert len({id(memory) for memory in starting}) == len(starting)
    await _go(ready, clock, 60)
    assert decision.seen[-1][2] is not decision.seen[-2][2]


async def test_a_trial_counts_the_second_house_once_and_has_its_own_battery(
    ready, clock, decision
):
    block = _block("trial")
    del block["second"]["inverter_entity"]
    block["second"]["solar_entity"] = "sensor.second_sun"
    decision.charge = 2000.0
    calls = []
    ready.bus.async_listen(EVENT_CALL_SERVICE, lambda event: calls.append(event))

    def more():
        _set(ready, "second_meter", -1000, "W")
        _set(ready, "second_sun", 1500, "W")

    async def go(seconds):
        for _ in range(seconds // 10):
            clock.tick(10)
            _report(ready)
            more()
            async_fire_time_changed(ready, dt_util.utcnow())
            await ready.async_block_till_done(wait_background_tasks=True)

    more()
    await _run(ready, block)
    await go(200)
    snapshot = decision.seen[-1][0]
    assert snapshot.second.inverter_w.value == 0
    assert snapshot.second.meter_w.value == -1000
    assert snapshot.slots[0].second.load_w == 500  # 1.5 kW sun, 0.5 kW used
    assert snapshot.slots[0].second.solar_w == 1500
    level = snapshot.level.value
    assert level > 65  # it began at the measured level and charged on paper

    _set(ready, "bank", 20, "%")
    clock.tick(10)
    more()
    async_fire_time_changed(ready, dt_util.utcnow())
    await ready.async_block_till_done(wait_background_tasks=True)
    assert decision.seen[-1][0].level.value >= level
    assert ready.states.get(REAL) is None
    shown = ready.states.get(TRIAL)
    assert shown.state == "trial"
    assert json.loads(shown.attributes["trial_set"])["calculated_level"] >= level - 0.1
    assert not calls  # it tells nothing to any device


def _keys(role, *more):
    return {f"{role}_{key}" for key in (*BASE, *more)}


def _phased(control):
    block = _block()
    block["first"]["phase_control"] = control
    block["first"]["phases"] = [
        {
            "meter_entity": f"sensor.phase_{n}",
            **({"inverter_entity": "sensor.phase_inverter"} if n == 1 else {}),
            "import_limit": 1300,
            "breaker_limit": 1600,
            "allowed_peak": 1600,
            "max_charge": 500 if n == 1 else 0,
            "max_discharge": 500 if n == 1 else 0,
        }
        for n in (1, 2, 3)
    ]
    return block


def _private(role):
    block = _block()
    block[role]["private"] = [
        {
            "name": "small",
            "capacity": 2,
            "max_charge": 500,
            "max_discharge": 500,
            "level_entity": "sensor.small_level",
            "power_entity": "sensor.small_power",
            "working_entity": "binary_sensor.small",
            "charging_is_negative": True,
            "can_rest": True,
        }
    ]
    return block


def _car():
    block = _block()
    block["second"]["car_entity"] = "sensor.car"
    return block


PHASE_KEYS = [
    f"phase_{n}_{key}"
    for n in (1, 2, 3)
    for key in ("grid_target_w", "max_charge_w", "max_discharge_w")
]


@pytest.mark.parametrize(
    ("block", "first", "second"),
    [
        (_block(), (), ()),
        (_phased(True), PHASE_KEYS, ()),
        (_phased(False), (), ()),
        (_private("first"), ("private_rest",), ()),
        (_private("second"), (), ("private_rest",)),
        (_car(), (), ("car_allowed", "car_limit_w")),
    ],
    ids=["base", "phases", "whole house", "private 1", "private 2", "car"],
)
async def test_each_set_has_exactly_the_keys_that_apply(
    ready, clock, decision, block, first, second
):
    await _run(ready, block)
    expected = {"contract", "number", "valid_from", "valid_until", "missing"}
    expected |= _keys("first", *first) | _keys("second", *second)
    for _ in range(22):
        await _go(ready, clock, 10)
        state = ready.states.get(REAL)
        shown = set(state.attributes) - {"friendly_name", "icon"}
        assert shown == expected
        assert state.state == str(state.attributes["number"])
    if "phase_1_max_charge_w" in _keys("first", *first) - _keys("first"):
        assert _seen(ready)["first_phase_3_max_discharge_w"] == 9


async def test_the_decision_gets_each_phase_with_its_own_readings(
    ready, clock, decision
):
    for n in (1, 2, 3):
        _set(ready, f"phase_{n}", n * 2000, "W")
    _set(ready, "phase_inverter", -300, "W")
    await _run(ready, _phased(True))
    await _go(ready, clock, 10)
    snapshot, settings, _memory = decision.seen[-1]
    assert [p.meter_w.value for p in snapshot.first.phases] == [2000, 4000, 6000]
    assert [p.inverter_w.value for p in snapshot.first.phases] == [-300, 0, 0]
    assert settings.first.phase_control and len(settings.first.phases) == 3
    assert settings.first.phases[2].max_charge_w == 0


async def test_the_decision_gets_the_car_and_how_old_the_meter_is(
    ready, clock, decision
):
    _set(ready, "car", 3.5, "kW")
    await _run(ready, _car())
    await _go(ready, clock, 10)
    snapshot, settings, _memory = decision.seen[-1]
    assert snapshot.second.car_w.value == 3500 and snapshot.first.car_w is None
    assert settings.second.has_car and not settings.first.has_car
    assert snapshot.second.car_planned is None
    ready.states.async_remove("sensor.second_meter")
    ready.states.async_set("sensor.first_meter", "unavailable")
    clock.tick(10)
    async_fire_time_changed(ready, dt_util.utcnow())
    await ready.async_block_till_done(wait_background_tasks=True)
    snapshot = decision.seen[-1][0]
    assert snapshot.second.meter_w.value is None
    assert snapshot.first.meter_w.value is None


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        ({"control": True, "charge": True}, True),
        ({"control": True, "charge": False}, False),
        ({"control": False, "charge": True}, None),
        (None, None),
    ],
)
def test_the_plan_of_the_second_car(plan, expected):
    planner = SimpleNamespace(data={"connection_cars": {"annex": plan}})
    reader = module.Reader(None, planner, {}, False)
    item = {"connection": "annex"}
    assert reader._car_planned("second", item) is expected
    assert reader._car_planned("first", item) is None


async def test_the_decision_gets_the_private_battery_as_it_is(ready, clock, decision):
    _set(ready, "small_level", 40, "%")
    _set(ready, "small_power", -150, "W")
    ready.states.async_set("binary_sensor.small", "on")
    await _run(ready, _private("second"))
    await _go(ready, clock, 60)
    (private,) = decision.seen[-1][0].second.private
    assert (private.level.value, private.power_w.value, private.off) == (40, 150, False)
    assert private.power_w.age_s >= 60  # reported once, a minute ago
    assert decision.seen[-1][0].first.private == ()
    ready.states.async_set("binary_sensor.small", "off")
    ready.states.async_set("sensor.small_power", "unknown")
    await _go(ready, clock, 10)
    (private,) = decision.seen[-1][0].second.private
    assert private.off and private.power_w.value is None
