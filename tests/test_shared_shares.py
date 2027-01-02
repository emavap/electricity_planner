"""The shares rule by itself: against the walked model, its state table and its own lines.

``fixtures/shares_model.txt`` holds random walks through the model that proved the rule
(one step is 10 s, limits in kW). Each line: event, what the sensor would say, silent (1) or
impossible (2), both wishes, the limit, both new limits, whether a set was sent, and how
often the line comes again.
"""

from __future__ import annotations

import os
import random
from pathlib import Path
from types import ModuleType

import pytest

from custom_components.electricity_planner import shared_shares as module
from custom_components.electricity_planner.shared_shares import House

SOURCE = Path(module.__file__).read_text(encoding="utf-8")
MODEL = Path(__file__).parent / "fixtures" / "shares_model.txt"
GONE = (None, None)


def changed(*changes):
    """Return the module with a planted mistake."""
    source = SOURCE
    for old, new in changes:
        assert old in source, old
        source = source.replace(old, new)
    made = ModuleType("custom_components.electricity_planner.shared_shares_changed")
    made.__package__ = module.__package__
    import sys

    sys.modules[made.__name__] = made
    exec(compile(source, "changed", "exec"), made.__dict__)
    return made


class Planner:
    """One direction with its clocks and its start, as the publisher uses them."""

    def __init__(self, code=module, setting=6000.0, sensor=True):
        self.code, self.setting = code, setting
        self.sensor = sensor
        self.restart()

    def restart(self):
        self.clock, self.end, self.start = self.code.Clock(), None, None

    def begin(self, wall, tick, back=False):
        self.start = self.code.Start(wall, tick, self.end, back)
        self.way = self.code.Way(self.code.LimitSensor() if self.sensor else None)

    def step(self, wall, tick, reading=GONE, wish=None, sent=True):
        """Return the limits of a new set and the battery limit that counted."""
        _seconds, begins, back = self.clock.look(wall, tick)
        if begins or self.start is None:
            self.begin(wall, tick, back)
        limit = self.way.limit(tick, self.setting, reading) or 0.0
        wanted = (limit / 2, limit / 2) if wish is None else wish(limit)
        new = self.way.rule(tick, limit, wanted)
        self.waits = self.start.waits(wall, tick)
        if self.waits is not None:
            new = (0.0, 0.0)
        if sent:
            self.way.issued.append((tick, *new))
            self.end = max(self.end or 0.0, wall + self.code.VALID_S)
        return new, limit


# -- against the model ----------------------------------------------------------------
def _walks(path):
    walk = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line == "walk":
            if walk:
                yield walk
            walk = []
        elif not line.startswith("#"):
            event, *rest = line.split()
            *values, times = map(int, rest)
            walk += [(event, *values)] + [("-", *values)] * (times - 1)
    yield walk


def test_the_same_inputs_give_the_limits_of_the_model(monkeypatch):
    # The small step of the model is a whole step of 10 s.
    monkeypatch.setattr(module, "JUMP_S", 10.0)
    path = Path(os.environ.get("SHARES_MODEL", MODEL))
    steps = lower = 0
    for walk in _walks(path):
        planner = Planner(setting=4000.0)
        planner.step(1e9, 0.0, GONE, sent=False)  # the model begins one step earlier
        shift = quiet = tick = 0
        said = 4000.0
        # While the model counts from the last report of a value that was replaced after
        # a pause of less than 180 s, the text counts from the change, which is later.
        later = None
        for event, truth, silent, g1, g2, limit, c1, c2, sent in walk:
            tick += 10
            if event == "planner_restarts":
                planner.restart()
            if event.startswith("clock_set_back_"):
                shift += 10 * int(event.split("_")[3])
            age = 0.0
            if silent:
                quiet += 1
                reading = (None if silent == 2 else said, quiet * 10.0)
            else:
                if truth * 1000 != said:
                    # It changed just after the last step.
                    age = 9.99
                    if 0 < quiet <= 18:
                        later = tick + 200
                said, quiet = truth * 1000.0, 0
                reading = (said, age)
            new, found = planner.step(
                1e9 + tick - shift,
                float(tick),
                reading,
                lambda _limit, g=(g1, g2): (g[0] * 1000.0, g[1] * 1000.0),
                sent == 1,
            )
            steps += 1
            if later is not None and tick <= later + 200:
                assert planner.waits or found <= limit * 1000, (steps, event)
                lower += 1
                continue
            assert (new, planner.waits is not None or found) == (
                (c1 * 1000, c2 * 1000),
                planner.waits is not None or limit * 1000,
            ), (steps, event)
    assert steps > 3000 and lower < steps / 4


