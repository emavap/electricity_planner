"""The shared decision against a simple calculation of its own, with random houses.

The calculation tries every power in steps and adds up the bill. It uses nothing of the
decision except the answer.
"""

from __future__ import annotations

import math
import random
from dataclasses import replace
from datetime import timedelta
from itertools import product

import pytest

from custom_components.electricity_planner.shared_decision import (
    Ahead,
    better,
    decide,
    losses_of,
    stock_worth,
)
from custom_components.electricity_planner.shared_types import (
    HandChoice,
    HouseMemory,
    HouseSlot,
    Input,
    Memory,
    PhaseSettings,
    PhaseSnapshot,
    PrivateSettings,
    PrivateSnapshot,
    Slot,
    Snapshot,
)
from tests.test_shared_decision_examples import (
    BATTERY,
    HOUR,
    KNOWN,
    NOON,
    QUARTER,
    ROOMY,
    both,
    house,
    own,
    snap,
)

INTO, OUT, WEAR, MARGIN = 0.89, 0.965 * 0.93, 0.02, 0.02


# -- one slot: every power in steps of 100 W ------------------------------------------
def bill(use, x, buy, sell):
    """Return the cost of an hour; ``x``: kW into the battery, below zero out of it."""
    meter = use + x
    cost = meter * buy if meter > 0 else meter * sell
    return cost + (-x * WEAR if x < 0 else 0.0)


def into_stock(x):
    return x * INTO if x > 0 else x / OUT


def score(case, x1, x2):
    worth = case["left"] * (into_stock(x1) + into_stock(x2))
    return worth - sum(
        bill(use, x, buy, sell)
        for x, (use, buy, sell, _on) in zip((x1, x2), case["houses"])
    )


def may(case, k, x):
    use, _buy, _sell, on = case["houses"][k]
    if x > 0:
        return use + x <= 4.0 or x <= -use
    return use + x >= (-1.0 if on else min(0.0, use))


def distance(case, x1, x2):
    """Return the lowest price where it goes out, minus the highest where it goes in."""
    into, out = [], []
    for x, (use, buy, sell, _on) in zip((x1, x2), case["houses"]):
        if x > 0:
            into += [sell] * (use < 0) + [buy] * (use + x > 1e-3)
        if x < 0:
            out += [buy] * (use > 1e-3) + [sell] * (use + x < -1e-3)
    return min(out) - max(into) + 1e-9


def best_of(case):
    """Return the best score without both at once, and the best one that is allowed."""
    powers = [n / 10 for n in range(-20, 21)]
    one_way, two_way = -math.inf, []
    for x1, x2 in product(powers, powers):
        if not (may(case, 0, x1) and may(case, 1, x2)):
            continue
        found = score(case, x1, x2)
        if x1 * x2 < 0:
            if distance(case, x1, x2) >= MARGIN:
                two_way.append((found, -min(x1, x2)))
        else:
            one_way = max(one_way, found)
    good = [s for s, served in two_way if s - one_way >= MARGIN * served]
    return one_way, max([one_way, *good])


@pytest.mark.parametrize("seed", range(150))
def test_no_power_is_better_than_the_answer(seed):
    dice = random.Random(seed)
    case = {
        "left": dice.uniform(0.02, 0.4),
        "houses": [
            (
                round(dice.uniform(-2.5, 3.5), 1),
                round(dice.uniform(-0.1, 0.5), 3),
                round(dice.uniform(-0.05, 0.3), 3),
                dice.random() < 0.5,
            )
            for _ in range(2)
        ],
    }
    slot = [HOUR]
    sides = []
    for use, buy, sell, on in case["houses"]:
        slot.append((buy, sell, max(0.0, use * 1000)))
        sides.append({"sell_from_battery": on, "export_limit_w": 1000})
    houses = [
        house(use * 1000, name, solar_w=Input("sun", 3000, 5))
        for name, (use, *_rest) in zip("AB", case["houses"])
    ]
    settings = both(ROOMY, *sides)
    targets, _ = decide(
        snap(*houses, [tuple(slot)], 50.0, case["left"]), settings, KNOWN
    )
    flows = [
        (t.planned.charge_w - t.planned.discharge_w) / 1000
        for t in (targets.first, targets.second)
    ]
    one_way, best = best_of(case)
    mine = score(case, *flows)
    assert mine >= best - 0.006, (case, flows, targets)
    if flows[0] * flows[1] < 0:
        assert mine - one_way >= MARGIN * -min(flows) - 0.004, (case, flows)
        assert distance(case, *flows) >= MARGIN, (case, flows)


