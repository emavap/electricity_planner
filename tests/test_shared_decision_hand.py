"""A choice by hand in the decision (HX1 to HX3, H2 to H6)."""

from __future__ import annotations

import random
from dataclasses import replace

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
    KNOWN,
    ROOMY,
    both,
    house,
    phases,
    snap,
    wire,
)
from tests.test_shared_decision_random import check_house, random_case

SELLS = {"sell_from_battery": True, "export_limit_w": 1000}
WIDE = replace(ROOMY, reserve_level=25)
REST = ("hold", 0, 0, 0, 0)


def charge(level=80, highest=None):
    return HandChoice("charge", level, highest)


def sell(level=40, highest=None):
    return HandChoice("sell", level, highest)


def ask(
    one,
    two=None,
    *,
    use=(600, 0),
    prices=((0.40, 0.04), (0.20, 0.04)),
    level=50.0,
    memory=KNOWN,
    tick=1000.0,
    own=({}, {}),
    more=({}, {}),
    turned=False,
    left=0.19,
):
    """Return (the house of ``one``, the other one, the memory)."""
    houses = [
        house(u, name, by_hand=wish, **extra)
        for u, name, wish, extra in zip(use, "AB", (one, two), more)
    ]
    rows = [(*price, max(0, u)) for price, u in zip(prices, use)]
    own = list(own)
    if turned:
        houses, rows, own = houses[::-1], rows[::-1], own[::-1]
    args = snap(*houses, [(HOUR, *rows)], level, left, tick=tick)
    targets, memory = decide(args, both(WIDE, *own), memory)
    found = (targets.first, targets.second)
    return (*(found[::-1] if turned else found), memory)


# -- HX1 and H2 -----------------------------------------------------------------------
@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize("price", [0.40, None])
@pytest.mark.parametrize(
    "aim, highest, expected",
    [
        (4000, None, ("charge", 2600, 2000, 0, 0)),
        (2000, None, ("charge", 2000, 1400, 0, 0)),
        (4000, 1000, ("charge", 1000, 400, 0, 0)),
    ],
)
def test_hx1_charge(aim, highest, expected, price, turned):
    a, b, memory = ask(
        charge(80, highest),
        prices=((price, 0.04), (0.20, 0.04)),
        own=({"import_limit_w": aim, "peak_price": 4.0}, {}),
        more=({"month_peak_w": Input("peak", 700, 5)}, {}),  # it may get higher
        turned=turned,
    )
    assert wire(a) == expected
    assert a.reason == "By hand: charging up to 80 %."
    assert wire(b) == REST


@pytest.mark.parametrize("wish, end, back", [(charge(80), 80, 79), (sell(40), 40, 41)])
def test_it_ends_at_its_level_and_does_not_begin_again(wish, end, back):
    def at(level, memory, choice=wish, tick=1000.0):
        return ask(choice, level=level, memory=memory, own=(SELLS, {}), tick=tick)

    a, _, memory = at(back, KNOWN)
    assert a.mode == wish.mode
    for n, level in enumerate((end, back, back)):
        a, _, memory = at(level, memory, tick=1020.0 + 20 * n)
        assert a.mode == "serve"  # the next set is chosen for money: 0.40 is dear
        assert "By hand" not in a.reason
    # A silent level in between changes nothing, a new choice does.
    _, _, memory = at(None, memory, tick=1100.0)
    a, _, memory = at(back, memory, tick=1120.0)
    assert a.mode == "serve"
    _, _, memory = at(back, memory, None, tick=1140.0)
    a, _, memory = at(back, memory, tick=1400.0)
    assert a.mode == wish.mode


@pytest.mark.parametrize("level, mode", [(99.9, "charge"), (100, "serve")])
def test_never_above_the_highest_level(level, mode):
    assert ask(charge(150), level=level)[0].mode == mode


# -- HX2 and H3 -----------------------------------------------------------------------
@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize("prices", [(0.30, 0.01), (None, None)])
@pytest.mark.parametrize(
    "highest, limits, expected",
    [
        (None, {}, ("sell", -1000, 0, 1500, 0)),
        (700, {}, ("sell", -700, 0, 1200, 0)),
        (5000, {}, ("sell", -1000, 0, 1500, 0)),
        (None, {"max_discharge_w": 1200}, ("sell", -700, 0, 1200, 0)),
    ],
)
def test_hx2_sell(highest, limits, expected, prices, turned):
    a, b, _ = ask(
        sell(40, highest),
        use=(500, 0),
        prices=(prices, (0.20, 0.04)),
        own=({**SELLS, **limits}, {}),
        turned=turned,
    )
    assert wire(a) == expected
    assert a.reason == "By hand: selling down to 40 %."
    assert wire(b) == REST


