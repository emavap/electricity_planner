"""Choices by hand on the shared battery (H1 to H4, H6 to H8), publisher side.

The decision is replaced: these tests are about the choice it is told, and when.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner import shared_hand, shared_targets
from custom_components.electricity_planner.shared_types import HandChoice
from tests.test_connection_lock import _planner, _start
from tests.test_shared_runtime import Decision
from tests.test_shared_targets import _block, _go, _report, clock  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

# flake8: noqa: F811
NAME = "electricity_planner"
PRESENT_START = f"button.{NAME}_force_battery_start"
PRESENT_STOP = f"button.{NAME}_force_stop"
PRESENT_TARGET = f"number.{NAME}_force_charge_target"


class Levels(Decision):
    """A decision, with the level of the shared battery under our control."""

    def told(self, role):
        return getattr(self.seen[-1][0], role).by_hand


@pytest.fixture
def decision(monkeypatch):
    made = Levels()
    monkeypatch.setattr(shared_targets, "_decide", made)
    return made


@pytest.fixture
def bank(monkeypatch):
    """The level of the shared battery; 65 % until a test says otherwise."""
    level = {"now": 65}
    real = shared_targets.Reader.level

    def read(self, now):
        found = real(self, now)
        return type(found)(found.name, level["now"], 0.0)

    monkeypatch.setattr(shared_targets.Reader, "level", read)
    return level


def _selling(mode="on", first=True, second=True):
    block = _block(mode)
    block["first"]["sell_from_battery"] = first
    block["second"]["sell_from_battery"] = second
    for role in ("first", "second"):
        block[role]["export_limit"] = 3000
    return block


async def _on(hass, clock, block=None):
    entry = await _start(hass, {"shared_targets": block or _selling()}, "options")
    await _go(hass, clock, 200)
    return entry


async def _press(hass, key, entity=None):
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity or f"button.{NAME}_shared_{key}"},
        blocking=True,
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def _set(hass, key, value):
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": f"number.{NAME}_shared_{key}", "value": value},
        blocking=True,
    )


def _ours(hass):
    return sorted(
        item.entity_id
        for item in er.async_get(hass).entities.values()
        if item.domain in ("button", "number") and "_shared_" in item.entity_id
    )


def _hand(hass, entry):
    return _planner(hass, entry).meters.shared.hand


def _force(hass, entry):
    return _planner(hass, entry).force.record("battery")


# -- H1 -----------------------------------------------------------------------------
@pytest.mark.parametrize("mode", [None, "off", "trial"])
async def test_h1_without_targets_on_nothing_is_added(ready, clock, decision, mode):
    stored = {} if mode is None else {"shared_targets": _selling(mode)}
    entry = await _start(ready, stored, "options")
    await _press(ready, None, PRESENT_START)
    await _go(ready, clock, 220)
    assert _ours(ready) == []
    assert _force(ready, entry)
    assert all(s[0].first.by_hand is s[0].second.by_hand is None for s in decision.seen)
    await _press(ready, None, PRESENT_STOP)
    assert not _force(ready, entry)


async def test_the_buttons_and_numbers_come_and_go_with_on(ready, clock, decision):
    entry = await _on(ready, clock)
    assert _ours(ready) == sorted(
        [f"button.{NAME}_shared_{key}" for key in shared_hand.BUTTON_KEYS]
        + [f"number.{NAME}_shared_{key}" for key in shared_hand.NUMBER_KEYS]
    )
    levels = {
        key: float(ready.states.get(f"number.{NAME}_shared_{key}").state)
        for key in shared_hand.NUMBER_KEYS
    }
    assert levels["hours"] == 12
    assert levels["second_charge_level"] == levels["first_charge_level"] == 90
    assert levels["second_sell_level"] == levels["first_sell_level"] == 50
    ready.config_entries.async_update_entry(
        entry, options={"shared_targets": _selling("off")}
    )
    await ready.async_block_till_done(wait_background_tasks=True)
    assert _ours(ready) == []


# -- H2, H3 ---------------------------------------------------------------------------
@pytest.mark.parametrize("role", ["first", "second"])
async def test_h2_a_charge_ends_at_its_level_and_stays_ended(
    ready, clock, decision, bank, role
):
    await _on(ready, clock)
    await _set(ready, f"{role}_charge_level", 80)
    await _press(ready, f"{role}_charge_start")
    await _go(ready, clock, 10)
    assert decision.told(role) == HandChoice("charge", 80, None)
    bank["now"] = 80
    await _go(ready, clock, 10)
    assert decision.told(role) is None
    bank["now"] = 79
    await _go(ready, clock, 20)
    assert decision.told(role) is None


@pytest.mark.parametrize("role", ["first", "second"])
async def test_h3_a_sale_ends_at_the_higher_of_level_and_reserve(
    ready, clock, decision, bank, role
):
    await _on(ready, clock)
    await _set(ready, f"{role}_sell_level", 10)
    await _press(ready, f"{role}_sell_start")
    await _go(ready, clock, 10)
    assert decision.told(role) == HandChoice("sell", 50, None)
    bank["now"] = 50
    await _go(ready, clock, 10)
    assert decision.told(role) is None


async def test_h3_selling_off_starts_nothing_and_says_why(ready, clock, decision):
    entry = await _on(ready, clock, _selling(first=False, second=False))
    with pytest.raises(HomeAssistantError, match="selling from the battery is off"):
        await _press(ready, "second_sell_start")
    await _planner(ready, entry).async_set_manual_override(
        "grid_setpoint", None, None, None, grid_setpoint=-1000
    )
    await _go(ready, clock, 20)
    assert decision.told("first") is decision.told("second") is None
    hand = _hand(ready, entry)
    assert "off for First" in hand.words("first")
    assert "off for Second" in hand.words("second")


async def test_h3_a_typed_setpoint_below_zero_sells_that_much(ready, clock, decision):
    entry = await _on(ready, clock)
    planner = _planner(ready, entry)
    await planner.async_set_manual_override(
        "grid_setpoint", None, None, None, grid_setpoint=-1000
    )
    await _go(ready, clock, 10)
    assert decision.told("first") == HandChoice("sell", 50, 1000)
    assert decision.told("second") is None
    await planner.async_clear_manual_override("grid_setpoint")
    await _go(ready, clock, 10)
    assert decision.told("first") is None


# -- C1, rule 5 -----------------------------------------------------------------------
async def test_c1_the_shared_button_looks_only_at_the_shared_battery(
    ready, clock, decision, bank
):
    entry = await _on(ready, clock)
    for number in (1, 2):
        ready.states.async_set(
            f"sensor.battery_soc_{number}", "85", {"unit_of_measurement": "%"}
        )
    await _planner(ready, entry).async_request_refresh()
    await ready.async_block_till_done(wait_background_tasks=True)
    bank["now"] = 40
    await ready.services.async_call(
        "number",
        "set_value",
        {"entity_id": PRESENT_TARGET, "value": 80},
        blocking=True,
    )
    with pytest.raises(HomeAssistantError):
        await _press(ready, None, PRESENT_START)
    await _go(ready, clock, 10)
    assert decision.told("first") is None
    await _set(ready, "first_charge_level", 80)
    await _press(ready, "first_charge_start")
    await _go(ready, clock, 30)
    assert decision.told("first") == HandChoice("charge", 80, None)
    assert not _force(ready, entry)


async def test_the_present_force_is_followed_and_read_only(ready, clock, decision):
    entry = await _on(ready, clock)
    planner = _planner(ready, entry)
    await planner.async_set_manual_override(
        "battery", True, None, "typed", grid_setpoint=1500
    )
    record = dict(_force(ready, entry))
    await _go(ready, clock, 10)
    told = decision.told("first")
    assert (told.mode, told.highest_w) == ("charge", 1500)
    assert told.level == min(record["target_soc"], 90)
    assert _force(ready, entry)["set_at"] == record["set_at"]
    await planner.async_stop_force_charge("battery")
    await _go(ready, clock, 10)
    assert decision.told("first") is None
    assert "ended with the force charge" in _hand(ready, entry).words("first")


# -- H4: the end time does not move -------------------------------------------------
async def test_h4_a_silent_level_ends_nothing_and_moves_no_end(
    ready, clock, decision, bank
):
    entry = await _on(ready, clock)
    await _press(ready, "second_charge_start")
    until = _hand(ready, entry).choices["second"].until
    bank["now"] = None
    await _go(ready, clock, 60)
    assert decision.told("second")
    assert _hand(ready, entry).choices["second"].until == until


# -- H6 -------------------------------------------------------------------------------
async def test_h6_two_presses(ready, clock, decision):
    await _on(ready, clock)
    await _press(ready, "first_charge_start")
    clock.tick(1)
    await _press(ready, "second_charge_start")
    await _go(ready, clock, 10)
    assert decision.told("first").mode == decision.told("second").mode == "charge"
    await _press(ready, "second_sell_start")  # opposite to the first house
    await _go(ready, clock, 10)
    assert decision.told("first") is None
    assert decision.told("second").mode == "sell"
    await _press(ready, "second_charge_start")  # the same house replaces
    await _go(ready, clock, 10)
    assert decision.told("second").mode == "charge"


@pytest.mark.parametrize("order", [("charge", "sell"), ("sell", "charge")])
@pytest.mark.parametrize("roles", [("first", "second"), ("first", "first")])
async def test_h6_at_the_same_moment_charging_wins(
    ready, clock, decision, order, roles
):
    entry = await _on(ready, clock)
    hand = _hand(ready, entry)
    now = dt_util.utcnow()
    for role, kind in zip(roles, order):
        hand._press(role, kind, 70, now, now + timedelta(hours=1))
    assert [c.kind for c in hand.choices.values()] == ["charge"]
    (winner,) = hand.choices
    loser = roles[order.index("sell")]
    if loser != winner:
        assert "chose the opposite" in hand.words(loser)


# -- H7 -------------------------------------------------------------------------------
@pytest.mark.parametrize("hours", [0.5, 12])
async def test_h7_it_ends_at_its_end_time(ready, clock, decision, hours):
    entry = await _on(ready, clock)
    await _set(ready, "hours", hours)
    await _press(ready, "second_charge_start")
    choice = _hand(ready, entry).choices["second"]
    assert choice.until - choice.at == timedelta(hours=hours)
    choice.until = dt_util.utcnow() + timedelta(seconds=15)
    await _go(ready, clock, 30)
    assert decision.told("second") is None
    assert "end time" in _hand(ready, entry).words("second")


async def test_h7_a_typed_sale_lasts_12_hours_at_most(ready, clock, decision):
    entry = await _on(ready, clock)
    await _planner(ready, entry).async_set_manual_override(
        "grid_setpoint", None, None, None, grid_setpoint=-1000
    )
    await _go(ready, clock, 10)
    choice = _hand(ready, entry).choices["first"]
    assert choice.until - choice.at == timedelta(hours=12)


async def test_h7_stop_ends_the_source_and_nothing_else(ready, clock, decision):
    entry = await _on(ready, clock)
    await _press(ready, None, PRESENT_START)
    await _go(ready, clock, 10)
    assert decision.told("first")
    await _press(ready, "stop")
    await _go(ready, clock, 10)
    assert decision.told("first") is None
    assert not _force(ready, entry)
    # A force that is not the source of the choice stays.
    await _press(ready, None, PRESENT_START)
    await _go(ready, clock, 10)
    await _press(ready, "first_charge_start")
    await _press(ready, "stop")
    await _go(ready, clock, 10)
    assert decision.told("first") is None
    assert _force(ready, entry)


# -- H8 -------------------------------------------------------------------------------
@pytest.mark.parametrize("what", ["reload", "edit", "jump", "off and on"])
async def test_h8_no_choice_survives_and_the_force_is_not_followed(
    ready, clock, decision, monkeypatch, what
):
    entry = await _on(ready, clock)
    await _press(ready, None, PRESENT_START)
    await _press(ready, "second_charge_start")
    await _go(ready, clock, 10)
    assert decision.told("first") and decision.told("second")
    before = dict(_force(ready, entry))
    if what == "reload":
        assert await ready.config_entries.async_reload(entry.entry_id)
    elif what == "jump":
        real = shared_targets.time.monotonic
        monkeypatch.setattr(shared_targets.time, "monotonic", lambda: real() + 300)
        clock.tick(300)
    else:
        blocks = [_selling()]
        blocks[0]["battery"]["first_part"] = 0.3
        if what == "off and on":
            blocks = [_selling("off"), _selling()]
        for block in blocks:
            ready.config_entries.async_update_entry(
                entry, options={"shared_targets": block}
            )
            await ready.async_block_till_done(wait_background_tasks=True)
    await ready.async_block_till_done(wait_background_tasks=True)
    await _go(ready, clock, 220)
    assert decision.told("first") is decision.told("second") is None
    assert _hand(ready, entry).not_followed
    record = _force(ready, entry)
    for key in ("set_at", "expires_at", "target_soc"):
        assert record[key] == before[key]
    clock.tick(1)
    await _press(ready, None, PRESENT_START)  # press again
    await _go(ready, clock, 10)
    assert decision.told("first").mode == "charge"
    assert not _hand(ready, entry).not_followed


async def test_h8_a_force_that_is_read_late_is_not_followed(ready, clock, decision):
    entry = await _on(ready, clock)
    await _press(ready, None, PRESENT_START)
    # As when the stored choice is read after the start: older, and not seen before.
    _force(ready, entry)["set_at"] -= timedelta(hours=1)
    await _go(ready, clock, 20)
    assert decision.told("first") is None
