"""The publisher of the shared targets: apart from the planner, and safe at a start."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.electricity_planner import shared_targets as module
from custom_components.electricity_planner.connections import (
    settings_in_use,
    settings_to_save,
)
from custom_components.electricity_planner.shared_settings import check
from tests.test_connection_lock import _entities, _planner, _start
from tests.test_smart_charging_setup import ready  # noqa: F401

# flake8: noqa: F811
REAL = "sensor.electricity_planner_shared_targets"
TRIAL = f"{REAL}_trial"
LIMITS = {
    "import_limit": 4000,
    "breaker_limit": 5000,
    "allowed_peak": 5000,
    "max_charge": 2000,
    "max_discharge": 2000,
}


def _block(mode="on"):
    return {
        "mode": mode,
        "battery": {
            "level_entity": "sensor.bank",
            "capacity": 10,
            "lowest_level": 5,
            "reserve_level": 50,
            "highest_level": 90,
            "charge_limit": 4000,
            "discharge_limit": 4000,
        },
        **{
            role: {
                "name": role.title(),
                "meter_entity": f"sensor.{role}_meter",
                "inverter_entity": f"sensor.{role}_inverter",
                "price_entity": f"sensor.{role}_price",
                **LIMITS,
            }
            for role in ("first", "second")
        },
    }


def _report(hass):
    for name, value, unit in (
        ("bank", 65, "%"),
        ("first_meter", 1000, "W"),
        ("second_meter", 800, "W"),
        ("first_inverter", 0, "W"),
        ("second_inverter", 0, "W"),
        ("first_price", 0.5, "EUR/kWh"),
        ("second_price", 0.4, "EUR/kWh"),
    ):
        hass.states.async_set(
            f"sensor.{name}",
            str(value),
            {"unit_of_measurement": unit},
            force_update=True,
        )


async def _go(hass, freezer, seconds, step=10):
    for _ in range(seconds // step):
        freezer.tick(step)
        _report(hass)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
def clock(ready, freezer):  # noqa: F811
    freezer.move_to(datetime(2027, 1, 4, 12, tzinfo=timezone.utc))
    _report(ready)
    return freezer


@pytest.mark.parametrize("mode", ["off", "trial", "on"])
async def test_one_sensor_per_position_and_the_planner_sees_nothing(ready, clock, mode):
    entry = await _start(ready, {"shared_targets": _block(mode)}, "options")
    await _go(ready, clock, 60)
    assert (ready.states.get(REAL) is not None) is (mode == "on")
    assert (ready.states.get(TRIAL) is not None) is (mode == "trial")
    planner = _planner(ready, entry)
    assert "shared_targets" not in planner.config
    assert planner.last_update_success
    ready.config_entries.async_update_entry(
        entry, options={"shared_targets": _block("off")}
    )
    await ready.async_block_till_done(wait_background_tasks=True)
    assert not ready.states.get(REAL) and not ready.states.get(TRIAL)
    assert not [i for i in _entities(ready, entry) if "shared_targets" in i]
    assert _planner(ready, entry) is planner  # not loaded again


async def test_it_starts_safe_and_says_until_when(ready, clock):
    await _start(ready, {"shared_targets": _block()}, "options")
    for _ in range(18):
        await _go(ready, clock, 10)
        seen = ready.states.get(REAL).attributes
        assert seen["first_mode"] == seen["second_mode"] == "safe"
        until = dt_util.as_local(datetime(2027, 1, 4, 12, 3, 10, tzinfo=timezone.utc))
        assert f"starting, until {until:%H:%M:%S}" in seen["first_reason"]
        ends = datetime.fromisoformat(seen["valid_until"])
        begins = datetime.fromisoformat(seen["valid_from"])
        assert ends - begins == timedelta(seconds=180)


async def test_a_fault_gives_no_new_set_and_the_old_one_ends(ready, clock, monkeypatch):
    entry = await _start(ready, {"shared_targets": _block()}, "options")
    await _go(ready, clock, 200)
    last = ready.states.get(REAL)

    def broken(*_args):
        raise ZeroDivisionError("broken")

    monkeypatch.setattr(module, "_decide", broken)
    await _go(ready, clock, 100)
    assert ready.states.get(REAL) == last
    await _go(ready, clock, 120)
    assert ready.states.get(REAL).state == "unavailable"
    assert _planner(ready, entry).last_update_success


@pytest.mark.parametrize("jump", [-20, 20, 300])
async def test_a_jump_of_the_clock_begins_again(ready, clock, monkeypatch, jump):
    await _start(ready, {"shared_targets": _block()}, "options")
    await _go(ready, clock, 200)
    if abs(jump) == 20:  # only the clock of the computer; the other one goes on
        real = module.time.monotonic
        monkeypatch.setattr(module.time, "monotonic", lambda: real() - jump)
    clock.tick(jump)
    await _go(ready, clock, 50)
    words = "starting, until" if jump > 0 else "clock was set back, waiting until"
    assert words in ready.states.get(REAL).attributes["first_reason"]


def test_what_is_wrong_is_named():
    assert check(_block())[1] == []
    block = _block()
    del block["battery"]["capacity"]
    block["first"]["import_limit"] = float("nan")
    block["second"]["sell_from_battery"] = True
    block["second"]["meter_entity"] = block["first"]["meter_entity"]
    settings, wrong = check(block)
    assert settings is None
    assert {why for _path, _words, why in wrong} == {
        "number_missing",
        "number_wrong",
        "export_missing",
        "sensor_used",
    }


def test_an_ordinary_save_keeps_the_block_as_it_is_now():
    class Entry:
        data: dict = {}
        options = {"shared_targets": _block("off")}

    old = {"shared_targets": _block("on"), "x": 1}
    for pages in (False, True):
        saved = settings_to_save(old, Entry, pages=pages)
        assert saved["shared_targets"]["mode"] == "off" and saved["x"] == 1
    assert "shared_targets" not in settings_in_use(Entry)