@pytest.mark.parametrize("level, sells", [(25.1, True), (25, False), (20, False)])
def test_hx2_stops_at_the_reserve(level, sells):
    a, _, _ = ask(sell(10), level=level, own=(SELLS, {}))
    assert (a.mode == "sell") is sells


def test_no_sale_by_hand_with_selling_off():
    a, _, _ = ask(sell(40))
    assert a.mode == "serve"
    assert a.reason == (
        "By hand, paused: selling from the battery is off for this house."
    )


# -- H4: what goes first --------------------------------------------------------------
PRIVATE = {"private": (PrivateSettings("own", 10, 10, 3000, 3000, True),)}


def private(power=0, level=60, age=5):
    state = PrivateSnapshot(Input("own level", level, 5), Input("own", power, age))
    return {"private": (state,)}


@pytest.mark.parametrize("wish", [charge(), sell()])
@pytest.mark.parametrize(
    "use, more, mode, why",
    [
        (600, {"meter_w": Input("meter", 600, 61)}, "safe", "meter"),
        (600, {"inverter_w": Input("inverter", 0, 181)}, "safe", "inverter"),
        (600, {"solar_w": Input("sun", 0, 301)}, "hold", "sun"),
        (600, {"car_w": Input("car", 0, 301)}, "hold", "car"),
        (600, private(age=301), "hold", "own"),
        (4600, {}, "hold", "import aim"),
        (600, {"car_w": Input("car", 500, 5)}, "hold", "a car is charging"),
        (None, {}, "safe", "battery level"),
    ],
)
def test_what_goes_first(use, more, mode, why, wish):
    own = (
        {**SELLS, "has_car": "car_w" in more, **(PRIVATE if "private" in more else {})},
        {},
    )
    memory, level = KNOWN, 50.0
    start = {"car_w": Input("car", 0, 5)} if "car_w" in more else {}
    if "private" in more:
        start = private(level=5)
    a, _, memory = ask(wish, own=own, more=(start, {}))
    assert a.mode == wish.mode
    if use is None:
        use, level = 600, None
    if "meter_w" in more or "inverter_w" in more:
        one = replace(house(use, by_hand=wish), **more)
        args = snap(one, 0, [(HOUR, (0.40, 0.04, 600), (0.2, 0.04, 0))], 50.0, 0.19)
        targets, memory = decide(replace(args, tick_s=1020.0), both(WIDE, *own), memory)
        a = targets.first
    else:
        a, _, memory = ask(
            wish, use=(use, 0), level=level, more=(more, {}), own=own, tick=1020.0
        )
    assert a.mode == mode
    assert a.reason.startswith("By hand, paused: ") and why in a.reason
    assert a.max_charge_w == 0
    assert a.max_discharge_w == (600 if use == 4600 else 0)
    # It goes on in the next set.
    a, _, _ = ask(wish, own=own, more=(start, {}), memory=memory, tick=1040.0)
    assert a.mode == wish.mode


def test_charging_waits_for_the_private_battery_and_selling_does_not():
    memory, own = KNOWN, ({**SELLS, **PRIVATE}, {})
    for n in range(0, 41, 10):
        a, _, memory = ask(
            charge(), own=own, more=(private(), {}), memory=memory, tick=1000.0 + n
        )
        assert a.private_rest is True
        assert a.mode == ("charge" if n >= 30 else "hold")
        assert n >= 30 or "private battery is not at rest" in a.reason
    a, _, _ = ask(sell(), own=own, more=(private(), {}))
    assert (a.mode, a.private_rest) == ("sell", False)


def test_a_pause_keeps_the_limits_of_the_house():
    a, _, _ = ask(charge(80, 500), use=(3000, 0))
    assert wire(a) == ("hold", 3000, 0, 0, 0)
    assert "limits" in a.reason


def test_three_phases():
    limits, now = phases([1200, 300, 500], [1500, 800, 800], [500, 300, 500])
    a, _, _ = ask(charge(), use=(2000, 0), own=(limits, {}), more=(now, {}))
    assert [p.max_charge_w for p in a.phases] == [300, 300, 300]
    assert wire(a) == ("charge", 2900, 900, 0, 0)