# -- the worth of the stock: every level in small steps -------------------------------
@pytest.mark.parametrize("seed", range(40))
def test_the_worth_of_the_stock(seed):
    """Against a table of levels, 0.1 kWh apart, without a margin and with one house."""
    dice = random.Random(seed)
    step, top, left = 0.1, 50, dice.uniform(0.0, 0.3)
    wide = {"import_limit_w": 9e3, "breaker_limit_w": 9e3, "allowed_month_peak_w": 1e4}
    settings, rows, slots = own(**wide), [], []
    for n in range(5):
        buy, sell = dice.uniform(0.05, 0.5), dice.uniform(0.0, 0.05)
        # Whole steps of the table, so that it can find the exact answer.
        kwh = dice.randint(-20, 30) * step
        load = kwh * OUT if kwh > 0 else kwh / INTO
        rows.append((buy, sell, load))
        side = HouseSlot(buy, sell, max(0.0, load) * 1000, max(0.0, -load) * 1000)
        slots.append(Slot(NOON + n * HOUR, NOON + (n + 1) * HOUR, side, side))
    worth = stock_worth(
        slots,
        [("first", settings, (1800 / INTO, 1800 * OUT), None)],
        [[Ahead(load * 1000, load * 1000, True) for _b, _s, load in rows]],
        [6000.0],
        losses_of(BATTERY),
        left,
        top * step,
    )
    table = [n * step * left for n in range(top + 1)]
    for buy, sell, load in reversed(rows):
        new = []
        for n in range(top + 1):
            best = -math.inf
            for m in range(top + 1):
                change = (m - n) * step
                x = change / INTO if change > 0 else change * OUT
                if abs(change) < 1.81 and (x > 0 or load + x >= min(0.0, load) - 1e-9):
                    best = max(best, table[m] - bill(load, x, buy, sell))
            new.append(best)
        table = new
    empty, total, mine = table[0], 0.0, [0.0]
    for price, energy in worth:
        total += price * energy
        mine.append(mine[-1] + energy)
    assert mine[-1] == pytest.approx(top * step)
    assert total == pytest.approx(table[-1] - empty, abs=1e-6)
    assert [p for p, _e in worth] == sorted((p for p, _e in worth), reverse=True)


def test_the_best_of_some_ways_at_every_level():
    """The lowest falling line that is nowhere below one of them."""

    def at(way, level):
        total, steps = way
        for price, energy in steps:
            total += price * min(level, energy)
            level -= min(level, energy)
        return total

    for seed in range(300):
        dice = random.Random(seed)
        ways = []
        for _ in range(2 + seed % 3):
            prices = sorted((dice.uniform(0, 0.5) for _ in range(5)), reverse=True)
            cuts = sorted(dice.uniform(0, 10) for _ in range(4))
            sizes = [b - a for a, b in zip([0, *cuts], [*cuts, 10])]
            ways.append((dice.uniform(0, 1), list(zip(prices, sizes))))
        hull = better(*ways)
        prices = [price for price, _energy in hull]
        assert prices == sorted(prices, reverse=True)
        start = max(total for total, _steps in ways)
        corner = 0.0
        for n in range(101):
            level = n / 10
            assert at((start, hull), level) >= max(at(w, level) for w in ways) - 1e-9
        for _price, energy in hull:
            corner += energy
            best = max(at(w, corner) for w in ways)
            assert at((start, hull), corner) == pytest.approx(best)
        assert corner == pytest.approx(10)


# -- every mix of settings, also impossible values ------------------------------------
BAD = [None, math.nan, math.inf, -math.inf, "5", True]


def some(dice, low, high, bad=0.02):
    return dice.choice(BAD) if dice.random() < bad else dice.uniform(low, high)


def reads(dice, name, low, high, oldest):
    age = dice.choice([None, 0, dice.uniform(0, oldest * 1.05), -2, -60, oldest])
    return Input(name, some(dice, low, high), age)


