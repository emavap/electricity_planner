"""Force charge: every situation of the review, on the real planner in the replay.

An invented winter evening at a high price; nothing would charge by itself.
"""

from __future__ import annotations

import copy
import json
from datetime import timedelta

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.electricity_planner.force_entities import force_buttons
from tools.offline_replay import reference_scenarios as R
from tools.offline_replay.car_world import CHARGER, CONNECTED, LIMIT, SOC
from tools.offline_replay.reference import MemoryStore, Scenario, replay
from tools.offline_replay.reference_scenarios import (
    ORDINARY,
    _car,
    _day,
    _override,
    _restart,
    _site,
)

pytestmark = pytest.mark.timeout(240)

EVENING = _day(2026, 1, 13, 18)
IMPORT_LIMIT = 3600
BREAKER_LIMIT = 5200
SELLING = 540  # minute at which the arbitrage scenario sells
LUNA, VICTRON = "soc_huawei", "soc_victron"


def force(target="battery", soc=None, minutes=None):
    async def start(run):
        await run.coordinator.async_start_force_charge(
            target, soc, timedelta(minutes=minutes) if minutes else None
        )

    return start


def stop(target=None):
    async def press(run):
        await run.coordinator.async_stop_force_charge(target)

    return press


async def never(run):
    await run.coordinator.async_set_manual_override("battery", False, None, "never")


def typed(**watts):
    key = next(iter(watts))
    return _override(key, None, 60, **watts)


def play(minutes, events=(), start=EVENING, shape="winter", site=None, **options):
    """Return the planner's data of every minute."""
    seen = {}

    def look(run):
        # The data of the update of one minute ago.
        if run.coordinator.data:
            seen[run.minute - 1] = copy.deepcopy(run.coordinator.data)

    scenario = Scenario(
        "force",
        "force",
        site or _site(start, 2, 3, shape),
        start,
        (minutes + 1) / 60,
        events=[*events, *((m, look) for m in range(1, minutes + 1))],
        **options,
    )
    # Events run in the order of their minutes; looking comes first.
    scenario.events.sort(key=lambda item: (item[0], item[1] is not look))
    result, run = replay(scenario, entity_every=10**9)
    assert result["final"]["errors"] == []
    seen["run"], seen["stores"] = run, result["final"]["stores"]
    return seen


def forced(data):
    return data["force_charge"]


# -- battery ---------------------------------------------------------------
def test_charges_at_any_price_and_stops_at_the_percentage():
    seen = play(240, [(10, force(soc=55))], soc=50)
    assert seen[9]["battery_grid_charging"] is False
    assert seen[10]["battery_grid_charging"] is True
    assert seen[10]["grid_setpoint"] == IMPORT_LIMIT
    status = forced(seen[10])
    assert status["state"] == "battery"
    assert status["text"] == "Forced by you: battery to 55 %, until 06:10 at the latest"
    assert "ready about" in forced(seen[15])["detail"]
    assert {item["soc"] for item in status["batteries"]} and len(
        status["batteries"]
    ) == 2
    ended = next(m for m in range(11, 240) if forced(seen[m])["state"] == "off")
    assert forced(seen[ended])["battery_level"] >= 55
    assert forced(seen[ended - 1])["battery_level"] < 55
    assert "Battery done: 55 % reached at" in forced(seen[ended])["detail"]
    assert seen[ended]["battery_grid_charging"] is False


def test_the_percentage_is_the_main_battery_not_the_average():
    """A full LUNA does not end it; the average stands well above the target."""

    def luna_full(run, states):
        states[LUNA] = 100

    seen = play(30, [(5, force(soc=60))], soc=50, states=luna_full)
    assert forced(seen[20])["state"] == "battery"
    assert forced(seen[20])["battery_level"] < 60


def test_default_percentage_is_the_normal_maximum_and_a_choice_is_used_once():
    async def choose(run):
        assert run.coordinator.force.target == 100
        await run.coordinator.async_set_force_target(80)

    async def check(run):
        assert run.coordinator.force.target == 100

    seen = play(
        20, [(3, choose), (5, force()), (10, stop()), (11, check), (12, force())]
    )
    assert forced(seen[6])["battery_target"] == 80
    assert forced(seen[13])["battery_target"] == 100


def test_already_at_the_percentage_is_refused():
    async def try_it(run):
        with pytest.raises(HomeAssistantError, match="already at"):
            await run.coordinator.async_start_force_charge("battery", 40)

    seen = play(10, [(5, try_it)], soc=50)
    assert forced(seen[8])["state"] == "off"


def test_a_full_battery_no_longer_asks():
    seen = play(20, [(5, _override("battery", True, 60))], soc=100)
    assert seen[8]["battery_grid_charging"] is False


