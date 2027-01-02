"""Lending and a battery limit from a sensor, through the publisher and on the page."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner import shared_targets as module
from custom_components.electricity_planner.shared_settings import check, settings_from
from custom_components.electricity_planner.shared_shares import with_limits
from custom_components.electricity_planner.shared_types import Memory, PlannedFlow
from tests.test_shared_pages import FORM, SAVED, _pages, _values
from tests.test_shared_runtime import _run, _seen, _set
from tests.test_shared_targets import _block, _go, clock  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

# flake8: noqa: F811
LIMIT, ALIVE = "sensor.charge_limit", "binary_sensor.alive"


def _down(value):
    return int((value + 1e-6) // 50 * 50)


def _fixed(settings):
    """The limits as the decision takes them from the settings."""
    bank, result = settings.battery, []
    for own, part in (
        (settings.first, bank.first_part),
        (settings.second, 1 - bank.first_part),
    ):
        out = part * bank.discharge_limit_w * bank.lowest_discharge_efficiency
        result.append(
            (
                _down(min(own.max_charge_w, part * bank.charge_limit_w)),
                _down(min(own.max_discharge_w, out)),
            )
        )
    return result


class Wishes:
    """A decision that charges what each house wants, as far as its limit goes."""

    def __init__(self):
        self.wants = [9000, 9000]
        self.settings = []

    def __call__(self, snapshot, settings, memory):
        self.settings.append(settings)
        houses = []
        safe = module.safe_set(settings, "answer")
        for target, limit, want in zip(
            (safe.first, safe.second), _fixed(settings), self.wants
        ):
            flow = PlannedFlow(0.0, float(min(want, limit[0])), 0.0)
            houses.append(
                replace(
                    target,
                    mode="charge" if want else "hold",
                    max_charge_w=limit[0],
                    max_discharge_w=limit[1],
                    planned=flow,
                )
            )
        return replace(safe, first=houses[0], second=houses[1]), Memory()


@pytest.fixture
def wishes(monkeypatch):
    made = Wishes()
    monkeypatch.setattr(module, "_decide", made)
    return made


def _with(**bank):
    block = _block()
    block["battery"].update(bank)
    for role in ("first", "second"):
        block[role].update(max_charge=9000, max_discharge=9000)
    return block


def _charge(hass):
    seen = _seen(hass)
    return seen["first_max_charge_w"], seen["second_max_charge_w"]


async def test_without_both_the_decision_gets_the_settings_as_they_are(
    ready, clock, wishes
):
    await _run(ready, _with())
    await _go(ready, clock, 250)
    assert wishes.settings[-1] is wishes.settings[0]
    assert len(wishes.settings) == 26  # asked once per tick
    assert _charge(ready) == (2000, 2000)


async def test_a_limit_from_a_sensor_counts_and_silence_is_zero(ready, clock, wishes):
    _set(ready, "charge_limit", 3, "kW")
    await _run(ready, _with(charge_limit_entity=LIMIT, charge_limit_alive_entity=ALIVE))

    async def go(seconds, alive="on"):
        for _ in range(seconds // 10):
            ready.states.async_set(ALIVE, alive, force_update=True)
            await _go(ready, clock, 10)

    await go(200)
    assert _charge(ready) == (1500, 1500)  # reported once: the signal is alive
    assert _seen(ready)["first_max_discharge_w"] == 1700  # the setting
    await go(600)
    assert _charge(ready) == (1500, 1500) and _seen(ready)["missing"] == []
    _set(ready, "charge_limit", 2000, "W")
    await go(10)
    assert _charge(ready) == (500, 500)
    await go(200)
    assert _charge(ready) == (1000, 1000)
    _set(ready, "charge_limit", 9000, "W")
    await go(180)
    assert _charge(ready) == (1000, 1000)
    await go(20)
    assert _charge(ready) == (2000, 2000)  # never above the setting
    ready.states.async_set(ALIVE, "unavailable")
    for _ in range(17):
        await _go(ready, clock, 10)
        assert _charge(ready) == (2000, 2000)
    await _go(ready, clock, 20)
    assert _charge(ready) == (0, 0)
    assert _seen(ready)["missing"] == [LIMIT]
    assert _seen(ready)["first_max_discharge_w"] == 1700
    assert _seen(ready)["first_mode"] != "safe"


@pytest.mark.parametrize("value", ["unavailable", "-5", "many"])
async def test_an_impossible_limit_is_zero_in_the_next_set(ready, clock, wishes, value):
    _set(ready, "charge_limit", 3000, "W")
    block = _with(charge_limit_entity=LIMIT, charge_limit_alive_entity="sensor.bank")
    await _run(ready, block)
    await _go(ready, clock, 200)
    assert _charge(ready) == (1500, 1500)
    _set(ready, "charge_limit", value, "W")
    await _go(ready, clock, 10)
    assert _charge(ready) == (0, 0) and _seen(ready)["missing"] == [LIMIT]


async def test_lending_goes_up_after_the_old_sets_and_back_at_once(
    ready, clock, wishes
):
    await _run(ready, _with(lending=True))
    wishes.wants = [1000, 9000]
    await _go(ready, clock, 300)
    assert _charge(ready) == (2000, 2000)
    wishes.wants = [0, 9000]
    await _go(ready, clock, 10)
    assert _charge(ready) == (0, 2000)
    highest = []
    for _ in range(21):
        await _go(ready, clock, 10)
        highest.append(_charge(ready)[1])
    assert highest[:17] == [2000] * 17 and highest[-1] == 4000
    wishes.wants = [9000, 9000]
    await _go(ready, clock, 10)
    assert _charge(ready) == (0, 2000)
    await _go(ready, clock, 210)
    assert _charge(ready) == (2000, 2000)


def _back(monkeypatch, clock, seconds):
    """Set the clock of the computer back; the other one goes on."""
    real = module.time.monotonic
    monkeypatch.setattr(module.time, "monotonic", lambda: real() + seconds)
    clock.tick(-seconds)


@pytest.mark.parametrize("reload", [False, True])
async def test_a_clock_set_back_waits_for_the_last_end_also_after_a_reload(
    ready, clock, wishes, monkeypatch, reload
):
    entry = await _run(ready, _with(lending=True))
    await _go(ready, clock, 250)
    end = datetime.fromisoformat(_seen(ready)["valid_until"])
    _back(monkeypatch, clock, 600)
    await _go(ready, clock, 30)
    if reload:
        assert await ready.config_entries.async_reload(entry.entry_id)
        await _go(ready, clock, 10)
    words = f"clock was set back, waiting until {dt_util.as_local(end):%H:%M:%S}."
    while dt_util.utcnow() + module.timedelta(seconds=10) <= end:
        await _go(ready, clock, 10)
        seen = _seen(ready)
        assert seen["first_mode"] == seen["second_mode"] == "safe"
        assert seen["first_reason"].rstrip(".") + "." == words
    await _go(ready, clock, 20)
    assert _seen(ready)["first_mode"] != "safe"


async def test_small_steps_back_that_add_up_are_a_start(
    ready, clock, wishes, monkeypatch
):
    await _run(ready, _with())
    await _go(ready, clock, 250)
    _back(monkeypatch, clock, 3)
    await _go(ready, clock, 30)
    assert _seen(ready)["first_mode"] != "safe"
    _back(monkeypatch, clock, 3)
    await _go(ready, clock, 10)
    assert _seen(ready)["first_mode"] == _seen(ready)["second_mode"] == "safe"


def test_the_settings_for_the_decision_give_exactly_these_limits():
    settings, _lacking = settings_from(_with())
    for charge in ((0.0, 4000.0), (1234.0, 50.0), (0.0, 0.0)):
        for discharge in ((4000.0, 0.0), (1000.0, 3000.0)):
            got = _fixed(with_limits(settings, charge, discharge))
            want = [(_down(c), _down(d * 0.85)) for c, d in zip(charge, discharge)]
            assert got == want


# -- the page ---------------------------------------------------------------------------
async def test_the_page_of_the_battery_saves_them_and_shows_their_age(ready, freezer):
    pages = await _pages(ready, _block("off"))
    form = await pages.open("bank")
    assert _values(form)["lending"] is False
    _set(ready, "charge_limit", 3000, "W")
    ready.states.async_set(ALIVE, "on")
    alone = {**_values(form), "charge_limit_alive_entity": ALIVE}
    refused = await pages.send(form, alone)
    assert refused["type"] == FORM
    assert refused["errors"] == {"charge_limit_alive_entity": "alive_alone"}
    done = await pages.send(
        refused, {**alone, "charge_limit_entity": LIMIT, "lending": True}
    )
    assert done["type"] == SAVED
    bank = pages.block["battery"]
    assert (bank["charge_limit_entity"], bank["lending"]) == (LIMIT, True)
    assert "discharge_limit_entity" not in bank
    freezer.tick(70)
    form = await pages.open("bank")
    ages = form["description_placeholders"]["ages"]
    assert f"- {LIMIT}: 70 s" in ages and f"- {ALIVE}: 70 s" in ages
    _set(ready, "wrong", 50, "A")
    done = await pages.send(
        form, {**_values(form), "discharge_limit_entity": "sensor.wrong"}
    )
    assert done["errors"] == {"discharge_limit_entity": "power_unit"}


def test_odd_values_written_by_hand_are_refused():
    assert check(_with(charge_limit_entity=5))[0] is None
    assert check(_with(discharge_limit_alive_entity=ALIVE))[0] is None
    assert check(_with(charge_limit_entity=LIMIT, lending=True))[1] == []
