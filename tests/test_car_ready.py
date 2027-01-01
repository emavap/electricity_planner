"""Car ready by a time: a simulated car, charger and house battery."""

from __future__ import annotations

import os
import random
from datetime import datetime, time, timedelta
from itertools import product
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electricity_planner import car_ready
from custom_components.electricity_planner import time as time_platform
from custom_components.electricity_planner.car_ready import (
    CarReadyPlanner,
    next_occurrence,
)
from custom_components.electricity_planner.car_ready_optimizer import (
    START_COST,
    CarSlot,
    cost_at_once,
    plan_car,
)
from custom_components.electricity_planner.const import DOMAIN
from custom_components.electricity_planner.sensor import CarReadyPlanSensor
from custom_components.electricity_planner.switch import (
    CarReadyBySwitch,
    CarReadyUseBatterySwitch,
)
from tools.offline_replay import car_world as cw
from tools.offline_replay.closed_loop import (
    LOCAL_TZ,
    Plant,
    Site,
    run_sync,
    synthetic_site,
)

LIMIT_KW = 3.6  # 90% of the 4000 W base
DAY = datetime(2026, 1, 14, tzinfo=LOCAL_TZ)


def ts(day: int, hour: float) -> int:
    """Return hours after midnight of DAY + day as a timestamp."""
    moment = DAY + timedelta(days=day)
    return int(moment.timestamp() + hour * 3600)


def switch_on(battery: bool = True):
    async def action(_world, coordinator):
        await coordinator.car_ready.async_set_enabled(True)
        if not battery:
            await coordinator.car_ready.async_set_use_battery(False)

    return action


def flat_site(prices=None, *, start: datetime = DAY, days: int = 2, **config) -> Site:
    """A quiet house: 300 W, no sun; ``prices`` maps a local hour to a raw price."""
    site = synthetic_site(start, days, 1, **config)
    site.house = [300.0] * len(site.house)
    site.solar = [0.0] * len(site.solar)
    site.car = [0.0] * len(site.car)
    prices = prices or (lambda moment: 0.10)
    site.prices = {
        t: prices(datetime.fromtimestamp(t, LOCAL_TZ)) for t in sorted(site.prices)
    }
    return site.finer(300)


def night(moment: datetime) -> float:
    return 0.05 if 2 <= moment.hour < 6 else 0.20


def drive(site, world, begin, end, *, soc=50.0, plant=Plant(), **options):
    result = run_sync(
        site,
        datetime.fromtimestamp(begin, LOCAL_TZ),
        datetime.fromtimestamp(end, LOCAL_TZ),
        start_soc=soc,
        plant=plant,
        world=world,
        **options,
    )
    assert not result.errors, result.errors[:2]
    return result


def evening(site=None, *, soc=70.0, house_soc=50.0, until=8.0, battery=True, **kw):
    """Plug in at 21:00 with ready at 07:00; return (world, result)."""
    options = kw.pop("options", {})
    world = cw.CarWorld(
        soc=soc,
        plugged=kw.pop("plugged", [(ts(0, 21), ts(2, 0))]),
        events=[(ts(0, 21), switch_on(battery)), *kw.pop("events", [])],
        **kw,
    )
    site = site or flat_site(night)
    return world, drive(site, world, ts(0, 20), ts(1, until), soc=house_soc, **options)


def at(world, day, hour):
    moment = ts(day, hour)
    return max((e for e in world.log if e["t"] <= moment), key=lambda e: e["t"])


def runs(world, key="allowed"):
    """Return the length in minutes of every on and off period in between."""
    out, begin, value = [], None, None
    for entry in world.log:
        if entry[key] != value:
            if begin is not None:
                out.append((value, (entry["t"] - begin) / 60))
            begin, value = entry["t"], entry[key]
    return out[1:]  # the first period began before the replay


# -- the calculation ---------------------------------------------------------


def test_plan_matches_every_possible_choice():
    rnd = random.Random(3)
    for _ in range(60):
        slots = [CarSlot(rnd.uniform(-0.1, 0.4), 1.0) for _ in range(8)]
        need = rnd.choice((1, 3, 5))
        plan = plan_car(slots, need)

        def cost(choice):
            total, on = 0.0, False
            for index, (used, slot) in enumerate(zip(choice, slots)):
                if used:
                    total += slot.price + index * 1e-4 + (index == 7) * 0.02
                    total += 0 if on else START_COST
                on = used
            return total

        best = min(
            cost(choice)
            for choice in product((False, True), repeat=8)
            if sum(choice) == need
        )
        assert cost([g > 0 for g in plan.grid]) == pytest.approx(best)
        assert plan.total == pytest.approx(need)


def test_battery_helps_only_when_needed_or_cheaper():
    slots = [CarSlot(0.10, 1.0, 1.0), CarSlot(0.10, 1.0, 1.0), CarSlot(0.50, 1.0, 1.0)]
    # Enough time, no value known: the grid alone.
    assert sum(plan_car(slots, 3, battery_kwh=9).battery) == 0
    # The dear slot is replaced when battery energy is worth less than its price.
    cheap = plan_car(slots, 3, battery_kwh=9, battery_value=0.2)
    assert cheap.grid[2] == 0 and sum(cheap.battery) == pytest.approx(1)
    assert cheap.cost == pytest.approx(0.2 + 0.2)
    assert sum(plan_car(slots, 3, battery_kwh=9, battery_value=0.49).battery) == 0
    # It never promises more than it has.
    assert sum(plan_car(slots, 3, battery_kwh=0.5, battery_value=0.2).battery) == 0
    # Not enough time: the battery adds what is missing and it has.
    late = plan_car(slots, 5, battery_kwh=1.5)
    assert sum(late.battery) == pytest.approx(1.5)
    assert late.short_kwh == pytest.approx(0.5)
    assert plan_car(slots, 5, battery_kwh=9).short_kwh == 0


def test_cost_at_once_stops_when_full():
    slots = [CarSlot(0.3, 2.0), CarSlot(0.1, 2.0)]
    assert cost_at_once(slots, 3) == pytest.approx(0.7)


@pytest.mark.parametrize(
    ("now", "clock", "expected"),
    [
        ("2026-01-14T21:00:00+01:00", time(7), "2026-01-15T07:00:00+01:00"),
        ("2026-01-14T07:00:00+01:00", time(7), "2026-01-15T07:00:00+01:00"),
        ("2026-03-28T21:00:00+01:00", time(7), "2026-03-29T07:00:00+02:00"),
        ("2026-03-28T21:00:00+01:00", time(2, 30), "2026-03-29T03:30:00+02:00"),
        ("2026-10-24T21:00:00+02:00", time(7), "2026-10-25T07:00:00+01:00"),
    ],
)
def test_next_occurrence_follows_the_local_clock(now, clock, expected):
    saved = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(LOCAL_TZ)
    try:
        result = next_occurrence(clock, datetime.fromisoformat(now))
    finally:
        dt_util.set_default_time_zone(saved)
    assert result == datetime.fromisoformat(expected)


# -- a normal night ------------------------------------------------------------


def test_waits_for_the_cheap_hours_and_switches_itself_off():
    world, _ = evening(soc=80)
    first = at(world, 0, 21.2)
    assert first["state"] == "waiting" and not first["allowed"]
    assert first["expected_soc_at_ready"] == 90 and first["target_soc"] == 90
    assert first["needed_kwh"] == pytest.approx(8)
    assert first["estimated_cost_eur"] < first["estimated_cost_now_eur"]
    assert len(first["reason"]) <= 80
    charged = [e for e in world.log if e["car_kw"] > 0]
    assert ts(1, 2) <= charged[0]["t"] and charged[-1]["t"] < ts(1, 7)
    assert at(world, 1, 7)["soc"] == pytest.approx(90, abs=0.5)
    assert at(world, 1, 7)["state"] == "done"
    assert at(world, 1, 8)["state"] == "done"  # the result stays on the screen


def test_both_switches_go_off_after_the_session():
    seen = []
    world, _ = evening(
        events=[
            (
                ts(1, 1),
                lambda _w, c: seen.append(
                    (c.car_ready.enabled, c.car_ready.use_battery)
                ),
            ),
            (
                ts(1, 7.5),
                lambda _w, c: seen.append(
                    (c.car_ready.enabled, c.car_ready.use_battery)
                ),
            ),
        ]
    )
    assert seen == [(True, True), (False, False)]


def test_switched_off_the_ordinary_rules_decide():
    world = cw.CarWorld(soc=50, plugged=[(ts(0, 21), ts(2, 0))])
    drive(flat_site(lambda m: 0.01), world, ts(0, 20), ts(0, 23))
    assert at(world, 0, 22.9)["state"] == "off"
    assert at(world, 0, 22.9)["allowed"]  # flat price below the threshold