def test_ends_at_the_safety_time():
    seen = play(40, [(5, force(soc=90, minutes=20))])
    assert forced(seen[24])["state"] == "battery"
    assert forced(seen[25])["state"] == "off"
    assert seen[25]["battery_grid_charging"] is False
    assert "stopped at the end time" in forced(seen[25])["detail"]


@pytest.mark.parametrize("minutes", [None, 1440])
def test_never_longer_than_twelve_hours_also_for_the_old_service(minutes):
    async def old(run):
        await run.coordinator.async_set_manual_override(
            "battery", True, timedelta(minutes=minutes) if minutes else None, "old"
        )

    seen = play(8, [(5, old)])
    record = seen["run"].coordinator._manual_override_manager.slots[
        "battery_grid_charging"
    ]
    assert record["expires_at"] - record["set_at"] == timedelta(hours=12)


def test_month_peak_and_connection_limit_apply():
    assert play(8, [(5, force())], peak_w=4800)[6]["grid_setpoint"] == 4320
    config = {"max_grid_power": 3000.0}
    assert (
        play(8, [(5, force())], peak_w=4800, config=config)[6]["grid_setpoint"] == 3000
    )


@pytest.mark.parametrize(
    "events",
    [
        [(5, force())],
        [(5, force("car"))],
        [(5, force()), (5, force("car"))],
        [(5, typed(grid_setpoint=9000))],
        [(5, _override("car", True, 60, charger_limit=7400))],
    ],
    ids=["battery", "car", "both", "typed grid", "typed car"],
)
def test_forced_import_stays_below_the_main_breaker(events):
    """25 A = 5,750 W; a high month peak and connection setting allow more."""
    seen = play(
        20, events, peak_w=9000, soc=60, car=_car(EVENING, 0, 900, 45, max_w=7400.0)
    )
    for minute in range(5, 19):
        assert seen[minute]["grid_setpoint"] <= BREAKER_LIMIT
        assert seen[minute]["charger_limit"] <= BREAKER_LIMIT
    if len(events) == 1 and events[0][1].__name__ != "start":
        assert seen[10]["grid_setpoint"] >= 4000  # the limit is really used


def test_the_breaker_limit_is_a_setting_for_forced_charges_only():
    options = {"peak_w": 9000, "config": {"main_breaker_limit": 4000}}
    assert play(8, [(5, force())], **options)[6]["grid_setpoint"] == 4000
    night = {"start": _day(2026, 1, 14, 1), "soc": 20}
    options["config"] = {**ORDINARY, "main_breaker_limit": 4000}
    # Automatic charging is another decision and stays as it was.
    assert play(8, **options, **night)[6]["grid_setpoint"] > 4000


def test_restart_keeps_percentage_and_end():
    seen = play(40, [(5, force(soc=90, minutes=30)), (15, _restart)])
    assert forced(seen[14])["battery_until"] == forced(seen[16])["battery_until"]
    assert forced(seen[16])["battery_target"] == 90
    assert forced(seen[34])["state"] == "battery"
    assert forced(seen[35])["state"] == "off"


def test_main_level_lost_pauses_and_continues():
    seen = play(
        60, [(5, force(soc=90))], outages=[(20, 40, (VICTRON,))], config=ORDINARY
    )
    # A short dropout is bridged with the last reading.
    assert forced(seen[21])["state"] == "battery"
    assert forced(seen[30])["state"] == "paused"
    assert seen[30]["battery_grid_charging"] is False
    assert seen[30]["grid_setpoint"] == 0
    assert (
        "Paused: the level of the main battery is missing."
        in forced(seen[30])["detail"]
    )
    assert forced(seen[41])["state"] == "battery"
    assert seen[41]["grid_setpoint"] == IMPORT_LIMIT


def test_both_levels_lost_does_not_say_charging():
    seen = play(40, [(5, force())], outages=[(20, 40, (VICTRON, LUNA))])
    assert seen[30]["battery_grid_charging"] is False
    assert forced(seen[30])["state"] == "paused"


def test_typed_grid_watts_of_a_paused_battery_wait_too():
    seen = play(
        40,
        [(5, _override("battery", True, 60, grid_setpoint=2000))],
        outages=[(15, 40, (VICTRON,))],
        config=ORDINARY,
    )
    assert seen[10]["grid_setpoint"] == 2000
    assert seen[30]["grid_setpoint"] == 0


def test_no_prices_keeps_charging():
    seen = play(
        60,
        [(5, force())],
        price_outages=[(10, 60)],
        outages=[(10, 60, ("current_price",))],
    )
    assert seen[50]["battery_grid_charging"] is True
    assert seen[50]["grid_setpoint"] == IMPORT_LIMIT