# -- the sentence in the box, for every mix of valid sets --------------------------------
def _limit_by_hand(setting, reports, tick):
    """The battery limit that counts, straight from the text: (tick, value) reports."""
    if not reports or reports[-1][1] is None or tick - reports[-1][0] > 180:
        return 0.0
    values = [setting, reports[-1][1]]
    for (at, value), (after, _next) in zip(reports, reports[1:]):
        if value is not None:
            until = after if _next is not None and after - at <= 180 else at
            if tick - until <= 190:
                values.append(value)
    return min(values)


def _find(code, seed, events, sensor=True, again=False):
    """Walk at random and return the first mix of sets that breaks the sentence."""
    rng = random.Random(seed)
    planner = Planner(code, sensor=sensor)
    tick, shift, now, reports = 0.0, 0.0, 6000.0, []
    sets, wish, silent = [], 0, 0.0
    for _ in range(160):
        tick += rng.choice((5, 10, 10, 15, 20))
        wall = 1e6 + tick - shift
        event = rng.choice(events) if rng.random() < 0.15 else ""
        if event == "restart":
            planner.restart()
            reports = []
        if event == "small":
            shift += rng.choice((2, 3, 5))
        if event == "big":
            shift += rng.choice((20, 20, -20, 60))
        wall = 1e6 + tick - shift
        if event == "limit":
            now = rng.choice((2000.0, 3000.0, 4000.0, 6000.0, 8000.0))
        if event == "silent":
            silent = tick + rng.choice((60, 150, 200, 400))
        if event == "wish":
            wish = rng.randrange(4)
        if sensor and tick >= silent:
            reports.append((tick, None if event == "bad" else now))
        known = [r for r in reports if r[1] is not None]
        reading = GONE
        if known:
            reading = (reports[-1][1], tick - reports[-1][0])

        def wanted(limit, wish=wish):
            pair = {0: (0.5, 0.5), 1: (0, 1), 2: (1, 0), 3: (0.1, 0.9)}[wish]
            return limit * pair[0], limit * pair[1]

        sent = event != "lost"
        new, _limit = planner.step(wall, tick, reading, wanted, sent)
        limit = _limit_by_hand(6000.0, reports, tick) if sensor else 6000.0
        if sent:
            sets.append([wall, *new, limit, False])
        usable = []
        for item in sets:
            if not 0 <= wall - item[0] <= 180:
                item[4] = True  # it was outside its time once
            elif again or not item[4]:
                usable.append(item)
        for n, older in enumerate(usable):
            for newer in usable[n:]:
                for old, young in ((older[1], newer[2]), (older[2], newer[1])):
                    alone = older is not newer and old > newer[3] and young == 0
                    if old + young > newer[3] + 1e-6 and not alone:
                        return tick, old, young, newer[3]
    return None


EVENTS = ("limit", "silent", "bad", "wish", "wish", "restart", "small", "big", "lost")


@pytest.mark.parametrize("sensor", [True, False])
def test_every_mix_of_valid_sets_stays_within_the_battery_limit(sensor):
    for seed in range(400):
        assert _find(module, seed, EVENTS, sensor) is None, seed


BACK = "if tick - item[0] <= BACK_S]\n        return ("
MISTAKES = {
    "back 170": [(BACK, BACK.replace("BACK_S", "170"))],
    "back 160": [(BACK, BACK.replace("BACK_S", "160"))],
    "back 180 with a small step": [(BACK, BACK.replace("BACK_S", "180"))],
    "raised at once": [
        ("had = self.highest(tick)\n        return (", "had=0,0\n        return (")
    ],
    "no lowest of 190 s": [("min([value, *(item[0] for item in self.old)])", "value")],
    "silent is the setting": [
        (
            "return None if found is None else min",
            "return setting if found is None else min",
        )
    ],
    "forgotten without a safe time": [("tick - self.tick < BACK_S", "False")],
    "safe for 180 s": [("tick - self.tick < BACK_S", "tick - self.tick < 180")],
    "small steps not added": [("self.back.append((tick, -step))", "pass")],
    "no wait for the last end": [("old = self.last_end is not None", "old = False")],
}


@pytest.mark.parametrize("name", MISTAKES)
def test_a_planted_mistake_is_found(name):
    code = changed(*MISTAKES[name])
    events, again = EVENTS, False
    if name == "small steps not added":
        events = ("small", "small", "small", "wish")
    if name == "no wait for the last end":
        # A receiver that uses an ended set again; the planner is not restarted.
        events, again = ("big", "wish", "wish"), True
        assert not any(_find(module, n, events, True, True) for n in range(300))
    assert any(_find(code, seed, events, True, again) for seed in range(4000))


