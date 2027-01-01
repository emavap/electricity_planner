"""Release 6.10.1, on the real coordinator."""

from __future__ import annotations

from datetime import timedelta, timezone

import pytest
from test_release_6_9_2 import NOON, _House, _Store

from tools.offline_replay import car_world as cw
from tools.offline_replay.runtime import ENT, isolated_runtime

BATTERY = "battery_grid_charging"
CHEAP = {"raw": lambda _moment: 0.01}


@pytest.fixture
def overrides(monkeypatch):
    """Give every coordinator of a test the same store of choices by hand."""
    store = _Store()
    start = _House.start

    async def with_store(house):
        await start(house)
        house.coordinator._manual_override_manager.store = store
        await house.coordinator._manual_override_manager.load()

    monkeypatch.setattr(_House, "start", with_store)
    return store


async def _choose(house, value, minutes=None):
    await house.coordinator.async_set_manual_override(
        "battery", value, minutes and timedelta(minutes=minutes), "test"
    )


async def _charges(house, minutes=0.0, **states):
    house.clock.set(house.clock.now + timedelta(minutes=minutes))
    return (await house.cycles(1, **states))[-1][BATTERY]


# -- "battery waits" does not end "never charge" ---------------------------------------

LOW = {ENT.soc_victron: 30, ENT.soc_huawei: 30}


@pytest.mark.parametrize("restart", [False, True])
async def test_never_charge_counts_again_after_a_wait(overrides, restart):
    house = _House(plugged=False, **CHEAP)
    with isolated_runtime(house.clock):
        await house.start()
        assert await _charges(house, **LOW)
        await _choose(house, False)
        await _choose(house, False, 120)
        never = house.coordinator.get_never_charge
        assert never() is not None and not await _charges(house)
        # An older version finds the safe choice.
        assert overrides.data["overrides"][BATTERY]["expires_at"] is None
        if restart:
            await house.start()
            assert house.coordinator._manual_override_manager.slots[BATTERY][
                "expires_at"
            ]
        assert not await _charges(house, 121)
        assert never() is not None
        if restart:
            await house.start()
        assert not await _charges(house, 10)
        await house.coordinator.async_end_never_charge()
        assert await _charges(house)


async def test_a_wait_alone_ends_by_itself_and_is_not_never_charge(overrides):
    house = _House(plugged=False, **CHEAP)
    with isolated_runtime(house.clock):
        await house.start()
        await _choose(house, False, 60)
        assert house.coordinator.get_never_charge() is None
        assert not await _charges(house, **LOW)
        assert await _charges(house, 61)


async def test_never_charge_switched_off_during_a_wait_lets_the_wait_go_on(overrides):
    house = _House(plugged=False, **CHEAP)
    with isolated_runtime(house.clock):
        await house.start()
        await _choose(house, False)
        await _choose(house, False, 60)
        await house.coordinator.async_end_never_charge()
        assert not await _charges(house, 30, **LOW)
        assert await _charges(house, 31)


@pytest.mark.parametrize(("minutes", "waits"), [(30, True), (200, False)])
async def test_a_force_before_a_wait_before_never_charge(overrides, minutes, waits):
    house = _House(plugged=False, **CHEAP)
    with isolated_runtime(house.clock):
        await house.start()
        await _choose(house, False)
        await _choose(house, False, 120)
        await _choose(house, True, minutes)
        await house.start()
        assert await _charges(house, **LOW)
        assert not await _charges(house, minutes + 1)
        now = house.coordinator._manual_override_manager.slots[BATTERY]
        assert now["value"] is False and bool(now["expires_at"]) is waits
        assert not await _charges(house, 200)
        assert house.coordinator.get_never_charge() is not None


async def test_back_to_automatic_ends_all_of_them(overrides):
    house = _House(plugged=False, **CHEAP)
    with isolated_runtime(house.clock):
        await house.start()
        await _choose(house, False)
        await _choose(house, False, 120)
        await house.coordinator.async_clear_manual_override("all")
        assert await _charges(house, **LOW)
        assert house.coordinator.get_never_charge() is None


# -- an error in words or in the reserve -----------------------------------------------