def test_wins_over_selling_and_leaves_the_mode_on():
    """As before, energy charged by hand has no known price, so it is not sold."""
    evening = R.arbitrage_evening()
    scenario = {"start": evening.start, "soc": 32, "config": evening.config}
    events = [*evening.events, (SELLING + 5, force(soc=100)), (SELLING + 8, stop())]
    seen = play(SELLING + 12, events, site=evening.site, **scenario)
    assert seen[SELLING + 3]["grid_setpoint"] < 0
    assert seen[SELLING + 6]["grid_setpoint"] == IMPORT_LIMIT
    assert seen[SELLING + 10]["battery_grid_charging"] is False
    assert seen[SELLING + 10]["arbitrage_mode_enabled"] is True


def test_negative_feed_in_with_sun():
    seen = play(
        20, [(5, force())], start=_day(2026, 6, 14, 11), shape="negative", soc=60
    )
    assert seen[10]["battery_grid_charging"] is True
    assert 0 < seen[10]["grid_setpoint"] <= IMPORT_LIMIT


def test_battery_protection_holds_it_back():
    """The planner asks, the guard refuses: no false "charging", still a safe end."""

    def held(run, states):
        states["grid"] = -float(states["house"])

    seen = play(40, [(5, force(soc=90, minutes=25))], states=held)
    assert "takes almost no power" in forced(seen[10])["detail"]
    assert forced(seen[31])["state"] == "off"


def test_a_new_start_replaces_the_percentage_and_the_end():
    seen = play(12, [(3, force(soc=80, minutes=30)), (8, force(soc=70, minutes=60))])
    assert forced(seen[4])["battery_target"] == 80
    assert forced(seen[9])["battery_target"] == 70
    assert forced(seen[9])["battery_until"] > forced(seen[4])["battery_until"]


# -- never charge from the grid ---------------------------------------------
@pytest.mark.parametrize(
    "start,end",
    [
        (force(soc=90, minutes=20), None),
        (force(soc=90), stop()),
        (_override("battery", True, 20), None),
    ],
    ids=["time", "stop", "old service"],
)
def test_never_charge_waits_and_comes_back(start, end):
    """In cheap night hours: without "never" it would charge by itself."""
    night = _day(2026, 1, 14, 1)
    options = {"start": night, "config": ORDINARY, "soc": 20}
    assert play(10, **options)[8]["battery_grid_charging"] is True
    events = [(2, never), (10, start), *([(30, end)] if end else [])]
    seen = play(50, events, **options)
    assert seen[8]["battery_grid_charging"] is False
    assert seen[12]["battery_grid_charging"] is True
    assert forced(seen[12])["never_charge_waits"] is True
    assert "'Never charge from the grid' waits" in forced(seen[12])["detail"]
    for minute in (31, 48):
        assert seen[minute]["battery_grid_charging"] is False
    never_record = seen["run"].coordinator._manual_override_manager.slots[
        "battery_grid_charging"
    ]
    assert never_record["value"] is False


def test_never_charge_comes_back_after_a_restart_and_after_the_percentage():
    night = _day(2026, 1, 14, 1)
    seen = play(
        120,
        [(2, never), (10, force(soc=22)), (15, _restart)],
        start=night,
        config=ORDINARY,
        soc=20,
    )
    assert forced(seen[17])["never_charge_waits"] is True
    ended = next(m for m in range(17, 120) if forced(seen[m])["state"] == "off")
    assert not any(seen[m]["battery_grid_charging"] for m in range(ended, 119))


def test_never_charge_counts_while_paused():
    """Paid hours may charge without a level, but not against "never"."""
    seen = play(
        40,
        [(0, R._buy_negative), (2, never), (5, force())],
        start=_day(2026, 6, 14, 12),
        shape="negative",
        outages=[(10, 40, (VICTRON,))],
    )
    assert seen[8]["battery_grid_charging"] is True
    assert seen[30]["battery_grid_charging"] is False


def test_switching_never_on_during_a_force_wins_and_off_lets_it_go_on():
    seen = play(12, [(3, force()), (8, never)])
    assert forced(seen[9])["state"] == "off"
    assert seen[9]["battery_grid_charging"] is False

    async def off(run):
        await run.coordinator.async_end_never_charge()

    seen = play(12, [(1, never), (3, force()), (8, off)])
    assert forced(seen[9])["state"] == "battery"
    assert forced(seen[9])["never_charge_waits"] is False


def test_an_older_version_reads_only_never_charge():
    """The way back: 6.9.1 must not turn a force into something else."""
    seen = play(8, [(1, never), (3, force(soc=80))])
    name = next(key for key in seen["stores"] if key.endswith("manual_overrides"))
    stored = seen["stores"][name]
    assert list(stored["overrides"]) == ["battery_grid_charging"]
    assert stored["overrides"]["battery_grid_charging"]["value"] is False
    assert stored["force"]["battery"]["target_soc"] == 80


