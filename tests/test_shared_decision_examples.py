"""The worked examples for two houses on one battery, with the numbers made by hand."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.electricity_planner.shared_decision import Kept, decide
from custom_components.electricity_planner.shared_types import (
    BatterySettings,
    HouseMemory,
    HouseSettings,
    HouseSlot,
    HouseSnapshot,
    Input,
    Memory,
    PhaseSettings,
    PhaseSnapshot,
    PrivateSettings,
    PrivateSnapshot,
    Settings,
    Slot,
    Snapshot,
)

NOON = datetime(2027, 1, 4, 12, tzinfo=timezone.utc)
HOUR, QUARTER = timedelta(hours=1), timedelta(minutes=15)
# What 1 kWh bought leaves for the other house (AC).
BACK = 0.7987305
BATTERY = BatterySettings(
    capacity_kwh=10,
    lowest_level=5,
    reserve_level=50,
    highest_level=58.9,  # room for exactly 1 kWh AC above the reserve
    charge_limit_w=4000,
    discharge_limit_w=5000,
)
ROOMY = replace(BATTERY, capacity_kwh=100, reserve_level=10, highest_level=100)


# All prices are there for long, so a pair may begin.
KNOWN = Memory(plan=Kept(since=((0.0, 0.0), (0.0, 0.0))))


def own(name="A", **changes):
    return HouseSettings(
        **{
            "name": name,
            "import_limit_w": 4000,
            "breaker_limit_w": 5000,
            "allowed_month_peak_w": 6000,
            "max_charge_w": 2000,
            "max_discharge_w": 2000,
            **changes,
        }
    )


def both(battery=BATTERY, a=None, b=None):
    return Settings(own("A", **(a or {})), own("B", **(b or {})), battery)


def house(use, name="A", **more):
    return HouseSnapshot(
        Input(f"meter {name}", use, 5), Input(f"inverter {name}", 0.0, 30), **more
    )


def snap(a, b, slots, level=50.0, left=0.0, now=NOON, tick=1000.0):
    """``slots``: per slot (buy, sell, load W) of A and of B."""
    rows, start = [], now
    for length, one, two in slots:
        rows.append(Slot(start, start + length, HouseSlot(*one), HouseSlot(*two)))
        start += length
    a = house(a) if isinstance(a, (int, float)) else a
    b = house(b, "B") if isinstance(b, (int, float)) else b
    return Snapshot(
        now, tick, Input("battery level", level, 20), tuple(rows), left, a, b
    )


def wire(target):
    return (
        target.mode,
        target.grid_target_w,
        target.max_charge_w,
        target.max_discharge_w,
        target.short_w,
    )


def check(targets, a, b, flow_a=None, flow_b=None):
    assert wire(targets.first) == a, targets.first
    assert wire(targets.second) == b, targets.second
    for target, flow in ((targets.first, flow_a), (targets.second, flow_b)):
        assert target.reason
        if flow is not None:
            planned = target.planned
            found = (planned.meter_w, planned.charge_w, planned.discharge_w)
            assert found == pytest.approx(flow, abs=5)


def test_e01_a_fills_b_uses():
    later = (HOUR, (0.25, 0.04, 600), (0.35, 0.04, BACK * 1000))
    now = (HOUR, (0.10, 0.04, 600), (0.25, 0.04, 400))
    targets, memory = decide(snap(600, 400, [now, later]), both(), Memory())
    check(
        targets,
        ("charge", 1600, 1000, 0, 0),
        ("hold", 400, 0, 0, 0),
        (1600, 1000, 0),
        (400, 0, 0),
    )
    assert memory.first.last_charge_at == 1000.0
    targets, _ = decide(snap(600, BACK * 1000, [later], 58.9), both(), Memory())
    check(
        targets,
        ("hold", 600, 0, 0, 0),
        ("serve", 0, 0, 2000, 0),
        (600, 0, 0),
        (0, 0, 798.73),
    )


def test_e02_b_fills_a_uses():
    later = (HOUR, (0.36, 0.04, BACK * 1000), (0.25, 0.04, 600))
    now = (HOUR, (0.25, 0.04, 400), (0.12, 0.04, 600))
    targets, _ = decide(snap(400, 600, [now, later]), both(), Memory())
    check(targets, ("hold", 400, 0, 0, 0), ("charge", 1600, 1000, 0, 0))
    targets, _ = decide(snap(BACK * 1000, 600, [later], 58.9), both(), Memory())
    check(targets, ("serve", 0, 0, 2000, 0), ("hold", 600, 0, 0, 0))


@pytest.mark.parametrize("level, limit", [(50.0, 2000), (58.9, 0)])
def test_e03_sun_of_a_for_b(level, limit):
    later = (HOUR, (0.25, 0.05, 500), (0.28, 0.04, BACK * 1000))
    now = (HOUR, (0.25, 0.05, 500), (0.25, 0.04, 0))
    sunny = house(-1000, solar_w=Input("sun", 1500, 5))
    targets, _ = decide(snap(sunny, 0, [now, later], level), both(), Memory())
    flow = (0, 1000, 0) if limit else (-1000, 0, 0)
    check(targets, ("hold", 0, limit, 0, 0), ("hold", 0, 0, 0, 0), flow, (0, 0, 0))


@pytest.mark.parametrize("price, charges", [(0.15, True), (0.30, False)])
def test_e04_e05_both_at_once(price, charges):
    # E05 in its variant "A D=0"; the example itself is the next test.
    a = {"max_charge_w": 1000, "max_discharge_w": 2000 if charges else 0}
    settings = both(ROOMY, a=a)
    now = (HOUR, (price, 0.04, 500), (0.33, 0.04, 1000))
    targets, _ = decide(snap(500, 1000, [now], left=0.2), settings, KNOWN)
    a = ("charge", 1500, 1000, 0, 0) if charges else ("hold", 500, 0, 0, 0)
    flow = (1500, 1000, 0) if charges else (500, 0, 0)
    check(targets, a, ("serve", 0, 0, 2000, 0), flow, (0, 0, 1000))


def test_e05_serves_both_houses():
    """0.5 x (0.30 - 0.02 - 0.20 / 0.89745) = EUR 0.02857 for A's own use."""
    now = (HOUR, (0.30, 0.04, 500), (0.33, 0.04, 1000))
    targets, _ = decide(snap(500, 1000, [now], left=0.2), both(ROOMY), KNOWN)
    wires = ("serve", 0, 0, 2000, 0), ("serve", 0, 0, 2000, 0)
    check(targets, *wires, (0, 0, 500), (0, 0, 1000))