# -- the state table ------------------------------------------------------------------
def _run(planner, tick, seconds, reading=None, wish=None, every=20):
    """Go on with a set every 20 s and return the last one."""
    new = None
    for _ in range(round(seconds / every)):
        tick[0] += every
        value = reading if reading is None or reading[0] is None else (reading[0], 0.0)
        new, _limit = planner.step(1e6 + tick[0], tick[0], value or GONE, wish)
    return new


def _first(limit):
    return 0.0, limit


def _steady(value=6000.0):
    planner, tick = Planner(), [0.0]
    for _ in range(9):
        assert _run(planner, tick, 20, (value, 0)) == (0, 0)
    assert _run(planner, tick, 20, (value, 0)) == (0, 0)  # 180 s after the first
    assert _run(planner, tick, 20, (value, 0)) == (value / 2, value / 2)
    _run(planner, tick, 400, (value, 0))
    return planner, tick


def test_the_state_table_of_the_rule():
    planner, tick = _steady()
    assert _run(planner, tick, 20, (6000, 0), _first) == (0, 3000)
    assert _run(planner, tick, 160, (6000, 0), _first) == (0, 3000)
    assert _run(planner, tick, 20, (6000, 0), _first) == (0, 6000)
    _run(planner, tick, 200, (6000, 0), _first)
    # u: it falls while lent; then it is lent back, and falls again
    assert _run(planner, tick, 20, (4000, 0), _first) == (0, 4000)
    assert _run(planner, tick, 20, (4000, 0)) == (0, 2000)
    assert _run(planner, tick, 20, (3000, 0)) == (0, 1500)
    assert _run(planner, tick, 120, (3000, 0)) == (0, 1500)
    assert _run(planner, tick, 20, (3000, 0)) == (0, 1500)  # u + 180 s
    assert _run(planner, tick, 20, (3000, 0)) == (1000, 1500)
    assert _run(planner, tick, 20, (3000, 0)) == (1500, 1500)


@pytest.mark.parametrize(
    ("falls", "at_once", "after"),
    [(5000, (2000, 2000), (2500, 2500)), (3000, (0, 0), (1500, 1500))],
)
def test_a_fall_with_both_at_their_part(falls, at_once, after):
    planner, tick = _steady()
    assert _run(planner, tick, 20, (falls, 0)) == at_once
    assert _run(planner, tick, 160, (falls, 0)) == at_once
    assert _run(planner, tick, 20, (falls, 0)) == after


def test_without_lending_and_sensor_the_limits_never_change():
    planner = Planner(sensor=False)
    seen = {planner.step(1e6 + t, float(t))[0] for t in range(0, 4000, 10) if t >= 190}
    assert planner.step(1e6 + 4000, 4000.0)[0] == (3000, 3000)
    assert seen <= {(3000, 3000), (0, 0)}
    fresh = Planner(sensor=False)
    got = [fresh.step(1e6 + t, float(t))[0] for t in range(0, 600, 10)]
    assert got == [(0, 0)] * 19 + [(3000, 3000)] * 41


# -- the lines of the sensor ------------------------------------------------------------
def test_a_steady_value_that_is_reported_stays():
    sensor = module.LimitSensor()
    for tick in range(0, 3601, 10):
        assert sensor.look(float(tick), 2000.0, float(tick % 60)) == 2000


@pytest.mark.parametrize("age", [0.0, 3600.0])
def test_it_is_silent_only_after_180_s(age):
    """Age 3600: the value is old and an alive signal reported; then that is gone."""
    sensor = module.LimitSensor()
    sensor.look(0.0, 2000.0, 0.0)
    for tick in range(10, 181, 10):
        assert sensor.look(float(tick), 2000.0, age + tick) == 2000
    assert sensor.look(180.5, 2000.0, age + 180.5) is None


@pytest.mark.parametrize("value", [None, -1.0])
def test_an_impossible_value_is_silent_at_once(value):
    sensor = module.LimitSensor()
    assert sensor.look(0.0, 2000.0, 0.0) == 2000
    assert sensor.look(10.0, value, 0.0) is None
    assert module.LimitSensor().look(0.0, 0.0, 0.0) == 0  # no charging is a value


def test_a_rise_counts_after_190_s_and_a_fall_at_once():
    sensor = module.LimitSensor()
    for tick in range(0, 3600, 10):
        sensor.look(float(tick), 2000.0, float(tick % 60))
    for tick in range(0, 191, 10):
        assert sensor.look(3600.0 + tick, 4000.0, 0.0) == 2000
    assert sensor.look(3791.0, 4000.0, 0.0) == 4000
    assert sensor.look(3800.0, 3000.0, 0.0) == 3000