def test_permissive_mode_has_no_influence():
    async def strict(_world, coordinator):
        await coordinator.async_clear_car_permissive_mode()

    normal, _ = evening()
    other, _ = evening(events=[(ts(0, 21.1), strict)])
    assert [e["car_kw"] for e in normal.log] == [e["car_kw"] for e in other.log]


def test_dear_night_still_makes_the_deadline():
    world, _ = evening(flat_site(lambda m: 0.9 if m.hour >= 20 or m.hour < 9 else 0.02))
    assert at(world, 1, 7)["soc"] >= 89.5


# -- not enough time and the house battery ---------------------------------------


def test_not_enough_time_starts_at_once_and_says_so():
    world, result = evening(soc=20, battery=False, until=12)
    first = at(world, 0, 21.2)
    assert first["state"] == "late" and first["allowed"]
    reached = at(world, 1, 7)["soc"]
    assert first["expected_soc_at_ready"] == pytest.approx(reached, abs=3)
    assert reached < 70
    # Late: it goes on to the target after the chosen time, then switches off.
    assert at(world, 1, 8)["state"] == "late" and at(world, 1, 8)["car_kw"] > 0
    assert max(r["grid_kw"] for r in result.rows) <= LIMIT_KW + 0.01


def test_house_battery_adds_power_without_a_higher_peak():
    alone, _ = evening(soc=40, house_soc=95, battery=False)
    helped, result = evening(soc=40, house_soc=95)
    assert at(alone, 1, 7)["soc"] < 85
    assert at(helped, 1, 7)["soc"] >= 89.5
    assert at(helped, 0, 21.2)["battery_kwh_planned"] > 0
    assert max(e["car_kw"] for e in helped.log) > LIMIT_KW
    assert max(r["grid_kw"] for r in result.rows) <= LIMIT_KW + 0.01
    # Never charging the battery and helping the car at the same moment.
    assert not any(e["help_w"] and e["battery_charge"] for e in helped.log)
    # The house keeps its reserve.
    assert min(r["soc"] for r in result.rows) >= 20 - 1


def test_a_small_house_load_jump_stays_within_the_limit():
    site = flat_site(night)
    begin = site.row(ts(0, 22))
    site.house[begin : begin + 6] = [1200.0] * 6  # 900 W more at once
    world, result = evening(site, soc=30, house_soc=100)
    assert at(world, 0, 21.9)["help_w"] > 0
    assert max(r["grid_kw"] for r in result.rows) <= LIMIT_KW + 0.01


def test_only_the_battery_behind_the_setpoint_helps():
    """The smaller battery is never counted, also when it is the only full one."""
    site = flat_site(night)
    site.other_soc = [100.0] * len(site.house)
    world, _ = evening(site, soc=30, house_soc=60)
    alone, _ = evening(soc=30, house_soc=60)
    assert at(world, 0, 21.2)["battery_kwh_planned"] > 0
    assert (
        at(world, 0, 21.2)["battery_kwh_planned"]
        == at(alone, 0, 21.2)["battery_kwh_planned"]
    )


def test_low_house_battery_does_not_help():
    world, _ = evening(soc=40, house_soc=22)
    assert not any(e["help_w"] for e in world.log if e["t"] < ts(1, 1))


def test_the_largest_battery_counts_not_the_average():
    site = flat_site(night)
    site.other_soc = [100.0] * len(site.house)
    world, _ = evening(site, soc=40, house_soc=21)
    assert not any(e["help_w"] for e in world.log if e["t"] < ts(1, 1))


def test_battery_loss_halfway_slows_the_car_at_once():
    gone = (ts(0, 22), ts(1, 8), "soc_victron")
    world, _ = evening(soc=40, house_soc=95, options={"outages": [gone]})
    before = at(world, 0, 21.9)
    after = [e for e in world.log if ts(0, 22) <= e["t"] < ts(1, 6)]
    assert before["help_w"] > 0 and before["car_kw"] > LIMIT_KW
    # In the very step in which the reading disappears.
    assert all(e["help_w"] == 0 and e["limit"] <= LIMIT_KW * 1000 for e in after)


def test_import_above_the_limit_stops_the_help():
    class Weak(Plant):
        """An inverter that gives nothing although its level is fine."""

        def step(self, energy, net_kw, setpoint_kw, hours):
            return energy, net_kw

    world = cw.CarWorld(
        soc=40, plugged=[(ts(0, 21), ts(2, 0))], events=[(ts(0, 21), switch_on())]
    )
    drive(flat_site(night), world, ts(0, 20), ts(0, 23), soc=95, plant=Weak())
    helped = [e["t"] for e in world.log if e["help_w"]]
    assert helped, "the plan wanted help"
    # Two attempts of at most two readings each, then no more this session.
    assert len(helped) <= 4 and helped[-1] < ts(0, 22)


def test_battery_plans_around_the_car():
    world, result = evening(soc=50, house_soc=25, battery=False)
    charging = [e for e in world.log if e["car_kw"] > 0]
    assert charging
    # The car gets the whole limit, also with a low house battery.
    assert min(e["limit"] for e in charging) >= 3000
    assert max(r["grid_kw"] for r in result.rows) <= LIMIT_KW + 0.01


# -- the car's own limit -----------------------------------------------------------


def new_limit(value):
    def action(world, _coordinator):
        world.limit = value

    return action


@pytest.mark.parametrize("hour", [21.5, 26.5])
def test_raised_limit_before_and_during_the_session(hour):
    world, _ = evening(events=[(ts(0, hour), new_limit(100))], silent=[])
    assert at(world, 0, hour + 0.2)["target_soc"] == 100
    assert at(world, 1, 7)["soc"] >= 99


def test_raised_limit_after_the_session_needs_a_new_tap():
    raised = (ts(1, 5), new_limit(100))
    world, _ = evening(soc=88, events=[raised])
    assert at(world, 1, 4.9)["state"] == "done"
    assert at(world, 1, 5.5)["state"] == "done"
    assert at(world, 1, 5.5)["soc"] == pytest.approx(90, abs=0.5)
    again, _ = evening(soc=88, events=[raised, (ts(1, 5.2), switch_on())])
    assert at(again, 1, 7)["soc"] > 95


def test_lowered_limit_stops_and_is_done():
    world, _ = evening(soc=85, limit=100, events=[(ts(0, 22), new_limit(80))])
    assert at(world, 0, 22.2)["state"] == "done"
    assert not any(e["car_kw"] for e in world.log if e["t"] > ts(0, 22.2))


def test_unavailable_limit_keeps_the_last_one():
    def gone(world, _c):
        world.override[cw.LIMIT] = "unavailable"

    world, _ = evening(events=[(ts(0, 22), gone)])
    assert at(world, 0, 23)["target_soc"] == 90
    assert at(world, 1, 7)["soc"] >= 89


def test_gate2_never_known_limit_waits_then_assumes_ninety_percent():
    world, _ = evening(override={cw.LIMIT: "unknown"})
    waiting = at(world, 0, 21.2)
    assert waiting["state"] == "unknown_battery" and not waiting["allowed"]
    assert waiting["target_soc"] is None and "Waiting briefly" in waiting["reason"]
    fallback = at(world, 0, 21.25)
    assert fallback["target_soc"] == 90
    assert "assuming 90%" in fallback["battery_warning"]
    assert at(world, 1, 7)["soc"] >= 89


def test_unconfigured_limit_sensor_keeps_the_legacy_fallback_plan(monkeypatch):
    monkeypatch.delitem(cw.CAR_CONFIG, "car_ready_limit_entity")
    world, _ = evening(battery=False)
    plan = at(world, 0, 21)
    assert plan["planned_windows"] and plan["target_soc"] == 90
    assert "assuming 90%" in plan["battery_warning"]
    assert plan["expected_soc_at_ready"] is None


def test_gate2_unavailable_limit_from_another_plug_in_is_kept_until_replaced():
    def limit_gone(world, _coordinator):
        world.override[cw.LIMIT] = "unavailable"

    world = cw.CarWorld(
        soc=85,
        plugged=[(ts(0, 20), ts(0, 21)), (ts(0, 22), ts(2, 0))],
        events=[
            (ts(0, 21.5), limit_gone),
            (ts(0, 22), switch_on()),
            (ts(0, 22.5), lambda w, _c: w.override.pop(cw.LIMIT, None)),
            (ts(0, 22.5), new_limit(92)),
        ],
    )
    drive(flat_site(night), world, ts(0, 20), ts(0, 23))
    plan = at(world, 0, 22.2)
    assert plan["target_soc"] == 90 and not plan["allowed"]
    assert "last known charge limit" in plan["battery_warning"]
    new = at(world, 0, 22.6)
    assert new["target_soc"] == 92 and new["battery_warning"] is None