def random_house(dice, name):
    count = dice.choice([0, 0, 3])
    private = tuple(
        PrivateSettings("own", 10, 10, 3000, 3000, dice.random() < 0.5)
        for _ in range(dice.choice([0, 0, 1, 2]))
    )
    settings = own(
        name,
        import_limit_w=dice.choice([1025, 2500, 4000, 9000]),
        breaker_limit_w=dice.choice([1500, 5000, 9000]),
        allowed_month_peak_w=dice.choice([2500, 6000]),
        max_charge_w=dice.choice([0, 830, 2000, 5000]),
        max_discharge_w=dice.choice([0, 1470, 2000, 5000]),
        sell_from_battery=dice.random() < 0.5,
        export_limit_w=dice.choice([0, 1010, 3000]),
        peak_price=dice.choice([0.0, 4.0]),
        has_car=dice.random() < 0.4,
        private=private,
        phase_control=count == 3 and dice.random() < 0.6,
        phases=tuple(
            PhaseSettings(
                dice.choice([1025, 2000]),
                2000,
                dice.choice([1500, 4000]),
                dice.choice([0, 730, 1500]),
                dice.choice([0, 730, 1500]),
            )
            for _ in range(count)
        ),
    )
    now = house(0)
    now = replace(
        now,
        meter_w=reads(dice, f"meter {name}", -3000, 6000, 60),
        inverter_w=reads(dice, f"inverter {name}", -2000, 2000, 180),
        inverter_off=dice.random() < 0.02,
        solar_w=reads(dice, "sun", 0, 4000, 300) if dice.random() < 0.5 else None,
        car_w=(
            reads(dice, "car", 0, 3000, 300)
            if settings.has_car and dice.random() < 0.95
            else None
        ),
        car_planned=dice.choice([None, True, False]),
        month_peak_w=(
            reads(dice, "month peak", 0, 5000, 93600) if dice.random() < 0.5 else None
        ),
        quarter_import_w=dice.choice([None, 0.0, 2000.0, math.nan]),
        private=tuple(
            PrivateSnapshot(
                reads(dice, "level own", 0, 100, 300),
                reads(dice, "power own", -3000, 200, 300),
                dice.random() < 0.1,
            )
            for _ in private
        ),
        phases=tuple(
            PhaseSnapshot(
                reads(dice, "meter phase", -1000, 2500, 60),
                reads(dice, "inverter phase", -700, 700, 180),
            )
            for _ in range(count)
        ),
    )
    return settings, now


def random_case(seed):
    dice = random.Random(seed)
    (one, a), (two, b) = random_house(dice, "A"), random_house(dice, "B")
    battery = replace(
        ROOMY,
        capacity_kwh=dice.choice([5, 30]),
        charge_limit_w=dice.choice([3000, 6000]),
        discharge_limit_w=dice.choice([5000, 8000]),
        first_part=dice.choice([0.3, 0.5, 0.7]),
    )
    settings = replace(both(battery), first=one, second=two)
    start, slots = NOON + dice.choice([0, 1]) * QUARTER, []
    for _ in range(dice.choice([0, 1, 4, 12])):
        sides = [
            HouseSlot(
                some(dice, -0.1, 0.5),
                some(dice, -0.05, 0.4),
                some(dice, 0, 4000),
                some(dice, 0, 3000),
            )
            for _ in range(2)
        ]
        slots.append(Slot(start, start + QUARTER, *sides))
        start += QUARTER
    level = reads(dice, "level", -1, 101, 300)
    now = NOON + timedelta(seconds=dice.choice([0, 300, 899]))
    left = some(dice, 0, 0.3)
    return Snapshot(now, 1000.0, level, tuple(slots), left, a, b), settings


def good(source, oldest, low=-math.inf, high=math.inf):
    """Judge an input once more, apart from the decision."""
    v, age = source.value, source.age_s
    return (
        type(v) in (int, float)
        and math.isfinite(v)
        and low <= v <= high
        and (age is None or -5 <= age <= oldest)
    )