async def test_an_error_in_the_force_words_does_not_stop_the_planner(
    overrides, monkeypatch, caplog
):
    house = _House(plugged=False)
    with isolated_runtime(house.clock):
        await house.start()
        await _choose(house, True, 60)
        force = house.coordinator.force

        def broken(*_args):
            raise ValueError("injected")

        monkeypatch.setattr(force, "_battery_words", broken)
        rows = await house.cycles(4, **LOW)
        assert all(row[BATTERY] and row["grid_setpoint"] > 0 for row in rows)
        assert rows[-1]["force_charge"]["state"] == "battery"
        assert rows[-1]["explanation"]["now"]
        assert caplog.text.count("words about the forced charge failed") == 1


async def test_an_error_in_the_reserve_is_logged_once(monkeypatch, caplog):
    house = _House(plugged=False)
    house.config["smart_charge_enabled"] = False
    with isolated_runtime(house.clock):
        await house.start()
        planner = type(house.coordinator._smart_charging_planner)

        def broken(*_args):
            raise ValueError("injected")

        monkeypatch.setattr(planner, "_house_load", broken)
        await house.cycles(5, **LOW)
        assert caplog.text.count("reserve for load peaks could not") == 1
        monkeypatch.undo()
        await house.cycles(1)
        monkeypatch.setattr(planner, "_house_load", broken)
        await house.cycles(2)
        assert caplog.text.count("reserve for load peaks could not") == 2


# -- a main battery level that is clearly wrong ----------------------------------------

SECOND = "sensor.replay_packs_level"


def _checked_house(**options):
    house = _House(plugged=False, **{**CHEAP, **options})
    house.config["battery_level_check_entity"] = SECOND
    house.config["smart_charge_enabled"] = False
    house.warned = []

    async def warn(_self, title, _message, _id):
        house.warned.append(title)

    house.warn = warn
    return house


async def _compare(house, minutes, main, second):
    """Let the two levels stand like this for some minutes; return each update."""
    return await house.cycles(
        int(minutes * 2),
        **{ENT.soc_victron: main, ENT.soc_huawei: 30, SECOND: second},
    )


@pytest.fixture
def checked(monkeypatch):
    house = _checked_house()
    kind = "custom_components.electricity_planner.coordinator"
    monkeypatch.setattr(
        f"{kind}.ElectricityPlannerCoordinator._send_notification", house.warn
    )
    return house


def _stopped(rows):
    return [
        not row[BATTERY] and "clearly wrong" in row["battery_grid_charging_reason"]
        for row in rows
    ]


async def test_a_level_ten_points_off_stops_buying_after_twenty_minutes(checked):
    with isolated_runtime(checked.clock):
        await checked.start()
        rows = await _compare(checked, 19, 30, 45)
        assert all(row[BATTERY] for row in rows)
        rows = await _compare(checked, 2, 30, 45)
        assert _stopped(rows)[-1] and rows[-1]["grid_setpoint"] == 0
        assert checked.warned == ["Electricity Planner: battery level clearly wrong"]
        said = rows[-1]["explanation"]
        assert "clearly wrong" in said["warning"] and "45%" in said["warning_action"]
        # Six points apart is not right yet, five is.
        assert all(_stopped(await _compare(checked, 3, 30, 36)))
        rows = await _compare(checked, 1, 30, 35)
        assert rows[-1][BATTERY] and rows[-1]["explanation"]["warning"] is None
        assert len(checked.warned) == 1


async def test_a_level_that_suddenly_reads_zero_stops_after_two_minutes(checked):
    with isolated_runtime(checked.clock):
        await checked.start()
        await _compare(checked, 5, 70, 70)
        rows = await _compare(checked, 4, 0, 70)
        assert _stopped(rows) == [False] * 4 + [True] * 4


async def test_corrections_and_a_missing_pack_are_no_fault(checked):
    """Up to nine points for long, and twelve until the second look corrects it."""
    with isolated_runtime(checked.clock):
        await checked.start()
        for main, second, minutes in (
            (30, 39, 60),
            (33, 45, 11),
            (30, 30, 5),
            (30, 18, 11),
            (31, 30, 5),
            (30, 60, 1),
            (30, 31, 5),
        ):
            assert not any(_stopped(await _compare(checked, minutes, main, second)))
    assert not checked.warned