def test_a_force_stored_by_an_older_version_gets_a_percentage_and_an_end():
    async def old_file(run):
        manager = run.coordinator._manual_override_manager
        name = (
            next((k for k in MemoryStore.files if k.endswith("manual_overrides")), None)
            or manager._coordinator._manual_override_manager.store.key
        )
        MemoryStore.files[name] = json.dumps(
            {"overrides": {"battery_grid_charging": {"value": True, "reason": "old"}}}
        )
        await run.restart()

    seen = play(12, [(5, old_file)])
    assert forced(seen[8])["battery_target"] == 100
    assert forced(seen[8])["battery_until"] is not None


def test_battery_waits_also_stops_the_emergency_charge():
    """Unchanged on purpose: the emergency at 3 % obeys a choice by hand."""

    def empty(run, states):
        states[VICTRON] = states[LUNA] = 3

    seen = play(20, [(10, _override("battery", False, 60))], states=empty)
    assert seen[8]["battery_grid_charging"] is True
    assert seen[12]["battery_grid_charging"] is False


# -- car ---------------------------------------------------------------------
def test_car_charges_until_stopped():
    seen = play(
        60, [(10, force("car")), (40, stop("car"))], car=_car(EVENING, 0, 900, 45)
    )
    assert seen[8]["car_grid_charging"] is False
    assert seen[20]["car_grid_charging"] is True
    assert 0 < seen[20]["charger_limit"] <= IMPORT_LIMIT
    assert forced(seen[20])["text"] == "Forced by you: car, until its own limit"
    assert forced(seen[20])["car_until"] is None
    assert "The car takes" in forced(seen[20])["detail"]
    assert seen[41]["car_grid_charging"] is False


def test_car_ends_at_its_own_limit():
    seen = play(150, [(5, force("car"))], car=_car(EVENING, 0, 900, 78))
    assert forced(seen[8])["car_active"] is True
    ended = next(m for m in range(8, 149) if not forced(seen[m])["car_active"])
    assert "Car done: its own limit reached" in forced(seen[ended])["detail"]


def _world(soc, stops_at, shows, **override):
    def build():
        car = _car(EVENING, 0, 900, soc)()
        car.limit = stops_at
        car.override.update({LIMIT: shows, **override})
        return car

    return build


def test_car_that_stopped_just_below_the_shown_limit_ends():
    seen = play(120, [(5, force("car"))], car=_world(88, 89.5, 90.0))
    ended = next(m for m in range(8, 119) if not forced(seen[m])["car_active"])
    assert "its own limit reached" in forced(seen[ended])["detail"]


def test_car_still_charging_inside_the_margin_goes_on_to_its_limit():
    """86 to 90 %: inside the margin all the time, but it takes power."""
    seen = play(150, [(5, force("car"))], car=_world(86, 90.0, 90.0))
    ended = next(m for m in range(8, 149) if not forced(seen[m])["car_active"])
    assert ended > 40
    assert seen["run"].car.soc == pytest.approx(90, abs=0.1)
    # It ends 10 minutes after the last power, not earlier.
    drew = [m for m in range(8, ended) if (seen[m]["car_charging_power"] or 0) > 100]
    assert 9 <= ended - drew[-1] <= 12


def test_car_below_the_margin_or_without_power_from_the_planner_does_not_end():
    def switched_off(run):
        run.car.override[CHARGER] = "off"

    # The charger is switched off at 87 %, inside the margin.
    seen = play(60, [(5, force("car")), (20, switched_off)], car=_world(86, 90.0, 90.0))
    assert forced(seen[58])["car_active"] is True
    # The car stops by itself far below its limit.
    seen = play(90, [(5, force("car"))], car=_world(70, 72.0, 90.0))
    assert forced(seen[88])["car_active"] is True


@pytest.mark.parametrize("soc", [{}, {SOC: "unavailable"}], ids=["known", "unknown"])
def test_a_stop_by_the_breaker_guard_does_not_end_a_forced_car(soc):
    """The guard takes the car away at 87 % for 45 minutes, then opens."""

    def guard(value, watts):
        def act(run):
            run.hass.states.set("input_number.car_guard_limit_w", value)
            run.car.max_w = watts

        return act

    seen = play(
        170,
        [(5, force("car")), (6, guard(-1, 6600.0)), (20, guard(0, 0.0))]
        + [(65, guard(-1, 6600.0))],
        car=_world(86, 90.0, 90.0, **soc),
        config={"car_guard_entity": "input_number.car_guard_limit_w"},
    )
    assert forced(seen[64])["car_active"] is True
    assert seen[70]["car_charging_power"] > 1000
    ended = next(m for m in range(70, 169) if not forced(seen[m])["car_active"])
    assert seen["run"].car.soc == pytest.approx(90, abs=0.1)
    assert ended > 75


