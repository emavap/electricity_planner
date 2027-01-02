"""The rules around the money: missing data, times, cars and private batteries."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.electricity_planner.shared_decision import decide
from custom_components.electricity_planner.shared_types import (
    HandChoice,
    HouseMemory,
    Input,
    Memory,
    PrivateSettings,
    PrivateSnapshot,
)
from tests.test_shared_decision_examples import (
    HOUR,
    NOON,
    KNOWN,
    QUARTER,
    ROOMY,
    both,
    house,
    phases,
    snap,
    wire,
)

NAN = float("nan")
# Both houses have a reason to serve.
DEAR = [(HOUR, (0.35, 0.04, 1000), (0.35, 0.04, 1000))]
FULL = {
    "solar_w": Input("sun", 0, 5),
    "car_w": Input("car", 0, 5),
    "month_peak_w": Input("month peak", 3000, 5),
    "private": (PrivateSnapshot(Input("own level", 50, 5), Input("own power", 0, 5)),),
}
PARTS = {"private": (PrivateSettings("own", 10, 10, 3000, 3000, True),)}


def modes(targets):
    return targets.first.mode, targets.second.mode


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize(
    "field, oldest, mode",
    [
        ("meter_w", 60, "safe"),
        ("inverter_w", 180, "safe"),
        ("solar_w", 300, "hold"),
        ("car_w", 300, "hold"),
        ("month_peak_w", 26 * 3600, "serve"),
        ("level", 300, "hold"),
        ("power_w", 300, "hold"),
    ],
)
def test_every_row_of_the_table(field, oldest, mode, turned):
    settings = both(ROOMY, {**PARTS, "has_car": True}, {**PARTS, "has_car": True})

    def ask(**bad):
        one, two = house(1000, "A", **FULL), house(1000, "B", **FULL)
        if field in ("level", "power_w"):
            state = one.private[0]
            state = replace(state, **{field: replace(getattr(state, field), **bad)})
            one = replace(one, private=(state,))
        else:
            one = replace(one, **{field: replace(getattr(one, field), **bad)})
        pair = (two, one) if turned else (one, two)
        targets, _ = decide(snap(*pair, DEAR, left=0.1), settings, Memory())
        mine = (targets.second, targets.first) if turned else targets.__dict__.values()
        return *tuple(mine)[:2], targets.missing

    here, other, missing = ask(age_s=oldest)
    assert (here.mode, other.mode, missing) == ("serve", "serve", ())
    for bad in ({"age_s": oldest + 1}, {"value": None}, {"value": NAN}, {"age_s": -6}):
        here, other, missing = ask(**bad)
        assert (here.mode, other.mode, len(missing)) == (mode, "serve", 1), bad
        assert here.max_charge_w == 0
        if mode == "safe":
            assert wire(here) == ("safe", 0, 0, 0, 0)
            assert "goes on alone" in other.reason
        elif mode == "hold":
            assert here.grid_target_w == 1000
            assert missing[0] in here.reason


@pytest.mark.parametrize("level", [None, NAN, -1, 101])
def test_without_the_level_both_are_safe(level):
    targets, _ = decide(snap(1000, 1000, DEAR, level, 0.1), both(ROOMY), Memory())
    assert modes(targets) == ("safe", "safe")
    assert targets.missing == ("battery level",)


def test_safe_comes_before_hold_and_a_peak_is_still_taken():
    settings = both(ROOMY)
    silent = [(HOUR, (None, 0.04, 0), (None, 0.04, 0))]
    old = replace(house(1000), meter_w=Input("meter A", 1000, 61))
    targets, _ = decide(snap(old, 4600, silent), settings, Memory())
    assert wire(targets.first) == ("safe", 0, 0, 0, 0)
    assert wire(targets.second) == ("hold", 4000, 0, 600, 0)
    assert targets.missing == ("meter A", "price A", "price B")
    targets, _ = decide(snap(1000, 1000, []), settings, Memory())
    assert modes(targets) == ("hold", "hold")


def test_a_steady_zero_that_is_reported_is_not_old():
    memory = Memory()
    for minute in range(0, 61):
        snapshot = snap(0, 1000, DEAR, left=0.1, tick=1000.0 + 60 * minute)
        snapshot = replace(snapshot, now=NOON + timedelta(seconds=59 * minute))
        targets, memory = decide(snapshot, both(ROOMY), memory)
        assert modes(targets) == ("hold", "serve")


def test_a_price_that_flickers_stays_missing_for_an_hour():
    memory = Memory()
    for n in range(0, 3600 + 200, 10):
        price = 0.35 if n % 60 < 30 or n > 3600 else None
        slots = [(2 * HOUR, (price, 0.04, 1000), (0.35, 0.04, 0))]
        snapshot = snap(1000, 0, slots, left=0.1, tick=float(n))
        targets, memory = decide(snapshot, both(ROOMY), memory)
        if 30 <= n < 3610 + 120 - 10:
            assert targets.first.mode == "hold", n
    assert targets.first.mode == "serve"


def test_nothing_is_bought_for_a_silent_house():
    later = (HOUR, (0.3, 0.04, 0), (0.5, 0.04, 2000))
    slots = [(HOUR, (0.1, 0.04, 0), (0.1, 0.04, 0)), later]
    targets, _ = decide(snap(0, 0, slots, 10.0), both(ROOMY), Memory())
    assert "charge" in modes(targets)
    silent = replace(house(0, "B"), inverter_off=True)
    targets, _ = decide(snap(0, silent, slots, 10.0), both(ROOMY), Memory())
    assert modes(targets) == ("hold", "safe")
    assert targets.missing == ("inverter B",)


def test_a_change_for_money_waits_five_minutes_and_for_a_reason():
    memory, seen = Memory(), []
    # The price changes at 100 s and at 200 s; the left value alone is no reason.
    for n in range(0, 800, 10):
        price = 0.35 if n < 100 else 0.10 if n < 200 else 0.36
        slots = [(HOUR, (price, 0.04, 1000), (0.1, 0.04, 0))]
        level = 100.0  # nothing can be bought
        left = 0.1 if n < 600 else 0.4
        snapshot = snap(1000, 0, slots, level, left, tick=float(n))
        targets, memory = decide(snapshot, both(ROOMY), memory)
        seen.append(targets.first.mode)
    assert seen[:10] == ["serve"] * 10
    assert seen[10:40] == ["hold"] * 30  # changed at 100 s, so not before 400 s
    assert seen[40:60] == ["serve"] * 20


def test_charge_and_sell_have_190_seconds_between():
    sells = {"sell_from_battery": True, "export_limit_w": 1000}
    settings = both(ROOMY, sells, sells)
    slots = [(HOUR, (0.6, 0.5, 0), (0.6, 0.04, 0))]
    past = Memory(second=HouseMemory(mode="charge", last_charge_at=1000.0))
    times, memory = [], past
    for n in range(1010, 1400, 10):
        targets, memory = decide(
            snap(0, 0, slots, left=0.1, tick=float(n)), settings, memory
        )
        if targets.first.mode == "sell":
            times.append(n)
        assert targets.second.mode != "charge"
    # Counted from the last set with "charge", at 1000 s.
    assert times[0] == 1190


@pytest.mark.parametrize("power, sells", [(0, True), (30, True), (1500, False)])
def test_no_sale_while_a_car_charges(power, sells):
    a = {"sell_from_battery": True, "export_limit_w": 1000, "has_car": True}
    slots = [(HOUR, (0.6, 0.5, 500), (0.2, 0.04, 0))]
    one = house(500 + power, car_w=Input("car", power, 5))
    targets, _ = decide(snap(one, 0, slots, left=0.1), both(ROOMY, a), Memory())
    if sells:
        assert targets.first.mode == "sell"
    else:
        assert wire(targets.first) == ("serve", 1500, 0, 500, 0)


@pytest.mark.parametrize(
    "plan, use, allowed, limit",
    [
        (None, 1200, True, 2800),
        (True, 1200, True, 2800),
        (False, 1200, False, 2800),
        (None, 4100, False, 0),
        (None, 1230, True, 2750),
    ],
)
def test_the_second_car(plan, use, allowed, limit):
    b = house(use, "B", car_w=Input("car", 0, 5), car_planned=plan)
    slots = [(HOUR, (0.2, 0.04, 0), (0.2, 0.04, use))]
    settings = both(ROOMY, b={"has_car": True})
    targets, _ = decide(snap(0, b, slots, left=0.2), settings, Memory())
    assert (targets.second.car_allowed, targets.second.car_limit_w) == (allowed, limit)


def test_a_car_is_no_load_peak_for_the_battery():
    a = {"import_limit_w": 2500, "has_car": True}
    one = house(3500, car_w=Input("car", 1700, 5))
    slots = [(HOUR, (0.1, 0.04, 1800), (0.1, 0.04, 0))]
    targets, _ = decide(snap(one, 0, slots, left=0.11), both(ROOMY, a), Memory())
    assert wire(targets.first) == ("hold", 2500, 0, 0, 1000)


@pytest.mark.parametrize(
    "state, charges",
    [
        ({"power_w": Input("p", 20, 5)}, False),  # quiet, but not for 30 s yet
        ({"level": Input("l", 10, 5), "power_w": Input("p", -500, 5)}, True),  # empty
        ({"off": True, "power_w": Input("p", None)}, True),
        ({"power_w": Input("p", 500, 5)}, False),  # it charges itself
    ],
)
def test_buying_behind_a_private_battery(state, charges):
    private = PrivateSettings("own", 10, 10, 3000, 3000, can_rest=False)
    now = PrivateSnapshot(Input("l", 60, 5), Input("p", 0, 5))
    one = house(500, private=(replace(now, **state),))
    slots = [(HOUR, (0.05, 0.04, 500), (0.3, 0.04, 0))]
    settings = both(ROOMY, {"private": (private,)})
    targets, _ = decide(snap(one, 0, slots, left=0.2), settings, Memory())
    assert (targets.first.mode == "charge") is charges
    assert targets.first.private_rest is None


@pytest.mark.parametrize("dear, pays", [(0.245, False), (0.275, True)])
def test_both_at_once_needs_the_margin(dear, pays):
    """Buying at 0.15 here, and using it there: 1 kWh AC costs 0.15 / 0.7987 = 0.1878.

    With wear that is 0.2078, and with the margin 0.2278 for what is bought anyway. The
    stock is worth 0.18 a kWh: buying brings 0.89 x 0.18 - 0.15 = 0.0102 for each kWh,
    so with 1 kW given, both bring 0.02 more only when two are bought.
    """
    settings = both(ROOMY, a={"max_charge_w": 2000 if pays else 1000})
    slots = [(HOUR, (0.15, 0.04, 0), (dear, 0.04, 1000))]
    targets, _ = decide(snap(0, 1000, slots, left=0.18), settings, KNOWN)
    assert modes(targets) == (("charge", "serve") if pays else ("hold", "serve"))


def test_the_month_peak_costs_only_its_new_part_of_the_quarter():
    """After 810 s at 2 kW, 2.4 kW for 90 s makes the quarter 2.04 kW."""
    a = {"import_limit_w": 9000, "breaker_limit_w": 9000, "peak_price": 4.0}
    one = house(2400, month_peak_w=Input("peak", 2000, 5), quarter_import_w=2000.0)
    slots = [(QUARTER, (0.1, 0.04, 2400), (0.1, 0.04, 0))]
    # The sale of 0.4 kW x 90 s from the stock costs less than 0.04 x 4 = EUR 0.16:
    # 0.01 kWh of stock, worth up to EUR 14 a kWh.
    for left, mode in ((13.0, "serve"), (15.0, "hold")):
        snapshot = snap(one, 0, slots, 100.0, left)
        snapshot = replace(
            snapshot,
            now=NOON + timedelta(seconds=810),
        )
        targets, _ = decide(snapshot, both(ROOMY, a), Memory())
        assert targets.first.mode == mode
    # The same in a house that reached 3 kW before costs nothing.
    one = replace(one, month_peak_w=Input("peak", 3000, 5))
    targets, _ = decide(snap(one, 0, slots, 100.0, 1.0), both(ROOMY, a), Memory())
    assert targets.first.mode == "hold"


def test_nothing_is_changed_and_the_same_question_gives_the_same_answer():
    args = snap(1000, 1000, DEAR, left=0.1), both(ROOMY), Memory()
    before = repr(args)
    assert decide(*args) == decide(*args)
    assert repr(args) == before
    hash(decide(*args)[1])


@pytest.mark.parametrize(
    "level, mode", [(9.0, "hold"), (10.0, "hold"), (11.0, "serve")]
)
def test_the_reserve_is_not_spent_for_money(level, mode):
    targets, _ = decide(snap(1000, 0, DEAR, level, 0.1), both(ROOMY), Memory())
    assert targets.first.mode == mode
    assert (targets.first.max_discharge_w > 0) is (mode == "serve")


def test_a_load_peak_uses_the_reserve_but_never_the_last_part():
    """1 kW too much for an hour asks 1 / 0.89745 = 1.114 kWh from the battery."""
    slots = [(HOUR, (0.1, 0.04, 5000), (0.1, 0.04, 0))]
    settings = both(ROOMY)  # lowest 5 %, reserve 10 %, 100 kWh
    for level, given in ((8.0, 1000), (5.0 + 0.5 / 0.89745, 500), (5.0, 0), (3.0, 0)):
        targets, _ = decide(snap(5000, 0, slots, level, 0.11), settings, Memory())
        assert wire(targets.first) == ("hold", 4000, 0, given, 1000 - given)


@pytest.mark.parametrize("given, stored", [(0, 300), (100, 200), (1000, 0)])
def test_what_a_private_battery_gives_is_no_sun(given, stored):
    now = PrivateSnapshot(Input("l", 60, 5), Input("p", -given, 5))
    one = house(-300, private=(now,), solar_w=Input("sun", 500, 5))
    slots = [(HOUR, (0.3, 0.01, 0), (0.3, 0.04, 0))]
    targets, _ = decide(snap(one, 0, slots, left=0.2), both(ROOMY, PARTS), Memory())
    assert targets.first.planned.charge_w == pytest.approx(stored)
    assert targets.first.max_charge_w == (2000 if stored else 0)


@pytest.mark.parametrize(
    "level, memory", [(10.5, KNOWN), (10.5, Memory()), (9.9, KNOWN)]
)
def test_serving_counts_on_what_the_other_house_buys_only_in_a_pair(level, memory):
    """One calculation of the battery for both flows, and never below the reserve."""
    slots = [(HOUR, (0.05, 0.04, 0), (0.5, 0.04, 1000))]
    targets, _ = decide(snap(0, 1000, slots, level, 0.3), both(ROOMY), memory)
    if level > 10 and memory is KNOWN:
        assert modes(targets) == ("charge", "serve")
        assert targets.second.planned.discharge_w == pytest.approx(1000)
    else:
        assert modes(targets) == ("charge", "hold")
        assert targets.second.max_discharge_w == 0


@pytest.mark.parametrize("full, charge", [(1900, 300), (1990, 0), (2000, 0), (2100, 0)])
@pytest.mark.parametrize("kind", ["sun", "bought", "by hand"])
def test_a_charge_is_three_times_the_room_on_the_fullest_phase(kind, full, charge):
    """The breaker of phase 2 is 2,000 W. At 1,900 W it has room for 100 W: 3 x 100."""
    limits, now = phases([-3000, full, 0], [2500, 2500, 2500], [0, 0, 0])
    rows = tuple(replace(p, breaker_limit_w=2000) for p in limits["phases"])
    limits = {"phases": rows, "phase_control": False}
    use = full - 3000
    if kind == "bought":
        now["phases"] = (replace(now["phases"][0], meter_w=Input("m", 0, 5)),) + now[
            "phases"
        ][1:]
        use = full
    wish = HandChoice("charge", 90) if kind == "by hand" else None
    one = house(use, by_hand=wish, **now)
    slots = [(HOUR, (0.05, 0.02, 0), (0.05, 0.04, 0))]
    targets, _ = decide(
        snap(one, 0, slots, left=0.3),
        both(ROOMY, limits, {"max_charge_w": 0}),
        Memory(),
    )
    mode = "charge" if charge and kind != "sun" else "hold"
    assert (targets.first.mode, targets.first.max_charge_w) == (mode, charge)
    assert targets.first.planned.charge_w == charge


def test_sun_that_does_not_fit_the_phase_counts_for_nothing():
    """A can store 300 W of its sun: 0.3 x (0.89 x 0.30 - 0.15) = EUR 0.035.

    B serves 2 kW: 2 x (0.4043 - 0.02 - 0.30 / 0.89745) = EUR 0.100. Both together miss
    the margin of 0.02 x 2 = 0.04 over B alone, so B goes first. With all the sun of A,
    2 kW, storing would seem to bring EUR 0.234.
    """
    limits, now = phases([-4000, 1900, 0], [2000, 2000, 2000], [0, 0, 0])
    limits["phase_control"] = False
    slots = [(HOUR, (0.5, 0.15, 0), (0.4043, 0.04, 2000))]
    targets, _ = decide(
        snap(house(-2100, **now), 2000, slots, left=0.30), both(ROOMY, limits), KNOWN
    )
    assert wire(targets.first) == ("hold", 0, 0, 0, 0)
    assert wire(targets.second) == ("serve", 0, 0, 2000, 0)
