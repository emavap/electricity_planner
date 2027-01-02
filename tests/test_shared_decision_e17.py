"""E17: buy in one house now, and sell it later from the other one."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.electricity_planner.shared_decision import decide
from custom_components.electricity_planner.shared_types import HouseMemory, Memory
from tests.test_shared_decision_examples import (
    BATTERY,
    HOUR,
    NOON,
    QUARTER,
    ROOMY,
    both,
    snap,
    wire,
)

SELLS = {"sell_from_battery": True, "export_limit_w": 3000}
INTO, OUT = 0.89, 0.965 * 0.93


def ask(now, later, turned, settings, level=50.0, memory=Memory(), **more):
    """``now`` and ``later``: (buy, sell, load) of the buyer and of the seller."""
    slots = [(HOUR, *now), (HOUR, *later)]
    if turned:
        slots = [(length, two, one) for length, one, two in slots]
    return decide(snap(0, 0, slots, level, **more), settings, memory)


def other_way(targets, turned):
    """Return the buyer and the seller."""
    pair = (targets.first, targets.second)
    return pair[::-1] if turned else pair


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize(
    "buy, sale, on, result",
    [
        (0.05, 0.20, True, 0.0937715),
        (0.05, 0.07, True, -0.0100635),
        (0.05, 0.0816, True, -0.0008),
        (0.05, 0.0836, True, 0.0008),
        (-0.05, 0.03, True, 0.0579873),
        (0.05, 0.20, False, None),
    ],
)
def test_e17_from_twelve_to_three(buy, sale, on, result, turned):
    """The printed fixture, every 20 s without a break; the battery follows the wires."""
    seller = {"sell_from_battery": on, "export_limit_w": 800}
    settings = both(
        replace(BATTERY, highest_level=58.92),
        seller if turned else {},
        {} if turned else seller,
    )
    rows = [
        ((buy, 0, 0), (0.25, 0, 0)),
        ((0.25, 0, 0), (0.25, 0, 0)),
        ((0.25, 0, 0), (0.25, sale, 0)),
    ]
    slots = [(HOUR, *(row[::-1] if turned else row)) for row in rows]
    all_slots = snap(0, 0, slots).slots
    level, memory, money, sold, wires = 50.0, Memory(), 0.0, 0.0, {}
    for n in range(0, 3 * 3600, 20):
        now = NOON + timedelta(seconds=n)
        snapshot = replace(
            snap(0, 0, [], level, now=now, tick=float(n)),
            slots=tuple(slot for slot in all_slots if slot.end > now),
        )
        targets, memory = decide(snapshot, settings, memory)
        buyer, other = other_way(targets, turned)
        wires.setdefault((n // 3600, wire(buyer), wire(other)), n)
        into = buyer.max_charge_w * 20 / 3.6e6
        out = min(other.max_discharge_w * 20 / 3.6e6, (level - 50) / 10 * OUT)
        level += (into * INTO - out / OUT) * 10
        money += out * (sale - 0.02) - into * buy
        sold += out
    rest = ("hold", 0, 0, 0, 0)
    if result is None or result < 0:
        assert list(wires) == [(hour, rest, rest) for hour in range(3)]
        return
    first = {n: found for found, n in wires.items() if n % 3600 == 0}
    assert list(first.values()) == [
        (0, ("charge", 1000, 1000, 0, 0), rest),
        (1, rest, rest),
        (2, rest, ("sell", -800, 0, 800, 0)),
    ]
    # Only in the last minutes the rest of 1.59 Wh that 1,000 W leaves is bought too,
    # and the sale ends when less than a step is left.
    others = {found: n for found, n in wires.items() if n % 3600}
    assert all(n % 3600 > 3400 for n in others.values())
    assert sold == pytest.approx(0.7987305, abs=0.002)
    assert money == pytest.approx(result, abs=2e-4)


def test_a_sale_right_after_the_purchase_waits_190_s():
    """Without the two minutes of both prices it is no pair, so the interval counts."""
    settings = both(ROOMY, {}, SELLS)
    slots = [(HOUR, (0.30, -0.1, 0), (0.30, 0.20, 0))]
    memory, times = Memory(first=HouseMemory("charge", last_charge_at=1000.0)), []
    for n in range(1010, 1300, 10):
        targets, memory = decide(
            snap(0, 0, slots, left=0.1, tick=float(n)), settings, memory
        )
        assert targets.first.mode == "hold"
        if targets.second.mode == "sell":
            times.append(n)
    assert times[0] == 1190


@pytest.mark.parametrize("sale, buys", [(0.0825, False), (0.0827, True)])
def test_the_border(sale, buys):
    settings = both(BATTERY, {}, SELLS)
    now = ((0.05, -0.1, 0), (0.30, -0.1, 0))
    later = ((0.30, -0.1, 0), (0.30, sale, 0))
    targets, _ = ask(now, later, False, settings)
    assert (targets.first.mode == "charge") is buys


@pytest.mark.parametrize(
    "use, export, bought", [(500, 300, 800), (0, 300, 300), (900, 3000, 1500)]
)
def test_no_kwh_is_planned_twice(use, export, bought):
    """Used or sold: the other house asks ``use`` and may sell ``export`` beside it."""
    # Its share is 1.5 kW, so a large use leaves less to sell.
    seller = {**SELLS, "export_limit_w": export, "max_discharge_w": 1500}
    settings = both(ROOMY, {}, seller)
    now = ((0.05, -0.1, 0), (0.30, -0.1, 0))
    later = ((0.30, -0.1, 0), (0.30, 0.20, use))
    targets, _ = ask(now, later, False, settings, level=10.0)
    assert targets.first.planned.charge_w == pytest.approx(bought / INTO / OUT, abs=50)


def test_prices_that_stay_give_both_at_once():
    """Buying at 0.05 and selling at 0.20 all day: together after two minutes."""
    settings, memory = both(BATTERY, {}, SELLS), Memory()
    level, bought, sold, together = 50.0, 0.0, 0.0, []
    for n in range(0, 6 * 3600, 20):
        q = n // 900
        slots = tuple(
            (QUARTER, (0.05, -0.1, 0), (0.30, 0.20, 0)) for _ in range(q, q + 48)
        )
        snapshot = snap(0, 0, slots, level, now=NOON + q * QUARTER, tick=float(n))
        snapshot = replace(snapshot, now=NOON + timedelta(seconds=n))
        targets, memory = decide(snapshot, settings, memory)
        assert targets.first.mode != "sell" and targets.second.mode != "charge"
        if (targets.first.mode, targets.second.mode) == ("charge", "sell"):
            together.append(n)
        for target in (targets.first, targets.second):
            into = target.planned.charge_w * 20 / 3.6e6
            out = target.planned.discharge_w * 20 / 3.6e6
            bought, sold = bought + into, sold + out
            level += (into * INTO - out / OUT) * 10  # 10 kWh: 1 kWh is 10 %
        assert 49.9 <= level <= 59.0
    assert together[0] >= 120
    assert len(together) > 900
    assert sold > 7.5


@pytest.mark.parametrize("sale, buy, buys", [(0.20, 0.06, False), (0.20, 0.04, True)])
def test_a_later_pair_leaves_nothing_to_store(sale, buy, buys):
    """Later A buys at 0.05 what B sells in the same hour: only a lower price now pays."""
    settings = both(ROOMY, {}, {**SELLS, "export_limit_w": 1000})
    now = ((buy, -0.1, 0), (0.30, -0.1, 0))
    later = ((0.05, -0.1, 0), (0.30, sale, 0))
    targets, _ = ask(now, later, False, settings, level=10.0)
    assert (targets.first.mode == "charge") is buys