# -- battery level: late, missing, another car ----------------------------------------


def test_arrival_uses_a_four_minute_old_report_without_starting_a_paid_run():
    plug = ts(0, 21)
    world = cw.CarWorld(
        soc=80,
        plugged=[(plug, ts(2, 0))],
        reported=(80, plug - 240),
        silent=[(plug, plug + 600)],
        events=[(plug, switch_on())],
    )
    drive(flat_site(night), world, plug, ts(0, 23))
    arrival = at(world, 0, 21)
    assert arrival["battery_soc"] == 80
    assert arrival["state"] == "waiting" and not arrival["allowed"]
    assert "recent level from before plug-in" in arrival["battery_warning"]
    confirmed = at(world, 0, 21.2)
    assert confirmed["battery_warning"] is None and not confirmed["allowed"]


def test_silent_recent_arrival_report_survives_thirty_minutes():
    plug = ts(0, 21)
    world = cw.CarWorld(
        soc=85,
        plugged=[(plug, ts(2, 0))],
        reported=(85, plug - 240),
        silent=[(plug, ts(0, 23))],
        events=[(plug, switch_on())],
    )
    drive(flat_site(night), world, plug, ts(0, 23))
    before = at(world, 0, 21.45)
    assert before["battery_soc"] == 85 and not before["allowed"]
    later = at(world, 0, 21.5)
    assert later["state"] == "waiting" and later["battery_soc"] == 85
    assert not later["allowed"]


def _gate_tariff(moment):
    hour = moment.hour
    return 0.40 if 17 <= hour < 22 else 0.05 if 2 <= hour < 6 else 0.20