@pytest.mark.parametrize("gives", [True, False])
def test_e05_no_purchase_beside_a_peak(gives):
    b = {"import_limit_w": 2000, "peak_price": 4.0}
    a = {"max_charge_w": 1000, "max_discharge_w": 2000 if gives else 0}
    settings = both(ROOMY, a=a, b=b)
    now = (QUARTER, (0.30, 0.04, 500), (0.20, 0.04, 2400))
    busy = house(2400, "B", month_peak_w=Input("peak", 2000, 60))
    targets, _ = decide(snap(500, busy, [now], left=0.2), settings, KNOWN)
    check(
        targets,
        ("serve", 0, 0, 2000, 0) if gives else ("hold", 500, 0, 0, 0),
        ("hold", 2000, 0, 400, 0),
        (0, 0, 500) if gives else (500, 0, 0),
        (2000, 0, 400),
    )


@pytest.mark.parametrize("load, mode", [(0, "hold"), (1000, "serve")])
def test_e06_b_is_silent(load, mode):
    silent = HouseSnapshot(Input("meter B", 400, 61), Input("inverter B", 0, 5))
    now = (HOUR, (0.35, 0.04, load), (0.35, 0.04, 400))
    settings = both(ROOMY, b={"has_car": True})
    silent = replace(silent, car_w=Input("car B", 0, 5))
    targets, _ = decide(snap(load, silent, [now], left=0.1), settings, Memory())
    a = (mode, 0, 0, 2000 if load else 0, 0)
    check(targets, a, ("safe", 0, 0, 0, 0), (0, 0, load))
    assert targets.missing == ("meter B",)
    assert (targets.second.car_allowed, targets.second.car_limit_w) == (False, 0)
    assert "B is silent" in targets.first.reason


def test_e07_price_returns():
    memory, settings = Memory(), both(ROOMY)
    for second in range(0, 781, 20):
        price = 0.30 if second < 300 else None if second < 600 else 0.18
        slots = [(QUARTER, (0.25, 0.04, 0), (price, 0.04, 1000))]
        snapshot = snap(0, 1000, slots, left=0.05, tick=1000.0 + second)
        snapshot = replace(snapshot, now=NOON + timedelta(seconds=second))
        targets, memory = decide(snapshot, settings, memory)
        if 300 <= second < 720:
            check(targets, ("hold", 0, 0, 0, 0), ("hold", 1000, 0, 0, 0), None)
            assert targets.missing == ("price B",)
        else:
            check(targets, ("hold", 0, 0, 0, 0), ("serve", 0, 0, 2000, 0))
            assert targets.missing == ()


def test_e08_battery_low():
    battery = replace(ROOMY, lowest_level=10)
    now = (HOUR, (0.40, 0.04, 1200), (0.35, 0.04, 800))
    targets, _ = decide(snap(1200, 800, [now], 10.0), both(battery), Memory())
    check(targets, ("hold", 1200, 0, 0, 0), ("hold", 800, 0, 0, 0))
    targets, _ = decide(snap(1200, 800, [now], None), both(battery), Memory())
    check(targets, ("safe", 0, 0, 0, 0), ("safe", 0, 0, 0, 0), (1200, 0, 0))
    assert targets.missing == ("battery level",)