# -- HX3 and H5: the other house ------------------------------------------------------
EDGE = 0.20 / (0.89 * 0.965 * 0.93) + 0.04


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize(
    "mine, other, serves",
    [
        (0.20, 0.33, True),
        (0.20, 0.25, False),
        (0.20, EDGE + 1e-6, True),
        (0.20, EDGE - 1e-6, False),
        (None, 0.33, False),
    ],
)
def test_hx3_the_other_house(mine, other, serves, turned):
    a, b, _ = ask(
        charge(),
        use=(600, 500),
        prices=((mine, 0.04), (other, 0.04)),
        left=0.05,
        turned=turned,
    )
    assert wire(a) == ("charge", 2600, 2000, 0, 0)
    assert wire(b) == (("serve", 0, 0, 2000, 0) if serves else ("hold", 500, 0, 0, 0))


def test_hx3_its_own_choice_must_say_so():
    _, b, _ = ask(
        charge(), use=(600, 500), prices=((0.2, 0.04), (0.33, 0.04)), left=0.5
    )
    assert b.mode != "serve"


@pytest.mark.parametrize("mine, other", [(0.20, 0.25), (None, 0.25), (0.20, None)])
def test_hx3_a_load_peak_is_always_covered(mine, other):
    a, b, _ = ask(
        charge(), use=(600, 4500), prices=((mine, 0.04), (other, 0.04)), left=0.05
    )
    assert a.mode == "charge"
    assert wire(b) == ("hold", 4000, 0, 500, 0)


@pytest.mark.parametrize("since, serves", [(881.0, False), (880.0, True)])
def test_hx3_both_prices_two_minutes(since, serves):
    plan = replace(KNOWN.plan, since=((0.0, 0.0), (since, 0.0)))
    _, b, _ = ask(
        charge(),
        use=(600, 500),
        prices=((0.2, 0.04), (0.33, 0.04)),
        left=0.05,
        memory=Memory(plan=plan),
    )
    assert (b.mode == "serve") is serves


@pytest.mark.parametrize("sale, buys", [(0.40, True), (0.16, False)])
def test_the_other_house_buys_beside_a_sale_by_hand(sale, buys):
    """0.10 / 0.7987305 + 0.04 = 0.1652."""
    a, b, _ = ask(
        sell(),
        use=(0, 0),
        prices=((0.5, sale), (0.10, 0.04)),
        own=(SELLS, {}),
        left=0.3,
    )
    assert a.mode == "sell"
    assert (b.mode == "charge") is buys


# -- H6: order ------------------------------------------------------------------------
def test_it_starts_without_the_rest_between_changes_for_money():
    past = HouseMemory("hold", changed_for_money_at=999.0)
    plan = replace(KNOWN.plan, modes=("hold", "hold"))
    a, _, memory = ask(charge(), memory=Memory(past, past, plan))
    assert a.mode == "charge"
    a, _, _ = ask(None, memory=memory, tick=1010.0)
    assert a.mode == "serve"  # and money does not wait after it


def test_after_it_ends_money_chooses_afresh():
    """0.175 is too much to begin buying, but not enough to stop a purchase for money."""
    prices = ((0.175, 0.04), (0.20, 0.04))
    _, _, memory = ask(charge(), prices=prices)
    a, _, _ = ask(None, prices=prices, memory=memory, tick=1010.0)
    assert a.mode == "hold"


def test_a_sale_may_begin_beside_a_purchase_by_hand():
    own, quiet = (SELLS, SELLS), ((0.10, 0.0), (0.20, 0.0))
    a, b, memory = ask(charge(), own=own, prices=quiet, use=(0, 0))
    assert (a.mode, b.mode) == ("charge", "hold")
    dear = ((0.10, 0.0), (0.50, 0.40))
    a, b, _ = ask(
        charge(), own=own, prices=dear, use=(0, 0), memory=memory, tick=1010.0
    )
    assert (a.mode, b.mode) == ("charge", "sell")


