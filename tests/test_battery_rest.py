"""The battery rests while power is cheap: when, how it is carried out, and what it says."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.electricity_planner as integration
from custom_components.electricity_planner import smart_charging, switch
from custom_components.electricity_planner.const import (
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_PHASE_GRID_POWER_ENTITY,
    CONF_PHASE_MODE,
    CONF_PHASES,
    CONF_SMART_CHARGE_ENABLED,
    CONF_SMART_CHARGE_REST,
    DOMAIN,
    PHASE_MODE_THREE,
)
from custom_components.electricity_planner.smart_charge_optimizer import (
    RestRule,
    SmartChargeParams,
    SmartChargeSlot,
    kept_for,
    optimize,
    simulate_rest,
    simulate_slot,
)
from tests.test_release_6_7_16 import NOW, _refresh, site  # noqa: F401
from tests.test_smart_charging import smart  # noqa: F401

# 30 kWh, reserve 25 %, 80 % round trip, import limit 3.15 kW.
PARAMS = SmartChargeParams(30, 25, 100, 0.8, 0.02, 4.0, 3.15, 0.24)
NEW = RestRule(0.5)


def _slots(*runs, load=1.0, **other):
    return [
        SmartChargeSlot(0.25, price, 0.02, load, other.get("solar", 0.0))
        for price, count in runs
        for _ in range(count)
    ]


# 21 ct now, 27 ct later: with losses and wear buying costs over 28 ct, but the energy
# that is there is worth more later.
EVENING = _slots((0.21, 8), (0.27, 32))


# -- the decision ------------------------------------------------------------------
def test_it_rests_while_power_is_cheap_and_uses_the_battery_later():
    result = optimize(12.0, EVENING, PARAMS, NEW)
    assert result.rest and not result.charge
    assert result.rest_slots[:8] == tuple(range(8))
    assert result.rest_gain_per_kwh > 0.03


def test_without_the_rule_nothing_changes():
    rng = random.Random(4)
    for _ in range(60):
        slots = [
            SmartChargeSlot(
                0.25,
                rng.uniform(-0.05, 0.4),
                0.02,
                rng.uniform(0, 4),
                rng.choice((0, 2)),
            )
            for _ in range(rng.randint(8, 40))
        ]
        result = optimize(rng.uniform(5, 30), slots, PARAMS)
        assert not result.rest and result.rest_slots == ()
        assert result.rest_gain_per_kwh == float("-inf")


def test_enough_energy_for_all_dear_hours_means_no_rest():
    assert not optimize(29.0, _slots((0.28, 8), (0.30, 8)), PARAMS, NEW).rest


@pytest.mark.parametrize("later,rests", [(0.215, False), (0.235, True)])
def test_a_small_difference_does_not_start_a_rest(later, rests):
    slots = _slots((0.21, 8), (later, 40))
    params = replace(PARAMS, future_price=0.10)
    assert optimize(12.0, slots, params, NEW).rest is rests


def test_a_running_rest_goes_on_until_it_really_costs():
    params = replace(PARAMS, future_price=0.10)
    near = _slots((0.21, 4), (0.212, 60))
    dearer = _slots((0.21, 4), (0.19, 60))
    assert not optimize(12.0, near, params, NEW).rest
    assert optimize(12.0, near, params, RestRule(0.5, 2.0)).rest
    assert not optimize(12.0, dearer, params, RestRule(0.5, 2.0)).rest
    # It first lasts as long as the shortest charge.
    assert optimize(12.0, dearer, params, RestRule(0.5, 0.25)).rest
    assert not optimize(12.0, dearer, params, RestRule(0.5, 0.5)).rest


def test_no_start_that_the_plan_ends_too_soon():
    short = _slots((0.21, 1), (0.27, 32))
    assert optimize(12.0, short, PARAMS, NEW).rest_slots[0] == 0
    assert not optimize(12.0, short, PARAMS, NEW).rest
    assert optimize(12.0, _slots((0.21, 2), (0.27, 32)), PARAMS, NEW).rest


def test_a_later_rest_counts_in_the_plan():
    """Without it the energy seems lost to the next hours, and nothing is kept."""
    slots = _slots((0.21, 8), (0.215, 40), (0.27, 8))
    result = optimize(12.0, slots, PARAMS, NEW)
    assert result.rest and result.rest_gain_per_kwh > 0.02


@pytest.mark.parametrize("energy", [7.5, 5.0])
def test_at_the_reserve_there_is_nothing_to_rest(energy):
    assert simulate_rest(energy, EVENING[0], PARAMS) is None
    assert not optimize(energy, EVENING, PARAMS, NEW).rest
    assert not optimize(energy, EVENING, PARAMS, RestRule(0.5, 1.0)).rest


def test_surplus_sun_is_not_a_matter_of_rest():
    assert simulate_rest(12.0, SmartChargeSlot(1, 0.2, 0.02, 1, 2), PARAMS) is None
    sunny = [replace(EVENING[0], solar_kw=3.0), *EVENING[1:]]
    assert not optimize(12.0, sunny, PARAMS, NEW).rest
    assert not optimize(12.0, sunny, PARAMS, RestRule(0.5, 1.0)).rest
    # A cloud more or less does not cut a rest that has just begun.
    assert optimize(12.0, sunny, PARAMS, RestRule(0.5, 0.25)).rest


def test_the_end_of_the_price_list_counts_the_usual_price():
    flat = _slots((0.21, 8))
    assert optimize(12.0, flat, PARAMS, NEW).rest
    assert not optimize(12.0, flat, replace(PARAMS, future_price=0.15), NEW).rest


def test_a_negative_price_is_never_worse_than_the_battery():
    after, _, cost = simulate_rest(12.0, SmartChargeSlot(1, -0.05, 0, 2, 0), PARAMS)
    assert after == 12.0 and cost == pytest.approx(-0.1)


# -- money and limits, by a judge that knows nothing of the optimizer ---------------
def _judge(energy, slot, action, params):
    """Meter and battery in plain steps of one minute: (energy, cost, highest grid)."""
    way, floor = params.efficiency**0.5, params.capacity_kwh * params.reserve_soc / 100
    cost = high = 0.0
    for _ in range(round(slot.hours * 60)):
        need = slot.load_kw - slot.solar_kw
        give = (
            need
            if action == "use"
            else need - max(0, params.grid_limit_kw - slot.car_kw)
        )
        give = min(
            max(0, give), params.max_charge_kw, max(0, energy - floor) * way * 60
        )
        grid = slot.car_kw + need - give
        energy -= give / 60 / way
        cost += grid / 60 * slot.buy_price
        high = max(high, grid)
    return energy, cost, high


@pytest.mark.parametrize("car", [0.0, 1.5, 3.15])
@pytest.mark.parametrize("load", [0.5, 2.0, 5.0])
def test_rest_costs_what_the_meter_counts_and_stays_under_the_limit(load, car):
    slot = SmartChargeSlot(1, 0.21, 0.02, load, 0, car)
    energy, cost, high = _judge(25, slot, "rest", PARAMS)
    rested = simulate_rest(25, slot, PARAMS)
    if car >= 3.15:
        # No room beside the car: exactly as without rest.
        assert rested is None
        rested = simulate_slot(25, False, slot, PARAMS)
    assert rested[0] == pytest.approx(energy, abs=0.01)
    assert rested[2] == pytest.approx(cost, abs=0.01)
    assert high <= 3.15 + 1e-9 or load - 4.0 + car > 3.15


def test_a_followed_plan_is_cheaper_for_the_judge():
    """Random days: resting saves money, and never more than its margin is lost."""
    rng, saved = random.Random(7), []
    for _ in range(25):
        base = rng.uniform(0.18, 0.24)
        slots = _slots(
            *((base + rng.uniform(-0.03, 0.10), 8) for _ in range(5)),
            load=rng.uniform(0.5, 2.5),
        )
        totals = []
        for allowed in (False, True):
            energy, total, since = 14.0, 0.0, None
            for number in range(len(slots)):
                running = None if since is None else (number - since) * 0.25
                rule = (RestRule(0.5, running),) if allowed else ()
                # Buying is left out: this is about rest alone.
                params = replace(PARAMS, max_charge_kw=4.0, max_soc=1)
                rest = optimize(energy, slots[number:], params, *rule).rest
                since = (number if since is None else since) if rest else None
                energy, cost, _ = _judge(
                    energy, slots[number], "rest" if rest else "use", params
                )
                total += cost
            totals.append(total - energy * 0.8**0.5 * PARAMS.future_price)
        saved.append(totals[0] - totals[1])
    assert sum(saved) > 0.5
    assert min(saved) > -0.02


def test_kept_for_the_dearest_hour_before_the_next_charge():
    slots = _slots((0.21, 4), (0.27, 4), (0.31, 4), (0.15, 4), (0.40, 4))
    assert kept_for(20, slots, PARAMS, range(12, 16), range(4)) == 8
    assert kept_for(20, slots, PARAMS, (), range(4)) == 16
    assert kept_for(20, slots, PARAMS, (), range(20)) is None


# -- inside the planner --------------------------------------------------------------
@pytest.fixture
def resting(smart):  # noqa: F811
    """A cheap evening before dear hours; 45 % in the battery."""
    smart.prices = lambda start: 150 if start < NOW + timedelta(hours=3) else 190
    smart.history = 0.2
    smart.site.set("sensor.house_consumption", 1200)
    build = smart.build
    smart.build = lambda **more: build(**{CONF_SMART_CHARGE_REST: True, **more})
    return smart


async def _rest(world, **more):
    coordinator = world.build(**more)
    data = await _refresh(coordinator)
    assert data["smart_charge_plan"]["rest"] is True, data["smart_charge_plan"]
    assert data["battery_rest"] is data["battery_reserve_hold"] is True
    return coordinator, data


def _as_without(data):
    assert not data.get("battery_rest")
    assert not data.get("battery_reserve_hold")


async def test_the_grid_feeds_the_house(resting):
    _, data = await _rest(resting)
    assert data["battery_grid_charging"] is False
    assert data["grid_setpoint"] == 1200
    assert "while the battery rests" in data["grid_setpoint_reason"]
    assert data["battery_grid_charging_reason"].startswith("Smart: the battery rests")


@pytest.mark.parametrize("value", [None, False])
async def test_switched_off_there_is_no_trace(resting, value):
    data = await _refresh(resting.build(**{CONF_SMART_CHARGE_REST: value}))
    assert data["smart_charge_plan"]["available"]
    _as_without(data)
    assert "battery_rest" not in data and "rest" not in data["smart_charge_plan"]
    assert data["grid_setpoint"] == 0


async def test_the_switch_works_within_the_quarter(resting):
    coordinator, _ = await _rest(resting)
    coordinator.config[CONF_SMART_CHARGE_REST] = False
    _as_without(await _refresh(coordinator))
    coordinator.config[CONF_SMART_CHARGE_REST] = True
    coordinator._smart_charging_planner._rest_from = None
    coordinator._smart_charging_planner._resting_since = None
    assert (await _refresh(coordinator))["battery_rest"] is True


async def test_a_peak_stays_under_the_limit(resting):
    coordinator, _ = await _rest(resting)
    resting.site.set("sensor.house_consumption", 9000)
    data = await _refresh(coordinator)
    assert data["battery_rest"] is True
    highest = coordinator.decision_engine.grid_charge_limit(data["monthly_grid_peak"])
    assert data["grid_setpoint"] == highest


async def test_the_limit_holds_for_every_load(resting):
    """From the gate: also with a low month peak."""
    resting.site.set("sensor.peak", 300)
    coordinator, _ = await _rest(resting)
    rng = random.Random(92023)
    for _ in range(40):
        resting.site.set("sensor.house_consumption", rng.randrange(350, 9000))
        data = await _refresh(coordinator)
        aim = coordinator.decision_engine.grid_charge_limit(data["monthly_grid_peak"])
        assert data["battery_rest"] and 0 <= data["grid_setpoint"] <= aim


async def test_a_level_that_jumps_to_full(resting):
    """From the gate: as a planner that starts with that level."""
    coordinator, _ = await _rest(resting)
    resting.site.set("sensor.battery_soc_1", 100)
    after = await _refresh(coordinator)
    fresh = await _refresh(resting.build())
    assert bool(after.get("battery_rest")) == bool(fresh.get("battery_rest"))


async def test_sun_comes(resting):
    coordinator, _ = await _rest(resting)
    resting.site.set("sensor.solar_production", 3000)
    assert (await _refresh(coordinator))["grid_setpoint"] == 0


async def test_the_car_keeps_all_its_room(resting):
    """The same charger limit and grid power for the car as without rest."""
    seen = []
    for allowed in (False, True):
        coordinator = resting.build(**{CONF_SMART_CHARGE_REST: allowed})
        await _refresh(coordinator)
        coordinator._manual_override_manager.slots["car_grid_charging"] = {
            "value": True,
            "reason": "car",
            "set_at": NOW,
            "expires_at": None,
        }
        resting.site.set("sensor.car_power", 3600)
        data = await _refresh(coordinator)
        assert bool(data.get("battery_rest")) is allowed
        seen.append((data["charger_limit"], data["grid_components"]["car"]))
        resting.site.set("sensor.car_power", 0)
    assert seen[0] == seen[1]


async def test_no_rest_while_the_battery_helps_the_car(resting, monkeypatch):
    coordinator, _ = await _rest(resting)
    monkeypatch.setattr(
        coordinator._car_ready_planner,
        "async_build_plan",
        AsyncMock(return_value={"battery_help_w": 1000}),
    )
    _as_without(await _refresh(coordinator))


async def test_the_level_goes_and_jumps(resting):
    coordinator, _ = await _rest(resting)
    kept = resting.site.hass.states._states.pop("sensor.battery_soc_1")
    coordinator._last_battery_soc = {}
    data = await _refresh(coordinator)
    if not data["smart_charge_plan"]["available"]:
        _as_without(data)
    resting.site.hass.states._states["sensor.battery_soc_1"] = kept
    resting.site.set("sensor.battery_soc_1", 20)  # at the reserve: the old rule
    data = await _refresh(coordinator)
    assert data["smart_charge_plan"]["hold"] is True
    assert not data.get("battery_rest") and data["battery_reserve_hold"] is True
    assert "keep the battery reserve" in data["grid_setpoint_reason"]


async def test_the_reserve_is_reached_during_a_rest(resting):
    """The old rule takes over, with its words; the car gives way to the house."""
    coordinator, _ = await _rest(resting)
    resting.site.set(LEVEL, 20)
    data = await _refresh(coordinator)
    assert data["smart_charge_plan"]["rest"] is False
    assert not data.get("battery_rest") and data["battery_reserve_hold"] is True
    assert "keep the battery reserve" in data["grid_setpoint_reason"]


async def test_no_rest_without_the_house_load(resting):
    coordinator, _ = await _rest(resting)
    resting.site.hass.states._states.pop("sensor.house_consumption")
    coordinator._smart_charging_planner._load_reading = None
    _as_without(await _refresh(coordinator))


@pytest.mark.parametrize("value", [True, False])
async def test_by_hand_is_as_without_rest(resting, value):
    """A forced charge, and "no grid charging", during a rest."""
    seen = []
    for allowed in (False, True):
        coordinator = resting.build(**{CONF_SMART_CHARGE_REST: allowed})
        await _refresh(coordinator)
        coordinator._manual_override_manager.slots["battery_grid_charging"] = {
            "value": value,
            "reason": "hand",
            "set_at": NOW,
            "expires_at": None,
        }
        data = await _refresh(coordinator)
        assert not data.get("battery_rest")
        assert "forced_during_reserve_hold" not in data
        seen.append(
            [
                data[key]
                for key in ("grid_setpoint", "charger_limit", "battery_reserve_hold")
            ]
        )
    assert seen[0] == seen[1]


async def test_too_few_prices_end_the_rest(resting):
    coordinator, _ = await _rest(resting)
    before = resting.prices
    resting.prices = lambda start: before(start) if start < NOW else None
    _as_without(await _refresh(coordinator))
    _as_without(await _refresh(coordinator))
    assert coordinator._smart_charging_planner._resting_since is None


GRID, HOUSE, LEVEL = "sensor.grid", "sensor.house_consumption", "sensor.battery_soc_1"
READINGS = pytest.mark.parametrize("entity", [GRID, HOUSE, LEVEL])
NO_NUMBER = ["removed", "unavailable", "unknown", "text", "nan", "inf", "-inf", ""]
# The level has no highest age: it may only report when it changes.
FAULTS = pytest.mark.parametrize(
    "entity,fault",
    [(e, f) for e in (GRID, HOUSE, LEVEL) for f in NO_NUMBER]
    + [(GRID, "old"), (HOUSE, "old")],
)
SEEN = (
    "grid_setpoint",
    "charger_limit",
    "battery_grid_charging",
    "battery_reserve_hold",
)
SEEN += ("battery_grid_charging_reason",)


def _break(world, entity, fault):
    """Spoil one reading; return what puts it back."""
    states = world.hass.states._states
    good = states[entity]
    if fault == "removed":
        del states[entity]
    elif fault == "old":
        at = NOW - timedelta(minutes=16)
        states[entity] = SimpleNamespace(
            state=good.state,
            attributes=dict(good.attributes),
            last_reported=at,
            last_updated=at,
            last_changed=at,
        )
    else:
        world.set(entity, fault)
    return lambda: states.__setitem__(entity, good)


@FAULTS
async def test_a_bad_reading_ends_a_rest_for_half_an_hour(resting, entity, fault):
    """At once all is as with rest off; the next rest waits 30 minutes."""
    off = resting.build(**{CONF_SMART_CHARGE_REST: False})
    await _refresh(off)
    on, _ = await _rest(resting)
    back = _break(resting.site, entity, fault)
    one, two = await _refresh(off), await _refresh(on)
    _as_without(two)
    assert [one.get(key) for key in SEEN] == [two.get(key) for key in SEEN]
    back()
    one, two = await _refresh(off), await _refresh(on)
    _as_without(two)
    assert [one.get(key) for key in SEEN] == [two.get(key) for key in SEEN]
    planner = on._smart_charging_planner
    assert planner._rest_from == NOW + timedelta(minutes=30)
    planner._rest_from = NOW + timedelta(seconds=1)
    _as_without(await _refresh(on))
    planner._rest_from = NOW
    assert (await _refresh(on))["battery_rest"] is True


@FAULTS
async def test_no_rest_begins_with_a_bad_reading(resting, entity, fault):
    """Without a rest before it there is nothing to wait for."""
    back = _break(resting.site, entity, fault)
    coordinator = resting.build()
    _as_without(await _refresh(coordinator))
    back()
    assert (await _refresh(coordinator))["battery_rest"] is True


@READINGS
async def test_a_reading_that_comes_and_goes_moves_the_target_once(resting, entity):
    coordinator, data = await _rest(resting)
    seen = [data["grid_setpoint"]]
    for _ in range(8):
        back = _break(resting.site, entity, "unavailable")
        seen.append((await _refresh(coordinator))["grid_setpoint"])
        back()
        seen.append((await _refresh(coordinator))["grid_setpoint"])
    assert seen == [1200] + [0] * 16


def _by_hand(value):
    def leave(world, coordinator, _patch):
        slots = coordinator._manual_override_manager.slots
        slots["battery_grid_charging"] = {
            "value": value,
            "reason": "hand",
            "set_at": NOW,
            "expires_at": None,
        }
        return lambda: slots.update(battery_grid_charging=None)

    return leave


def _by_plan(name, plan):
    def leave(_world, coordinator, patch):
        owner = coordinator
        *path, last = name.split(".")
        for part in path:
            owner = getattr(owner, part)
        before = getattr(owner, last)
        mock = AsyncMock if last.startswith("async") else Mock
        patch.setattr(owner, last, mock(return_value=plan))
        return lambda: patch.setattr(owner, last, before)

    return leave


def _by_setting(key):
    def leave(_world, coordinator, _patch):
        coordinator.config[key] = False
        return lambda: coordinator.config.update({key: True})

    return leave


def _by_targets(_world, coordinator, _patch):
    before = coordinator.entry
    stored = {"shared_targets": {"mode": "on"}}
    coordinator.entry = SimpleNamespace(data={}, options=stored)
    return lambda: setattr(coordinator, "entry", before)


def _by_reserve(world, _coordinator, _patch):
    world.site.set(LEVEL, 20)
    return lambda: world.site.set(LEVEL, 45)


SELLING = {"active": True, "export_power": 2000, "reason": "sell"}
PAID = {"enabled": True, "active": True, "import_power": 2000, "reason": "paid"}
WAYS_OUT = {
    "car help": _by_plan(
        "_car_ready_planner.async_build_plan", {"battery_help_w": 1000}
    ),
    "forced": _by_hand(True),
    "no grid charging": _by_hand(False),
    "reserve": _by_reserve,
    "selling": _by_plan("_calculate_arbitrage_mode_plan", SELLING),
    "paid to use": _by_plan("_calculate_negative_buy_plan", PAID),
    "rest off": _by_setting(CONF_SMART_CHARGE_REST),
    "smart charging off": _by_setting(CONF_SMART_CHARGE_ENABLED),
    "shared targets": _by_targets,
}


@pytest.mark.parametrize("missing", [GRID, HOUSE, LEVEL, "prices"])
@pytest.mark.parametrize("way", WAYS_OUT)
async def test_the_wait_is_set_also_when_something_else_ends_the_rest(
    resting, monkeypatch, way, missing
):
    """Both in one update; then both are gone again."""
    if way == "reserve" and missing == LEVEL:
        pytest.skip("one sensor cannot do both")
    coordinator, _ = await _rest(resting)
    prices = resting.prices
    undo = WAYS_OUT[way](resting, coordinator, monkeypatch)
    if missing == "prices":
        resting.prices = lambda start: None
    else:
        back = _break(resting.site, missing, "unavailable")
    assert not (await _refresh(coordinator)).get("battery_rest")
    assert coordinator._smart_charging_planner._rest_from == NOW + timedelta(minutes=30)
    undo()
    if missing == "prices":
        resting.prices = prices
    else:
        back()
    _as_without(await _refresh(coordinator))
    coordinator._smart_charging_planner._rest_from = NOW
    assert (await _refresh(coordinator))["battery_rest"] is True


def _by_prices(world, _coordinator, _patch):
    good = world.prices
    world.prices = lambda start: 190 if start < NOW + timedelta(hours=3) else 150
    return lambda: setattr(world, "prices", good)


def _by_reading(entity, fault):
    return lambda world, _coordinator, _patch: _break(world.site, entity, fault)


def _by_no_prices(world, _coordinator, _patch):
    good = world.prices
    world.prices = lambda start: None
    return lambda: setattr(world, "prices", good)


EVERY_WAY = {
    **WAYS_OUT,
    "other prices": _by_prices,
    "no prices": _by_no_prices,
    "no grid reading": _by_reading(GRID, "unavailable"),
    "no house reading": _by_reading(HOUSE, "nan"),
    "old house reading": _by_reading(HOUSE, "old"),
    "no level": _by_reading(LEVEL, "unavailable"),
}
every_way = pytest.mark.parametrize("way", EVERY_WAY)


@every_way
async def test_at_most_one_rest_starts_per_half_hour(resting, monkeypatch, way):
    """Whatever ends it comes and goes every minute, for two hours."""
    resting.prices = lambda start: 150 if start < NOW + timedelta(hours=5) else 190
    if way == "other prices":
        bad = lambda start: (
            190 if start < NOW + timedelta(hours=5) else 150
        )  # noqa: E731
        good = resting.prices

        def leave(world, _coordinator, _patch):
            world.prices = bad
            return lambda: setattr(world, "prices", good)

    else:
        leave = EVERY_WAY[way]
    coordinator = resting.build()
    starts, before = [], False
    for minute in range(0, 120, 2):
        for part, out in enumerate((False, True)):
            now = NOW + timedelta(minutes=minute + part)
            resting.site.clock["value"] = now
            undo = leave(resting, coordinator, monkeypatch) if out else None
            rests = bool((await _refresh(coordinator)).get("battery_rest"))
            if undo:
                assert not rests
                undo()
            if rests and not before:
                starts.append(now)
            before = rests
    assert starts[0] == NOW and len(starts) >= 2
    assert all(b - a >= timedelta(minutes=30) for a, b in zip(starts, starts[1:]))


@pytest.mark.parametrize("way", [*WAYS_OUT, "other prices"])
@pytest.mark.parametrize("minutes,waits", [(29, True), (30, False)])
async def test_only_a_rest_that_ended_early_is_followed_by_the_wait(
    resting, monkeypatch, way, minutes, waits
):
    coordinator, _ = await _rest(resting)
    resting.site.clock["value"] = NOW + timedelta(minutes=minutes)
    # The plan of this quarter is made before the disturbance.
    assert (await _refresh(coordinator))["battery_rest"] is True
    undo = EVERY_WAY[way](resting, coordinator, monkeypatch)
    assert not (await _refresh(coordinator)).get("battery_rest")
    undo()
    resting.site.clock["value"] = NOW + timedelta(minutes=minutes + 1)
    assert bool((await _refresh(coordinator)).get("battery_rest")) is not waits
    resting.site.clock["value"] = NOW + timedelta(minutes=minutes + 30)
    assert (await _refresh(coordinator))["battery_rest"] is True


async def test_a_long_choice_by_hand_sets_no_wait(resting, monkeypatch):
    """A rest that was never carried out cannot end."""
    coordinator = resting.build()
    undo = _by_hand(False)(resting, coordinator, monkeypatch)
    for minute in range(5):
        resting.site.clock["value"] = NOW + timedelta(minutes=minute)
        assert not (await _refresh(coordinator)).get("battery_rest")
    undo()
    assert (await _refresh(coordinator))["battery_rest"] is True


async def test_too_few_prices_set_the_wait_also_when_switched_off(resting):
    """An hour of prices is as good as none."""
    coordinator, _ = await _rest(resting)
    whole = resting.prices
    resting.prices = lambda s: whole(s) if s < NOW + timedelta(hours=1) else None
    coordinator.config[CONF_SMART_CHARGE_ENABLED] = False
    await _refresh(coordinator)
    assert coordinator._smart_charging_planner._rest_from == NOW + timedelta(minutes=30)


async def test_a_missing_sun_forecast_sets_the_wait(resting):
    coordinator, _ = await _rest(resting)
    planner = coordinator._smart_charging_planner
    resting.site.set("sensor.solar_today", "unavailable")
    planner._forecasts = {}
    planner._decision = None  # the next quarter
    _as_without(await _refresh(coordinator))
    assert planner._rest_from == NOW + timedelta(minutes=30)


async def test_a_price_that_is_missing_makes_the_next_rest_wait(resting):
    coordinator, _ = await _rest(resting)
    before = resting.prices
    resting.prices = lambda start: None
    _as_without(await _refresh(coordinator))
    resting.prices = before
    _as_without(await _refresh(coordinator))
    coordinator._smart_charging_planner._rest_from = NOW
    assert (await _refresh(coordinator))["battery_rest"] is True


async def test_a_level_that_is_clearly_wrong_counts_as_missing(resting, monkeypatch):
    coordinator, _ = await _rest(resting)
    wrong = {"level": 45.0, "second": 90.0}
    monkeypatch.setattr(
        coordinator, "_check_main_battery_level", AsyncMock(return_value=wrong)
    )
    _as_without(await _refresh(coordinator))
    assert coordinator._smart_charging_planner._rest_from is not None


@pytest.mark.parametrize("fault", ["unavailable", "nan", "old"])
@pytest.mark.parametrize("kind", ["grid", "house"])
async def test_every_phase_counts(resting, kind, fault):
    """One silent phase is enough, also when the others still give a total."""
    phases = {}
    for name in ("phase_1", "phase_2", "phase_3"):
        phases[name] = {
            CONF_PHASE_GRID_POWER_ENTITY: f"sensor.{name}_grid",
            CONF_PHASE_CONSUMPTION_ENTITY: f"sensor.{name}_house",
        }
        resting.site.set(f"sensor.{name}_grid", -400)
        resting.site.set(f"sensor.{name}_house", 400)
    coordinator, _ = await _rest(
        resting, **{CONF_PHASE_MODE: PHASE_MODE_THREE, CONF_PHASES: phases}
    )
    _break(resting.site, f"sensor.phase_2_{kind}", fault)
    assert not (await _refresh(coordinator)).get("battery_rest")


def _reported(good, value, at):
    """A sensor as Home Assistant keeps it, last heard of at a moment."""
    return SimpleNamespace(
        state=str(value),
        attributes=dict(good.attributes),
        last_reported=at,
        last_updated=at,
        last_changed=at,
    )


@pytest.mark.parametrize("steps", [0, 1])
async def test_a_level_that_only_reports_changes_does_not_end_a_rest(resting, steps):
    """Six hours on a moving clock; grid and house report at every update."""
    resting.prices = lambda start: 150 if start < NOW + timedelta(hours=8) else 190
    states = resting.site.hass.states._states
    good = {entity: states[entity] for entity in (GRID, HOUSE, LEVEL)}
    states[LEVEL] = _reported(good[LEVEL], 45, NOW)
    coordinator = resting.build()
    planner = coordinator._smart_charging_planner
    for number in range(6 * 12 + 1):
        now = NOW + timedelta(minutes=5 * number)
        resting.site.clock["value"] = now
        states[GRID] = _reported(good[GRID], -1200, now)
        states[HOUSE] = _reported(good[HOUSE], 1200, now)
        if steps and number and number % 24 == 0:  # 1 % less, every two hours
            states[LEVEL] = _reported(good[LEVEL], 45 - number // 24, now)
        data = await _refresh(coordinator)
        assert data["battery_rest"] is True, now
        assert data["grid_setpoint"] == 1200
        assert planner._rest_from is None and (
            number == 0 or planner._resting_since == NOW
        )


@pytest.mark.parametrize("entity", [GRID, HOUSE])
async def test_a_meter_that_goes_silent_ends_the_rest(resting, entity):
    coordinator, _ = await _rest(resting)
    states = resting.site.hass.states._states
    for minutes, rests in ((4, True), (6, False)):
        states[entity] = _reported(
            states[entity], states[entity].state, NOW - timedelta(minutes=minutes)
        )
        assert bool((await _refresh(coordinator)).get("battery_rest")) is rests


@pytest.mark.parametrize("level", [-1, 101, 4500])
async def test_a_level_outside_0_to_100_is_no_level(resting, level):
    coordinator, _ = await _rest(resting)
    resting.site.set(LEVEL, level)
    assert not (await _refresh(coordinator)).get("battery_rest")
    assert coordinator._smart_charging_planner._rest_from is not None


async def test_prices_that_change_within_the_quarter_make_a_new_plan(resting):
    coordinator, _ = await _rest(resting)
    resting.prices = lambda start: 190 if start < NOW + timedelta(hours=3) else 150
    data = await _refresh(coordinator)
    _as_without(data)
    fresh = await _refresh(resting.build())
    for key in ("current_price", "charge", "rest"):
        assert data["smart_charge_plan"][key] == fresh["smart_charge_plan"][key]


async def test_prices_that_are_added_within_the_quarter_make_a_new_plan(resting):
    whole = resting.prices
    resting.prices = lambda s: whole(s) if s < NOW + timedelta(hours=6) else None
    coordinator, data = await _rest(resting)
    short = data["smart_charge_plan"]["known_until"]
    resting.prices = whole
    plan = (await _refresh(coordinator))["smart_charge_plan"]
    assert plan["known_until"] > short and plan["rest"] is True


async def test_the_same_prices_make_no_new_plan(resting, monkeypatch):
    coordinator, _ = await _rest(resting)
    monkeypatch.setattr(smart_charging, "optimize", lambda *_: 1 / 0)
    assert (await _refresh(coordinator))["battery_rest"] is True


async def test_switched_off_the_plan_of_the_quarter_stays_as_before(resting):
    """The old behaviour of 7.1.2, kept on purpose."""
    coordinator = resting.build(**{CONF_SMART_CHARGE_REST: False})
    before = (await _refresh(coordinator))["smart_charge_plan"]["current_price"]
    resting.prices = lambda start: 190
    after = (await _refresh(coordinator))["smart_charge_plan"]["current_price"]
    assert after == before


async def test_a_restart_decides_again(resting):
    """The wait is not kept."""
    coordinator, _ = await _rest(resting)
    coordinator._smart_charging_planner._rest_from = NOW + timedelta(minutes=30)
    _as_without(await _refresh(coordinator))
    await _rest(resting)


async def test_shared_targets_switch_it_off(resting):
    for mode, rests in (("on", False), ("trial", True)):
        coordinator = resting.build()
        stored = {"shared_targets": {"mode": mode}}
        coordinator.entry = SimpleNamespace(data={}, options=stored)
        assert coordinator._smart_charging_planner.rest_enabled is rests


def test_a_charge_waits_for_a_short_rest():
    add = smart_charging.SmartChargingPlanner._add_rest
    result = SimpleNamespace(rest=True)
    for running, rests in ((0.25, True), (0.5, False), (None, False)):
        decision = {"charge": True, "current_price": 0.2, "usual_price": 0.2}
        add(decision, result, RestRule(0.5, running))
        assert (decision["rest"], decision["charge"]) == (rests, not rests)


# -- words and switch -----------------------------------------------------------------
async def test_the_words(resting):
    resting.site.set("sensor.grid", -1200)
    _, data = await _rest(resting)
    plan = data["explanation"]
    assert plan["state"] == "resting" and plan["now"] == "The battery rests"
    assert "high peaks" not in plan["why"]
    assert "The battery is kept for " in plan["why"]
    assert plan["why"].startswith("Power costs ")
    assert plan["short"] == "Grid powers house"


async def test_the_words_during_a_peak(resting):
    """The battery gives more than the grid here: no word about a share."""
    resting.site.set(HOUSE, 9000)
    resting.site.set(GRID, -3000)
    _, data = await _rest(resting)
    plan = data["explanation"]
    assert plan["state"] == "powering_house"
    assert plan["why"].startswith("The grid and the battery power the house together.")
    assert "most" not in plan["why"]


@pytest.mark.parametrize("grid", [0, -200, 500])
@pytest.mark.parametrize(
    "house,sun", [(1200, 0), (9000, 0), (1200, 1200), (1200, 3000)]
)
async def test_the_words_when_the_meter_shows_no_import(resting, grid, house, sun):
    """At 0 W and on export the words are those of a planner without rest."""
    for entity, value in (
        (GRID, grid),
        (HOUSE, house),
        ("sensor.solar_production", sun),
    ):
        resting.site.set(entity, value)
    coordinator, on = await _rest(resting)
    off = {**on, "battery_rest": False, "battery_reserve_hold": False}
    off["explanation"] = coordinator._explainer.build(off)
    for key in ("state", "now", "why", "short"):
        assert on["explanation"][key] == off["explanation"][key]
    assert "grid feeds" not in on["battery_grid_charging_reason"]


async def test_the_words_when_the_target_is_zero(resting):
    """The sun covers the house, while the meter still shows import."""
    resting.site.set("sensor.solar_production", 1200)
    resting.site.set(GRID, -600)
    _, data = await _rest(resting)
    assert data["grid_setpoint"] == 0
    assert "kept for" not in data["explanation"]["why"]
    assert data["explanation"]["short"] != "Grid powers house"


async def test_the_switch_saves_its_position(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, title="Electricity Planner", options={"keep": 1}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        config={"keep": 1}, data={}, async_request_refresh=AsyncMock()
    )
    toggle = switch.BatteryRestSwitch(coordinator, entry)
    toggle.hass = hass
    assert toggle.entity_id == "switch.electricity_planner_battery_rest"
    assert toggle.is_on is False
    await toggle.async_turn_on()
    assert toggle.is_on is True
    assert dict(entry.options) == {"keep": 1, CONF_SMART_CHARGE_REST: True}
    await toggle.async_turn_off()
    assert entry.options[CONF_SMART_CHARGE_REST] is False


def test_the_switch_does_not_reload_the_planner():
    assert CONF_SMART_CHARGE_REST in integration.LIVE_UPDATE_OPTIONS