@pytest.mark.parametrize("price, serves", [(0.10, False), (0.35, True)])
def test_e09_a_car_at_a(price, serves):
    settings = both(ROOMY, a={"import_limit_w": 2500, "has_car": True})
    a = house(2500, car_w=Input("car", 1700, 5))
    now = (HOUR, (price, 0.04, 800), (0.10, 0.04, 500))
    targets, _ = decide(snap(a, 500, [now], left=0.11), settings, Memory())
    first = ("serve", 1700, 0, 800, 0) if serves else ("hold", 2500, 0, 0, 0)
    flow = (1700, 0, 800) if serves else (2500, 0, 0)
    check(targets, first, ("hold", 500, 0, 0, 0), flow, (500, 0, 0))
    assert targets.first.car_allowed is targets.first.car_limit_w is None


def test_e10_cars_in_both():
    settings = both(
        replace(ROOMY, lowest_level=10),
        a={"import_limit_w": 2500, "has_car": True},
        b={"has_car": True},
    )
    a = house(2500, car_w=Input("car A", 1700, 5))
    now = (QUARTER, (0.25, 0.04, 800), (0.25, 0.04, 1200))
    for power in (2800, 3000):  # after and before the car follows its limit
        b = house(1200 + power, "B", car_w=Input("car B", power, 5))
        targets, _ = decide(snap(a, b, [now], 10.0), settings, Memory())
        check(targets, ("hold", 2500, 0, 0, 0), ("hold", 4000, 0, 0, 0))
        assert (targets.second.car_allowed, targets.second.car_limit_w) == (True, 2800)
        assert targets.first.car_allowed is None


def phases(uses, aims, caps):
    made = tuple(
        PhaseSettings(aim, 4000 if aim > 2000 else 2000, 9000, cap, cap)
        for aim, cap in zip(aims, caps)
    )
    now = tuple(PhaseSnapshot(Input("m", u, 5), Input("i", 0.0, 5)) for u in uses)
    return {"phases": made, "phase_control": True}, {"phases": now}


def test_e11_three_phases():
    limits, now = phases([1200, 300, 500], [1000, 800, 800], [500, 300, 500])
    slot = (HOUR, (0.35, 0.04, 2000), (0.25, 0.04, 0))
    args = snap(house(2000, **now), 0, [slot], left=0.1)
    targets, _ = decide(args, both(ROOMY, a=limits), Memory())
    check(
        targets,
        ("serve", 700, 0, 1300, 0),
        ("hold", 0, 0, 0, 0),
        (700, 0, 1300),
        (0, 0, 0),
    )
    rows = [
        (p.grid_target_w, p.max_charge_w, p.max_discharge_w)
        for p in targets.first.phases
    ]
    assert rows == [(700, 0, 500), (0, 0, 300), (0, 0, 500)]
    total_only = replace(both(ROOMY, a=limits).first, phase_control=False)
    settings = replace(both(ROOMY), first=total_only)
    assert decide(args, settings, Memory())[0].first.phases == ()


def test_e11_a_phase_without_inverter():
    limits, now = phases([6000, 0, 0], [4000, 4000, 4000], [0, 0, 0])
    slot = (HOUR, (0.35, 0.04, 6000), (0.25, 0.04, 0))
    args = snap(house(6000, **now), 0, [slot], left=0.1)
    targets, _ = decide(args, both(ROOMY, a=limits), Memory())
    check(
        targets,
        ("hold", 4000, 0, 0, 2000),
        ("hold", 0, 0, 0, 0),
        (6000, 0, 0),
        (0,) * 3,
    )
    grid = [p.grid_target_w for p in targets.first.phases]
    assert grid == [4000, 0, 0]


def test_e12_private_battery():
    private = PrivateSettings("own", 10, 10, 3000, 3000, can_rest=True)
    settings = both(a={"private": (private,)})

    def at(price, use, gives, level=50.0, memory=Memory(), tick=1000.0):
        state = PrivateSnapshot(Input("own level", 60, 5), Input("own", -gives, 5))
        slots = [
            (HOUR, (price, 0.04, 900), (0.34, 0.04, 0)),
            (HOUR, (0.25, 0.04, 0), (0.35, 0.04, BACK * 1000)),
        ]
        a = house(use, private=(state,))
        return decide(snap(a, 0, slots, level, tick=tick), settings, memory)

    targets, memory = at(0.10, 200, 700)
    check(targets, ("hold", 200, 0, 0, 0), ("hold", 0, 0, 0, 0), (200, 0, 0))
    assert targets.first.private_rest is True  # asked for, not yet proven
    for tick, mode in ((1010.0, "hold"), (1039.0, "hold"), (1040.0, "charge")):
        targets, memory = at(0.10, 900, 0, memory=memory, tick=tick)
        assert targets.first.mode == mode
        assert targets.first.private_rest is True
    check(targets, ("charge", 1900, 1000, 0, 0), ("hold", 0, 0, 0, 0))

    slots = [(HOUR, (0.35, 0.04, 900), (0.25, 0.04, 0))]
    state = PrivateSnapshot(Input("own level", 60, 5), Input("own", -700, 5))
    a = house(200, private=(state,))
    targets, _ = decide(snap(a, 0, slots, 55.0, 0.1), settings, Memory())
    check(targets, ("serve", 0, 0, 200, 0), ("hold", 0, 0, 0, 0), (0, 0, 200))
    assert targets.first.private_rest is False


