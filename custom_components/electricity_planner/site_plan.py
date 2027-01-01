"""The plan for a site where houses also have a battery of their own.

Pure calculation without Home Assistant imports. A private battery stands behind the
meter of one house and serves only that house. What it gives there, the shared battery
need not give, and may give to the other house.

Every battery is planned with the same engine, one after the other: the shared one with
what the private ones leave, a private one with what the shared one leaves. It is tried
with either of them first; the cheaper plan counts.

Two things are never allowed, in no house and not between the houses:
* the shared battery charges from the grid through a meter while a private battery there
  can give power: that one would see the import and empty itself into the shared one;
* the shared battery serves a house while a private battery there charges from the grid.

A house without a known price stays on its own grid: the shared battery rests there, and
a private battery there serves its house by itself and buys nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import product

from .joint_plan import (
    CHARGE,
    HOLD,
    SERVE,
    Bank,
    Inverter,
    JointResult,
    JointSlot,
    SideFlow,
    SideSlot,
    optimize,
    short_of,
    simulate,
)

# What can be controlled of a private battery; each includes the ones before it.
WATCH, REST, MAY_CHARGE, SETPOINT = "watch", "hold", "charge", "setpoint"
CONTROLS = (WATCH, REST, MAY_CHARGE, SETPOINT)
# A battery this close to its lowest level gives nothing more.
_EMPTY_KWH = 0.1
_EPSILON = 1e-6


@dataclass(frozen=True)
class Private:
    """A battery behind the meter of one house."""

    side: int
    bank: Bank
    inverter: Inverter
    control: str = WATCH
    # The user measured how it reacts to import, and accepts it.
    accepted: bool = False
    # False: switched off or in alarm, and proven at rest. It does nothing at all.
    working: bool = True
    # False: its level or power is not known. It may do anything.
    known: bool = True

    @property
    def lowest_kwh(self) -> float:
        """Return the energy that stays in it."""
        return self.bank.capacity_kwh * self.bank.reserve_soc / 100

    def modes(self) -> tuple[str, ...]:
        """Return what the planner may ask of it."""
        if self.control == WATCH:
            return (SERVE,)
        if self.control == REST:
            return (SERVE, HOLD)
        return (SERVE, HOLD, CHARGE)

    def can_rest(self) -> bool:
        """Return whether it can be kept from giving power."""
        return not self.working or (self.known and self.control != WATCH)

    def harmless(self, energy: float) -> bool:
        """Return whether a charge behind its meter is safe without control."""
        if not self.working or self.accepted:
            return True
        return self.known and energy <= self.lowest_kwh + _EMPTY_KWH


@dataclass(frozen=True)
class SiteFlows:
    """What all batteries do in one slot."""

    energy: float
    shared: tuple[SideFlow, ...]
    private_energy: tuple[float, ...]
    private: tuple[SideFlow, ...]
    cost: float


@dataclass(frozen=True)
class SitePlan:
    """The modes now, and the schedule behind them."""

    modes: tuple[str, ...]
    private_modes: tuple[str, ...]
    private_first: bool
    schedule: tuple[tuple[str, ...], ...]
    private_schedule: tuple[tuple[str, ...], ...]
    cost: float


def _one(slot: JointSlot, side: SideSlot, private: Private) -> JointSlot:
    """Return the slot as the private battery sees it."""
    return JointSlot(
        slot.hours,
        # Without the shared inverter the house still has its own battery.
        (replace(side, usable=True, own=True),),
        private.inverter.max_charge_kw,
        private.inverter.max_discharge_kw,
    )


def _idle(private: Private) -> bool:
    return not private.working or not private.known


def private_mode(private: Private, wanted: str, shared: str, energy: float) -> str:
    """Return the mode that goes together with what the shared battery does there."""
    controlled = private.control != WATCH and not private.accepted
    if shared == CHARGE and (controlled or not private.harmless(energy)):
        return CHARGE if wanted == CHARGE else HOLD  # it may take, never give
    if shared == SERVE and wanted == CHARGE:
        return SERVE
    return wanted


def shared_mode(privates: Sequence[tuple[Private, float]], wanted: str) -> str:
    """Return the mode of the shared battery that is safe behind this meter."""
    if wanted == CHARGE and any(
        not private.can_rest() and not private.harmless(energy)
        for private, energy in privates
    ):
        return HOLD
    return wanted


def _private_step(
    private: Private, energy: float, mode: str, slot: JointSlot, side: SideSlot
) -> tuple[float, SideFlow]:
    if _idle(private):
        return energy, SideFlow(0.0, 0.0, 0.0, 0.0, 0.0)
    after, (flow,), _cost = simulate(
        energy, (mode,), _one(slot, side, private), private.bank, (_bare(private),)
    )
    # The meter belongs to the house: it is counted once, with the shared battery.
    return after, replace(flow, import_kw=0.0, export_kw=0.0, short_kw=0.0)


def _bare(private: Private) -> Inverter:
    """Return its inverter without own use: that is already in the use of the house."""
    return replace(private.inverter, standby_kw=0.0)


def _with_own_use(
    slot: JointSlot, privates: Sequence[Private], inverters: Sequence[Inverter] = ()
) -> JointSlot:
    """Add what the inverters use themselves, which no battery serves, to each meter.

    The shared battery adds the use of its own inverter itself. A private one sees only
    its meter, so for it the shared ``inverters`` are added here too.
    """
    extra = [0.0] * len(slot.sides)
    for private in privates:
        if private.working:
            extra[private.side] += private.inverter.standby_kw
    for k, inverter in enumerate(inverters):
        extra[k] += inverter.standby_kw
    if not any(extra):
        return slot
    return replace(
        slot,
        sides=tuple(
            replace(side, car_kw=side.car_kw + kw) if kw else side
            for side, kw in zip(slot.sides, extra)
        ),
    )


def _plus(side: SideSlot, inverter: Inverter) -> SideSlot:
    """Return the side as a private battery sees it, beside the shared inverter."""
    return replace(side, car_kw=side.car_kw + inverter.standby_kw)


def _rest_of(side: SideSlot, flow: SideFlow) -> SideSlot:
    """Return what a private battery leaves of the use and the sun of its house."""
    return replace(
        side,
        load_kw=max(0.0, side.load_kw - flow.discharge_kw),
        solar_kw=max(0.0, side.solar_kw - flow.solar_charge_kw),
        # Its charge comes from the grid, never from the shared battery.
        car_kw=side.car_kw + flow.grid_charge_kw,
    )


def simulate_site(
    energy: float,
    private_energy: Sequence[float],
    modes: Sequence[str],
    private_modes: Sequence[str],
    slot: JointSlot,
    bank: Bank,
    inverters: Sequence[Inverter],
    privates: Sequence[Private],
    private_first: bool = True,
) -> SiteFlows:
    """Move every battery through one slot. Unsafe pairs of modes become safe ones.

    A load peak comes before the order of the batteries: when the shared one cannot take
    over every peak, a private battery first takes over that of its own house.
    """
    args = (modes, private_modes, slot, bank, inverters, privates)
    step = _simulate_site(energy, private_energy, *args, private_first)
    if private_first or not privates or not any(f.short_kw for f in step.shared):
        return step
    other = _simulate_site(energy, private_energy, *args, True)
    left, less = (sum(f.short_kw for f in s.shared) for s in (step, other))
    return other if less < left - _EPSILON else step


def _simulate_site(
    energy: float,
    private_energy: Sequence[float],
    modes: Sequence[str],
    private_modes: Sequence[str],
    slot: JointSlot,
    bank: Bank,
    inverters: Sequence[Inverter],
    privates: Sequence[Private],
    private_first: bool,
) -> SiteFlows:
    slot = _with_own_use(slot, privates)
    behind: list[list[int]] = [[] for _ in slot.sides]
    for n, private in enumerate(privates):
        behind[private.side].append(n)
    shared = tuple(
        (
            HOLD
            if slot.sides[k].buy_price is None
            else shared_mode(
                [(privates[n], private_energy[n]) for n in behind[k]], mode
            )
        )
        for k, mode in enumerate(modes)
    )
    own = [
        private_mode(private, private_modes[n], shared[private.side], private_energy[n])
        for n, private in enumerate(privates)
    ]
    energies, sides = list(private_energy), list(slot.sides)
    flows = [SideFlow(0.0, 0.0, 0.0, 0.0, 0.0) for _ in privates]

    def private_turn(n: int, side: SideSlot) -> SideSlot:
        before = energies[n]
        energies[n], flows[n] = _private_step(
            privates[n], before, own[n], slot, _plus(side, inverters[privates[n].side])
        )
        return _rest_of(side, flows[n])

    # The sun of a house fills its own battery first; a charge from the grid counts
    # before the shared battery looks at the limit of the meter.
    first = [
        private_first
        or sides[p.side].solar_kw > sides[p.side].load_kw
        or own[n] == CHARGE
        for n, p in enumerate(privates)
    ]
    for n, private in enumerate(privates):
        if first[n]:
            sides[private.side] = private_turn(n, sides[private.side])
    # A charge of a private battery ends at the limit of the meter, so there is no
    # load peak left that the shared battery would take over beside it.
    after, bank_flows, _cost = simulate(
        energy, shared, replace(slot, sides=tuple(sides)), bank, inverters
    )
    result = list(bank_flows)
    for n, private in enumerate(privates):
        if first[n]:
            continue
        k = private.side
        # Only the house: not a charge, a car or what an inverter uses itself.
        left = sides[k].load_kw - sides[k].solar_kw - result[k].discharge_kw
        side = replace(sides[k], load_kw=max(0.0, left), solar_kw=0.0)
        private_turn(n, side)
        given = flows[n].discharge_kw
        into = max(0.0, result[k].import_kw - given)
        short = short_of(into, slot.sides[k])
        result[k] = replace(result[k], import_kw=into, short_kw=short)
        sides[k] = replace(sides[k], load_kw=max(0.0, sides[k].load_kw - given))

    one_way = bank.efficiency**0.5
    taken = sum(f.discharge_kw for f in result) / one_way
    stored = sum(f.grid_charge_kw + f.solar_charge_kw for f in result) * one_way
    cost = bank.wear_cost * max(0.0, taken - stored) * slot.hours
    for side, flow in zip(slot.sides, result):
        if side.buy_price is None:  # see money_known
            cost -= flow.discharge_kw * bank.future_price * slot.hours
        else:
            cost += flow.import_kw * side.buy_price * slot.hours
        if side.sell_price is not None:
            cost -= flow.export_kw * side.sell_price * slot.hours
        cost += max(0.0, flow.import_kw - side.peak_kw) * side.peak_cost * slot.hours
    for private, flow in zip(privates, flows):
        out = flow.discharge_kw / private.bank.efficiency**0.5
        cost += out * private.bank.wear_cost * slot.hours
        if slot.sides[private.side].buy_price is None:
            cost -= flow.discharge_kw * private.bank.future_price * slot.hours
    return SiteFlows(after, tuple(result), tuple(energies), tuple(flows), cost)


def _worth(bank: Bank) -> float:
    return bank.future_price * bank.efficiency**0.5


def follow(
    energy: float,
    private_energy: Sequence[float],
    schedule: Sequence[Sequence[str]],
    private_schedule: Sequence[Sequence[str]],
    slots: Sequence[JointSlot],
    bank: Bank,
    inverters: Sequence[Inverter],
    privates: Sequence[Private],
    private_first: bool,
) -> tuple[float, list[SiteFlows]]:
    """Return the cost of a schedule, less the worth of what is left, and its flows."""
    total, flows, energies = 0.0, [], tuple(private_energy)
    for modes, own, slot in zip(schedule, private_schedule, slots):
        step = simulate_site(
            energy, energies, modes, own, slot, bank, inverters, privates, private_first
        )
        energy, energies = step.energy, step.private_energy
        total += step.cost
        flows.append(step)
    total -= energy * _worth(bank)
    for left, private in zip(energies, privates):
        total -= left * _worth(private.bank)
    return total, flows


def _known(slot: JointSlot) -> list[tuple[bool, bool]]:
    """Return which prices are known; hours with and without one are not mixed."""
    return [(s.buy_price is None, s.sell_price is None) for s in slot.sides]


def coarser(slots: Sequence[JointSlot], keep: int = 8) -> list[tuple[int, JointSlot]]:
    """Join later quarters to hours, so that a plan of two days stays quick.

    Returns (number of joined slots, slot).
    """
    result: list[tuple[int, JointSlot]] = []
    n = 0
    while n < len(slots):
        group = [slots[n]]
        while (
            n >= keep
            and n + len(group) < len(slots)
            and sum(s.hours for s in group) + slots[n + len(group)].hours <= 1.001
            and _known(slots[n + len(group)]) == _known(slots[n])
        ):
            group.append(slots[n + len(group)])
        hours = sum(s.hours for s in group)

        def mean(k: int, name: str) -> float | None:
            if getattr(group[0].sides[k], name) is None:
                return None
            return sum(getattr(s.sides[k], name) * s.hours for s in group) / hours

        if len(group) == 1:
            result.append((1, group[0]))
        else:
            sides = tuple(
                replace(
                    side,
                    **{
                        name: mean(k, name)
                        for name in (
                            "buy_price",
                            "sell_price",
                            "load_kw",
                            "solar_kw",
                            "car_kw",
                        )
                    },
                )
                for k, side in enumerate(group[0].sides)
            )
            result.append((len(group), replace(group[0], hours=hours, sides=sides)))
        n += len(group)
    return result


def plan_site(
    energy: float,
    private_energy: Sequence[float],
    slots: Sequence[JointSlot],
    bank: Bank,
    inverters: Sequence[Inverter],
    privates: Sequence[Private] = (),
    previous: tuple[str, ...] | None = None,
    previous_private: tuple[str, ...] | None = None,
) -> SitePlan:
    """Return the cheapest plan found for the shared battery and all private ones."""
    joined = coarser(slots)
    counts, slots = [count for count, _slot in joined], [
        slot for _count, slot in joined
    ]
    slots = [_safe(slot, n, privates, private_energy) for n, slot in enumerate(slots)]
    if not privates:
        plan = optimize(energy, slots, bank, inverters, previous)
        wide = _spread(plan.schedule, counts)
        return SitePlan(plan.modes, (), True, wide, ((),) * len(wide), plan.cost)
    best: SitePlan | None = None
    # The batteries are planned one after the other, so a charge that looks good for one
    # may cost more in the end. Without such charges is therefore tried too.
    ways = [privates]
    if any(CHARGE in private.modes() for private in privates):
        ways.append(
            [replace(p, control=REST) if CHARGE in p.modes() else p for p in privates]
        )
    for way, private_first in product(ways, (True, False)):
        found = _round(
            energy,
            private_energy,
            slots,
            bank,
            inverters,
            way,
            private_first,
            previous,
            previous_private,
        )
        if best is None or found.cost < best.cost - _EPSILON:
            best = found
    assert best is not None
    return replace(
        best,
        schedule=_spread(best.schedule, counts),
        private_schedule=_spread(best.private_schedule, counts),
    )


def _spread(
    schedule: Sequence[tuple[str, ...]], counts: Sequence[int]
) -> tuple[tuple[str, ...], ...]:
    return tuple(m for m, count in zip(schedule, counts) for _ in range(count))


def _safe(
    slot: JointSlot,
    number: int,
    privates: Sequence[Private],
    private_energy: Sequence[float],
) -> JointSlot:
    """Forbid a charge where a private battery cannot be kept at rest."""
    sides = list(slot.sides)
    for private, energy in zip(privates, private_energy):
        safe = private.can_rest() or (private.harmless(energy) and number == 0)
        if not (safe or private.accepted):
            sides[private.side] = replace(sides[private.side], may_charge=False)
    return replace(slot, sides=tuple(sides))


def _round(
    energy: float,
    private_energy: Sequence[float],
    slots: list[JointSlot],
    bank: Bank,
    inverters: Sequence[Inverter],
    privates: Sequence[Private],
    private_first: bool,
    previous: tuple[str, ...] | None,
    previous_private: tuple[str, ...] | None,
) -> SitePlan:
    """Plan the batteries one after the other, and once more with the result."""
    # To begin with: private batteries serve their house, as they do by themselves.
    own = [[SERVE] * len(privates) for _ in slots]
    schedule: tuple[tuple[str, ...], ...] = ((HOLD,) * len(inverters),) * len(slots)
    candidates = []
    plan: JointResult | None = None
    for turn in range(2):
        if turn or not private_first:
            _plan_privates(
                private_energy,
                slots,
                own,
                schedule if plan else ((HOLD,) * len(inverters),) * len(slots),
                energy,
                bank,
                inverters,
                privates,
                private_first,
                previous_private,
            )
        left = _left_by_privates(
            private_energy, slots, own, inverters, privates, private_first
        )
        plan = optimize(energy, left, bank, inverters, previous)
        schedule = plan.schedule
        cost, _flows = follow(
            energy,
            private_energy,
            schedule,
            own,
            slots,
            bank,
            inverters,
            privates,
            private_first,
        )
        candidates.append((cost, schedule, [tuple(row) for row in own]))
    cost, schedule, rows = min(candidates, key=lambda item: item[0])
    now = tuple(
        private_mode(p, rows[0][n], schedule[0][p.side], private_energy[n])
        for n, p in enumerate(privates)
    )
    return SitePlan(schedule[0], now, private_first, schedule, tuple(rows), cost)


def _left_by_privates(
    private_energy: Sequence[float],
    slots: Sequence[JointSlot],
    own: Sequence[Sequence[str]],
    inverters: Sequence[Inverter],
    privates: Sequence[Private],
    private_first: bool,
) -> list[JointSlot]:
    """Return the slots for the shared battery, after the private ones."""
    energies, result = list(private_energy), []
    for slot, modes in zip(slots, own):
        slot = _with_own_use(slot, privates)
        sides = list(slot.sides)
        for n, private in enumerate(privates):
            side = sides[private.side]
            energies[n], flow = _private_step(
                private,
                energies[n],
                modes[n],
                slot,
                _plus(side, inverters[private.side]),
            )
            sun = side.solar_kw > side.load_kw
            if not private_first and not sun and modes[n] != CHARGE:
                continue  # it only serves what the shared one leaves
            after = _rest_of(side, flow)
            if flow.discharge_kw > 0 and not private.accepted:
                # Were the shared battery to charge here, this one would have to rest.
                whole = side.load_if_charge_kw
                after = replace(
                    after, load_if_charge_kw=side.load_kw if whole is None else whole
                )
            if modes[n] == CHARGE:
                only = after.only or (SERVE, HOLD, CHARGE)
                after = replace(after, only=tuple(m for m in only if m != SERVE))
            sides[private.side] = after
        result.append(replace(slot, sides=tuple(sides)))
    return result


def _plan_privates(
    private_energy: Sequence[float],
    slots: Sequence[JointSlot],
    own: list[list[str]],
    schedule: Sequence[Sequence[str]],
    energy: float,
    bank: Bank,
    inverters: Sequence[Inverter],
    privates: Sequence[Private],
    private_first: bool,
    previous: tuple[str, ...] | None,
) -> None:
    """Plan every private battery with what the shared one leaves; changes ``own``."""
    _cost, flows = follow(
        energy,
        private_energy,
        schedule,
        own,
        slots,
        bank,
        inverters,
        privates,
        private_first,
    )
    for n, private in enumerate(privates):
        if _idle(private):
            continue
        k, seen = private.side, []
        for slot, step, modes in zip(slots, flows, schedule):
            slot = _with_own_use(slot, privates, inverters)
            side, flow = slot.sides[k], step.shared[k]
            others = [
                step.private[m]
                for m, other in enumerate(privates)
                if other.side == k and m != n
            ]
            for other in others:
                side = _rest_of(side, other)
            load = side.load_kw - flow.discharge_kw
            allowed = private.modes()
            if modes[k] == CHARGE and private.can_rest() and not private.accepted:
                allowed = tuple(m for m in allowed if m != SERVE)
            elif modes[k] == SERVE:
                allowed = tuple(m for m in allowed if m != CHARGE)
            seen.append(
                _one(
                    slot,
                    replace(
                        side,
                        load_kw=max(0.0, load),
                        car_kw=side.car_kw + flow.grid_charge_kw,
                        may_charge=True,
                        only=allowed,
                    ),
                    private,
                )
            )
        before = None if previous is None else (previous[n],)
        plan = optimize(
            private_energy[n], seen, private.bank, (_bare(private),), before
        )
        for row, modes in zip(own, plan.schedule):
            row[n] = modes[0]


class RestGuard:
    """Whether a private battery really rests, before and during a charge.

    For the orders to the real batteries: a wish to rest proves nothing, only the
    measured power does.
    """

    _QUIET_W, _QUIET_FOR = 100.0, timedelta(seconds=30)
    _GIVES_W, _GIVES_FOR = 300.0, timedelta(seconds=60)
    _PAUSE = timedelta(minutes=15)

    def __init__(self) -> None:
        self._quiet_since: datetime | None = None
        self._gives_since: datetime | None = None
        self._paused_until: datetime | None = None
        self.confirmed = False

    def update(self, asked: bool, gives_w: float | None, now: datetime) -> bool:
        """Return whether the shared battery may charge behind this meter now.

        ``asked``: the battery was told to rest. ``gives_w``: what it gives, None when
        that is not known.
        """
        if gives_w is None:
            self._quiet_since, self.confirmed = None, False
            return False
        self._gives_since = (
            (self._gives_since or now) if gives_w > self._GIVES_W else None
        )
        if gives_w > self._QUIET_W:
            self._quiet_since = None
        else:
            self._quiet_since = self._quiet_since or now
        if (
            self.confirmed
            and self._gives_since
            and (now - self._gives_since >= self._GIVES_FOR)
        ):
            self.confirmed, self._paused_until = False, now + self._PAUSE
        if not asked:
            self.confirmed = False
            return False
        paused = self._paused_until is not None and now < self._paused_until
        if (
            not paused
            and self._quiet_since
            and (now - self._quiet_since >= self._QUIET_FOR)
        ):
            self.confirmed = True
        return self.confirmed