def _gate_cost(site, world):
    hours = (world.log[1]["t"] - world.log[0]["t"]) / 3600
    return sum(
        e["car_kw"] * site.prices[e["t"] // 900 * 900] * hours for e in world.log
    )


@pytest.mark.parametrize("soc", [75, 78, 82, 86])
@pytest.mark.parametrize("report_before_plug", [False, True])
def test_gate_quiet_fuller_car_waits_for_cheap_power(soc, report_before_plug):
    plug = ts(0, 17.6)
    site = flat_site(_gate_tariff).finer(60)
    world = cw.CarWorld(
        soc=soc,
        plugged=[(plug, ts(2, 0))],
        silent=[(plug - 300 if report_before_plug else ts(0, 17.83), ts(1, 9))],
        events=[(plug, switch_on(False))],
    )
    drive(site, world, ts(0, 16.6), ts(1, 9), soc=50)
    quiet = next(e for e in world.log if e["t"] >= ts(1, 0))
    assert quiet["battery_soc"] == soc and not quiet["allowed"]
    assert "over six hours" in quiet["battery_warning"]
    assert _gate_cost(site, world) <= (90 - soc) * 0.8 * 0.05 + 0.01
    assert at(world, 1, 7)["soc"] >= 89.5


@pytest.mark.parametrize("drop", ["off", "restart", "unavailable"])
def test_gate_brief_plug_dropout_keeps_the_cheap_plan(drop):
    def set_plug(value):
        def action(world, _coordinator):
            if value is None:
                world.override.pop(cw.CONNECTED)
            else:
                world.override[cw.CONNECTED] = value

        return action

    plug, blip = ts(0, 18), ts(0, 20.5)
    events = [(plug, switch_on(False))]
    if drop == "restart":
        events += [
            (blip - 60, set_plug("off")),
            (blip, restart()),
            (blip + 60, set_plug(None)),
        ]
    elif drop == "unavailable":
        events += [(blip, set_plug("unavailable")), (blip + 600, set_plug(None))]
    sessions = (
        [(plug, ts(2, 0))] if drop != "off" else [(plug, blip), (blip + 60, ts(2, 0))]
    )
    site = flat_site(_gate_tariff).finer(60)
    world = cw.CarWorld(
        soc=82, plugged=sessions, silent=[(ts(0, 18.5), ts(1, 9))], events=events
    )
    drive(site, world, ts(0, 17), ts(1, 9), soc=50)
    assert at(world, 0, 21)["battery_soc"] == 82
    assert _gate_cost(site, world) <= 0.33
    assert at(world, 1, 7)["soc"] >= 89.5


@pytest.mark.parametrize(
    "timestamp",
    [
        "unavailable",
        "bad date",
        "2026-02-31T12:00:00+00:00",
        "2099-01-01T00:00:00+00:00",
    ],
)
def test_gate_invalid_report_time_uses_current_ha_level(timestamp):
    plug = ts(0, 17.6)
    site = flat_site(_gate_tariff).finer(60)
    world = cw.CarWorld(
        soc=78,
        plugged=[(plug, ts(2, 0))],
        override={cw.REPORT: timestamp},
        events=[(plug, switch_on(False))],
    )
    drive(site, world, ts(0, 16.6), ts(1, 9), soc=50)
    first = at(world, 0, 17.6)
    assert first["battery_soc"] == 78 and not first["allowed"]
    assert "Home Assistant" in first["battery_warning"]
    assert _gate_cost(site, world) <= 0.49


@pytest.mark.parametrize("late", [False, True])
def test_gate_upgrade_with_legacy_silent_car_session(late):
    async def restore_legacy(_world, coordinator):
        old = coordinator.car_ready
        stored = {
            k: v
            for k, v in old._as_dict().items()
            if k not in ("last_unplugged_at", "last_energy_at")
        }
        if not late:
            stored.pop("plugged_at")  # Old store with inconclusive plug timing.
        new = CarReadyPlanner(coordinator)
        new._restore(stored)
        new.store = old.store
        coordinator._car_ready_planner = new

    plug, last, soc, restore_at = (
        (21.45, 23.25, 40, 29.4) if late else (18, 18.3, 74, 28.1)
    )

    def price(moment):
        if late:
            return _gate_tariff(moment)
        hour = moment.hour
        return 0.40 if 17 <= hour < 22 else 0.05 if hour in (2, 3, 6) else 0.30

    site = flat_site(price)
    world = cw.CarWorld(
        soc=soc,
        plugged=[(ts(0, plug), ts(2, 0))],
        silent=[(ts(0, last), ts(1, 9))],
        events=[(ts(0, plug), switch_on(False)), (ts(0, restore_at), restore_legacy)],
    )
    drive(site, world, ts(0, plug - 1), ts(1, 9), soc=50)
    assert at(world, 1, restore_at - 24)["battery_soc"] is not None
    assert round(_gate_cost(site, world), 2) <= (6.07 if late else 1.47)
    if late:
        after = at(world, 1, 7.25)
        assert after["allowed"] and after["battery_soc"] is not None
        assert after["soc"] > at(world, 1, 7)["soc"]
    else:
        assert at(world, 1, 7)["soc"] >= 89.5


def test_gate2_recent_report_is_accepted_after_confirmed_unplug():
    first, leave, back = (ts(0, h) for h in (17, 18, 18.4))
    site = flat_site(_gate_tariff).finer(60)
    world = cw.CarWorld(
        soc=80,
        plugged=[(first, leave), (back, ts(2, 0))],
        drives=[(ts(0, 18.1), 15)],
        silent=[(leave - 300, ts(1, 9))],
        events=[(first, switch_on(False)), (back, switch_on(False))],
    )
    drive(site, world, ts(0, 16), ts(1, 9), soc=50)
    assert at(world, 0, 18.4)["battery_soc"] == 80  # 30 minutes old at replug.
    assert not at(world, 0, 18.4)["allowed"]
    assert round(_gate_cost(site, world), 2) <= 0.52


def test_gate_silent_car_waits_for_cheap_midday():
    async def ready(_world, coordinator):
        await coordinator.car_ready.async_set_ready_time(time(16, 0))

    def price(moment):
        hour = moment.hour
        return 0.40 if 17 <= hour < 22 else 0.02 if 12 <= hour < 15 else 0.20

    plug = ts(0, 18)
    site = flat_site(price, days=3)
    world = cw.CarWorld(
        soc=80,
        plugged=[(plug, ts(2, 0))],
        silent=[(ts(0, 18.3), ts(1, 17))],
        events=[(plug, switch_on(False)), (plug, ready)],
    )
    drive(site, world, ts(0, 17), ts(1, 17), soc=50)
    assert round(_gate_cost(site, world), 2) <= 0.16
    assert at(world, 1, 16)["soc"] >= 89.5


def test_gate_prices_flapping_every_seven_minutes_do_not_add_switches():
    site = flat_site(_gate_tariff).finer(60)
    original = dict(site.prices)

    def flip(_world, coordinator):
        for t in original:
            hour = datetime.fromtimestamp(t, LOCAL_TZ).hour
            if hour in (2, 3):
                site.prices[t] = 0.60 if site.prices[t] == 0.05 else 0.05
            if hour in (5, 6):
                site.prices[t] = 0.06 if site.prices[t] != 0.06 else original[t]
        coordinator._nordpool_service._cache.clear()

    plug = ts(0, 20)
    events = [(plug, switch_on(False))]
    events += [(ts(1, 2) + 420 * i, flip) for i in range(30)]
    world = cw.CarWorld(soc=80, plugged=[(plug, ts(2, 0))], events=events)
    drive(site, world, ts(0, 19), ts(1, 9), soc=50)
    switches = sum(
        a["allowed"] != b["allowed"] for a, b in zip(world.log, world.log[1:])
    )
    assert switches <= 2
    assert round(_gate_cost(site, world), 2) <= 0.39


@pytest.mark.parametrize("report_configured", [False, True])
@pytest.mark.parametrize("soc,limit,cost", [(78, 90, 0.32), (60, 80, 1.45)])
def test_gate2_resent_unchanged_level_does_not_reset_meter(
    report_configured, soc, limit, cost
):
    def tariff(t):
        h = t.hour
        return (
            0.40
            if 17 <= h < 22
            else 0.05 if h in (0, 1) else 0.02 if h in (5, 6) else 0.30
        )

    def poll(_world, c):
        c.hass.states.get(cw.SOC).last_reported = dt_util.utcnow() - timedelta(
            seconds=1
        )

    def configure(_world, c):
        if not report_configured:
            c.config.pop("car_ready_report_entity", None)

    plug = ts(0, 18)
    site = flat_site(tariff)
    world = cw.CarWorld(
        soc=soc,
        limit=limit,
        plugged=[(plug, ts(2, 0))],
        silent=[(ts(0, 18.3), ts(1, 9))],
        override={cw.REPORT: "unavailable"},
        events=[
            (ts(0, 17), configure),
            (plug, switch_on(False)),
            *[(t, poll) for t in range(plug, ts(1, 9), 300)],
        ],
    )
    drive(site, world, ts(0, 17), ts(1, 9), soc=50)
    assert at(world, 1, 6)["battery_soc"] > soc
    assert round(_gate_cost(site, world), 2) <= cost
    assert at(world, 1, 7)["soc"] >= limit - 0.5


def test_gate2_waits_for_first_report_even_if_empty_car_needs_whole_night():
    plug = ts(0, 20)
    site = flat_site(_gate_tariff).finer(60)
    world = cw.CarWorld(
        soc=78,
        plugged=[(plug, ts(2, 0))],
        silent=[(ts(0, 19), plug + 14 * 60), (ts(0, 20.5), ts(1, 9))],
        events=[(plug, switch_on(False))],
    )
    drive(
        site,
        world,
        ts(0, 19),
        ts(1, 9),
        soc=50,
        overrides={"max_grid_power": 5200.0, "max_car_power": 7400.0},
        monthly_peak_w=5200.0,
    )
    assert not at(world, 0, 20)["allowed"]
    assert "Waiting briefly" in at(world, 0, 20)["reason"]
    assert round(_gate_cost(site, world), 2) <= 0.48


def test_gate2_no_wait_at_three_hours_even_when_fallback_would_fit():
    async def ready(_world, c):
        await c.car_ready.async_set_ready_time(time(0))

    world, _ = evening(
        flat_site(lambda t: 0.01 if t.hour == 21 else 0.50),
        limit=22,
        soc=20,
        until=0,
        battery=False,
        override={cw.SOC: "unavailable"},
        events=[(ts(0, 21), ready)],
    )
    assert at(world, 0, 21)["allowed"]


def test_missing_first_report_waits_up_to_fifteen_minutes_even_after_restart():
    plug = ts(0, 21)
    world, _ = evening(
        flat_site(lambda t: 0.01 if (t.hour, t.minute) == (21, 15) else 0.50),
        limit=45,
        soc=25,
        until=0,
        battery=False,
        override={cw.SOC: "unavailable"},
        events=[(plug + 600, restart())],
    )
    first, restarted, expired = [at(world, 0, hour) for hour in (21, 21.2, 21.25)]
    for plan in (first, restarted):
        assert plan["state"] == "unknown_battery" and not plan["allowed"]
        assert "Waiting briefly" in plan["reason"]
    assert expired["state"] == "unknown_battery" and expired["allowed"]
    assert "Waiting briefly" not in expired["reason"]


def test_missing_first_report_does_not_wait_if_that_would_miss_the_deadline():
    async def tight(_world, coordinator):
        await coordinator.car_ready.async_set_ready_time(time(23, 30))

    world, _ = evening(
        flat_site(),
        soc=20,
        limit=30,
        until=0,
        battery=False,
        override={cw.SOC: "unavailable"},
        events=[(ts(0, 21), tight)],
    )
    assert at(world, 0, 21)["allowed"]


def test_missing_first_report_does_not_hold_a_known_negative_price_run():
    world, _ = evening(
        flat_site(lambda t: -0.25 if (t.hour, t.minute) == (21, 0) else 0.50),
        soc=25,
        limit=45,
        until=0,
        battery=False,
        override={cw.SOC: "unavailable"},
    )
    assert at(world, 0, 21)["allowed"]


def test_silent_car_is_counted_with_the_charger_meter():
    world, _ = evening(silent=[(ts(0, 21.1), ts(1, 8))])
    during = [e for e in world.log if 0 < e["soc"] - 70 < 15 and e["battery_soc"]]
    assert during
    assert all(abs(e["battery_soc"] - e["soc"]) < 1.5 for e in during)
    assert at(world, 1, 7)["soc"] >= 89.5
    assert at(world, 1, 7)["state"] == "done"


def test_old_report_from_before_plugging_in():
    # The last report was from a different plug-in session.
    world, _ = evening(silent=[(ts(0, 20.2), ts(1, 8))], soc=60)
    first = at(world, 0, 21)
    assert first["battery_soc"] is None
    assert first["state"] == "unknown_battery"
    assert "before this plug-in" in first["battery_warning"]
    assert at(world, 1, 7)["soc"] >= 89


def test_unavailable_level_does_not_follow_the_car_through_a_replug():
    # Last available level at 01:00; the next plug-in is at 23:00, 22 hours later.
    async def replug(world, coordinator):
        world.soc = 75  # Charged elsewhere; the old level was 42%.
        await coordinator.car_ready.async_set_enabled(True)

    def gone(world, _coordinator):
        world.override[cw.SOC] = "unavailable"

    world = cw.CarWorld(
        soc=42,
        plugged=[(ts(0, 0), ts(0, 1)), (ts(0, 23), ts(2, 0))],
        events=[(ts(0, 1), gone), (ts(0, 23), replug)],
    )
    drive(flat_site(night), world, ts(0, 0), ts(1, 0))
    plan = at(world, 0, 23)
    assert plan["state"] == "unknown_battery"
    assert plan["battery_soc"] is None
    assert plan["expected_soc_at_ready"] is None
    assert "before this plug-in" in plan["battery_warning"]


def test_level_stays_valid_while_parked_and_meter_counts_on(controls, monkeypatch):
    coordinator, _ = controls
    now = dt_util.utcnow()
    clock = SimpleNamespace(now=now)
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock.now)
    coordinator.config = cw.CAR_CONFIG
    states = {
        cw.CONNECTED: SimpleNamespace(state="on"),
        cw.METER: SimpleNamespace(state="100"),
        cw.SOC: SimpleNamespace(state="85"),
        cw.REPORT: SimpleNamespace(state=now.isoformat()),
    }
    coordinator.hass = SimpleNamespace(states=states)
    planner = coordinator.car_ready
    planner._follow_charger(now, 0)
    planner._follow_car(now)
    clock.now += timedelta(hours=5, minutes=59)
    assert planner._soc() == 85
    clock.now += timedelta(minutes=1)
    assert planner._soc() == 85
    clock.now += timedelta(minutes=5)
    states[cw.METER].state = "101"
    planner._follow_charger(clock.now, 4000)
    assert planner._soc() == pytest.approx(86.25)
    states[cw.SOC].state = "86"
    states[cw.REPORT].state = clock.now.isoformat()
    planner._follow_car(clock.now)
    assert planner._soc() == 86


