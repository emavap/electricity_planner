"""The parts of the shared targets together: real decision, real publisher, real pages."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.electricity_planner import (
    shared_decision,
    shared_hand,
    shared_targets,
)
from custom_components.electricity_planner.bank_account import SharedAccount
from custom_components.electricity_planner.shared_page import GridCost, TwoHousesSensor
from custom_components.electricity_planner.shared_sensors import (
    TargetsSensor,
    TrialSensor,
)
from custom_components.electricity_planner.shared_settings import check
from tests.test_connection_lock import _entities, _planner, _start
from tests.test_shared_balance_sensors import _changes
from tests.test_shared_targets import REAL, _block, clock  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

# flake8: noqa: F811
PAGE = "sensor.electricity_planner_two_houses"
NAME = "sensor.electricity_planner_shared_"


async def _settle(hass):
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("kind", ["targets", "trial", "page", "button", "number"])
async def test_nothing_stays_behind_when_it_goes_before_it_is_added(ready, kind):
    """Home Assistant writes the first state just after ``async_added_to_hass``."""
    entry = await _start(ready, {}, "options")
    shared = _planner(ready, entry).meters.shared
    if kind in ("button", "number"):
        made = shared_hand.controls(entry, shared.hand, lambda: None)[kind][0]
        add = shared.adders[kind]
    else:
        kinds = {"targets": TargetsSensor, "trial": TrialSensor}
        made = kinds.get(kind, TwoHousesSensor)(entry)
        add = shared._add
    made.withdraw(for_good=True)
    add([made])
    await _settle(ready)
    assert ready.states.get(made.entity_id) is None
    assert made.entity_id not in _entities(ready, entry)


# -- the readings of both houses ------------------------------------------------------
def _roomy(**bank):
    """So much in the battery that using it now never costs a better use later."""
    block = _block()
    block["battery"] |= {"capacity": 1000, "reserve_level": 10, **bank}
    return block


UNITS = {"bank": "%", "first_price": "EUR/kWh", "second_price": "EUR/kWh"}
CALM = {
    "bank": 65,
    "first_meter": 1000,
    "second_meter": 800,
    "first_inverter": 0,
    "second_inverter": 0,
    "first_price": 0.30,
    "second_price": 0.30,
}


def _tell(hass, values):
    for name, value in values.items():
        if value is None:
            continue  # silent: its last report only gets older
        unit = {"unit_of_measurement": UNITS.get(name, "W")}
        hass.states.async_set(f"sensor.{name}", str(value), unit, force_update=True)


class Lab:
    """Both houses behind their sensors, with every published set."""

    def __init__(self, hass, freezer):
        self.hass, self.freezer, self.sets = hass, freezer, []
        self.values = dict(CALM)

    async def begin(self, block, **more):
        _tell(self.hass, self.values)
        stored = {"shared_targets": block, **more}
        self.entry = await _start(self.hass, stored, "options")
        return self

    @property
    def shared(self):
        return _planner(self.hass, self.entry).meters.shared

    @property
    def now(self):
        """The set that is shown now."""
        return dict(self.hass.states.get(REAL).attributes)

    async def go(self, seconds, step=10, **values):
        self.values.update(values)
        for _ in range(round(seconds / step)):
            self.freezer.tick(step)
            _tell(self.hass, self.values)
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await _settle(self.hass)
            state = self.hass.states.get(REAL)
            if state and state.state not in ("unknown", "unavailable"):
                if not self.sets or self.sets[-1]["number"] != int(state.state):
                    self.sets.append(dict(state.attributes))

    async def change(self, **options):
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, **options}
        )
        await _settle(self.hass)

    async def press(self, key):
        await self.hass.services.async_call(
            "button",
            "press",
            {"entity_id": f"button.electricity_planner_shared_{key}"},
            blocking=True,
        )
        await _settle(self.hass)

    def words(self, key):
        return self.hass.states.get(PAGE).attributes[key]


@pytest.fixture
def lab(ready, clock):
    return Lab(ready, clock)


def _wire(seen, role):
    keys = ("mode", "grid_target_w", "max_charge_w", "max_discharge_w", "short_w")
    return tuple(seen[f"{role}_{key}"] for key in keys)


SAFE = ("safe", 0, 0, 0, 0)


# -- A17, A19 with the real decision --------------------------------------------------
async def test_a17_safe_for_190_s_then_the_real_answer(lab):
    await lab.begin(_block())
    await lab.go(180)
    assert lab.sets
    for seen in lab.sets:
        assert _wire(seen, "first") == _wire(seen, "second") == SAFE
        assert "starting, until " in seen["first_reason"]
    await lab.go(20)
    assert _wire(lab.now, "first") == ("serve", 0, 0, 1700, 0)
    assert _wire(lab.now, "second") == ("serve", 0, 0, 1700, 0)
    assert "starting" not in lab.now["first_reason"]


async def test_a17_other_shares_come_after_every_old_set_has_ended(lab):
    block = _roomy(first_part=0.7)
    block["first"]["max_discharge"] = block["second"]["max_discharge"] = 4000
    await lab.begin(block)
    await lab.go(220, first_meter=3500, second_meter=3500)
    # 4,000 W at the battery, 0.85: 3,400 W for both together.
    assert lab.now["first_max_discharge_w"] == 2350
    assert lab.now["second_max_discharge_w"] == 1000
    last = dt_util.parse_datetime(lab.now["valid_until"])
    other = deepcopy(block)
    other["battery"]["first_part"] = 0.3
    lab.sets.clear()
    await lab.change(shared_targets=other)
    await lab.go(260)
    given = [s for s in lab.sets if s["first_max_discharge_w"]]
    assert given and given[0]["first_max_discharge_w"] == 1000
    assert all(dt_util.parse_datetime(s["valid_from"]) > last for s in given)


@pytest.mark.parametrize("fails", ["decision", "balance", "page"])
async def test_a19_h14_a_fault_gives_no_new_set_or_does_not_matter(
    lab, monkeypatch, fails
):
    def fail(*_args, **_more):
        raise RuntimeError("it fails")

    await lab.begin(_block())
    await lab.go(220)
    before, count = lab.now, len(lab.sets)
    if fails == "decision":
        monkeypatch.setattr(shared_decision, "decide", fail)
        await lab.go(100)
        assert lab.now == before  # not changed, and not made longer
        await lab.go(100)
        assert lab.hass.states.get(REAL).state == "unavailable"
        return
    if fails == "balance":
        monkeypatch.setattr(SharedAccount, "follow", fail)
    else:
        monkeypatch.setattr(TwoHousesSensor, "show", fail)
    await lab.go(100)
    assert len(lab.sets) >= count + 5
    assert _wire(lab.now, "first") == _wire(before, "first")


# -- H14: the balance decides nothing ---------------------------------------------------
STORY = (
    (260, {}),
    (120, {"first_price": 0.01, "second_price": 0.45}),
    (120, {"first_meter": 4800}),
    (120, {"first_meter": 900, "second_price": None, "first_price": 0.33}),
    (120, {"second_price": 0.2, "bank": 51}),
)


async def test_h14_the_same_sets_whatever_the_balance_is(lab, monkeypatch):
    def first_house():
        mine = (REAL, PAGE, NAME)
        return {
            s.entity_id: (s.state, dict(s.attributes))
            for s in lab.hass.states.async_all()
            if s.entity_id.startswith(("sensor.electricity", "binary_sensor."))
            and not s.entity_id.startswith(mine)
        }

    asked = []
    real = shared_decision.decide

    def decide(*asks):
        asked.append(asks)
        return real(*asks)

    monkeypatch.setattr(shared_decision, "decide", decide)
    await lab.begin(_block())
    found, inputs = [], []
    begin = lab.freezer.time_to_freeze
    for balance in (0.0, 1000.0, -1000.0, None):
        lab.freezer.move_to(begin)
        _tell(lab.hass, CALM)
        await lab.change(shared_targets=_block("off"))
        # The clock of this test went back; that is not what it is about.
        lab.hass.data[shared_targets._NUMBER] = 0
        lab.hass.data[shared_targets._ENDS] = {}
        await lab.change(shared_targets=_block())
        account = lab.shared.balance.account
        if balance is None:
            monkeypatch.setattr(SharedAccount, "follow", lambda *_: 1 / 0)
        else:
            account.balance = balance
        lab.sets, lab.values = [], dict(CALM)
        asked.clear()
        for seconds, values in STORY:
            await lab.go(seconds, **values)
        shown = lab.hass.states.get(f"{NAME}balance").state
        assert (shown == "unavailable") is (balance is None)
        if balance:
            assert abs(float(shown)) > 900
        answers = [[_wire(s, r) for r in ("first", "second")] for s in lab.sets]
        found.append((answers, first_house()))
        inputs.append([replace(a[0], tick_s=0) for a in asked])
    assert all(asks == inputs[0] for asks in inputs)
    assert len({str(answers) for answers, _first in found}) == 1
    assert (
        len({wire[0] for a in found[0][0] for wire in a}) >= 3
    )  # it was no calm story
    assert all(first == found[0][1] for _answers, first in found)


# -- H13: fed by the real publisher, read from the real recorder --------------------------
async def test_h13_balance_over_midnight_and_a_gap_through_the_publisher(lab):
    hass = lab.hass
    await hass.config.async_set_time_zone("Europe/Brussels")
    midnight = datetime(2027, 1, 5, 23, tzinfo=timezone.utc)
    start = midnight - timedelta(minutes=30)
    lab.freezer.move_to(start)
    lab.values |= {"first_price": 0.2, "second_price": 0.2}
    await lab.begin(_block())
    buys = {"first_meter": 2300, "first_inverter": 2000}
    rests = {"first_meter": 300, "first_inverter": 0}
    uses = {"second_meter": -500, "second_inverter": -1000}
    await lab.go(900, **buys)
    await lab.go(900, **rests, **uses)
    names = ("first_paid_in", "second_taken_out", "balance", "first_gap")

    def values():
        return {n: float(hass.states.get(NAME + n).state) for n in names}

    one = values()
    await lab.go(600)
    await lab.go(600, first_meter=None)  # silent for 10 minutes
    await lab.go(20, first_meter=300)
    both = values()
    assert one["first_paid_in"] == pytest.approx(0.5 * 0.2, abs=0.002)
    assert one["balance"] > 0.002 and both["balance"] > one["balance"]
    assert both["first_gap"] == pytest.approx(550 / 3600, abs=0.01)
    changes = await _changes(hass, midnight - timedelta(hours=1), "day", names)
    step = 0.002  # one update around midnight
    for name in names:
        expected = [one[name], both[name] - one[name]]
        assert changes[name] == pytest.approx(expected, abs=step), name


# -- the believable prices of each house (A39) ------------------------------------------
@pytest.mark.parametrize("role", ["first", "second"])
@pytest.mark.parametrize(
    ("price", "low", "high", "good"),
    [
        (1.5, None, None, True),
        (1.5001, None, None, False),
        (-0.6, None, None, True),
        (-0.6001, None, None, False),
        (1.8, None, 1.8, True),
        (-0.8, -0.8, None, True),
        (0.3001, None, 0.3, False),
        (0.0999, 0.1, None, False),
    ],
)
async def test_a39_each_house_has_its_own_believable_prices(
    lab, role, price, low, high, good
):
    block = _block()
    limits = {"lowest_price": low, "highest_price": high}
    block[role] |= {k: v for k, v in limits.items() if v is not None}
    await lab.begin(block)
    other = "second" if role == "first" else "first"
    await lab.go(220, first_price=price, second_price=price)
    missing = lab.now["missing"]
    assert (f"price {role.title()}" not in missing) is good
    normal = -0.6 <= price <= 1.5
    assert (f"price {other.title()}" not in missing) is normal
    if not good:
        assert lab.now[f"{role}_mode"] == "hold"
        assert "without a price" in lab.words(role)


def test_a39_a_price_range_must_be_a_range():
    block = _block()
    block["second"] |= {"lowest_price": 0.5, "highest_price": 0.5}
    assert [(p, why) for p, _words, why in check(block)[1]] == [
        (("second", "highest_price"), "prices_order")
    ]


# -- A35, A37: prices through the publisher ---------------------------------------------
async def test_a37_every_gap_of_a_price_starts_the_two_minutes_again(lab):
    await lab.begin(_roomy())
    await lab.go(220)
    assert lab.now["second_mode"] == "serve"
    for _ in range(4):
        # Away for 30 s, back for 100 s: never long enough.
        for price, seconds in (("unavailable", 30), (0.3, 100)):
            lab.sets.clear()
            await lab.go(seconds, second_price=price)
            for seen in lab.sets[1:]:
                assert _wire(seen, "second") == ("hold", 800, 0, 0, 0)
                assert seen["missing"] == ["price Second"]
                assert seen["first_mode"] == "serve"
    await lab.go(40)
    assert lab.now["second_mode"] == "serve" and lab.now["missing"] == []


@pytest.mark.parametrize("role", ["first", "second"])
@pytest.mark.parametrize("what", ["meter", "inverter"])
async def test_a37_a_silent_house_is_safe_and_the_other_says_so(lab, role, what):
    other = "second" if role == "first" else "first"
    await lab.begin(_roomy())
    await lab.go(220)
    await lab.go(200, **{f"{role}_{what}": None})
    assert _wire(lab.now, role) == SAFE
    assert lab.now[f"{other}_mode"] == "serve"
    name = role.title()
    assert (
        f"{name} is silent, so this house goes on alone" in lab.now[f"{other}_reason"]
    )
    assert lab.now["missing"] == [f"sensor.{role}_{what}"]


async def test_a37_a_silent_level_makes_both_safe_after_five_minutes(lab):
    await lab.begin(_roomy())
    await lab.go(220)
    await lab.go(290, bank=None)
    assert lab.now["first_mode"] == lab.now["second_mode"] == "serve"
    await lab.go(30)
    assert _wire(lab.now, "first") == _wire(lab.now, "second") == SAFE
    assert lab.now["missing"] == ["sensor.bank"]


def _with_exchange_prices(hass, entry, prices):
    """Put exchange prices (EUR/kWh, per quarter from now) in the planner of this entry."""
    planner = _planner(hass, entry)
    first = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    rows = [
        {
            "start": (first + timedelta(minutes=15 * n)).isoformat(),
            "end": (first + timedelta(minutes=15 * (n + 1))).isoformat(),
            "price": price * 1000,
        }
        for n, price in enumerate(prices)
        if price is not None
    ]
    planner.data = {**(planner.data or {}), "nordpool_prices_today": {"BE": rows}}
    planner.data["nordpool_prices_tomorrow"] = None


async def test_a35_a_hole_in_the_price_list_does_not_hide_what_comes_after(
    lab, monkeypatch
):
    block = _block()
    for role in ("first", "second"):
        del block[role]["price_entity"]
        block[role]["contracts"] = [
            {"name": "hourly", "type": "dynamic", "multiplier": 1.0, "surcharge": 0.0}
        ]
    asked = []
    real = shared_decision.decide
    monkeypatch.setattr(
        shared_decision, "decide", lambda *a: (asked.append(a), real(*a))[1]
    )
    await lab.begin(block)
    prices = [0.10] * 8 + [None] * 2 + [0.90] * 14
    _with_exchange_prices(lab.hass, lab.entry, prices)
    await lab.go(10)
    slots = asked[-1][0].slots
    bought = [slot.second.buy for slot in slots]
    assert None not in bought[:8] and bought[8:10] == [None, None]
    assert None not in bought[10:24] and bought[10] > bought[0] + 0.5
    assert all(a.end == b.start for a, b in zip(slots, slots[1:]))
    # A changed list counts at the next set, and the same list changes nothing.
    _with_exchange_prices(lab.hass, lab.entry, [0.20] * 24)
    await lab.go(10)
    again = [slot.second.buy for slot in asked[-1][0].slots]
    assert again[0] != bought[0] and None not in again[:24]
    await lab.go(10)
    assert [slot.second.buy for slot in asked[-1][0].slots] == again


# -- by hand with the real decision -------------------------------------------------------
async def test_the_same_choice_again_after_its_end_really_starts_again(lab):
    """The decision keeps a choice that reached its level; one set without it must come."""
    await lab.begin(_roomy(highest_level=90))
    await lab.go(220)
    await lab.press("second_charge_start")
    await lab.go(20)
    assert _wire(lab.now, "second") == ("charge", 2800, 2000, 0, 0)
    assert lab.now["second_reason"] == "By hand: charging up to 90 %."
    await lab.go(20, bank=90)
    assert lab.now["second_mode"] != "charge"
    # Between two sets: the level fell and the same button is pressed.
    lab.values["bank"] = 89
    _tell(lab.hass, lab.values)
    await lab.press("second_charge_start")
    await lab.go(30)
    assert lab.now["second_mode"] == "charge"


async def test_after_stop_the_same_choice_waits_for_one_set_without_it(
    lab, monkeypatch
):
    told = []
    real = shared_decision.decide

    def decide(snapshot, *more):
        told.append(snapshot.second.by_hand)
        return real(snapshot, *more)

    monkeypatch.setattr(shared_decision, "decide", decide)
    await lab.begin(_roomy())
    await lab.go(220)
    await lab.press("second_charge_start")
    await lab.go(20)
    choice = told[-1]
    assert choice is not None
    # Both before the next set is calculated.
    await lab.shared.hand.async_stop()
    assert lab.shared.hand.press("second", "charge") is None
    told.clear()
    await lab.go(30)
    assert told == [None, choice, choice]
    assert lab.now["second_mode"] == "charge"


async def test_the_same_press_while_it_runs_does_not_interrupt(lab):
    await lab.begin(_roomy())
    await lab.go(220)
    await lab.press("first_charge_start")
    await lab.go(20)
    until = lab.shared.hand.choices["first"].until
    lab.sets.clear()
    for _ in range(4):
        # Also between two looks, when a changed set is published at once.
        await lab.go(5, step=5)
        await lab.press("first_charge_start")
        await lab.go(5, step=5)
    assert {seen["first_mode"] for seen in lab.sets} == {"charge"}
    assert lab.shared.hand.choices["first"].until > until


async def test_h6_190_s_between_opposite_choices_in_two_houses(lab):
    block = _roomy()
    for role in ("first", "second"):
        block[role] |= {"sell_from_battery": True, "export_limit": 2000}
    await lab.begin(block)
    await lab.go(220)
    await lab.press("first_charge_start")
    await lab.go(40)
    await lab.press("second_sell_start")
    lab.sets.clear()
    await lab.go(260)
    modes = [(s["first_mode"], s["second_mode"]) for s in lab.sets]
    assert all(mode[0] != "charge" for mode in modes[1:])
    assert ("serve", "sell") in modes or ("hold", "sell") in modes
    charged = [s for s in lab.sets if s["first_mode"] == "charge"]
    sold = next(s for s in lab.sets if s["second_mode"] == "sell")
    last = charged[-1] if charged else None
    began = dt_util.parse_datetime(sold["valid_from"])
    pressed = dt_util.parse_datetime(lab.sets[0]["valid_from"])
    if last is not None:
        pressed = dt_util.parse_datetime(last["valid_from"])
    assert began - pressed >= timedelta(seconds=180)


async def test_h4_a_level_of_four_minutes_still_ends_a_choice(lab):
    """The level counts for five minutes (D6), here as in the decision."""
    await lab.begin(_roomy())
    await lab.go(220)
    await lab.press("second_charge_start")
    await lab.go(20)
    _tell(lab.hass, {"bank": 90})
    await lab.go(10, bank=None)
    assert "second" not in lab.shared.hand.choices
    lab.hass.states.async_set("sensor.bank", "65", {"unit_of_measurement": "%"})
    await lab.press("second_charge_start")
    await lab.go(240)
    assert lab.now["second_mode"] == "charge"


# -- A28: three phases ---------------------------------------------------------------------
async def test_a28_the_house_is_the_sum_of_its_phases(lab):
    """Phase 1 has the inverter; phase 2 uses more than its aim and nothing helps it."""
    block = _roomy()
    phase = {"import_limit": 4000, "breaker_limit": 4000, "allowed_peak": 4445}
    block["first"] |= {"phase_control": True, "import_limit": 9000}
    block["first"] |= {"breaker_limit": 9025, "allowed_peak": 12000}
    block["first"]["phases"] = [
        {
            "meter_entity": f"sensor.phase_{n}",
            **phase,
            "max_charge": 2000 if n == 1 else 0,
            "max_discharge": 1025 if n == 1 else 0,
            **({"inverter_entity": "sensor.phase_inverter"} if n == 1 else {}),
        }
        for n in (1, 2, 3)
    ]
    lab.values |= {"phase_1": 1500, "phase_2": 6000, "phase_3": 300}
    lab.values |= {"phase_inverter": 0, "first_meter": 7800}
    await lab.begin(block)
    await lab.go(220)
    seen = lab.now
    for key in ("grid_target_w", "max_charge_w", "max_discharge_w"):
        parts = [seen[f"first_phase_{n}_{key}"] for n in (1, 2, 3)]
        assert seen[f"first_{key}"] == sum(parts), key
        assert all(part % 50 == 0 for part in parts)
    assert seen["first_phase_1_max_discharge_w"] == 1000  # 1,025 W, rounded down
    assert seen["first_phase_2_grid_target_w"] == 4000  # its aim, not its use
    assert seen["first_phase_2_max_discharge_w"] == 0
    assert seen["first_short_w"] == 2000
    assert not [key for key in seen if key.startswith("second_phase")]


# -- A40: the car of the second house --------------------------------------------------------
async def test_a40_the_car_of_the_second_house(lab):
    block = _roomy()
    block["second"]["car_entity"] = "sensor.car"
    lab.values |= {"second_meter": 2800, "car": 2000}
    await lab.begin(block)
    await lab.go(220)
    # Aim 4,000 W, 800 W for the house: the battery serves that and not the car.
    assert (lab.now["second_car_allowed"], lab.now["second_car_limit_w"]) == (
        True,
        3200,
    )
    assert _wire(lab.now, "second") == ("serve", 2000, 0, 800, 0)
    assert not [key for key in lab.now if key.startswith("first_car")]
    await lab.go(100, second_meter=None)
    assert _wire(lab.now, "second") == SAFE
    assert (lab.now["second_car_allowed"], lab.now["second_car_limit_w"]) == (False, 0)
    await lab.go(30, second_meter=6200)
    # The house itself is above the aim: nothing is left for the car.
    assert (lab.now["second_car_allowed"], lab.now["second_car_limit_w"]) == (False, 0)


# -- A42: a private battery must be measured at rest first -----------------------------------
async def test_a42_no_purchase_before_the_private_battery_rests(lab):
    block = _roomy()
    block["second"]["private"] = [
        {
            "name": "small",
            "capacity": 2,
            "max_charge": 500,
            "max_discharge": 500,
            "level_entity": "sensor.small_level",
            "power_entity": "sensor.small_power",
            "can_rest": True,
        }
    ]
    UNITS["small_level"] = "%"
    lab.values |= {"small_level": 60, "small_power": -400}
    await lab.begin(block)
    await lab.go(220)
    await lab.press("second_charge_start")
    await lab.go(20)
    assert lab.now["second_private_rest"] is True
    assert lab.now["second_max_charge_w"] == 0
    assert "the private battery is not at rest" in lab.now["second_reason"]
    await lab.go(20, small_power=0)
    assert lab.now["second_max_charge_w"] == 0  # asked for is not measured
    await lab.go(30)
    assert lab.now["second_mode"] == "charge" and lab.now["second_max_charge_w"] == 2000


# -- limits from a sensor and the real decision -----------------------------------------------
async def test_a_battery_limit_from_a_sensor_reaches_the_targets(lab):
    block = _roomy(discharge_limit_entity="sensor.may_give")
    lab.values["may_give"] = 4000
    await lab.begin(block)
    await lab.go(220)
    assert lab.now["first_max_discharge_w"] == lab.now["second_max_discharge_w"] == 1700
    await lab.go(10, may_give=1000)
    seen = lab.now
    both = (seen["first_max_discharge_w"] + seen["second_max_discharge_w"]) / 0.85
    assert both <= 1000
    await lab.go(200, may_give=None)
    assert "sensor.may_give" in lab.now["missing"]
    assert lab.now["first_max_discharge_w"] == lab.now["second_max_discharge_w"] == 0


# -- cost of today on the page (R6) -------------------------------------------------------------
def _at(hour, minute=0, second=0, day=4):
    return datetime(2027, 1, day, hour, minute, second, tzinfo=timezone.utc)


def _count(steps, start):
    """Give a counter (seconds, W, buy, sell) after each other, each 10 s."""
    cost, now = GridCost(), start
    for seconds, *values in steps:
        for _ in range(seconds // 10):
            cost.follow(now, *values)
            now += timedelta(seconds=10)
    cost.follow(now, None, None, None)
    return cost


def test_cost_signs_missing_prices_and_a_gap():
    cost = _count(
        [
            (3600, 1000, 0.30, 0.05),  # 0.30
            (3600, -2000, 0.30, 0.05),  # -0.10
            (3600, 1000, -0.10, None),  # -0.10
            (1800, 1000, None, 0.05),  # 0.5 kWh without a price
            (1800, -1000, 0.30, None),  # 0.5 kWh more
            (1800, None, 0.30, 0.05),  # no meter
        ],
        _at(9),
    )
    assert cost.eur == pytest.approx(0.10)
    assert cost.unpriced_kwh == pytest.approx(1.0)
    assert cost.gap_h == pytest.approx(0.5)
    words = cost.words()
    for part in ("EUR 0.10", "1.00 kWh without a price", "0.5 h without measurement"):
        assert part in words
    assert "counted since " in words


async def test_cost_over_midnight_begins_at_zero(hass):
    await hass.config.async_set_time_zone("Europe/Brussels")
    cost = _count([(3600, 1000, 0.30, None)], _at(22, 29, 55))
    # Local midnight is 23:00 UTC: 29 minutes and 55 seconds belong to the new day.
    assert cost.eur == pytest.approx(0.30 * 1795 / 3600)
    assert cost.words() == "Cost today: EUR 0.15"  # the whole day, so no "since"


def test_cost_a_long_step_or_a_clock_set_back_counts_nothing():
    cost = GridCost()
    cost.follow(_at(9), 1000, 0.3, None)
    assert cost.words() == "Cost today: not counted"
    cost.follow(_at(10), 1000, 0.3, None)
    assert cost.eur == 0 and cost.gap_h == 1 and "not counted" in cost.words()
    cost.follow(_at(9, 30), 1000, 0.3, None)
    cost.follow(_at(9, 30, 10), 0, 0.3, None)
    assert cost.eur == pytest.approx(0.3 / 360)
    cost = _count([(60, 0, 0.3, None)], _at(9))
    assert "EUR 0.00" in cost.words()  # known, and zero


@pytest.mark.parametrize("mode", ["off", "trial", "on"])
async def test_the_page_shows_the_cost_of_both_houses(lab, mode):
    await lab.begin(_block(mode))
    await lab.go(1800, first_price=0.4)
    assert "Cost today: EUR 0.20; counted since" in lab.words("first")
    assert "Cost today: EUR 0.12; counted since" in lab.words("second")
    await lab.go(360, first_price="unavailable", second_meter=None)
    assert "0.10 kWh without a price" in lab.words("first")
    assert "0.1 h without measurement" in lab.words("second")


async def test_the_cost_says_not_counted_without_a_price(lab):
    block = _block("off")
    del block["second"]["price_entity"]
    await lab.begin(block)
    await lab.go(600)
    assert "Cost today: not counted; 0.13 kWh without a price" in lab.words("second")
    assert "Cost today: EUR " in lab.words("first")