def test_back_after_a_silence_the_new_value_counts_at_once():
    sensor = module.LimitSensor()
    sensor.look(0.0, 2000.0, 0.0)
    for tick in range(10, 200, 10):
        sensor.look(float(tick), 2000.0, float(tick))
    assert sensor.look(200.0, 4000.0, 0.0) == 4000
    early = module.LimitSensor()
    early.look(0.0, 2000.0, 0.0)
    assert early.look(185.0, 2000.0, 185.0) is None
    assert early.look(188.0, 4000.0, 0.0) == 2000  # its last report is 188 s ago
    assert early.look(191.0, 4000.0, 0.0) == 4000


# -- the clocks -------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("steps", "begins"),
    [((3, 3), True), ((2, 3), False), ((5,), False), ((6,), True), ((-6,), True)],
)
def test_which_steps_of_the_clock_are_a_start(steps, begins):
    clock, shift, found = module.Clock(), 0, []
    for n in range(20):
        shift += steps[n // 10] if n % 10 == 5 and n // 10 < len(steps) else 0
        found.append(clock.look(1e6 + 10 * n - shift, 10.0 * n)[1:])
    assert (True in {item[0] for item in found}) is begins
    assert ((True, True) in found) is (begins and steps[0] > 0)


def test_small_steps_further_apart_than_190_s_do_not_add_up():
    clock = module.Clock()
    for n in range(60):
        shift = 3 * (n >= 10) + 3 * (n >= 30)
        assert clock.look(1e6 + 10 * n - shift, 10.0 * n)[1] is False


def test_after_twenty_seconds_back_it_waits_for_the_last_end():
    planner, tick = _steady()
    end = planner.end
    shift, waited = 20, 0
    while True:
        tick[0] += 10
        wall = 1e6 + tick[0] - shift
        new, _limit = planner.step(wall, tick[0], (6000, 0))
        if planner.waits is None:
            break
        assert new == (0, 0)
        if wall <= end:
            assert planner.waits == (end, True)
        waited += 10
    assert waited >= 190 and wall > end and new == (3000, 3000)


# -- lending -----------------------------------------------------------------------------
REST, FULL = House(True, 20, 0, 9000), House(True, 2000, 3000, 9000)
PARTS = (3000.0, 3000.0)


def _lend(way, start, seconds, houses, out=1.0):
    found = None
    for tick in range(start, start + seconds, 10):
        found = way.lend(float(tick), PARTS, houses, out)
        way.issued.append((float(tick), *way.rule(tick, 6000.0, found)))
    return found


def test_lending_begins_after_190_s_of_measured_rest():
    way = module.Way()
    assert _lend(way, 0, 190, (REST, FULL)) == PARTS
    assert _lend(way, 190, 10, (REST, FULL)) == (50, 5950)
    way = module.Way()
    _lend(way, 0, 100, (REST._replace(used=500), FULL))
    assert _lend(way, 100, 190, (REST, FULL)) == PARTS
    assert _lend(way, 290, 10, (REST._replace(used=0), FULL)) == (50, 5950)
    way = module.Way()
    assert _lend(way, 0, 300, (FULL, REST._replace(used=0))) == (6000, 0)


@pytest.mark.parametrize(
    "houses",
    [
        (REST._replace(asks=500), FULL),
        (REST, FULL._replace(asks=1500)),
        (REST._replace(seen=False), FULL),
        (REST, FULL._replace(seen=False)),
        (REST._replace(used=400), FULL),
        (REST, FULL._replace(used=7000)),
        (FULL, FULL),
    ],
    ids=[
        "lender asks",
        "no longer needed",
        "lender silent",
        "other silent",
        "lender uses",
        "other above its limit",
        "both",
    ],
)
def test_lending_ends_at_once_and_begins_again_after_ten_minutes(houses):
    way = module.Way()
    assert _lend(way, 0, 200, (REST, FULL)) != PARTS  # since 190 s
    assert _lend(way, 200, 10, houses) == PARTS
    assert _lend(way, 210, 580, (REST, FULL)) == PARTS
    assert _lend(way, 790, 10, (REST, FULL)) != PARTS


def test_a_house_that_can_take_no_more_than_its_part_gets_no_more():
    way = module.Way()
    assert _lend(way, 0, 400, (REST, FULL._replace(most=3000))) == PARTS


def test_what_the_lender_keeps_is_enough_at_its_inverter():
    way, out = module.Way(), 0.85
    full = House(True, 2000, 2550, 9000)
    keeps, rest = _lend(way, 0, 300, (REST, full), out)
    assert keeps * out == pytest.approx(50) and keeps + rest == 6000