def test_invalid_report_time_does_not_make_an_old_ha_level_current(controls):
    coordinator, _ = controls
    now = dt_util.utcnow()
    coordinator.config = cw.CAR_CONFIG
    coordinator.hass = SimpleNamespace(
        states={
            cw.CONNECTED: SimpleNamespace(state="on", last_changed=now),
            cw.SOC: SimpleNamespace(
                state="84", last_updated=now - timedelta(minutes=31)
            ),
            cw.REPORT: SimpleNamespace(state="unavailable"),
        }
    )
    planner = coordinator.car_ready
    planner._follow_charger(now, 0)
    planner._follow_car(now)
    assert planner._soc() is None

    received = now + timedelta(minutes=2)
    coordinator.hass.states[cw.SOC].last_updated = received
    coordinator.hass.states[cw.SOC].state = "85"
    planner._follow_car(received)
    assert planner._soc() == 85
    restarted = CarReadyPlanner(coordinator)
    restarted._restore(planner._as_dict())
    assert restarted._as_dict()["report"]["ha_time"] is True
    assert restarted._soc() == 85


def test_same_session_meter_keeps_estimate_current_across_restart(controls):
    coordinator, _ = controls
    now = dt_util.utcnow()
    coordinator.config = cw.CAR_CONFIG
    states = {
        cw.CONNECTED: SimpleNamespace(state="on"),
        cw.METER: SimpleNamespace(state="100"),
        cw.SOC: SimpleNamespace(state="60"),
        cw.REPORT: SimpleNamespace(state=now.isoformat()),
    }
    coordinator.hass = SimpleNamespace(states=states)
    planner = coordinator.car_ready
    planner._follow_charger(now, 0)
    planner._follow_car(now)
    states[cw.SOC].state = "unavailable"
    states[cw.METER].state = "104"
    planner._follow_charger(now + timedelta(hours=5), 4000)
    restarted = CarReadyPlanner(coordinator)
    restarted._restore(planner._as_dict())
    assert restarted._soc() == pytest.approx(65)


def test_unknown_level_charges_early():
    world, _ = evening(soc=40, override={cw.SOC: "unavailable"}, battery=False)
    first = at(world, 0, 21.25)
    assert first["state"] == "unknown_battery" and first["allowed"]
    assert first["needed_kwh"] is None
    assert at(world, 1, 7)["soc"] > 75


def test_car_that_stops_far_below_its_limit_is_done_with_the_real_level():
    def weak(world, _c):
        world.max_w = 0.0

    world, _ = evening(soc=50, battery=False, events=[(ts(1, 3), weak)])
    assert at(world, 1, 3.25)["state"] == "blocked"
    end = at(world, 1, 3.75)
    assert end["state"] == "done" and end["soc"] < 80
    assert f"{end['soc']:.0f}%" in end["reason"]


def test_a_missing_power_reading_is_not_a_stopped_car():
    gone = (ts(1, 2.5), ts(1, 3.5), "car")
    world, _ = evening(soc=60, battery=False, options={"outages": [gone]})
    during = [e for e in world.log if gone[0] <= e["t"] <= gone[1]]
    assert all(e["state"] in ("charging", "late") for e in during)
    assert at(world, 1, 7)["soc"] >= 89


def test_a_charger_switched_off_halfway_is_not_done():
    def off(world, _c):
        world.override[cw.CHARGER] = "off"

    world, _ = evening(soc=50, battery=False, events=[(ts(1, 3), off)])
    assert at(world, 1, 4)["state"] == "blocked"
    assert at(world, 1, 4)["reason"] == "Charger is switched off"


@pytest.mark.parametrize(
    ("place", "attributes", "ours"),
    [
        ("home", {"location_is_stale": True}, True),
        ("Driveway", {"in_zones": ["zone.driveway", "zone.home"]}, True),
        ("not_home", {"location_is_stale": True}, False),
        ("Work", {}, False),
        ("unavailable", {}, True),
    ],
)
def test_whose_car_is_on_the_charger(controls, place, attributes, ours):
    coordinator, _ = controls
    state = SimpleNamespace(state=place, attributes=attributes)
    coordinator.hass = SimpleNamespace(states=SimpleNamespace(get=lambda _id: state))
    coordinator.config = {"car_ready_location_entity": "device_tracker.car"}
    assert coordinator.car_ready._elsewhere() is not ours


def test_another_car_does_not_get_this_cars_level():
    world, _ = evening(override={cw.LOCATION: "not_home"})
    first = at(world, 0, 21.2)
    assert first["state"] == "unknown_battery" and "Another car" in first["reason"]


def test_meter_outage_is_bridged_with_measured_power():
    def meter(value):
        def action(world, _c):
            world.override.pop(cw.METER, None)
            if value:
                world.override[cw.METER] = value

        return action

    world, _ = evening(
        silent=[(ts(0, 21.1), ts(1, 8))],
        events=[(ts(1, 2.5), meter("unavailable")), (ts(1, 4), meter(None))],
    )
    assert at(world, 1, 3.9)["battery_soc"] == pytest.approx(
        at(world, 1, 3.9)["soc"], abs=2
    )
    assert at(world, 1, 4.2)["battery_soc"] == pytest.approx(
        at(world, 1, 4.2)["soc"], abs=1.2
    )


def test_car_that_stops_early_is_done():
    def full(world, _c):
        world.max_w = 0.0

    world, _ = evening(
        soc=80, silent=[(ts(0, 21.1), ts(1, 8))], events=[(ts(1, 4), full)]
    )
    assert 86 <= at(world, 1, 4)["soc"] < 89.5
    assert at(world, 1, 4.5)["state"] == "done"


def test_no_power_although_allowed_is_reported():
    world, _ = evening(soc=30, max_w=0.0)
    assert at(world, 0, 21.5)["state"] == "blocked"
    assert "no power" in at(world, 0, 21.5)["reason"]


# -- session end ------------------------------------------------------------------------


def test_unplugged_for_three_minutes_ends_the_session():
    world, _ = evening(plugged=[(ts(0, 21), ts(0, 23)), (ts(1, 1), ts(2, 0))])
    assert at(world, 0, 23.0)["state"] == "waiting"  # not yet: three minutes
    assert at(world, 0, 23.2)["state"] == "off"
    assert "Unplugged at about 70%" in at(world, 0, 23.2)["reason"]
    # Plugged in again: the ordinary rules, not the old plan.
    assert at(world, 1, 1.5)["reason"] == "Switched off"


def test_unavailable_charger_is_not_unplugged():
    def gone(world, _c):
        world.override[cw.CONNECTED] = "unavailable"

    world, _ = evening(events=[(ts(0, 22), gone)])
    assert at(world, 0, 23)["state"] == "waiting"
    assert at(world, 1, 7)["soc"] >= 89.5


def test_set_before_plugging_in_waits_and_expires():
    world, _ = evening(plugged=[(ts(0, 23), ts(2, 0))])
    assert at(world, 0, 22)["state"] == "not_connected"
    assert at(world, 1, 7)["soc"] >= 89.5
    never, _ = evening(plugged=[])
    assert at(never, 1, 6.9)["state"] == "not_connected"
    assert at(never, 1, 7.2)["state"] == "off"
    assert "No car connected" in at(never, 1, 7.2)["reason"]


def test_never_rolls_on_to_the_next_morning():
    seen = []
    world, _ = evening(
        soc=60,
        until=9,
        events=[(ts(1, 7.2), lambda _w, c: seen.append(c.car_ready.ready_at))],
    )
    assert at(world, 1, 7.2)["state"] == "done"
    assert seen == [None]


class _Store:
    def __init__(self, data=None):
        self.data = data

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


def restart(coordinator_store=None):
    async def action(_world, coordinator):
        import json

        old = coordinator._car_ready_planner
        planner = CarReadyPlanner(coordinator)
        planner.store = _Store(json.loads(json.dumps(old._as_dict())))
        await planner.async_load()
        assert planner._as_dict() == old._as_dict()
        coordinator._car_ready_planner = planner
        coordinator.data = None

    return action


def test_restart_halfway_goes_on():
    calm, _ = evening()
    world, _ = evening(events=[(ts(1, 1), restart()), (ts(1, 3), restart())])
    assert at(world, 1, 7)["soc"] >= 89.5
    assert sum(e["car_kw"] for e in world.log) == pytest.approx(
        sum(e["car_kw"] for e in calm.log), rel=0.03
    )
    assert at(world, 1, 7.5)["state"] == "done"


# -- prices that come later than the restart ---------------------------------------------