@pytest.mark.parametrize("gone", ["unavailable", "unknown", 140])
async def test_without_the_second_reading_there_is_no_check(checked, gone):
    with isolated_runtime(checked.clock):
        await checked.start()
        assert not any(_stopped(await _compare(checked, 60, 30, gone)))
        # Time without a comparison does not count.
        await _compare(checked, 15, 30, 45)
        await _compare(checked, 2, 30, gone)
        assert not any(_stopped(await _compare(checked, 15, 30, 45)))
        # A verdict stays for an hour without a comparison, not for ever.
        assert _stopped(await _compare(checked, 10, 30, 45))[-1]
        assert all(_stopped(await _compare(checked, 59, 30, gone)))
        assert not _stopped(await _compare(checked, 3, 30, gone))[-1]


async def test_an_old_second_reading_proves_nothing(checked):
    with isolated_runtime(checked.clock):
        await checked.start()
        show, begin = checked.hass.states.set, checked.clock.now

        def stamped(entity_id, value, attributes=None):
            show(entity_id, value, attributes)
            checked.hass.states.get(entity_id).last_reported = begin

        checked.hass.states.set = stamped
        assert not any(_stopped(await _compare(checked, 40, 30, 45)))


async def test_after_a_restart_the_twenty_minutes_start_again(checked):
    with isolated_runtime(checked.clock):
        await checked.start()
        await _compare(checked, 19, 30, 45)
        await checked.start()
        assert not any(_stopped(await _compare(checked, 19, 30, 45)))


async def test_a_nearly_empty_battery_is_charged_whichever_level_is_wrong(checked):
    with isolated_runtime(checked.clock):
        await checked.start()
        assert not any(_stopped(await _compare(checked, 40, 5, 16)))
        # The packs fill, the main level still stands low: now it is a fault.
        assert _stopped(await _compare(checked, 21, 5, 26))[-1]
        # It empties again while the verdict stands: buying must go on.
        assert not any(_stopped(await _compare(checked, 5, 5, 25)))


async def test_without_the_setting_nothing_changes(checked):
    checked.config["battery_level_check_entity"] = None
    with isolated_runtime(checked.clock):
        await checked.start()
        rows = await _compare(checked, 40, 30, 90)
        assert all(row[BATTERY] for row in rows)
        assert rows[-1]["main_battery_wrong"] is None


async def test_a_wrong_level_pauses_a_force_and_leaves_paid_hours_alone(monkeypatch):
    kind = "custom_components.electricity_planner.coordinator"
    house = _checked_house()
    monkeypatch.setattr(
        f"{kind}.ElectricityPlannerCoordinator._send_notification", house.warn
    )
    with isolated_runtime(house.clock):
        await house.start()
        await _compare(house, 3, 60, 99)
        await house.coordinator.async_set_manual_override(
            "battery", True, timedelta(hours=5), "test"
        )
        row = (await _compare(house, 1, 60, 99))[-1]
        assert not row[BATTERY] and row["force_charge"]["battery_paused"]
        assert "clearly wrong" in row["force_charge"]["battery_detail"]
        assert (await _compare(house, 1, 60, 61))[-1][BATTERY]
    paid = _checked_house(raw=lambda _moment: -0.5)
    monkeypatch.setattr(
        f"{kind}.ElectricityPlannerCoordinator._send_notification", paid.warn
    )
    with isolated_runtime(paid.clock):
        await paid.start()
        row = (await _compare(paid, 5, 60, 99))[-1]
        assert row["main_battery_wrong"] and row[BATTERY]


# -- a car that must be ready, without any price ---------------------------------------


async def _ready_by(house, *, house_soc=60, **states):
    """Plug in at noon for 07:00, with the prices gone since a restart."""
    house.config["smart_charge_enabled"] = False
    house.hass.services._price_book.days.clear()
    for name in ("current_price", "next_price", "highest_price", "lowest_price"):
        house.states[getattr(ENT, name)] = "unavailable"
    await house.start()
    house.states.update(
        {
            cw.SOC: 60,
            cw.REPORT: house.clock.now.isoformat(),
            cw.LIMIT: 90,
            cw.CHARGER: "on",
            ENT.soc_victron: house_soc,
            ENT.soc_huawei: house_soc,
            **states,
        }
    )
    await house.cycles(2)
    await house.coordinator.car_ready.async_set_enabled(True)


async def _past_the_price_wait(house):
    end = house.clock.now + timedelta(minutes=5)
    while house.clock.now < end:
        await house.cycles(1)


