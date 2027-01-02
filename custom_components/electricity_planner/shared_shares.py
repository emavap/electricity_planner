"""How much of the shared battery each house may use now. Pure: no clock, no Home Assistant.

One rule for every change, for charge and discharge each by itself, in W at the battery:

    new limit of a house = the lowest of what is wanted for it, and the battery limit minus
    the highest limit that the other house had in the sets of the last 190 s. Never below 0.

Lower happens at once; higher waits by itself until the old sets of the other house ended.
Every ``tick`` is in seconds of a clock that nobody can set; ``wall`` is the computer's.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from math import ceil
from typing import NamedTuple

from .shared_types import (
    HouseSnapshot,
    HouseTarget,
    Memory,
    Settings,
    Snapshot,
    TargetSet,
)

# A set is valid this long, and a sensor is silent when its last report is older.
VALID_S = 180.0
# Wherever the planner looks back or waits, this moment itself included. Longer than a
# set is valid, because a receiver judges by a clock that may go back a little.
BACK_S = 190.0
# A larger step of the computer's clock is a start; so are small steps back that add up.
JUMP_S = 5.0
# A longer step: the program stood still, and nobody knows what happened meanwhile.
STOOD_STILL_S = 60.0
# Two clocks are never read at exactly the same moment.
_READING_S = 0.01
# An inverter that is measured at or below this rests (W, AC side).
REST_W = 100.0
# Lending begins at most once in this time, per direction.
_LEND_AGAIN_S = 600.0
_STEP_W = 50

Pair = tuple[float, float]
Decide = Callable[[Snapshot, Settings, Memory], tuple[TargetSet, Memory]]


# -- the clocks, and the time after a start -------------------------------------------
@dataclass
class Clock:
    """Compares the clock of the computer with the one that nobody can set."""

    before: Pair | None = None
    back: list[Pair] = field(default_factory=list)  # (tick, seconds) of small steps

    def look(self, wall: float, tick: float) -> tuple[float, bool, bool]:
        """Return the seconds since the last look, whether this is a start, and
        whether the clock was set back."""
        last, self.before = self.before, (wall, tick)
        if last is None:
            return 0.0, False, False
        seconds = tick - last[1]
        step = wall - last[0] - seconds
        self.back = [item for item in self.back if tick - item[0] <= BACK_S]
        if step < 0:
            self.back.append((tick, -step))
        most = JUMP_S + _READING_S
        back = sum(size for _tick, size in self.back) > most
        if back or abs(step) > most or not 0 <= seconds <= STOOD_STILL_S:
            self.back = []
            return 0.0, True, back
        return seconds, False, False


@dataclass(frozen=True)
class Start:
    """A moment after which both houses are safe for a while."""

    wall: float
    tick: float
    # The latest end of the sets from before it, as far as that is known.
    last_end: float | None = None
    set_back: bool = False

    def waits(self, wall: float, tick: float) -> tuple[float, bool] | None:
        """Return until when it waits, and whether that is for a clock that was set
        back. None: the wait is over."""
        old = self.last_end is not None and wall <= self.last_end
        # Without a step back no set ends later than this.
        if old and (self.set_back or self.last_end > self.wall + VALID_S + JUMP_S):
            return self.last_end, True
        if old or tick - self.tick < BACK_S:
            return self.wall + BACK_S, False
        return None


# -- the battery limit from a sensor --------------------------------------------------
@dataclass
class LimitSensor:
    """The limit that a sensor allows: the lowest value of the last 190 s."""

    value: float | None = None  # the current one; None: silent
    report: float = 0.0  # tick of its last report
    # (value, the last moment that it was the current one)
    old: list[Pair] = field(default_factory=list)

    def look(self, tick: float, value: float | None, age: float | None) -> float | None:
        """Return the lowest value that counts; None: silent or impossible."""
        good = value is not None and value >= 0 and age is not None
        report = tick - max(0.0, age) if good else 0.0
        if good and value == self.value:
            # Also the last report of an alive signal that is gone now.
            report = max(report, self.report)
        good = good and tick - report <= VALID_S
        if self.value is not None and not (good and value == self.value):
            # Followed by another value it was current until then, in a silence until
            # its own last report.
            self.old.append((self.value, report if good else self.report))
        self.value, self.report = (value, report) if good else (None, 0.0)
        self.old = [item for item in self.old if tick - item[1] <= BACK_S]
        if not good:
            return None
        return min([value, *(item[0] for item in self.old)])


# -- one direction --------------------------------------------------------------------
class House(NamedTuple):
    """What lending must know of one house in one direction (W, AC side)."""

    seen: bool  # not safe, and its inverter is measured
    used: float  # measured
    asks: float  # what it would do with the fixed parts
    most: float  # of its inverter


@dataclass
class Way:
    """Charge, or discharge: what was issued, and who lends."""

    sensor: LimitSensor | None = None
    issued: list[tuple[float, float, float]] = field(default_factory=list)
    lender: int | None = None
    lent_at: float | None = None
    # Per house since when it rests, and the most it used in that time.
    rest: list[Pair | None] = field(default_factory=lambda: [None, None])

    def limit(
        self, tick: float, setting: float, reading: tuple[float | None, float | None]
    ) -> float | None:
        """Return the battery limit that counts now; None: its sensor is silent."""
        if self.sensor is None:
            return setting
        found = self.sensor.look(tick, *reading)
        return None if found is None else min(setting, found)

    def highest(self, tick: float) -> Pair:
        """Return the highest limit of each house in the sets of the last 190 s."""
        self.issued[:] = [item for item in self.issued if tick - item[0] <= BACK_S]
        return (
            max((item[1] for item in self.issued), default=0.0),
            max((item[2] for item in self.issued), default=0.0),
        )

    def rule(self, tick: float, limit: float, wanted: Pair) -> Pair:
        """Return the new limits of both houses."""
        had = self.highest(tick)
        return (
            max(0.0, min(wanted[0], limit - had[1])),
            max(0.0, min(wanted[1], limit - had[0])),
        )

    def lend(
        self, tick: float, parts: Pair, houses: Sequence[House], out: float
    ) -> Pair:
        """Return what is wanted for both. ``out``: W at the inverter per W here."""
        had = self.highest(tick)
        for k, house in enumerate(houses):
            if not house.seen or house.used > REST_W:
                self.rest[k] = None
            else:
                since, most = self.rest[k] or (tick, 0.0)
                self.rest[k] = (since, max(most, house.used))

        def able(k: int) -> bool:
            """Whether house k rests and the other one can use more than its part."""
            other = houses[1 - k]
            part = parts[1 - k] * out
            return (
                self.rest[k] is not None
                and houses[k].seen
                and houses[k].asks <= 0
                and other.seen
                and 0 < part < other.most
                and other.asks >= part - _STEP_W  # its limit is rounded down
                and other.used <= had[1 - k] * out + REST_W
            )

        if self.lender is not None and not able(self.lender):
            self.lender = None
        may = self.lent_at is None or tick - self.lent_at >= _LEND_AGAIN_S
        if self.lender is None and may:
            for k in (0, 1):
                if able(k) and tick - self.rest[k][0] >= BACK_S:
                    self.lender, self.lent_at = k, tick
                    break
        if self.lender is None:
            return parts
        keeps = ceil(self.rest[self.lender][1] / _STEP_W) * _STEP_W / out
        keeps = min(keeps, parts[self.lender])
        rest = sum(parts) - keeps
        return (keeps, rest) if self.lender == 0 else (rest, keeps)


# -- both directions, around the decision ---------------------------------------------
class Reading(NamedTuple):
    """A limit sensor now."""

    name: str
    value: float | None  # W; None: no usable number
    age_s: float | None  # since its last report, or that of its alive signal


def with_limits(settings: Settings, charge: Pair, discharge: Pair) -> Settings:
    """Return the settings in which each house has exactly these limits (W, battery)."""
    bank = settings.battery
    out = min(1.0, bank.lowest_discharge_efficiency)
    first, second = (
        replace(
            house,
            max_charge_w=min(house.max_charge_w, charge[k]),
            max_discharge_w=min(house.max_discharge_w, discharge[k] * out),
        )
        for k, house in enumerate((settings.first, settings.second))
    )
    # Half of this is never below the limit of a house: that one decides.
    bank = replace(
        bank,
        first_part=0.5,
        charge_limit_w=2 * max(charge),
        discharge_limit_w=2 * max(discharge),
    )
    return Settings(first, second, bank)


class Shares:
    """The limits of one life of the targets, from a start to the next."""

    def __init__(self, lending: bool = False, sensors: Sequence[bool] = (False, False)):
        self.lending = lending
        # Without these two the limits are always the fixed parts.
        self.active = lending or any(sensors)
        self.ways = tuple(Way(LimitSensor() if has else None) for has in sensors)
        self.now: tuple[Pair, Pair] = ((0.0, 0.0), (0.0, 0.0))
        self._memory = Memory()  # of the question what fixed parts would give

    def decide(
        self,
        decide: Decide,
        snapshot: Snapshot,
        settings: Settings,
        memory: Memory,
        readings: Sequence[Reading | None] = (None, None),
    ) -> tuple[TargetSet, Memory]:
        """Ask the decision, with the limits that count now."""
        if not self.active:
            return decide(snapshot, settings, memory)
        tick, bank = snapshot.tick_s, settings.battery
        silent, limits = [], []
        for way, setting, reading in zip(
            self.ways, (bank.charge_limit_w, bank.discharge_limit_w), readings
        ):
            limit = way.limit(tick, setting, reading[1:] if reading else (None, None))
            if limit is None and reading:
                silent.append(reading.name)
            limits.append(limit or 0.0)
        part = bank.first_part
        wanted = [(limit * part, limit * (1 - part)) for limit in limits]
        if self.lending:
            fixed = with_limits(settings, *wanted)
            asked, self._memory = decide(snapshot, fixed, self._memory)
            outs = (1.0, min(1.0, bank.lowest_discharge_efficiency))
            wanted = [
                way.lend(tick, parts, _houses(snapshot, settings, asked, k), outs[k])
                for k, (way, parts) in enumerate(zip(self.ways, wanted))
            ]
        self.now = tuple(
            way.rule(tick, limit, pair)
            for way, limit, pair in zip(self.ways, limits, wanted)
        )
        targets, memory = decide(snapshot, with_limits(settings, *self.now), memory)
        names = dict.fromkeys((*targets.missing, *silent))
        return replace(targets, missing=tuple(names)), memory

    def issued(self, tick: float) -> None:
        """Remember the limits of a set that was published."""
        if self.active:
            for way, pair in zip(self.ways, self.now):
                way.issued.append((tick, *pair))


def _houses(
    snapshot: Snapshot, settings: Settings, asked: TargetSet, way: int
) -> list[House]:
    """Return both houses in one direction; 0 is charge, 1 is discharge."""
    result = []
    rows: Sequence[tuple[HouseSnapshot, HouseTarget]] = (
        (snapshot.first, asked.first),
        (snapshot.second, asked.second),
    )
    for (house, target), own in zip(rows, (settings.first, settings.second)):
        power = house.inverter_w.value
        seen = target.mode != "safe" and power is not None and not house.inverter_off
        sign, flow = (
            (-1, target.planned.discharge_w)
            if way
            else (
                1,
                target.planned.charge_w,
            )
        )
        most = own.max_discharge_w if way else own.max_charge_w
        result.append(House(seen, max(0.0, sign * (power or 0.0)), flow, most))
    return result