def check_house(target, other, now, settings, battery, part):
    peak = 0.0
    if now.month_peak_w and good(now.month_peak_w, 93600):
        peak = now.month_peak_w.value
    aim = min(
        settings.import_limit_w,
        settings.breaker_limit_w,
        0.9 * max(settings.allowed_month_peak_w, peak),
    )
    charge = min(settings.max_charge_w, part * battery.charge_limit_w)
    discharge = min(settings.max_discharge_w, part * battery.discharge_limit_w * 0.85)
    assert 0 <= target.max_charge_w <= charge
    assert 0 <= target.max_discharge_w <= discharge
    assert target.grid_target_w <= aim
    numbers = [target.max_charge_w, target.max_discharge_w, target.grid_target_w]
    assert all(type(n) is int and n % 50 == 0 for n in numbers)
    assert type(target.short_w) is int and target.short_w >= 0
    planned = target.planned
    for value in (planned.meter_w, planned.charge_w, planned.discharge_w):
        assert math.isfinite(value)
    assert planned.charge_w <= target.max_charge_w + 1e-6
    assert planned.discharge_w <= target.max_discharge_w + 1e-6
    assert not (target.max_charge_w and target.max_discharge_w)
    if target.mode == "sell":
        assert settings.sell_from_battery
        assert -settings.export_limit_w <= target.grid_target_w < 0
        assert not (now.car_w and now.car_w.value > 50)
    else:
        assert target.grid_target_w >= 0
    if target.mode == "safe":
        assert numbers == [0, 0, 0]
    if target.mode == "serve":
        assert target.max_charge_w == 0 < target.max_discharge_w
    if target.mode == "hold" and target.max_charge_w:
        assert now.meter_w.value - now.inverter_w.value < 0 or settings.phase_control
        assert planned.charge_w > 0
    if target.mode == "charge":
        assert target.max_discharge_w == 0 < target.max_charge_w
        assert not any(
            not p.off and p.level.value > 10 for p in now.private
        ), "no private battery was measured at rest for 30 s"
    if settings.phase_control:
        assert len(target.phases) == 3
        for name in ("grid_target_w", "max_charge_w", "max_discharge_w"):
            whole = sum(getattr(p, name) for p in target.phases)
            assert whole == getattr(target, name)
        for p, limits in zip(target.phases, settings.phases):
            assert p.max_charge_w <= limits.max_charge_w
            assert p.max_discharge_w <= limits.max_discharge_w
            assert p.grid_target_w <= min(
                limits.import_limit_w, 0.9 * limits.allowed_month_peak_w
            )
    else:
        assert target.phases == ()


def check_pair(targets, snapshot, settings):
    """Energy in here and out there: inside the battery, and never for equal prices."""
    both_now = (targets.first, targets.second)
    into = sum(t.planned.charge_w for t in both_now)
    out = sum(t.planned.discharge_w for t in both_now)
    if not (into and out):
        return False
    here = next(s for s in snapshot.slots if s.start <= snapshot.now < s.end)
    hours = (here.end - snapshot.now).total_seconds() / 3600
    battery, level = settings.battery, snapshot.level.value
    after = level + (into * INTO - out / OUT) * hours / 10 / battery.capacity_kwh
    assert after <= battery.highest_level + 1e-6
    if any(t.mode in ("serve", "sell") for t in both_now):
        assert after >= battery.reserve_level - 1e-6
    sides = []
    for target, side in zip(both_now, (here.first, here.second)):
        flow = target.planned
        use = flow.meter_w - flow.charge_w + flow.discharge_w
        sides.append(
            (
                (flow.charge_w - flow.discharge_w) / 1000,
                (use / 1000, *side_prices(side)),
            )
        )
    case = {"houses": [side for _x, side in sides]}
    if not any(s.has_car or s.phases for s in (settings.first, settings.second)):
        assert distance(case, *(x for x, _side in sides)) >= MARGIN
    return True


def side_prices(side):
    return side.buy, side.sell, True