async def test_ready_by_charges_without_any_price_after_a_short_wait():
    house = _House(plugged=True)
    with isolated_runtime(house.clock):
        await _ready_by(house)
        for row in await house.cycles(2):  # just after a restart
            assert not row["car_grid_charging"] and row["charger_limit"] == 0
            assert "prices" in row["car_ready_plan"]["reason"]
        await _past_the_price_wait(house)
        row = (await house.cycles(2, **{ENT.car: 3000}))[-1]
        assert row["car_grid_charging"] and row["car_grid_import_allowed"]
        assert 1400 <= row["charger_limit"] <= 3600
        assert row["grid_setpoint"] == 3000
        assert not row[BATTERY]
        assert "No prices known: charging now" in row["car_grid_charging_reason"]
        assert row["car_ready_plan"]["estimated_cost_eur"] is None
        assert "it must be ready in time" in row["explanation"]["car_why"]


async def test_without_price_the_house_goes_before_the_car_at_the_reserve():
    house = _House(plugged=True)
    with isolated_runtime(house.clock):
        await _ready_by(house, house_soc=18, **{ENT.house: 1500})
        await _past_the_price_wait(house)
        row = (await house.cycles(2, **{ENT.car: 2100}))[-1]
        assert row["charger_limit"] == 2100
        assert row["grid_setpoint"] == 3600


async def test_without_ready_by_nothing_is_bought_without_a_price():
    house = _House(plugged=True)
    with isolated_runtime(house.clock):
        await _ready_by(house)
        await house.coordinator.car_ready.async_set_enabled(False)
        row = (await house.cycles(3, **{ENT.car: 3000}))[-1]
        assert not row["car_grid_charging"] and row["grid_setpoint"] == 0


# -- restless switching ----------------------------------------------------------------


async def test_without_a_sun_forecast_the_limit_keeps_its_margin():
    house = _House(plugged=False, **CHEAP)
    house.config.update({"smart_charge_enabled": False, "max_soc_threshold": 40.0})
    gone = {ENT.forecast_today: "unavailable", ENT.forecast_tomorrow: "unavailable"}
    seen = []
    with isolated_runtime(house.clock):
        await house.start()
        for level in (39, 40, 39.5, 40.5, 41.5, 42, 41, 40, 39.5):
            row = (
                await house.cycles(
                    1, **{ENT.soc_victron: level, ENT.soc_huawei: level, **gone}
                )
            )[-1]
            seen.append(row[BATTERY])
    assert seen == [True] * 5 + [False] * 3 + [True]


async def test_car_and_battery_go_on_sharing_a_little_above_the_level():
    house = _House(plugged=True, raw=lambda m: 0.01 if 11 <= m.hour < 17 else 0.2)
    house.config.update(
        {"smart_charge_enabled": False, "predictive_charging_min_soc": 30.0}
    )
    limits = []
    with isolated_runtime(house.clock):
        await house.start()
        await house.cycles(
            3, **{ENT.car: 1800, ENT.soc_victron: 35, ENT.soc_huawei: 35}
        )
        for level in (31, 29.9, 30.1, 29.9, 32.9, 33, 31, 30, 29.9):
            row = (
                await house.cycles(1, **{ENT.soc_victron: level, ENT.soc_huawei: level})
            )[-1]
            assert row[BATTERY] and row["car_grid_import_allowed"]
            limits.append(row["charger_limit"])
    assert limits == [3600] + [1800] * 4 + [3600] * 3 + [1800]


# -- lost readings ---------------------------------------------------------------------

AFTERNOON = {"raw": lambda moment: 0.01 if 11 <= moment.hour < 17 else 0.2}


async def test_the_grid_goes_on_feeding_a_car_whose_power_reading_is_lost():
    house = _House(plugged=True, **AFTERNOON)
    house.config.update({"smart_charge_enabled": False, "max_soc_threshold": 40.0})
    with isolated_runtime(house.clock):
        await house.start()
        await house.cycles(4, **{ENT.car: 3000, ENT.soc_victron: 60})
        gone = {ENT.car: "unavailable"}
        rows = await house.cycles(60, **gone)
        assert {row["grid_setpoint"] for row in rows} == {3000}
        assert {row["grid_setpoint"] for row in (await house.cycles(4))[2:]} == {0}
        # Unplugged, or standing still before the loss: nothing to bridge.
        await house.cycles(2, **{ENT.car: 3000})
        rows = await house.cycles(2, **gone, **{cw.CONNECTED: "off"})
        assert rows[-1]["grid_setpoint"] == 0
        await house.cycles(2, **{ENT.car: 0, cw.CONNECTED: "on"})
        assert (await house.cycles(2, **gone))[-1]["grid_setpoint"] == 0


