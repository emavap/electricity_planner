"""Both at once: energy in at one house, out at the other (E18, E19, A34, A60)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from custom_components.electricity_planner.shared_decision import decide
from custom_components.electricity_planner.shared_types import (
    HouseMemory,
    Input,
    Memory,
)
from tests.test_shared_decision_examples import (
    BATTERY,
    HOUR,
    KNOWN,
    QUARTER,
    ROOMY,
    both,
    house,
    snap,
    wire,
)

SELLS = {"sell_from_battery": True, "export_limit_w": 800}
REST = ("hold", 0, 0, 0, 0)
CHARGE, SELL = ("charge", 1000, 1000, 0, 0), ("sell", -800, 0, 800, 0)
INTO, OUT = 0.89, 0.965 * 0.93


def ask(buy, sale, level=58.9, memory=KNOWN, turned=False, left=0.10, **more):
    """E18: A buys, B sells, the battery is full."""
    a, b = {"max_charge_w": more.pop("charge", 1000)}, {**SELLS, **more.pop("b", {})}
    battery = more.pop("battery", BATTERY)
    # B could buy at its own price, and A sell: both are too bad.
    rows = (buy, -0.3, more.pop("use_a", 0)), (0.5, sale, more.pop("use_b", 0))
    uses = [row[2] for row in rows]
    pair = [(HOUR, *(rows[::-1] if turned else rows))]
    settings = both(battery, *((b, a) if turned else (a, b)))
    uses = uses[::-1] if turned else uses
    args = snap(*uses, pair, level, left, **more)
    targets, memory = decide(args, settings, memory)
    found = (targets.first, targets.second)
    return (*(found[::-1] if turned else found), memory)


def net(*targets):
    """kWh DC into the battery in this hour."""
    return sum(t.planned.charge_w * INTO - t.planned.discharge_w / OUT for t in targets)


@pytest.mark.parametrize("turned", [False, True])
def test_e18_pays(turned):
    a, b, _ = ask(-0.05, 0.03, turned=turned)
    assert (wire(a), wire(b)) == (CHARGE, SELL)
    assert (a.planned.meter_w, a.planned.charge_w) == (1000, 1000)
    assert (b.planned.meter_w, b.planned.discharge_w) == (-800, 800)
    assert net(a, b) == pytest.approx(-1.41456, abs=1e-4)


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize(
    "buy, sale",
    [(0.05, 0.07), (0.05, 0.05), (0.05, 0.051), (-0.2, -0.2), (-0.2004, -0.1999)],
)
def test_e19_does_not_pay(buy, sale, turned):
    a, b, _ = ask(buy, sale, turned=turned)
    assert (wire(a), wire(b)) == (REST, REST)


@pytest.mark.parametrize("sale, pays", [(-0.1801, False), (-0.18, True)])
def test_the_distance_counts_apart_from_the_score(sale, pays):
    """Without wear, both below zero score well; only the distance of 0.02 decides."""
    a, b, _ = ask(-0.20, sale, battery=replace(BATTERY, wear_cost=-0.2))
    assert (wire(a), wire(b)) == ((CHARGE, SELL) if pays else (REST, REST))


def test_the_score_has_an_exact_border():
    """Each kWh in and out: 0.8 x (sale - 0.02) - buy - 0.00014 >= 0.02 x 0.8."""
    border = 0.05 / 0.8 + 0.02 + 0.02 + 0.00014146 / 0.8
    for sale, pays in ((border - 1e-5, False), (border + 1e-5, True)):
        a, b, _ = ask(0.05, sale)
        assert (wire(a), wire(b)) == ((CHARGE, SELL) if pays else (REST, REST))


@pytest.mark.parametrize("field", ["buy", "sale"])
def test_both_prices_need_two_minutes(field):
    """At the first start, after a gap, and after an impossible price."""
    memory, modes = Memory(), []
    for n in range(0, 1201, 20):
        prices = {"buy": -0.05, "sale": 0.03}
        if 600 <= n < 620:
            prices[field] = None
        if 800 <= n < 820:
            prices[field] = 1.51
        a, b, memory = ask(**prices, memory=memory, tick=1000.0 + n)
        modes.append((a.mode, b.mode) == ("charge", "sell"))
        if not modes[-1]:
            assert (wire(a), wire(b)) == (REST, REST)
    times = [n * 20 for n, both_now in enumerate(modes) if both_now]
    assert times[:25] == list(range(120, 620, 20))[:24] + [times[24]]
    assert times[24] >= 820 + 120  # the gap ended the pair at once
    assert times[-1] == 1200


@pytest.mark.parametrize(
    "price, there", [(-0.60, True), (-0.61, False), (1.50, True), (1.51, False)]
)
def test_a_price_that_is_not_believable_is_missing(price, there):
    slots = [(HOUR, (price, 0.04, 0), (0.2, 0.04, 0))]
    targets, _ = decide(snap(0, 0, slots, left=0.3), both(ROOMY), KNOWN)
    assert targets.missing == (() if there else ("price A",))
    a, b, _ = ask(-0.05, price, left=0.0, level=55)
    assert (b.mode == "sell") is (price == 1.50)


@pytest.mark.parametrize("silent", ["buyer", "seller"])
def test_a_silent_meter_ends_the_pair_and_the_other_one_goes_on_alone(silent):
    """With room and stock, and each choice good by itself."""
    settings = both(ROOMY, {"max_charge_w": 1000}, SELLS)
    slots = [(HOUR, (0.01, -0.3, 0), (0.5, 0.3, 0))]
    args = snap(0, 0, slots, left=0.1)
    targets, memory = decide(args, settings, KNOWN)
    assert (wire(targets.first), wire(targets.second)) == (CHARGE, SELL)
    name = "first" if silent == "buyer" else "second"
    one = replace(getattr(args, name), meter_w=Input("meter", 0, 61))
    late = replace(args, tick_s=1020.0, **{name: one})
    targets, memory = decide(late, settings, memory)
    alone = (targets.second, SELL) if silent == "buyer" else (targets.first, CHARGE)
    assert getattr(targets, name).mode == "safe"
    assert wire(alone[0]) == alone[1]  # part of the tested pair: no interval
    # It comes back, but a pair begins only after the normal rest of 5 minutes.
    times = []
    for n in range(1040, 1400, 20):
        targets, memory = decide(replace(args, tick_s=float(n)), settings, memory)
        if "hold" not in (targets.first.mode, targets.second.mode):
            times.append(n)
    assert times[0] == 1320


def test_a_running_pair_stops_at_once_when_it_no_longer_pays():
    _a, _b, memory = ask(-0.05, 0.03)
    a, b, memory = ask(0.05, 0.03, memory=memory, tick=1020.0)
    assert (wire(a), wire(b)) == (REST, REST)
    times = []
    for n in range(1040, 1400, 20):
        a, b, memory = ask(-0.05, 0.03, memory=memory, tick=float(n))
        times += [n] * (b.mode == "sell")
    assert times[0] == 1320


def test_after_a_pair_the_sale_goes_on_and_a_new_one_waits():
    settings = both(ROOMY, {**SELLS, "max_charge_w": 1000}, SELLS)
    now = [(HOUR, (0.01, 0.0, 0), (0.5, 0.3, 0))]
    targets, memory = decide(snap(0, 0, now, left=0.1), settings, KNOWN)
    assert (targets.first.mode, targets.second.mode) == ("charge", "sell")
    # Now selling is the best in both houses.
    then = [(HOUR, (0.5, 0.3, 0), (0.5, 0.3, 0))]
    times = []
    for n in range(1010, 1400, 10):
        targets, memory = decide(
            snap(0, 0, then, left=0.1, tick=float(n)), settings, memory
        )
        assert targets.second.mode == "sell"
        times += [n] * (targets.first.mode == "sell")
    assert times[0] >= 1190


# -- the level ------------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["sell", "serve", "sun"])
@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize("level", [4, 5, 49.99, 50, 50.001, 58.899, 58.9, 58.901, 70])
def test_the_level_stops_each_side_by_itself(level, turned, kind):
    more = {"use_b": 700} if kind == "serve" else {}
    if kind == "serve":
        more["b"] = {"sell_from_battery": False}
    if kind == "sun":
        more = {"use_a": -1500, "use_b": 900, "b": {"sell_from_battery": False}}
    a, b, _ = ask(-0.05, 0.4, level, turned=turned, left=0.05, **more)
    if level > 58.9:
        assert a.max_charge_w == b.max_charge_w == 0
    if level < 50:
        assert a.max_discharge_w == b.max_discharge_w == 0
    change = net(a, b) / 1000
    assert level + change * 10 <= 58.9 + 1e-6 or not a.max_charge_w
    assert level + change * 10 >= 50 - 1e-6 or not b.max_discharge_w
    if 50 <= level <= 58.9:
        assert a.planned.charge_w > 0 and b.planned.discharge_w > 0
    if level == 58.9 and a.mode == "hold":  # not all the sun fits
        assert a.max_charge_w <= a.planned.charge_w + 1


def test_a_load_peak_never_lets_the_other_house_buy_for_the_same_price():
    """E13 with room: the refill misses the distance, also below the reserve."""
    a = {"import_limit_w": 2000, "breaker_limit_w": 4000, "peak_price": 4.0}
    busy = house(2400, month_peak_w=Input("peak", 2000, 5))
    for level in (30, 50, 58):
        for price, buys in ((0.20, False), (0.181, False), (0.18, True)):
            slots = [(QUARTER, (0.20, 0.04, 2400), (price, 0.04, 0))]
            targets, _ = decide(
                snap(busy, 0, slots, level, 0.25), both(BATTERY, a), KNOWN
            )
            assert targets.first.max_discharge_w == 400
            assert (targets.second.mode == "charge") is buys
    slots = [(QUARTER, (None, 0.04, 2400), (0.01, 0.04, 0))]
    targets, _ = decide(snap(2400, 0, slots, 50, 0.25), both(BATTERY, a), KNOWN)
    assert targets.first.max_discharge_w == 400
    assert targets.second.mode == "hold"  # a pair needs both prices


@pytest.mark.parametrize("limit", ["export", "share", "import"])
def test_every_limit_holds_in_a_pair(limit):
    b = {"export_limit_w": 430} if limit == "export" else {"export_limit_w": 3000}
    a = {"import_limit_w": 730} if limit == "import" else {"max_charge_w": 2000}
    slots = [(HOUR, (-0.1, -0.3, 0), (0.5, 0.3, 0))]
    targets, _ = decide(
        snap(0, 0, slots, 50, 0.1), both(ROOMY, a, {**SELLS, **b}), KNOWN
    )
    grids = targets.first.grid_target_w, targets.second.grid_target_w
    assert (
        grids
        == {
            "export": (2000, -400),
            "share": (2000, -2000),
            "import": (700, -2000),
        }[limit]
    )


def test_a_new_month_peak_counts_in_the_score_of_the_pair():
    """Buying never raises the month peak, so a house at its peak has no part in it."""
    a = {"peak_price": 4.0}
    slots = [(QUARTER, (-0.1, -0.3, 2000), (0.5, 0.3, 0))]
    one = house(2000, month_peak_w=Input("peak", 2500, 5))
    targets, _ = decide(snap(one, 0, slots, 50, 0.1), both(ROOMY, a, SELLS), KNOWN)
    assert (targets.first.grid_target_w, targets.second.mode) == (2500, "sell")


def test_nothing_goes_out_at_the_lowest_level():
    """Also when the reserve is as low, and the other house would fill it up."""
    for lowest, gives in ((50, False), (49, True)):
        battery = replace(BATTERY, lowest_level=lowest)
        _a, b, _ = ask(-0.05, 0.4, 50, battery=battery, left=0.05)
        assert (b.max_discharge_w > 0) is gives


@pytest.mark.parametrize("sold_at, waits", [(811.0, True), (810.0, False)])
def test_a_purchase_beside_use_still_waits_after_a_sale(sold_at, waits):
    """Only "charge" beside "sell" needs no interval."""
    past = HouseMemory("hold", last_sell_at=sold_at)
    slots = [(HOUR, (0.05, 0.04, 0), (0.5, 0.04, 1000))]
    targets, _ = decide(
        snap(0, 1000, slots, left=0.1), both(ROOMY), replace(KNOWN, second=past)
    )
    assert (targets.first.mode == "charge") is not waits


def test_a_load_peak_is_rounded_alike_with_and_without_a_purchase():
    """B buys 0.125 kWh: 0.125 x 0.05 + 0.11125 x 0.05 = 0.0118, the margin is 0.005.

    Of the 1,030 W of A 1,000 W is taken over in both cases. The other 30 W would cost
    EUR 0.12 of month peak, and must not count against the purchase.
    """
    a = {"import_limit_w": 2000, "peak_price": 4.0}
    one = house(3030, month_peak_w=Input("peak", 2000, 5))
    slots = [(QUARTER, (0.07, 0.04, 3030), (-0.05, 0.04, 0))]
    settings = both(ROOMY, a, {"max_charge_w": 500})
    targets, _ = decide(snap(one, 0, slots, 50, 0.05), settings, KNOWN)
    assert wire(targets.first) == ("hold", 2000, 0, 1000, 30)
    assert wire(targets.second) == ("charge", 500, 500, 0, 0)


@pytest.mark.parametrize("memory", [KNOWN, Memory()])
def test_a_load_peak_below_a_step_is_no_flow(memory):
    """1 W is never taken over, so the sun of A is stored: 0.89 x 0.13 > 0.02."""
    sunny = house(-1000, solar_w=Input("sun", 1000, 5))
    slots = [(HOUR, (0.25, 0.02, 0), (0.16, 0.04, 4001))]
    targets, _ = decide(snap(sunny, 4001, slots, 50, 0.13), both(ROOMY), memory)
    assert wire(targets.first) == ("hold", 0, 2000, 0, 0)
    assert wire(targets.second) == ("hold", 4000, 0, 0, 1)