def test_a_pair_stays_in_the_battery_and_keeps_its_distance(monkeypatch):
    """Everything known, prices far apart, near the highest level and near the reserve."""
    found = 0
    for seed in range(4000):
        dice = random.Random(seed)
        with monkeypatch.context() as patch:
            patch.setitem(globals(), "BAD", [0.2])
            patch.setitem(
                globals(),
                "reads",
                lambda d, name, low, high, _age: Input(name, d.uniform(low, high), 5),
            )
            snapshot, settings = random_case(seed)
        if not snapshot.slots:
            continue
        size = replace(settings.battery, highest_level=60, reserve_level=40)
        level = dice.choice([40, 40.01, 59.99, 60, dice.uniform(40, 60)])
        sides = [
            replace(getattr(snapshot.slots[0], name), buy=dice.uniform(-0.3, 0.6))
            for name in ("first", "second")
        ]
        slot = replace(snapshot.slots[0], first=sides[0], second=sides[1])
        snapshot = replace(
            snapshot,
            level=Input("level", level, 5),
            slots=(slot, *snapshot.slots[1:]),
            first=replace(snapshot.first, inverter_off=False),
            second=replace(snapshot.second, inverter_off=False),
        )
        settings = replace(settings, battery=size)
        targets, _ = decide(snapshot, settings, KNOWN)
        try:
            found += check_pair(targets, snapshot, settings)
        except AssertionError as err:
            raise AssertionError(f"seed {seed}: {err}\n{targets}") from err
    assert found > 60


def test_ten_thousand_mixes_keep_every_limit():
    seen = set()
    for seed in range(10_000):
        snapshot, settings = random_case(seed)
        targets, memory = decide(snapshot, settings, KNOWN)
        try:
            level = good(snapshot.level, 300, 0, 100)
            battery = settings.battery
            for target, other, now, own_settings, part in (
                (
                    targets.first,
                    targets.second,
                    snapshot.first,
                    settings.first,
                    battery.first_part,
                ),
                (
                    targets.second,
                    targets.first,
                    snapshot.second,
                    settings.second,
                    1 - battery.first_part,
                ),
            ):
                talks = (
                    good(now.meter_w, 60)
                    and good(now.inverter_w, 180)
                    and not now.inverter_off
                    and all(
                        good(p.meter_w, 60) and good(p.inverter_w, 180)
                        for p in now.phases
                    )
                )
                assert (target.mode == "safe") == (not (level and talks))
                check_house(target, other, now, own_settings, battery, part)
                seen.add(target.mode)
            check_pair(targets, snapshot, settings)
            assert targets.first.car_allowed is targets.first.car_limit_w is None
            assert (targets.second.car_limit_w is None) != settings.second.has_car
            assert (memory.first.mode, memory.second.mode) == (
                targets.first.mode,
                targets.second.mode,
            )
        except AssertionError as err:
            raise AssertionError(f"seed {seed}: {err}\n{targets}") from err
    assert seen == {"charge", "serve", "hold", "sell", "safe"}


def test_the_houses_are_equal():
    """Exchange everything of both houses, and the answer is exchanged too."""
    for seed in range(1500):
        snapshot, settings = random_case(seed)
        # Only the second car has keys of its own.
        one, two = (
            replace(h, has_car=False) for h in (settings.first, settings.second)
        )
        a, b = (replace(h, car_w=None) for h in (snapshot.first, snapshot.second))
        battery = replace(settings.battery, first_part=0.5)
        straight = decide(
            replace(snapshot, first=a, second=b),
            replace(settings, first=one, second=two, battery=battery),
            KNOWN,
        )[0]
        turned = decide(
            replace(
                snapshot,
                first=b,
                second=a,
                slots=tuple(
                    replace(s, first=s.second, second=s.first) for s in snapshot.slots
                ),
            ),
            replace(settings, first=two, second=one, battery=battery),
            KNOWN,
        )[0]
        assert replace(straight.first, planned=None) == replace(
            turned.second, planned=None
        ), seed
        assert replace(straight.second, planned=None) == replace(
            turned.first, planned=None
        ), seed


