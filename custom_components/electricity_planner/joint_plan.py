"""One plan for one battery on several grid connections.

Pure calculation without Home Assistant imports. In every slot each connection has
one mode: the grid charges the battery, the battery serves the house, or the battery
rests there. A backward dynamic programme over the stored energy finds the modes with
the lowest total cost: energy, losses, wear, standby use and a higher month peak.

Charging on one connection while the battery serves another is a transfer. It is
allowed only when it pays, after losses and a margin.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import product
from math import inf

CHARGE, SERVE, HOLD = "charge", "serve", "hold"
MODES = (SERVE, HOLD, CHARGE)

# Energy resolution of the value function; interpolated in between.
_GRID_STEP_KWH = 1.0
_MIN_POINTS, _MAX_POINTS = 10, 60
# Cost of being below the reserve, €/kWh missing per hour.
_SHORTFALL_COST = 0.02
# Above this surplus the sun charges, not the grid.
_SURPLUS_KW = 0.3
# Differences below this are rounding, not power.
_NOTHING_KW = 1e-9
# A change of mode must bring this much (€), so that equal choices do not alternate.
_SWITCH_COST = 0.005
# Prices this close are equal: those houses are served together or not at all.
_SAME_PRICE = 0.005
_EPSILON = 1e-9
# Only an order, never an amount: a house without a price comes after all others.
_UNKNOWN_LAST = -1e6


@dataclass(frozen=True)
class Bank:
    """The shared battery and its costs."""

    capacity_kwh: float
    reserve_soc: float
    max_soc: float
    efficiency: float
    wear_cost: float
    # What a kWh taken out after the known prices is worth.
    future_price: float
    # A transfer must bring this much per kWh, €.
    margin: float = 0.02
    # The reserve is there for load peaks: they may empty the battery down to here.
    empty_soc: float = 5.0


@dataclass(frozen=True)
class Inverter:
    """The inverter of one connection."""

    max_charge_kw: float
    max_discharge_kw: float
    standby_kw: float = 0.0


@dataclass(frozen=True)
class SideSlot:
    """One connection during one slot (€/kWh, kW)."""

    # None: not known. It is never filled in: such a side buys nothing for the battery
    # and is not served by it. Only a load peak above the limit is still taken over.
    buy_price: float | None
    sell_price: float | None
    load_kw: float
    solar_kw: float = 0.0
    # Never from the battery, like the main planner does it; the own sun may feed it.
    car_kw: float = 0.0
    grid_limit_kw: float = inf
    # Import above this raises the month peak, which costs so much per kW.
    peak_kw: float = inf
    peak_cost: float = 0.0
    # Without its meter or inverter a connection does nothing with the battery.
    usable: bool = True
    # Not while another battery behind the same meter would empty itself into this one.
    may_charge: bool = True
    # Only these modes; None: all of them.
    only: tuple[str, ...] | None = None
    # A price that is not final yet: the range it will be in. None: it is final.
    buy_low: float | None = None
    buy_high: float | None = None
    # The use of the house while this one charges: another battery there then rests.
    load_if_charge_kw: float | None = None
    # The battery belongs to this house alone. Without a price it goes on by itself:
    # it serves the house and takes its sun, but buys nothing.
    own: bool = False


@dataclass(frozen=True)
class JointSlot:
    """All connections during one slot, and what the battery may do then."""

    hours: float
    sides: tuple[SideSlot, ...]
    max_charge_kw: float
    max_discharge_kw: float


@dataclass(frozen=True)
class SideFlow:
    """What one connection does (kW, on the grid side of the inverter)."""

    grid_charge_kw: float
    solar_charge_kw: float
    discharge_kw: float
    import_kw: float
    export_kw: float
    # Import above the limit of the meter that no battery could take over.
    short_kw: float = 0.0


@dataclass(frozen=True)
class JointResult:
    """The modes for now, and the plan behind them."""

    modes: tuple[str, ...]
    schedule: tuple[tuple[str, ...], ...]
    energy: tuple[float, ...]
    cost: float


def transfer_pays(source: SideSlot, target: SideSlot, bank: Bank) -> bool:
    """Return whether a transfer pays, also when a price turns out badly."""
    if source.buy_price is None or target.buy_price is None:
        return False  # without both prices nothing shows that it pays
    buy = source.buy_price if source.buy_high is None else source.buy_high
    use = target.buy_price if target.buy_low is None else target.buy_low
    return pays(buy, use, bank)


def money_known(
    side: SideSlot, import_kw: float, export_kw: float, given_kw: float, worth: float
) -> float:
    """Return what the meter costs per hour (€), as far as the prices are known.

    Without a price the import is left out: it is not zero, but the same in every plan,
    except for what a battery gives there. That counts at what it is worth when it
    stays in the battery, so that it looks neither free nor useful.
    """
    cost = 0.0 if side.buy_price is None else import_kw * side.buy_price
    if side.buy_price is None:
        cost -= given_kw * worth
    if side.sell_price is not None:
        cost -= export_kw * side.sell_price
    return cost


def _rank(price: float | None) -> float:
    """Return a price to compare with; an unknown one comes last."""
    return _UNKNOWN_LAST if price is None else price


def _trades(side: SideSlot) -> bool:
    """Return whether the battery may buy, serve and take sun on this side."""
    return side.usable and (side.own or side.buy_price is not None)


def _takes_sun(side: SideSlot) -> bool:
    """Return whether sun goes in the battery.

    The shared battery takes only sun with a known worth. Otherwise the other houses
    would pay a cost that nobody knows.
    """
    return _trades(side) and (side.own or side.sell_price is not None)


def pays(buy: float, use: float, bank: Bank) -> bool:
    """Return whether moving a kWh from one price to another pays."""
    return use > buy / bank.efficiency + bank.margin


def allowed(modes: Sequence[str], slot: JointSlot, bank: Bank) -> bool:
    """Return whether every charge beside a served house is a paying transfer."""
    return all(
        transfer_pays(source, target, bank)
        for source, charging in zip(slot.sides, modes)
        if charging == CHARGE
        for target, serving in zip(slot.sides, modes)
        if serving == SERVE
    )


def short_of(import_kw: float, side: SideSlot) -> float:
    """Return how much of an import stays above the limit of the meter."""
    above = import_kw - side.grid_limit_kw
    return above if above > _NOTHING_KW else 0.0


def _share(
    wanted: list[float], limits: list[float], total: float, worth: list[float]
) -> list[float]:
    """Divide a limited power: the highest worth first, equal worth equally."""
    given = [0.0] * len(wanted)
    left = [n for n, kw in enumerate(wanted) if kw > 0]
    while left:
        best = max(worth[n] for n in left)
        group = [n for n in left if best - worth[n] < _SAME_PRICE]
        left = [n for n in left if n not in group]
        while group and total > _EPSILON:
            part = total / len(group)
            for n in list(group):
                more = min(part, min(wanted[n], limits[n]) - given[n])
                given[n] += more
                total -= more
                if min(wanted[n], limits[n]) - given[n] <= _EPSILON:
                    group.remove(n)
    return given


def simulate(
    energy: float,
    modes: Sequence[str],
    slot: JointSlot,
    bank: Bank,
    inverters: Sequence[Inverter],
) -> tuple[float, tuple[SideFlow, ...], float]:
    """Move the battery through one slot: (energy, flows, cost).

    The limits of the battery count for all charging together and for all serving
    together, also when both happen at once: when one inverter stops, the battery
    carries the other one alone.

    The battery first takes over what every house needs above its import limit, in every
    mode and from the reserve if need be. Only what is left then serves a house because
    of its price. Too little for all such peaks: a house with a known price comes before
    one without, then the higher price; equal prices get equal parts. The order of the
    settings never counts. What stays uncovered is in ``short_kw``.

    A connection has one meter. House, car, sun, battery and the own use of the inverter
    are added up before import and export are known, so there is never both at once. The
    battery itself does not feed the car.
    """
    one_way, hours = bank.efficiency**0.5, slot.hours
    net = [
        (
            side.load_if_charge_kw
            if mode == CHARGE and side.load_if_charge_kw is not None
            else side.load_kw
        )
        - side.solar_kw
        for side, mode in zip(slot.sides, modes)
    ]
    # The whole meter without this battery.
    meter = [
        n + side.car_kw + inverter.standby_kw
        for side, inverter, n in zip(slot.sides, inverters, net)
    ]

    sun = [
        max(0.0, -m) if _takes_sun(side) else 0.0 for side, m in zip(slot.sides, meter)
    ]
    room = max(0.0, bank.capacity_kwh - energy) / one_way / hours
    limits = [inverter.max_charge_kw for inverter in inverters]
    sun = _share(
        sun,
        limits,
        min(room, slot.max_charge_kw),
        [-_rank(side.sell_price) for side in slot.sides],
    )
    room = (bank.capacity_kwh * bank.max_soc / 100 - energy) / one_way / hours
    wanted = [
        (
            max(0.0, side.grid_limit_kw - max(0.0, m))
            if mode == CHARGE
            and side.usable
            and side.buy_price is not None
            and side.may_charge
            and m > -_SURPLUS_KW
            else 0.0
        )
        for side, mode, m in zip(slot.sides, modes, meter)
    ]
    over = [
        max(0.0, min(n, short_of(m, side))) if side.usable else 0.0
        for side, n, m in zip(slot.sides, net, meter)
    ]
    for n, source in enumerate(slot.sides):
        # Taking over a peak is no reason for a transfer that does not pay.
        if any(
            peak > 0 and m != n and not transfer_pays(source, side, bank)
            for m, (peak, side) in enumerate(zip(over, slot.sides))
        ):
            wanted[n] = 0.0
    grid = _share(
        wanted,
        [max(0.0, limit - s) for limit, s in zip(limits, sun)],
        max(0.0, min(room, slot.max_charge_kw) - sum(sun)),
        [-_rank(side.buy_price) for side in slot.sides],
    )
    stored = (sum(sun) + sum(grid)) * one_way

    floor = bank.capacity_kwh * bank.reserve_soc / 100
    empty = bank.capacity_kwh * bank.empty_soc / 100
    ranks = [_rank(side.buy_price) for side in slot.sides]
    peaks = _share(
        over,
        [inverter.max_discharge_kw for inverter in inverters],
        min(
            (max(0.0, energy - empty) / hours + stored) * one_way,
            slot.max_discharge_kw,
        ),
        ranks,
    )
    covered = sum(peaks)
    available = (max(0.0, energy - floor) / hours + stored) * one_way
    served = _share(
        [
            max(0.0, n - peak) if mode == SERVE and _trades(side) else 0.0
            for side, mode, n, peak in zip(slot.sides, modes, net, peaks)
        ],
        [
            max(0.0, inverter.max_discharge_kw - peak)
            for inverter, peak in zip(inverters, peaks)
        ],
        max(0.0, min(available, slot.max_discharge_kw) - covered),
        ranks,
    )
    out = [peak + d for peak, d in zip(peaks, served)]
    taken = sum(out) / one_way

    flows, cost = [], bank.wear_cost * max(0.0, taken - stored) * hours
    for side, m, s, g, d in zip(slot.sides, meter, sun, grid, out):
        through = m + s + g - d
        if abs(through - side.grid_limit_kw) < _NOTHING_KW:
            through = side.grid_limit_kw
        into, export = max(0.0, through), max(0.0, -through)
        flows.append(SideFlow(g, s, d, into, export, short_of(into, side)))
        cost += money_known(side, into, export, d, bank.future_price) * hours
        cost += max(0.0, into - side.peak_kw) * side.peak_cost * hours
    after = min(bank.capacity_kwh, max(0.0, energy + (stored - taken) * hours))
    return after, tuple(flows), cost


@lru_cache(maxsize=8)
def _all_modes(sides: int) -> tuple[tuple[str, ...], ...]:
    return tuple(product(MODES, repeat=sides))


def _fair(modes: Sequence[str], slot: JointSlot) -> bool:
    """Return whether houses that use power at the same price are treated the same.

    Serving only one of them can cost the same in total. Then it would be chance, or
    the order of the settings, which house gets the battery.
    """
    houses = [
        (side.buy_price, mode)
        for side, mode in zip(slot.sides, modes)
        if side.usable
        and side.buy_price is not None
        and side.load_kw > side.solar_kw
        and mode != CHARGE
    ]
    return not any(
        serving == SERVE and resting == HOLD and abs(one - other) < _SAME_PRICE
        for one, serving in houses
        for other, resting in houses
    )


def possible_modes(slot: JointSlot, bank: Bank) -> list[tuple[str, ...]]:
    """Return the modes that make a difference and are allowed."""
    result = []
    for modes in _all_modes(len(slot.sides)):
        if slot.max_charge_kw <= 0 and CHARGE in modes:
            continue
        if slot.max_discharge_kw <= 0 and SERVE in modes:
            continue
        if any(
            (mode != HOLD and not _trades(side))
            # Nothing tells when its energy is worth most: it does as it does alone.
            or (side.own and side.buy_price is None and mode != SERVE)
            or (mode == CHARGE and not side.may_charge)
            or (side.only is not None and mode not in side.only)
            for mode, side in zip(modes, slot.sides)
        ):
            continue
        if allowed(modes, slot, bank) and _fair(modes, slot):
            result.append(modes)
    return result


def optimize(
    energy: float,
    slots: Sequence[JointSlot],
    bank: Bank,
    inverters: Sequence[Inverter],
    previous: tuple[str, ...] | None = None,
) -> JointResult:
    """Return the cheapest modes for now and for every later slot."""
    if not slots:
        raise ValueError("at least one price slot is required")
    capacity = bank.capacity_kwh
    points = max(_MIN_POINTS, min(_MAX_POINTS, round(capacity / _GRID_STEP_KWH)))
    width = capacity / points
    reserve = capacity * bank.reserve_soc / 100
    worth = bank.future_price * bank.efficiency**0.5
    energy = max(0.0, min(capacity, energy))

    def value_at(values: list[float], level: float) -> float:
        position = max(0.0, min(capacity, level)) / width
        index = min(int(position), points - 1)
        share = position - index
        return values[index] + share * (values[index + 1] - values[index])

    def best(
        level: float,
        slot: JointSlot,
        options: list[tuple[str, ...]],
        after: list[float],
        before: tuple[str, ...] | None = None,
    ) -> tuple[float, tuple[str, ...], float, float]:
        found: tuple[float, tuple[str, ...], float, float] | None = None
        for modes in options:
            new, _flows, cost = simulate(level, modes, slot, bank, inverters)
            total = cost + value_at(after, new)
            total += max(0.0, reserve - new) * slot.hours * _SHORTFALL_COST
            if before is not None:
                total += _SWITCH_COST * sum(a != b for a, b in zip(modes, before))
            if found is None or total < found[0] - _EPSILON:
                found = (total, modes, new, cost)
        assert found is not None  # holding everywhere is always possible
        return found

    options = [possible_modes(slot, bank) for slot in slots]
    values = [-index * width * worth for index in range(points + 1)]
    after: list[list[float]] = [values] * len(slots)
    for number in range(len(slots) - 1, 0, -1):
        after[number] = values
        values = [
            best(index * width, slots[number], options[number], values)[0]
            for index in range(points + 1)
        ]
    after[0] = values

    schedule, levels, total, level = [], [], 0.0, energy
    before = previous
    for number, slot in enumerate(slots):
        _value, before, level, cost = best(
            level, slot, options[number], after[number], before
        )
        schedule.append(before)
        levels.append(level)
        total += cost
    return JointResult(
        schedule[0], tuple(schedule), tuple(levels), total - level * worth
    )


def optimize_apart(
    energies: Sequence[float],
    slots: Sequence[JointSlot],
    bank: Bank,
    inverters: Sequence[Inverter],
    previous: tuple[str, ...] | None = None,
) -> JointResult:
    """Plan without sharing: every connection has an equal part of the battery.

    It may only take out what it put in. The limits are divided too, so that the
    battery never does more than it may.
    """
    count = len(inverters)
    own = replace(bank, capacity_kwh=bank.capacity_kwh / count)
    results = []
    for n in range(count):
        part = [
            JointSlot(
                slot.hours,
                (slot.sides[n],),
                slot.max_charge_kw / count,
                slot.max_discharge_kw / count,
            )
            for slot in slots
        ]
        before = None if previous is None else (previous[n],)
        results.append(optimize(energies[n], part, own, (inverters[n],), before))
    return JointResult(
        tuple(r.modes[0] for r in results),
        tuple(tuple(m[0] for m in row) for row in zip(*(r.schedule for r in results))),
        tuple(sum(row) for row in zip(*(r.energy for r in results))),
        sum(r.cost for r in results),
    )