def restart_without_prices(prices_after):
    """Restart; the price lists come after this many seconds, or never (None)."""

    async def action(world, coordinator):
        await restart()(world, coordinator)
        fetch = coordinator._fetch_nordpool_prices
        began = dt_util.utcnow()

        async def late(entry, day):
            waited = (dt_util.utcnow() - began).total_seconds()
            if prices_after is None or waited < prices_after:
                return None
            return await fetch(entry, day)

        coordinator._fetch_nordpool_prices = late

    return action


def restarted_evening(prices_after, *, step=10, minutes=60, soc=70.0, ready=None):
    """Plug in at 21:00, restart at 21:07; the plan begins at 01:30."""
    events = [(ts(0, 21) + 420, restart_without_prices(prices_after))]
    if ready is not None:
        events.insert(0, (ts(0, 21), set_ready(ready)))
    world = cw.CarWorld(
        soc=soc,
        plugged=[(ts(0, 21), ts(2, 0))],
        events=[(ts(0, 21), switch_on(False)), *events],
    )
    begin = ts(0, 21) - 60
    drive(flat_site(night).finer(step), world, begin, ts(0, 21) + minutes * 60)
    return world


def set_ready(clock):
    async def action(_world, coordinator):
        await coordinator.car_ready.async_set_ready_time(clock)

    return action


def seconds_allowed(world):
    """Seconds after the restart at which the car was allowed to charge."""
    began = ts(0, 21) + 420
    return [e["t"] - began for e in world.log if e["allowed"] and e["t"] >= began]


@pytest.mark.parametrize("prices_after", [10, 120])
def test_restart_waits_for_late_prices_and_keeps_the_plan(prices_after):
    world = restarted_evening(prices_after)
    assert seconds_allowed(world) == []
    waiting = at(world, 0, 21 + 421 / 3600)
    assert waiting["state"] == "waiting" and "prices" in waiting["reason"]
    before, after = at(world, 0, 21.1), at(world, 0, 21.5)
    assert after["planned_windows"] == before["planned_windows"]
    assert after["reason"].startswith("Cheaper from 01:30")


def test_restart_without_prices_starts_after_five_minutes():
    world = restarted_evening(None)
    on = seconds_allowed(world)
    assert 300 <= on[0] <= 310
    assert at(world, 0, 21.5)["reason"].startswith("No prices known: charging now")


def test_restart_with_a_tight_deadline_starts_at_once():
    # 8 kWh at about 3 kW until 24:00 fits, but not five minutes later.
    calm = restarted_evening(None, ready=time(23, 59), soc=80)
    assert seconds_allowed(calm)[0] >= 300
    tight = restarted_evening(None, ready=time(23, 59), soc=79.4, minutes=20)
    assert seconds_allowed(tight)[0] == 0


def test_a_start_without_prices_is_judged_again_when_they_come():
    world = restarted_evening(420)
    on = seconds_allowed(world)
    assert 300 <= on[0] <= 310 and on[-1] < 430
    assert at(world, 0, 21.5)["reason"].startswith("Cheaper from 01:30")


def test_judged_again_does_not_delay_a_planned_start_minutes_later():
    """The minimum pause must not follow a run that should not have begun."""
    site = flat_site(lambda m: 0.05 if (m.hour, m.minute) >= (21, 30) else 0.20)
    world = cw.CarWorld(
        soc=80,
        plugged=[(ts(0, 21), ts(2, 0))],
        events=[
            (ts(0, 21), switch_on(False)),
            (ts(0, 21) + 420, restart_without_prices(420)),
        ],
    )
    drive(site.finer(10), world, ts(0, 21) - 60, ts(0, 22))
    assert not at(world, 0, 21.4)["allowed"]
    assert at(world, 0, 21.51)["allowed"]


def test_restart_without_prices_goes_on_with_a_running_charge():
    world, _ = evening(events=[(ts(1, 3), restart_without_prices(600))])
    calm, _ = evening()
    assert [e["allowed"] for e in world.log] == [e["allowed"] for e in calm.log]


def test_a_start_without_prices_is_remembered_over_a_second_restart():
    planner = CarReadyPlanner(SimpleNamespace())
    assert "blind_start" not in planner._as_dict()
    planner._blind_start = planner._charging = True
    again = CarReadyPlanner(SimpleNamespace())
    again._restore(planner._as_dict())
    assert again._blind_start


# -- the charger does not follow -----------------------------------------------------------


def test_charger_switched_off_is_reported():
    world, _ = evening(override={cw.CHARGER: "off"})
    entry = at(world, 0, 21.3)
    assert entry["state"] == "blocked" and entry["reason"] == "Charger is switched off"


@pytest.mark.parametrize(
    ("begin", "end", "blocked"),
    [("09:00", "19:00", True), ("21:00", "08:00", False), ("01:00", "07:00", False)],
)
def test_the_cars_own_schedule(begin, end, blocked):
    world, _ = evening(
        override={
            cw.SCHEDULE: "on",
            cw.SCHEDULE_START: begin,
            cw.SCHEDULE_END: end,
        }
    )
    assert (at(world, 0, 21.3)["state"] == "blocked") is blocked


# -- prices -----------------------------------------------------------------------------------


def test_hours_without_a_price_yet_are_expected_like_today():
    # Plugged in at 09:00; tomorrow is published at 13:00, ready at 07:00. The
    # cheap hours of this night are known from the prices of last night.
    world = cw.CarWorld(
        soc=80,
        plugged=[(ts(0, 9), ts(2, 0))],
        events=[(ts(0, 9), switch_on())],
    )
    drive(flat_site(night), world, ts(0, 8), ts(1, 8))
    assert at(world, 0, 12)["state"] == "waiting"
    charged = [e["t"] for e in world.log if e["car_kw"] > 0]
    assert charged[0] >= ts(1, 2)
    assert at(world, 1, 7)["soc"] >= 89.5


def test_no_published_price_at_all_keeps_enough_time():
    world, _ = evening(options={"publish": (23, 59)}, soc=40, battery=False)
    assert at(world, 0, 21.2)["allowed"]
    assert at(world, 1, 7)["soc"] > 75


def test_price_dropout_does_not_switch_the_charger():
    calm, _ = evening()
    gone = (ts(1, 3), ts(1, 3) + 299, "current_price")
    world, _ = evening(options={"outages": [gone]})
    assert [e["allowed"] for e in world.log] == [e["allowed"] for e in calm.log]


def test_negative_prices_are_used_first():
    site = flat_site(lambda m: -0.25 if 4 <= m.hour < 6 else 0.15)
    world, result = evening(site, soc=82)
    charged = [e["t"] for e in world.log if e["car_kw"] > 0]
    assert all(ts(1, 4) <= t < ts(1, 6) for t in charged) and charged
    assert max(r["grid_kw"] for r in result.rows) <= LIMIT_KW + 0.01


# -- special nights ----------------------------------------------------------------------------


@pytest.mark.parametrize("day", [datetime(2026, 3, 28), datetime(2026, 10, 24)])
def test_nights_with_a_clock_change(day):
    start = day.replace(tzinfo=LOCAL_TZ)
    evening_at = int(start.timestamp()) + 21 * 3600
    ready = int((day + timedelta(days=1)).replace(hour=7, tzinfo=LOCAL_TZ).timestamp())
    world = cw.CarWorld(
        soc=50,
        plugged=[(evening_at, ready + 7200)],
        events=[(evening_at, switch_on(False))],
    )
    drive(flat_site(night, start=start, days=2), world, evening_at - 3600, ready + 3600)
    last = [e for e in world.log if e["t"] < ready][-1]
    assert last["soc"] >= 89 or last["state"] == "late"
    # 40% is 32 kWh: too much for the short spring night, enough in autumn.
    assert (last["soc"] >= 89.5) is (day.month == 10)


def test_new_month_uses_the_lower_import_limit():
    start = datetime(2026, 1, 31, tzinfo=LOCAL_TZ)
    evening_at = int(start.timestamp()) + 21 * 3600
    world = cw.CarWorld(
        soc=20,
        plugged=[(evening_at, evening_at + 12 * 3600)],
        events=[(evening_at, switch_on(False))],
    )
    result = drive(
        flat_site(start=start),
        world,
        evening_at - 3600,
        evening_at + 10 * 3600,
        monthly_peak_w=6000,
    )
    midnight = evening_at + 3 * 3600
    # The plan knows it: what it promises in the evening is what the car gets.
    first = [e for e in world.log if e["t"] >= evening_at][1]
    ready = [e for e in world.log if e["t"] < evening_at + 10 * 3600][-1]
    assert first["state"] == "late"
    assert first["expected_soc_at_ready"] == pytest.approx(ready["soc"], abs=2)
    # Before midnight 5.4 kW is allowed; the plan uses it because later is less.
    assert max(r["grid_kw"] for r in result.rows if r["t"] < midnight - 900) > 4.5
    assert (
        max(r["grid_kw"] for r in result.rows if r["t"] >= midnight) <= LIMIT_KW + 0.01
    )