def test_car_with_an_unknown_level_ends_half_an_hour_after_it_stopped():
    seen = play(
        120, [(5, force("car"))], car=_world(88, 90.0, 90.0, **{SOC: "unavailable"})
    )
    ended = next(m for m in range(8, 119) if not forced(seen[m])["car_active"])
    drew = [m for m in range(8, ended) if (seen[m]["car_charging_power"] or 0) > 100]
    assert 29 <= ended - drew[-1] <= 32


@pytest.mark.parametrize("cable", [None, "unavailable"])
def test_forced_car_that_never_comes_ends_after_twelve_hours(cable):
    """Also over a restart; plugged in an hour later it stays off."""

    def build():
        car = _car(EVENING, 785, 3000, 45)()
        if cable:
            car.override[CONNECTED] = cable
        return car

    seen = play(800, [(5, force("car")), (400, _restart)], car=build)
    assert forced(seen[724])["car_active"] is True
    assert forced(seen[725])["car_active"] is False
    assert "no car was plugged in" in forced(seen[725])["detail"]
    assert forced(seen[799])["car_active"] is False


def test_car_plugged_in_while_home_assistant_was_off_after_the_end_stays_off():
    async def return_late(run):
        record = run.coordinator._manual_override_manager.slots["car_grid_charging"]
        record["set_at"] -= timedelta(hours=12)
        await run.coordinator._manual_override_manager.persist()
        await run.restart()

    seen = play(30, [(5, force("car")), (20, return_late)], car=_car(EVENING, 20, 900))
    assert forced(seen[18])["car_active"] is True
    assert forced(seen[20])["car_active"] is False


def test_car_ends_when_unplugged_and_at_a_typed_end():
    seen = play(40, [(5, force("car"))], car=_car(EVENING, 0, 20, 45))
    assert forced(seen[18])["car_active"] is True
    assert forced(seen[24])["car_active"] is False
    assert "unplugged" in forced(seen[24])["detail"]
    seen = play(30, [(5, force("car", minutes=10))], car=_car(EVENING, 0, 900, 45))
    assert forced(seen[14])["text"].endswith("until its own limit or 18:15")
    assert forced(seen[15])["car_active"] is False


def test_car_waits_for_the_plug_and_survives_a_restart():
    seen = play(40, [(5, force("car")), (20, _restart)], car=_car(EVENING, 10, 900, 45))
    assert "No car is connected" in forced(seen[7])["detail"]
    assert seen[25]["car_grid_charging"] is True


def test_car_says_that_the_charger_is_switched_off():
    def world():
        car = _car(EVENING, 0, 900, 45, max_w=0.0)()
        car.override[CHARGER] = "off"
        return car

    seen = play(12, [(3, force("car"))], car=world)
    assert "the charger itself is switched off" in forced(seen[8])["detail"]


def test_both_share_the_import_limit():
    seen = play(
        40, [(5, force()), (5, force("car"))], car=_car(EVENING, 0, 900, 45), soc=60
    )
    data = seen[30]
    parts = data["grid_components"]
    assert data["grid_setpoint"] <= IMPORT_LIMIT
    assert parts["car"] + parts["battery"] == data["grid_setpoint"]
    assert forced(data)["state"] == "both"
    assert "battery to 100 %" in forced(data)["text"]
    assert "car, until its own limit" in forced(data)["text"]


@pytest.mark.parametrize("soc", [15, 60])
def test_both_forced_get_half_each(soc):
    """Half of what the house leaves, at a low and at an ordinary level."""

    def load(run, states):
        states["house"], states["solar"] = 600.0, 0.0

    options = {"soc": soc, "states": load, "car": _car(EVENING, 0, 900, 45)}
    data = play(40, [(5, force()), (5, force("car"))], **options)[30]
    assert data["charger_limit"] == (IMPORT_LIMIT - 600) / 2
    assert data["grid_setpoint"] == IMPORT_LIMIT
    # The battery part also feeds the house.
    assert data["grid_components"]["battery"] >= IMPORT_LIMIT / 2


def test_what_the_battery_does_not_take_goes_to_the_car_and_comes_back():
    """The guard slows the battery to 500 W from minute 10 to 40."""

    def load(run, states):
        states["house"], states["solar"] = 600.0, 0.0
        battery = 500.0 if 10 <= run.minute < 40 else 9000.0
        need = 600.0 + run.car.watts + battery
        states["grid"] = -min(need, float(IMPORT_LIMIT))

    seen = play(
        60,
        [(5, force()), (5, force("car"))],
        soc=60,
        states=load,
        car=_car(EVENING, 0, 900, 45),
    )
    half = (IMPORT_LIMIT - 600) / 2
    assert seen[9]["charger_limit"] == half
    late = [seen[m]["charger_limit"] for m in range(25, 40)]
    assert min(late) > half + 500
    assert late == sorted(late)  # no jumping up and down
    assert all(600 + limit + 500 <= IMPORT_LIMIT for limit in late)
    assert {seen[m]["charger_limit"] for m in range(42, 59)} == {half}