# -- in time --------------------------------------------------------------------------
def test_changes_for_money_rest_and_charge_and_sell_stay_apart():
    """Random prices per quarter, called every 20 s for some days."""
    dice, memory = random.Random(7), Memory()
    sells = {"sell_from_battery": True, "export_limit_w": 2000}
    settings = both(ROOMY, sells, sells)
    prices = [dice.choice([0.02, 0.1, 0.3, 0.5]) for _ in range(140)]
    last = {"charge": -math.inf, "sell": -math.inf}
    changes, before, level = [-math.inf, -math.inf], [None, None], 50.0
    found = set()
    for n in range(0, 100 * 900, 20):
        now = NOON + timedelta(seconds=n)
        first, slots = n // 900, []
        for q in range(first, first + 24):
            side = HouseSlot(prices[q], prices[q] - 0.01, 500)
            slots.append(Slot(NOON + q * QUARTER, NOON + (q + 1) * QUARTER, side, side))
        snapshot = Snapshot(
            now,
            float(n),
            Input("level", level, 5),
            tuple(slots),
            0.1,
            house(500),
            house(500, "B"),
        )
        targets, memory = decide(snapshot, settings, memory)
        modes = [targets.first.mode, targets.second.mode]
        for k, mode in enumerate(modes):
            if before[k] not in (None, mode):
                assert n - changes[k] >= 300
                changes[k] = n
        found.update(modes)
        for word, opposite in (("charge", "sell"), ("sell", "charge")):
            if word in modes:
                assert opposite not in modes
                assert n - last[opposite] > 180
                last[word] = n
        before = modes
        for target in (targets.first, targets.second):
            flow = target.planned
            kwh = flow.charge_w * INTO - flow.discharge_w / OUT
            level += kwh * 20 / 3600 / 1000  # 100 kWh: 1 kWh is 1 %
    assert found == {"charge", "serve", "hold", "sell"} or found >= {"charge", "sell"}


def test_a_limit_interrupts_at_once_and_the_choice_returns():
    settings = both(ROOMY)
    slots = [(HOUR, (0.1, 0.04, 500), (0.2, 0.04, 0))]
    memory = Memory(first=HouseMemory(mode="charge", changed_for_money_at=990.0))
    modes = []
    for tick, use in ((1000.0, 500), (1010.0, 4500), (1020.0, 500)):
        targets, memory = decide(
            snap(use, 0, slots, left=0.14, tick=tick), settings, memory
        )
        modes.append(targets.first.mode)
    assert modes == ["charge", "hold", "charge"]


def test_a_broken_memory_is_a_fresh_start():
    now = [(HOUR, (0.35, 0.04, 500), (0.25, 0.04, 0))]
    args = snap(500, 0, now, left=0.1), both(ROOMY)
    fresh = decide(*args, Memory())[0]
    assert decide(*args, Memory(plan="something else"))[0] == fresh


def known_case(seed, monkeypatch):
    """Return a random mix in which every reading is there; selling is off."""

    def read(dice, name, low, high, _oldest):
        if "level" in name:
            low, high = max(low, 0), min(high, 100)
        return Input(name, dice.uniform(low, high), 5)

    with monkeypatch.context() as patch:
        patch.setitem(globals(), "some", lambda d, low, high: d.uniform(low, high))
        patch.setitem(globals(), "reads", read)
        snapshot, settings = random_case(seed)
    return (
        replace(
            snapshot,
            first=replace(snapshot.first, inverter_off=False),
            second=replace(snapshot.second, inverter_off=False),
        ),
        replace(
            settings,
            first=replace(settings.first, sell_from_battery=False),
            second=replace(settings.second, sell_from_battery=False),
        ),
    )


def test_a_charge_in_three_equal_parts_fits_the_fullest_phase(monkeypatch):
    """Without control per phase, also from own sun and by hand."""
    found = {"sun": 0, "bought": 0, "by hand": 0, "full": 0}
    for seed in (16917, 13622, *range(3000)):
        snapshot, settings = known_case(seed, monkeypatch)
        wish = HandChoice("charge", 100) if seed % 4 == 1 else None
        snapshot = replace(
            snapshot,
            first=replace(snapshot.first, by_hand=wish),
            second=replace(snapshot.second, by_hand=wish),
        )
        targets, _ = decide(snapshot, settings, KNOWN)
        for name in ("first", "second"):
            target, limits = getattr(targets, name), getattr(settings, name)
            if limits.phase_control or not limits.phases:
                continue
            room = min(
                min(p.import_limit_w, p.breaker_limit_w, 0.9 * p.allowed_month_peak_w)
                - (now.meter_w.value - now.inverter_w.value)
                for p, now in zip(limits.phases, getattr(snapshot, name).phases)
            )
            assert target.max_charge_w <= max(0, 3 * room), (seed, target, room)
            found["full"] += room <= 0
            if target.max_charge_w:
                hand = target.reason.startswith("By hand")
                kind = "sun" if target.mode == "hold" else "bought"
                found["by hand" if hand else kind] += 1
    assert min(found.values()) >= 3, found