# -- random sessions -------------------------------------------------------------------------------

FIRST = int(os.environ.get("CAR_FIRST_SEED", "0"))
SEEDS = range(FIRST, FIRST + int(os.environ.get("CAR_SEEDS", "6")))


@pytest.mark.parametrize("seed", SEEDS)
def test_random_sessions_keep_every_promise(seed):
    rnd = random.Random(seed)
    site = synthetic_site(DAY, 3, seed)
    site.car = [0.0] * len(site.car)
    site.house = [min(value, 3000.0) for value in site.house]
    plug = rnd.uniform(12, 30)
    unplug = 31 + rnd.uniform(1, 6)
    silent = []
    if rnd.random() < 0.5:
        a = rnd.uniform(plug - 2, 31)
        silent.append((ts(0, a), ts(0, a + rnd.uniform(1, 8))))
    world = cw.CarWorld(
        soc=rnd.uniform(15, 88),
        limit=rnd.choice((80, 90, 90, 100)),
        plugged=[(ts(0, plug), ts(0, unplug))],
        silent=silent,
        achieved=rnd.uniform(0.85, 0.97),
        events=[
            (ts(0, plug + rnd.uniform(-1, 1)), switch_on(rnd.random() < 0.6)),
        ],
    )
    house_soc = rnd.uniform(10, 100)
    result = drive(
        site.finer(300), world, ts(0, plug - 1.5), ts(0, unplug + 1), soc=house_soc
    )
    fine = site.finer(300)
    for entry, row in zip(world.log, result.rows):
        if row["grid_kw"] > LIMIT_KW + 0.05 and entry["help_w"]:
            # Only a house load that jumped after the last reading, for one step.
            jump = fine.at(fine.house, entry["t"]) - fine.at(
                fine.house, entry["t"] - 300
            )
            assert jump > 1000
        assert not (entry["help_w"] and entry["battery_charge"])
        assert entry["reason"] is None or len(entry["reason"]) <= 80
    active = [
        i
        for i, e in enumerate(world.log)
        if e["state"] in ("waiting", "charging", "late")
    ]
    if not active:
        return
    # No flapping while the plan decides.
    part = SimpleNamespace(log=world.log[active[0] : active[-1] + 1])
    assert all(minutes >= 25 for _, minutes in runs(part)[:-1]), runs(part)
    # Never slower than promised: what the first plan expects is reached.
    first = world.log[active[0]]
    ready = at(world, 1, 7)
    if first["t"] < ts(1, 6) and first["expected_soc_at_ready"] is not None:
        assert ready["soc"] >= first["expected_soc_at_ready"] - 8


# -- entities -----------------------------------------------------------------------------------------


@pytest.fixture
def controls():
    refreshed = []

    async def refresh():
        refreshed.append(True)

    coordinator = SimpleNamespace(config={}, data={}, hass=None)
    coordinator.async_request_refresh = refresh
    coordinator.last_update_success = True
    planner = CarReadyPlanner(coordinator)
    planner.store = _Store()
    coordinator.car_ready = planner
    entry = MockConfigEntry(domain=DOMAIN, title="Electricity Planner", entry_id="abc")
    entities = [
        kind(coordinator, entry)
        for kind in (
            CarReadyBySwitch,
            CarReadyUseBatterySwitch,
            time_platform.CarReadyTime,
            CarReadyPlanSensor,
        )
    ]
    for entity in entities:
        entity.async_write_ha_state = lambda: None
    return coordinator, entities


def test_entity_names_of_the_contract(controls):
    _, entities = controls
    assert [entity.entity_id for entity in entities] == [
        "switch.electricity_planner_car_ready_by",
        "switch.electricity_planner_car_ready_use_battery",
        "time.electricity_planner_car_ready_time",
        "sensor.electricity_planner_car_ready_plan",
    ]


async def test_switches_and_time(controls):
    coordinator, (ready_by, battery, clock, sensor) = controls
    assert not ready_by.is_on and not battery.is_on
    assert clock.native_value == time(7)
    with pytest.raises(HomeAssistantError):
        await battery.async_turn_on()
    await ready_by.async_turn_on()
    assert ready_by.is_on and battery.is_on
    await battery.async_turn_off()
    assert ready_by.is_on and not battery.is_on
    await clock.async_set_value(time(6, 30))
    assert clock.native_value == time(6, 30)
    assert dt_util.as_local(coordinator.car_ready.ready_at).strftime("%H:%M") == "06:30"
    await ready_by.async_turn_off()
    assert not ready_by.is_on
    assert clock.native_value == time(6, 30)  # remembered
    assert coordinator.car_ready.store.data["ready_time"] == "06:30"
    coordinator.data = {"car_ready_plan": coordinator.car_ready._plain("off", "x" * 99)}
    assert sensor.native_value == "off"
    assert set(sensor.extra_state_attributes) == {
        "ready_at",
        "target_soc",
        "battery_soc",
        "battery_age_min",
        "battery_warning",
        "needed_kwh",
        "planned_windows",
        "next_start",
        "expected_soc_at_ready",
        "estimated_cost_eur",
        "estimated_cost_now_eur",
        "battery_kwh_planned",
        "reason",
    }
    assert len(sensor.extra_state_attributes["reason"]) == 80


async def test_without_car_sensors_it_says_so(controls):
    coordinator, _ = controls
    coordinator.hass = SimpleNamespace(states=SimpleNamespace(get=lambda _id: None))
    await coordinator.car_ready.async_set_enabled(True)
    plan = await coordinator.car_ready.async_build_plan({})
    assert plan["state"] == "blocked" and "not configured" in plan["reason"]
    assert plan["control"] is False


async def test_unreadable_storage_starts_switched_off(controls):
    coordinator, _ = controls
    for data in (None, [], {"enabled": True}, {"enabled": True, "ready_at": "x"}):
        planner = CarReadyPlanner(coordinator)
        planner.store = _Store(data)
        await planner.async_load()
        assert planner.enabled is False
    assert car_ready.DEFAULT_CAR_READY_TIME == "07:00"


async def test_diagnostics_can_be_stored_as_json(controls):
    import json

    from custom_components.electricity_planner.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    coordinator, _ = controls
    plan = {"state": "waiting", "slots": {dt_util.utcnow(): (1.0, 0.0)}}
    coordinator.data = {"car_ready_plan": plan}
    entry = MockConfigEntry(domain=DOMAIN, entry_id="abc")
    hass = SimpleNamespace(data={DOMAIN: {"abc": coordinator}})
    result = await async_get_config_entry_diagnostics(hass, entry)
    json.dumps(result, default=str)
    assert result["diagnostics"]["car_ready_plan"] == {"state": "waiting"}
    assert plan["slots"]  # the live plan is untouched


def test_plan_after_a_restart_knows_last_nights_prices():
    """Past hours of today are the forecast for tomorrow's unpublished hours."""
    world = cw.CarWorld(
        soc=80, plugged=[(ts(0, 9), ts(2, 0))], events=[(ts(0, 9), switch_on())]
    )
    drive(flat_site(night), world, ts(0, 8.75), ts(0, 12))
    windows = at(world, 0, 11)["planned_windows"]
    assert windows and all(
        w["start"][11:13] in ("02", "03", "04", "05") for w in windows
    )


def test_time_for_the_last_percents_is_longer():
    site = flat_site(night)
    begins = []
    for limit in (90, 100):
        world, _ = evening(site, soc=limit - 20, limit=limit)
        charged = [e["t"] for e in world.log if e["allowed"] and e["t"] > ts(0, 21)]
        ends = max(e["t"] for e in world.log if e["car_kw"] > 0)
        first = at(world, 0, 21.2)["planned_windows"]
        begins.append(
            sum(
                (
                    datetime.fromisoformat(w["end"])
                    - datetime.fromisoformat(w["start"])
                ).total_seconds()
                for w in first
            )
        )
        assert charged and ends
    assert begins[1] > begins[0]


# -- one safeguard at a time ----------------------------------------------------