def test_what_the_car_does_not_take_goes_to_the_battery():
    seen = play(
        30,
        [(5, force()), (5, force("car"))],
        soc=60,
        car=_car(EVENING, 0, 900, 45, max_w=1000.0),
    )
    parts = seen[20]["grid_components"]
    assert parts["car"] < 1100
    assert parts["car"] + parts["battery"] == IMPORT_LIMIT


def _cheap_evening():
    site = _site(EVENING, 2, 3)
    for moment in site.prices:
        near = moment < EVENING.timestamp() + 6 * 3600
        site.prices[moment] = 0.05 if near else 0.30
    return site


@pytest.mark.parametrize("soc", [15, 30, 80])
def test_forced_battery_rises_while_the_car_charges_by_itself(soc):
    """The car took the whole import and the battery went down."""

    def load(run, states):
        states["house"], states["solar"] = 600.0, 0.0

    seen = play(
        120,
        [(5, force(soc=95))],
        site=_cheap_evening(),
        soc=soc,
        states=load,
        car=_car(EVENING, 0, 900, 20),
    )
    data = seen[60]
    assert forced(data)["state"] == "battery"
    assert data["car_grid_charging"] is True
    assert data["charger_limit"] == (IMPORT_LIMIT - 600) / 2
    assert "half of the power each" in forced(data)["detail"]
    assert forced(seen[119])["battery_level"] > soc + 3


def test_no_word_about_the_car_when_none_takes_power():
    """In cheap hours the car may charge, but there is none."""
    seen = play(20, [(5, force(soc=95))], site=_cheap_evening(), soc=30)
    assert seen[15]["car_grid_import_allowed"] is True
    assert "car" not in forced(seen[15])["detail"].lower()
    # Both forced, still no car: nothing is shared either.
    seen = play(20, [(5, force(soc=95)), (6, force("car"))], soc=30)
    assert "half of the power" not in forced(seen[15])["detail"]
    assert "Without a car this ends at 06:06" in forced(seen[15])["detail"]


def test_ready_by_goes_before_a_forced_battery_and_the_page_says_so():
    seen = play(
        60,
        [(2, R._ready("20:30")), (5, force(soc=90))],
        soc=50,
        car=_car(EVENING, 0, 900, 40),
    )
    data = seen[30]
    assert data["car_ready_plan"]["charge"] is True
    assert data["charger_limit"] > IMPORT_LIMIT / 2
    assert "The car goes first, it must be ready in time" in forced(data)["detail"]
    assert "battery protection" not in forced(data)["detail"]


def test_low_battery_and_high_house_load_the_house_comes_first():
    """Forcing the battery must not give the car more than without it (F4)."""

    def busy(run, states):
        states["house"] = 5000

    options = {"soc": 6, "states": busy, "car": _car(EVENING, 0, 900, 45)}
    alone = play(30, [(10, force("car"))], **options)[20]
    both = play(30, [(10, force("car")), (10, force())], **options)[20]
    assert both["charger_limit"] <= alone["charger_limit"]
    assert both["battery_grid_charging"] is True


def test_low_battery_and_normal_load_both_share():
    options = {"soc": 15, "car": _car(EVENING, 0, 900, 45)}
    data = play(30, [(10, force("car")), (10, force())], **options)[20]
    assert 0 < data["charger_limit"] <= IMPORT_LIMIT / 2


def test_meter_feedback_does_not_flip_a_forced_car():
    """The limit went 0, full, 0, full with every update (F3)."""

    def heavy(run, states):
        states["house"] = 8000.0
        states["grid"] = -(8000.0 + run.car.watts)

    seen = play(
        60,
        [(5, force("car"))],
        config={**ORDINARY, "grid_import_negative_feedback": True},
        states=heavy,
        car=_car(EVENING, 0, 900, 45),
        soc=60,
    )
    limits = [seen[m]["charger_limit"] for m in range(15, 55)]
    assert sum(1 for a, b in zip(limits, limits[1:]) if b > a) <= 1
    assert limits[-1] < 1000


# -- together with the reserve, a stored car charge and a fresh month peak -------
def _quiet(run, states):
    states["house"], states["solar"] = 600.0, 0.0