@pytest.mark.parametrize("who", [0, 1])
@pytest.mark.parametrize("first, then", [(charge(), sell(30)), (sell(30), charge())])
def test_190_seconds_between_the_directions(first, then, who):
    """In one house, and from one house to the other."""
    own = (SELLS, SELLS)
    quiet = ((0.2, 0.0), (0.2, 0.0))
    a, _, memory = ask(first, own=own, prices=quiet, use=(0, 0))
    assert a.mode == first.mode
    times = []
    for n in range(1010, 1260, 10):
        wishes = (then, None) if who == 0 else (None, then)
        pair = ask(
            *wishes, own=own, prices=quiet, use=(0, 0), memory=memory, tick=float(n)
        )
        memory = pair[2]
        found = pair[who]
        if found.mode == then.mode:
            times.append(n)
        else:
            assert {pair[0].mode, pair[1].mode} == {"hold"}
            assert "less than 190 s ago" in found.reason
    assert times == list(range(1190, 1260, 10))


def test_the_other_house_stops_its_own_opposite_choice_first():
    """It sells for money; the price is too low beside a purchase by hand."""
    own = (SELLS, SELLS)
    prices = ((0.30, 0.0), (0.30, 0.25))
    memory, wish, seen = KNOWN, None, []
    for n in range(0, 300, 10):
        a, b, memory = ask(
            wish, own=own, prices=prices, use=(0, 0), memory=memory, tick=1000.0 + n
        )
        seen.append((a.mode, b.mode))
        wish = charge()
    assert seen[0] == ("hold", "sell")
    assert seen[1:19] == [("hold", "hold")] * 18
    assert seen[19:] == [("charge", "hold")] * 11


def test_no_interval_when_the_other_house_passes_the_test():
    own, memory, wish = (SELLS, SELLS), KNOWN, None
    for n, expected in enumerate(("hold", "charge", "charge")):
        a, b, memory = ask(
            wish,
            own=own,
            prices=((0.10, 0.0), (0.50, 0.40)),
            use=(0, 0),
            memory=memory,
            tick=1000.0 + 10 * n,
            left=0.11,
        )
        assert (a.mode, b.mode) == (expected, "sell")
        wish = charge()


@pytest.mark.parametrize("turned", [False, True])
def test_two_opposite_choices_charging_wins(turned):
    a, b, _ = ask(sell(), charge(), own=(SELLS, SELLS), use=(0, 0), turned=turned)
    assert (a.mode, b.mode) == ("hold", "charge")


@pytest.mark.parametrize("wish", [charge(), sell()])
def test_two_of_the_same_kind_go_on_together(wish):
    a, b, _ = ask(wish, wish, own=(SELLS, SELLS))
    assert a.mode == b.mode == wish.mode


def test_a_choice_by_hand_goes_on_when_the_other_house_is_silent():
    silent = {"inverter_off": True}
    a, b, _ = ask(charge(), more=({}, silent))
    assert (a.mode, b.mode) == ("charge", "safe")


@pytest.mark.parametrize("bad", [float("nan"), None])
def test_a_choice_without_a_level_is_not_followed(bad):
    assert ask(charge(bad))[0].mode == "serve"
    a, _, _ = ask(charge(80, float("nan")))
    assert a.mode == "hold"


def test_every_limit_holds_by_hand():
    """Random houses, with a choice by hand in one or in both of them."""
    followed = set()
    for seed in range(6000):
        dice = random.Random(seed)
        snapshot, settings = random_case(seed)
        wishes = [
            (
                HandChoice(
                    dice.choice(["charge", "sell"]),
                    dice.uniform(0, 100),
                    dice.choice([None, 700.0, 1500.0]),
                )
                if dice.random() < 0.7
                else None
            )
            for _ in range(2)
        ]
        args = replace(
            snapshot,
            first=replace(snapshot.first, by_hand=wishes[0]),
            second=replace(snapshot.second, by_hand=wishes[1]),
        )
        targets, memory = decide(args, settings, KNOWN)
        assert decide(args, settings, KNOWN) == (targets, memory)
        hash(memory)
        both_now = (targets.first, targets.second)
        sides = (snapshot.first, snapshot.second)
        own = (settings.first, settings.second)
        part = settings.battery.first_part
        try:
            for k, share in enumerate((part, 1 - part)):
                if both_now[k].reason.startswith("By hand: "):
                    followed.add(wishes[k].mode)
                    assert both_now[k].mode == wishes[k].mode
                    highest = wishes[k].highest_w
                    if highest and not own[k].phase_control:
                        assert abs(both_now[k].grid_target_w) <= highest
                check_house(
                    both_now[k],
                    both_now[1 - k],
                    sides[k],
                    own[k],
                    settings.battery,
                    share,
                )
        except AssertionError as err:
            raise AssertionError(f"seed {seed}: {err}\n{wishes}\n{targets}") from err
    assert followed == {"charge", "sell"}