async def test_the_reserve_stays_while_the_house_load_reading_is_lost():
    house = _House(plugged=False)
    with isolated_runtime(house.clock):
        await house.start()
        planner = house.coordinator._smart_charging_planner
        await house.cycles(2, **{ENT.soc_victron: 18, ENT.soc_huawei: 60})
        gone = {ENT.house: "unavailable"}
        # No history: as before, the reserve ends with the bridged reading.
        assert not (await house.cycles(8, **gone))[-1].get("battery_reserve_hold")
        planner._load_profile = lambda _now: lambda _when: 0.7
        rows = await house.cycles(20, **gone)
        assert all(row["battery_reserve_hold"] for row in rows)
        assert rows[-1]["grid_setpoint"] == 700
        # Back again: the real load.
        assert (await house.cycles(1, **{ENT.house: 1200}))[-1]["grid_setpoint"] == 1200


@pytest.mark.parametrize(("hour", "counts"), [(8, True), (17, True), (19, False)])
async def test_a_frozen_sun_reading_does_not_count_at_night(monkeypatch, hour, counts):
    """14 January: the sun is up from about 08:40 to 17:05."""
    house = _House(plugged=False)
    rise, down = (NOON.replace(hour=h, minute=m) for h, m in ((8, 40), (17, 5)))
    monkeypatch.setattr(
        "custom_components.electricity_planner.readings.get_astral_event_date",
        lambda _hass, event, _day: rise if event == "sunrise" else down,
    )
    house.clock.set(NOON.replace(hour=hour, minute=30).astimezone(timezone.utc))
    with isolated_runtime(house.clock):
        await house.start()
        row = (await house.cycles(1, **{ENT.solar: 3000}))[-1]
        assert (row["solar_production"] > 0) is counts
        assert (row["solar_surplus"] > 0) is counts


async def test_an_unknown_place_leaves_the_sun_reading_alone(monkeypatch):
    house = _House(plugged=False)
    house.clock.set(NOON.replace(hour=23).astimezone(timezone.utc))
    with isolated_runtime(house.clock):
        await house.start()
        monkeypatch.setattr(
            "custom_components.electricity_planner.readings.get_astral_event_date",
            lambda *_args: None,
        )
        row = (await house.cycles(1, **{ENT.solar: 3000}))[-1]
        assert row["solar_production"] == 3000


# -- without the rules "bottom of the day" and "confidence" ----------------------------


@pytest.mark.parametrize("maximum", [40, 70])
async def test_the_simple_rule_charges_below_the_average_up_to_its_maximum(maximum):
    house = _House(plugged=False, **AFTERNOON)
    # Settings of an older version stay stored and do nothing.
    house.config.update(
        {
            "smart_charge_enabled": False,
            "max_soc_threshold": float(maximum),
            "very_low_price_threshold": 10.0,
            "use_dynamic_threshold": True,
            "dynamic_threshold_confidence": 90.0,
        }
    )
    seen = []
    with isolated_runtime(house.clock):
        await house.start()
        for level in (maximum - 5, maximum - 0.5, maximum + 1, maximum + 2, maximum):
            row = await _charges(
                house, **{ENT.soc_victron: level, ENT.soc_huawei: level}
            )
            seen.append(row)
    assert seen == [True, True, True, False, False]


async def test_the_entity_of_the_removed_rule_is_cleaned_up(monkeypatch):
    from types import SimpleNamespace

    import custom_components.electricity_planner as integration

    known = {
        ("sensor", "electricity_planner", "e1_very_low_price_threshold"): "sensor.x"
    }
    removed = []
    registry = SimpleNamespace(
        async_get_entity_id=lambda *key: known.get(key), async_remove=removed.append
    )
    monkeypatch.setattr(integration.er, "async_get", lambda _hass: registry)
    integration._remove_old_entities(None, SimpleNamespace(entry_id="e1"))
    integration._remove_old_entities(None, SimpleNamespace(entry_id="e2"))
    assert removed == ["sensor.x"]