@pytest.mark.parametrize("config", [None, ORDINARY], ids=["smart", "rules"])
def test_force_below_the_reserve_and_never_charge_afterwards(config):
    """Charges from 15 to 17 %; then "never" counts and the grid feeds the house."""
    seen = play(
        60,
        [(2, never), (10, force(soc=17)), (14, _restart)],
        soc=15,
        config=config or {},
        states=_quiet,
    )
    assert seen[8]["battery_reserve_hold"] is True
    assert seen[8]["grid_setpoint"] == 600
    assert seen[12]["battery_grid_charging"] is True
    assert seen[12]["battery_reserve_hold"] is False
    assert forced(seen[16])["battery_target"] == 17
    ended = next(m for m in range(16, 60) if forced(seen[m])["state"] == "off")
    for minute in (ended, 58):
        assert seen[minute]["battery_grid_charging"] is False
        assert seen[minute]["battery_reserve_hold"] is True
        assert seen[minute]["grid_setpoint"] == 600


def test_never_charge_during_a_pause_does_not_buy():
    """Without a level there is no reserve either: nothing is bought."""
    seen = play(
        40,
        [(2, never), (5, force(soc=90))],
        soc=15,
        states=_quiet,
        outages=[(10, 40, (VICTRON,))],
    )
    assert forced(seen[30])["state"] == "paused"
    assert seen[30]["battery_grid_charging"] is False


def test_forced_car_over_a_restart_does_not_leave_a_charge_behind():
    """After Stop the dear price counts: no stored charge keeps the car going."""
    seen = play(
        60,
        [(5, force("car")), (20, _restart), (40, stop())],
        car=_car(EVENING, 0, 900, 20),
        soc=60,
    )
    assert all(seen[m]["car_grid_charging"] for m in range(7, 39))
    assert not any(seen[m]["car_grid_charging"] for m in range(41, 59))


def test_automatic_car_charge_goes_on_over_a_restart_with_a_forced_battery():
    seen = play(
        60,
        [(10, force(soc=90)), (20, _restart), (40, stop())],
        site=_cheap_evening(),
        car=_car(EVENING, 0, 900, 20),
        states=_quiet,
        soc=50,
    )
    half = (IMPORT_LIMIT - 600) / 2
    for minute in (15, 25, 35):
        assert seen[minute]["car_grid_charging"] is True
        assert seen[minute]["charger_limit"] == half
        assert seen[minute]["battery_grid_charging"] is True
    assert all(seen[m]["car_grid_charging"] for m in range(15, 59))


def test_a_fresh_month_peak_does_not_raise_a_forced_charge():
    def jump(run, states):
        states["monthly_peak"] = 4200.0 if run.minute < 20 else 5500.0

    seen = play(40, [(5, force()), (30, _restart)], states=jump, peak_w=4200)
    assert {seen[m]["grid_setpoint"] for m in range(6, 39)} == {3780}


# -- typed watts ---------------------------------------------------------------
def test_typed_watts_stay_inside_the_limits():
    seen = play(12, [(3, typed(grid_setpoint=9000))])
    assert seen[5]["grid_setpoint"] == IMPORT_LIMIT
    assert "typed 9000W limited to 3600W" in seen[5]["grid_setpoint_reason"]
    seen = play(12, [(3, typed(grid_setpoint=-9000))])
    assert seen[5]["grid_setpoint"] == -BREAKER_LIMIT
    car = _car(EVENING, 0, 900, 45)
    seen = play(
        12, [(3, _override("car", True, 60, charger_limit=7400))], car=car, soc=60
    )
    assert seen[8]["charger_limit"] == IMPORT_LIMIT
    seen = play(
        12, [(3, _override("car", True, 60, charger_limit=2000))], car=car, soc=60
    )
    assert seen[8]["charger_limit"] == 2000


def test_typed_zero_counts_also_with_a_forced_battery():
    seen = play(12, [(3, _override("battery", True, 60, grid_setpoint=0))])
    assert seen[5]["grid_setpoint"] == 0
    assert seen[5]["grid_components"] == {"battery": 0, "car": 0}


def test_typed_zero_for_the_car_stops_it():
    """The charger would read "allowed, 0 W" as "keep the present power"."""
    seen = play(
        20,
        [(3, force("car")), (10, typed(charger_limit=0))],
        car=_car(EVENING, 0, 900, 45),
        soc=60,
    )
    assert seen[8]["car_grid_charging"] is True
    assert seen[12]["charger_limit"] == 0
    assert seen[12]["car_grid_charging"] is False
    assert seen[12]["grid_setpoint"] == 0


def test_no_power_left_for_a_forced_car_stops_it():
    def busy(run, states):
        states["house"] = 5000

    seen = play(
        20,
        [(5, force("car")), (5, force())],
        soc=6,
        states=busy,
        car=_car(EVENING, 0, 900, 45),
    )
    assert seen[15]["charger_limit"] == 0
    assert seen[15]["car_grid_charging"] is False