@pytest.fixture
def helping(monkeypatch):
    """A planner in the middle of a slot with 2.5 kW from the house battery."""
    world = SimpleNamespace(now=dt_util.utcnow(), soc=80.0, raw="80")
    monkeypatch.setattr(car_ready.dt_util, "utcnow", lambda: world.now)
    battery = {"entity_id": "sensor.b", "capacity": 30.0}
    coordinator = SimpleNamespace(
        config={"max_battery_power": 4500},
        data={},
        _smart_charging_planner=SimpleNamespace(
            _battery=lambda _data: {**battery, "soc": world.soc}
        ),
        decision_engine=SimpleNamespace(grid_charge_limit=lambda _peak: 3600),
        hass=SimpleNamespace(
            states=SimpleNamespace(get=lambda _id: SimpleNamespace(state=world.raw))
        ),
    )
    world.planner = CarReadyPlanner(coordinator)
    world.planner.use_battery = True
    world.decision = {"help_w": 2500, "floor": 40.0}
    world.data = {"grid_power": -3600, "house_consumption": 300}

    def live(seconds=0, **data):
        world.now += timedelta(seconds=seconds)
        world.data.update(data)
        return world.planner._live_help(world.data, world.now, world.decision)

    world.live = live
    return world


def test_import_above_the_limit_ends_the_help_after_a_minute(helping):
    assert helping.live() == 2500
    assert helping.live(30, grid_power=-5000) == 2500  # one reading is not enough
    assert helping.live(30, grid_power=-3600) == 2500
    assert helping.live(30, grid_power=-5000) == 2500
    assert helping.live(61) == 0
    assert not helping.planner._battery_can_help({}, helping.now)
    helping.now += timedelta(minutes=16)
    assert helping.planner._battery_can_help({}, helping.now)
    helping.live()
    assert helping.live(61) == 0  # the second time is the last
    helping.now += timedelta(hours=9)
    assert not helping.planner._battery_can_help({}, helping.now)


def test_live_help_leaves_room_for_the_house(helping):
    # 4500 W, 10% and 1000 W free: 3050 W for house and car together.
    assert helping.live(house_consumption=1050) == 2000
    assert helping.live(house_consumption=4000) == 0


def test_live_help_stops_at_the_floor_until_the_next_slot(helping):
    helping.soc = 40.0
    assert helping.live() == 0
    helping.soc = 41.0
    assert helping.live() == 0


def test_a_bridged_battery_level_is_no_reason_to_help(helping):
    assert helping.planner._battery_can_help({}, helping.now)
    helping.raw = "unavailable"  # the planner itself still holds 80%
    assert not helping.planner._battery_can_help({}, helping.now)


def test_a_late_report_from_before_plugging_in_cannot_seed_an_estimate(controls):
    coordinator, _ = controls
    states = {}
    coordinator.config = {
        "car_ready_soc_entity": "soc",
        "car_ready_report_entity": "report",
    }
    coordinator.hass = SimpleNamespace(states=states)
    planner, now = coordinator.car_ready, dt_util.utcnow()
    planner._plugged_at = now - timedelta(hours=2)
    planner._counter_at_plug, planner._counter = 100.0, 108.0
    states["soc"] = SimpleNamespace(state="50")
    states["report"] = SimpleNamespace(state=(now - timedelta(hours=3)).isoformat())
    planner._follow_car(now)
    assert planner._soc() is None


@pytest.mark.asyncio
async def test_corrected_prices_replan_at_the_next_slot(controls):
    coordinator, _ = controls
    planner = coordinator.car_ready
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    planner.ready_at = now + timedelta(minutes=45)
    planner._limit = 90
    planner._prices[now] = (planner.ready_at, 0.05)  # Not the no-prices fallback.
    prices = [0.05, 0.90, 0.90]
    planner._price_slots = lambda _data, current, _until: [
        (
            now + timedelta(minutes=15 * i),
            now + timedelta(minutes=15 * (i + 1)),
            p,
            True,
        )
        for i, p in enumerate(prices)
        if now + timedelta(minutes=15 * (i + 1)) > current
    ]
    planner._battery_can_help = lambda *_: False
    planner._battery_value = lambda *_: None
    planner._car_slots = lambda _data, _now, slots: (
        [CarSlot(p, 1.0) for _, _, p, _ in slots],
        0.0,
    )

    async def refresh(_now):
        pass

    async def run(job):
        return job()

    coordinator.hass = SimpleNamespace(async_add_executor_job=run)
    coordinator._smart_charging_planner = SimpleNamespace(
        _async_refresh_statistics=refresh, _battery=lambda _: None
    )
    first = await planner._async_decide({}, now, 0.5, True)
    assert first["plan"].grid == pytest.approx([0.5, 0.0, 0.0])
    planner._changed_at = None  # Test replanning, not the minimum-run safeguard.
    prices.reverse()
    assert await planner._async_decide({}, now, 0.5, True) is first
    fixed = await planner._async_decide({}, now + timedelta(minutes=15), 0.5, True)
    assert fixed["plan"].grid == pytest.approx([0.0, 0.5])


def test_a_started_charge_runs_half_an_hour():
    """New prices at 13:00 change the plan, the charger keeps its minimum time."""
    site = flat_site(night)

    def cheaper(_world, coordinator):
        planner = coordinator.car_ready
        planner._charging, planner._changed_at = True, dt_util.utcnow()
        planner._decision = None

    world, _ = evening(site, soc=80, events=[(ts(0, 22), cheaper)])
    on = [e["t"] for e in world.log if e["allowed"] and ts(0, 21.5) < e["t"] < ts(1, 0)]
    assert len(on) * 5 >= 25


def _limits(**plan):
    """Charger limit with a low battery that charges next to the car."""
    from custom_components.electricity_planner.charger_limit import (
        ChargerLimitCalculator,
    )

    setpoint = SimpleNamespace(
        get_safe_setpoint=lambda _peak: 3600, get_max_grid_power=lambda: 7400
    )
    settings = SimpleNamespace(
        max_car_power=7400, min_car_charging_threshold=100, predictive_min_soc=30
    )
    ctx = SimpleNamespace(
        car_charging_power=3000,
        car_grid_charging=True,
        car_grid_import_allowed=True,
        car_solar_only=False,
        car_arbitrage_power=0,
        arbitrage_mode_reserve_soc=60,
        arbitrage_mode_active=False,
        allocated_car_solar=0,
        remaining_solar=0,
        monthly_grid_peak=0,
        battery_grid_charging=True,
        car_peak_limited=False,
        battery_reserve_hold=False,
        main_battery_missing=False,
        house_consumption=0.0,
        solar_production=0.0,
        **{"car_ready_charge": False, "car_ready_help_w": 0, **plan},
    )
    battery = {"average_soc": 20, "max_soc_threshold": 40}
    return ChargerLimitCalculator(settings, setpoint).calculate(battery, ctx)


def test_a_car_with_a_deadline_does_not_share_with_a_low_battery():
    assert _limits()["charger_limit"] == 1800
    assert _limits(car_ready_charge=True)["charger_limit"] == 3600


async def test_smart_charging_pauses_while_the_battery_helps():
    seen = []

    def cheap_now(_world, coordinator):
        smart = coordinator._smart_charging_planner
        inner = smart._async_decide

        async def always(*args):
            decision = await inner(*args)
            return (
                decision if isinstance(decision, str) else {**decision, "charge": True}
            )

        smart._async_decide = always

        async def look(data, _plan=smart.async_build_plan):
            plan = await _plan(data)
            seen.append((data["car_ready_plan"]["battery_help_w"], plan["charge"]))
            return plan

        smart.async_build_plan = look

    from tools.offline_replay.closed_loop import run

    world = cw.CarWorld(
        soc=30,
        plugged=[(ts(0, 21), ts(2, 0))],
        events=[(ts(0, 20), cheap_now), (ts(0, 21), switch_on())],
    )
    await run(
        flat_site(night),
        datetime.fromtimestamp(ts(0, 20), LOCAL_TZ),
        datetime.fromtimestamp(ts(0, 22), LOCAL_TZ),
        start_soc=90.0,
        world=world,
    )
    assert any(help_w for help_w, _ in seen) and any(charge for _, charge in seen)
    assert not any(help_w and charge for help_w, charge in seen)


@pytest.mark.parametrize(
    "data", [None, {}, {"car_ready_plan": {}}, {"car_ready_plan": {"state": "off"}}]
)
def test_the_plan_sensor_never_leaves_an_attribute_out(controls, data):
    coordinator, entities = controls
    coordinator.data = data
    attributes = entities[3].extra_state_attributes
    assert set(attributes) == set(CarReadyPlanSensor._ATTRIBUTES)
    assert len(attributes) == 13
    assert all(value is None for value in attributes.values())