@pytest.mark.parametrize("cap, given", [(2000, 400), (100, 100)])
def test_e13_peaks(cap, given):
    a = {"import_limit_w": 2000, "breaker_limit_w": 4000, "peak_price": 4.0}
    a["max_discharge_w"] = cap
    b = {"import_limit_w": 3500, "peak_price": 4.0, "max_charge_w": 0}
    now = (QUARTER, (0.20, 0.04, 2400), (0.20, 0.04, 2400))
    args = snap(
        house(2400, month_peak_w=Input("peak A", 2000, 60)),
        house(2400, "B", month_peak_w=Input("peak B", 3000, 60)),
        [now],
        left=0.25,
    )
    targets, _ = decide(args, both(ROOMY, a, b), KNOWN)
    check(
        targets,
        ("hold", 2000, 0, given, 400 - given),
        ("hold", 2400, 0, 0, 0),
        (2400 - given, 0, given),
        (2400, 0, 0),
    )


def test_e14_negative_price():
    now = (HOUR, (-0.10, -0.04, 400), (0.05, 0.04, 600))
    later = (HOUR, (0.15, 0.04, 400), (0.20, 0.04, BACK * 1000))
    targets, _ = decide(snap(400, 600, [now, later]), both(), Memory())
    check(targets, ("charge", 1400, 1000, 0, 0), ("hold", 600, 0, 0, 0))
    targets, _ = decide(snap(400, BACK * 1000, [later], 58.9), both(), Memory())
    check(
        targets,
        ("hold", 400, 0, 0, 0),
        ("serve", 0, 0, 2000, 0),
        (400, 0, 0),
        (0, 0, 798.73),
    )


@pytest.mark.parametrize(
    "on, price, sells", [(False, 0.24, False), (True, 0.24, True), (True, -0.04, False)]
)
def test_e15_selling(on, price, sells):
    a = {"sell_from_battery": on, "export_limit_w": 1000}
    now = (HOUR, (0.30, price, 500), (0.25, 0.04, 0))
    targets, _ = decide(snap(500, 0, [now], left=0.1), both(ROOMY, a), Memory())
    first = ("sell", -1000, 0, 1500, 0) if sells else ("serve", 0, 0, 2000, 0)
    flow = (-1000, 0, 1500) if sells else (0, 0, 500)
    check(targets, first, ("hold", 0, 0, 0, 0), flow, (0, 0, 0))


def test_e15_own_sun_beside_a_purchase():
    now = (HOUR, (0.30, 0.30, 0), (-0.10, 0.04, 0))
    sunny = house(-1000, solar_w=Input("sun", 1000, 5))
    targets, _ = decide(snap(sunny, 0, [now], left=0.1), both(), KNOWN)
    check(
        targets,
        ("hold", 0, 0, 0, 0),
        ("charge", 1000, 1000, 0, 0),
        (-1000, 0, 0),
        (1000, 1000, 0),
    )


def test_e16_a_house_without_inverter_changes_nothing():
    """With only a meter nobody asks for a decision; if asked, nothing is done there."""
    b = {"max_charge_w": 0, "max_discharge_w": 0}
    now = (QUARTER, (0.25, 0.04, 700), (0.24, 0.04, 1250))
    targets, _ = decide(snap(700, 1250, [now], left=0.26), both(ROOMY, b=b), Memory())
    check(targets, ("hold", 700, 0, 0, 0), ("hold", 1250, 0, 0, 0), None, (1250, 0, 0))


def test_an_old_memory_keeps_its_choice_for_five_minutes():
    now = (HOUR, (0.35, 0.04, 500), (0.25, 0.04, 0))
    for since, mode in ((299, "hold"), (300, "serve")):
        past = HouseMemory(mode="hold", changed_for_money_at=1000.0 - since)
        targets, _ = decide(
            snap(500, 0, [now], left=0.1), both(ROOMY), Memory(first=past)
        )
        assert targets.first.mode == mode