def test_typed_watts_of_a_force_end_with_it():
    seen = play(
        20, [(3, _override("battery", True, 60, grid_setpoint=2000)), (8, stop())]
    )
    assert seen[5]["grid_setpoint"] == 2000
    assert (
        seen["run"].coordinator._manual_override_manager.slots["grid_setpoint"] is None
    )


def test_a_typed_number_without_minutes_ends_after_a_day():
    async def endless(run):
        await run.coordinator.async_set_manual_override(
            "grid_setpoint", None, None, "old", grid_setpoint=1000
        )

    coordinator = play(6, [(3, endless)])["run"].coordinator
    record = coordinator._manual_override_manager.slots["grid_setpoint"]
    assert record["expires_at"] - record["set_at"] == timedelta(hours=24)


# -- entities --------------------------------------------------------------------
def test_buttons_number_and_sensors():
    async def press(run, index):
        coordinator = run.coordinator
        coordinator.async_request_refresh = _nothing
        from types import SimpleNamespace

        entry = SimpleNamespace(entry_id="e", title="Electricity Planner")
        buttons = force_buttons(coordinator, entry)
        assert buttons[index].entity_id.startswith("button.electricity_planner_force")
        await buttons[index].async_press()

    async def _nothing():
        return None

    seen = play(
        20,
        [
            (3, lambda run: press(run, 0)),
            (6, lambda run: press(run, 1)),
            (10, lambda run: press(run, 2)),
        ],
        car=_car(EVENING, 0, 900, 45),
    )
    assert forced(seen[4])["state"] == "battery"
    assert forced(seen[7])["state"] == "both"
    assert forced(seen[11])["state"] == "off"


def test_services_start_and_stop():
    from types import SimpleNamespace

    from custom_components.electricity_planner import (
        START_FORCE_CHARGE_SCHEMA,
        STOP_FORCE_CHARGE_SCHEMA,
        _register_services_once,
    )

    handlers = {}

    def call(service, schema, data):
        async def go(run):
            run.coordinator.async_request_refresh = _nothing
            hass = SimpleNamespace(
                data={"electricity_planner": {"e": run.coordinator}},
                services=SimpleNamespace(
                    async_register=lambda _d, name, handler, schema: handlers.update(
                        {name: handler}
                    )
                ),
            )
            _register_services_once(hass)
            await handlers[service](SimpleNamespace(data=schema(data)))

        return go

    async def _nothing():
        return None

    async def wrong(run):
        with pytest.raises(HomeAssistantError, match="only for the battery"):
            await call(
                "start_force_charge",
                START_FORCE_CHARGE_SCHEMA,
                {"target": "car", "target_soc": 80},
            )(run)

    seen = play(
        14,
        [
            (
                3,
                call(
                    "start_force_charge",
                    START_FORCE_CHARGE_SCHEMA,
                    {"target": "battery", "target_soc": 77, "duration": 30},
                ),
            ),
            (6, wrong),
            (9, call("stop_force_charge", STOP_FORCE_CHARGE_SCHEMA, {})),
        ],
    )
    assert forced(seen[5])["battery_target"] == 77
    assert forced(seen[7])["car_active"] is False
    assert forced(seen[10])["state"] == "off"


def test_the_page_gets_the_force_cards():
    import yaml

    from custom_components.electricity_planner import dashboard

    page = yaml.safe_load(dashboard._load_template_text())
    cards = yaml.safe_load(dashboard._load_template_text(dashboard.FORCE_FILENAME))
    assert dashboard.FORCE_CARD in json.dumps(page)
    dashboard._replace_cards(page, dashboard.FORCE_CARD, cards)
    text = json.dumps(page)
    assert dashboard.FORCE_CARD not in text
    known = {ref.placeholder for ref in dashboard.ENTITY_REFERENCES}
    used = {
        word
        for word in json.dumps(cards).replace('"', " ").replace("'", " ").split()
        if ".electricity_planner_" in word
    }
    assert len(used) == 5
    assert used <= known


def test_the_breaker_limit_number():
    import asyncio
    from types import SimpleNamespace

    from custom_components.electricity_planner.force_entities import (
        MainBreakerLimitNumber,
    )

    stored = {}

    async def refresh():
        return None

    entry = SimpleNamespace(entry_id="e", title="Planner", options={"a": 1})
    coordinator = SimpleNamespace(
        config={},
        decision_engine=SimpleNamespace(refresh_settings=lambda config: None),
        async_request_refresh=refresh,
    )
    entity = MainBreakerLimitNumber(coordinator, entry)
    entity.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_update_entry=lambda _entry, options: stored.update(options)
        )
    )
    assert entity.native_value == BREAKER_LIMIT
    asyncio.run(entity.async_set_native_value(5000))
    assert stored == {"a": 1, "main_breaker_limit": 5000}
    assert entity.native_value == 5000
