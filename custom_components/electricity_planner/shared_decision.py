"""What two houses do now with the battery they share.

Pure calculation: no Home Assistant, no clock, no file. ``decide`` takes what is known,
what the user filled in and its own small memory, and gives the targets of both houses.

The order is always the same:
1. what is missing decides first (``MISSING``);
2. then the limits (``house_limits``);
3. then a choice by hand (``follow_hand``);
4. then the money: nothing, charge, serve or both (``choose``).

Energy in the battery is counted in kWh DC above the reserve. Power is in W, AC side.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import permutations, product
from math import ceil, floor, inf, isfinite
from typing import NamedTuple

from .shared_types import (
    BatterySettings,
    HandChoice,
    HouseMemory,
    HouseSettings,
    HouseSlot,
    HouseSnapshot,
    HouseTarget,
    Input,
    Memory,
    Mode,
    PhaseTarget,
    PlannedFlow,
    Settings,
    Slot,
    Snapshot,
    TargetSet,
)

# Targets and limits are whole steps of this many W.
STEP_W = 50
# The import aim stays this far below the month peak.
PEAK_PART = 0.9
# A price that comes back must stay this long (s).
PRICE_BACK_S = 120.0
# The least time between two changes for money (s).
DWELL_S = 300.0
# The least time from the last set with "charge" to one with "sell", or back (s). Not for
# a pair that passes its test.
NEUTRAL_S = 190.0
# Both prices of a pair must be there this long without a gap (s).
PAIR_PRICE_S = 120.0
# A private battery rests when it does less than this (W), for this long (s).
REST_W, REST_S = 100.0, 30.0
# Less than this is the own use of a charger, not a car that charges (W).
CAR_W = 50.0
# A report may be this far in the future by rounding of clocks (s).
FUTURE_S = 5.0
# A choice that is kept is not given up for less than this (EUR per AC kWh).
KEEP = 0.01
QUARTER_S = 900.0
_TINY = 1e-9


# -- 1. what is missing ---------------------------------------------------------------
class Rule(NamedTuple):
    """One line of the table: how old it may be, and what happens without it."""

    max_age_s: float
    effect: str  # "safe", "hold" or "go on"
    valid: Callable[[float], bool] = isfinite


def _percent(value: float) -> bool:
    return 0.0 <= value <= 100.0


# The whole table of the contract. Only the level counts for both houses; a missing
# price gives "hold" too, see ``_price_rule``. Month peak: the allowed one counts.
MISSING = {
    "level": Rule(300.0, "safe", _percent),
    "meter": Rule(60.0, "safe"),
    "inverter": Rule(180.0, "safe"),
    "solar": Rule(300.0, "hold"),
    "car": Rule(300.0, "hold"),
    "private": Rule(300.0, "hold"),
    "private_level": Rule(300.0, "hold", _percent),
    "month_peak": Rule(26 * 3600.0, "go on"),
}


def reading(kind: str, source: Input | None) -> float | None:
    """Return the value of an input, None when it is missing, too old or impossible."""
    if source is None:
        return None
    value, age, rule = _finite(source.value), source.age_s, MISSING[kind]
    if value is None or not rule.valid(value):
        return None
    if age is not None and not -FUTURE_S <= age <= rule.max_age_s:
        return None
    return value


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if isfinite(value) else None


def _price(value: object, own: HouseSettings) -> float | None:
    """Return a buying or selling price, None when it is missing or not believable."""
    price = _finite(value)
    if price is None or not own.lowest_price <= price <= own.highest_price:
        return None
    return price


def _limit(value: object) -> float:
    """Return a limit; one that is not a number, or below zero, allows nothing."""
    return max(0.0, _finite(value) or 0.0)


@dataclass(frozen=True)
class Phase:
    """One phase now (W)."""

    use: float
    car: float
    aim: float
    max_charge: float
    max_discharge: float


@dataclass(frozen=True)
class Seen:
    """What is known of one house now, after the table of missing data."""

    status: str = "ok"  # "ok", "hold" or "safe"
    missing: tuple[str, ...] = ()
    unread: tuple[str, ...] = ()  # of these, all that is no price
    meter_known: bool = False
    use: float = 0.0  # without the shared battery; below zero with more sun than use
    car: float = 0.0
    given: float = 0.0  # by private batteries
    month_peak: float | None = None
    buy: float | None = None
    sell: float | None = None
    # A private battery that is not at rest, not empty and not off.
    private_active: bool = False
    phases: tuple[Phase, ...] = ()


def see(
    house: HouseSnapshot,
    settings: HouseSettings,
    slot: HouseSlot | None,
    memory: HouseMemory,
    tick: float,
) -> tuple[Seen, HouseMemory]:
    """Apply the table of missing data to one house."""
    missing: list[tuple[str, str]] = []  # (effect, name)

    def need(kind: str, source: Input | None, name: str) -> float:
        value = reading(kind, source)
        if value is None:
            missing.append((MISSING[kind].effect, source.name if source else name))
        return 0.0 if value is None else value

    meter = need("meter", house.meter_w, "meter")
    meter_known = not missing
    inverter = need("inverter", house.inverter_w, "inverter")
    if house.inverter_off:
        missing.append(("safe", house.inverter_w.name))
    use = meter - inverter

    if house.solar_w is not None:
        need("solar", house.solar_w, "sun")
    car = 0.0
    if house.car_w is not None or settings.has_car:
        car = max(0.0, need("car", house.car_w, f"car {settings.name}"))

    phases = []
    for number, limits in enumerate(settings.phases):
        if number >= len(house.phases):
            missing.append(("safe", f"phases {settings.name}"))
            break
        now = house.phases[number]
        phase_use = need("meter", now.meter_w, "meter") - need(
            "inverter", now.inverter_w, "inverter"
        )
        phase_car = 0.0
        if now.car_w is not None:
            phase_car = max(0.0, need("car", now.car_w, "car"))
        phases.append(
            Phase(
                phase_use,
                phase_car,
                min(
                    _limit(limits.import_limit_w),
                    _limit(limits.breaker_limit_w),
                    PEAK_PART * _limit(limits.allowed_month_peak_w),
                ),
                _limit(limits.max_charge_w),
                _limit(limits.max_discharge_w),
            )
        )
    if settings.phase_control and len(phases) == len(settings.phases) and phases:
        use = sum(phase.use for phase in phases)

    given, active, since = 0.0, False, []
    for number, battery in enumerate(settings.private):
        if number >= len(house.private):
            missing.append(("hold", battery.name))
            active = True
            since.append(None)
            continue
        state = house.private[number]
        if state.off:
            since.append(None)
            continue
        level = reading("private_level", state.level)
        power = reading("private", state.power_w)
        for value, source in ((level, state.level), (power, state.power_w)):
            if value is None:
                missing.append(("hold", source.name))
        before = memory.private_rest_since
        rests = power is not None and abs(power) < REST_W
        began = (before[number] if number < len(before) else None) if rests else None
        began = tick if rests and began is None else began
        since.append(began)
        given += max(0.0, -(power or 0.0))
        proven = began is not None and tick - began >= REST_S
        empty = level is not None and level <= battery.lowest_level
        active = active or not (proven or empty)

    month_peak = None
    if house.month_peak_w is not None:
        month_peak = reading("month_peak", house.month_peak_w)
        if month_peak is None:
            missing.append(("go on", house.month_peak_w.name))

    unread = tuple(name for effect, name in missing if effect != "go on")
    buy, memory = _price_rule(slot, settings, memory, tick)
    if buy is None:
        missing.append(("hold", f"price {settings.name}"))

    effects = {effect for effect, _name in missing}
    status = "safe" if "safe" in effects else "hold" if "hold" in effects else "ok"
    seen = Seen(
        status,
        tuple(name for _effect, name in missing),
        unread,
        meter_known,
        use,
        car,
        given,
        month_peak,
        buy,
        _price(slot.sell, settings) if slot else None,
        active,
        tuple(phases),
    )
    return seen, replace(memory, private_rest_since=tuple(since))


def _price_rule(
    slot: HouseSlot | None, own: HouseSettings, memory: HouseMemory, tick: float
) -> tuple[float | None, HouseMemory]:
    """Return the price, None until it was there for two minutes without a gap."""
    buy = _price(slot.buy, own) if slot else None
    if buy is None:
        return None, replace(memory, price_missing=True, price_back_since=None)
    if not memory.price_missing:
        return buy, replace(memory, price_back_since=None)
    since = memory.price_back_since
    since = tick if since is None else since
    if tick - since >= PRICE_BACK_S:
        return buy, replace(memory, price_missing=False, price_back_since=None)
    return None, replace(memory, price_back_since=since)


# -- 2. the limits --------------------------------------------------------------------
class Steps(NamedTuple):
    """Power that has one price: (EUR per AC kWh, W)."""

    price: float
    power: float


@dataclass(frozen=True)
class Limits:
    """What one house can do in this slot, after every limit (W)."""

    aim: float
    share_charge: float
    share_discharge: float
    # The load peak that the battery takes over, whatever the money says.
    peak: float
    # Without the car: what the battery may serve.
    base: float
    serve: float  # at most this, the peak included
    sell: float  # at most this, above the use
    surplus: float  # own sun that can be stored
    charge: float  # at most this from sun and grid together
    # The same, if a private battery that gives power now would rest.
    charge_if_rest: float
    # The month peak: above this import it gets higher, for so much per W.
    peak_from: float = inf
    peak_rate: float = 0.0


def aim_of(settings: HouseSettings, month_peak: float | None) -> float:
    """Return the import aim: the lowest of the three limits of a house."""
    allowed = _limit(settings.allowed_month_peak_w)
    return min(
        _limit(settings.import_limit_w),
        _limit(settings.breaker_limit_w),
        PEAK_PART * max(allowed, month_peak or 0.0),
    )


def shares(settings: Settings) -> tuple[tuple[float, float], ...]:
    """Return the largest charge and discharge of each house. They never change."""
    battery = settings.battery
    first = min(1.0, _limit(battery.first_part))
    result = []
    for house, part in ((settings.first, first), (settings.second, 1.0 - first)):
        charge = min(_limit(house.max_charge_w), part * _limit(battery.charge_limit_w))
        discharge = min(
            _limit(house.max_discharge_w),
            part
            * _limit(battery.discharge_limit_w)
            * min(1.0, _limit(battery.lowest_discharge_efficiency)),
        )
        result.append((_down(charge), _down(discharge)))
    return tuple(result)


def house_limits(
    seen: Seen,
    settings: HouseSettings,
    share: tuple[float, float],
    usual_peak: float,
    quarter: tuple[float, float | None],
    past_quarter: bool,
) -> Limits:
    """Cut everything that this house could do to its limits, before any money.

    ``usual_peak``: the import that the month reaches anyway. ``quarter``: the part of
    this quarter that is still to come, and its mean import so far.
    """
    charge_share, discharge_share = share
    aim = aim_of(settings, seen.month_peak)
    base = seen.use - seen.car
    phases, control = seen.phases, settings.phase_control
    over = max(0.0, base - aim)
    serve = min(max(0.0, base), discharge_share)
    headroom = aim - seen.use
    storable = charge_share
    room_to_sell = discharge_share
    if phases and control:
        needs = [min(max(0.0, p.use - p.car), p.max_discharge) for p in phases]
        serve = min(serve, sum(needs))
        over = max(over, sum(max(0.0, p.use - p.car - p.aim) for p in phases))
        headroom = min(
            headroom,
            sum(max(0.0, min(p.max_charge, p.aim - p.use)) for p in phases),
        )
        storable = min(storable, sum(p.max_charge for p in phases if p.use < 0))
        room_to_sell = min(room_to_sell, sum(p.max_discharge for p in phases))
    elif phases:
        # Equal parts: the fullest phase decides for all three.
        count = len(phases)
        over = max(over, *(count * (p.use - p.car - p.aim) for p in phases))
        headroom = min(headroom, *(count * (p.aim - p.use) for p in phases))
        # For own sun too, and for the limit that is asked.
        charge_share = max(0.0, min(charge_share, headroom))
        storable = min(storable, charge_share)
    peak = min(over, serve)

    # The month peak: what is reached, or comes anyway, costs nothing more.
    peak_from, rate = inf, _limit(settings.peak_price) / 1000
    buy_up_to = aim
    if rate > 0:
        reached = seen.month_peak
        if reached is None:
            reached = _limit(settings.allowed_month_peak_w)
        level = max(reached, usual_peak)
        left, mean = quarter
        peak_from = level
        if mean is not None and left > 0:
            peak_from = max(0.0, (level - (1.0 - left) * mean) / left)
        if past_quarter:
            peak_from = min(peak_from, level)
        else:
            rate *= left
        buy_up_to = min(aim, level, peak_from)
    headroom = min(headroom, buy_up_to - seen.use)

    # What a private battery gives is no sun.
    surplus = max(0.0, -seen.use - seen.given)
    surplus = min(surplus, storable)
    selling = (
        settings.sell_from_battery
        and seen.sell is not None
        and seen.car <= CAR_W
        and _limit(settings.export_limit_w) > 0
    )
    sell = 0.0
    if selling:
        sell = min(
            room_to_sell - max(0.0, base),
            _limit(settings.export_limit_w) + min(0.0, seen.use),
        )
    charge = 0.0 if over > 0 else max(0.0, min(charge_share, headroom))
    at_rest = 0.0 if over > 0 else max(0.0, min(charge_share, headroom - seen.given))
    return Limits(
        aim,
        charge_share,
        discharge_share,
        peak,
        max(0.0, base),
        serve,
        max(0.0, sell),
        surplus,
        charge,
        at_rest,
        peak_from,
        rate,
    )


@dataclass(frozen=True)
class Kept:
    """The plan in the memory: what was chosen, and for which prices and limits."""

    modes: tuple[Mode | None, ...] = (None, None)
    because: tuple[object, ...] = (None, None)
    # Whether energy went in at one house and out at the other.
    pair: bool = False
    # Per house: since when the buying and the selling price are there without a gap.
    since: tuple[tuple[float | None, float | None], ...] = ((None, None), (None, None))
    # Per house: the choice by hand that has reached its level.
    done: tuple[HandChoice | None, ...] = (None, None)


# -- both at once: everything about this pair is here ---------------------------------
# What may be tried in one moment: (buying, selling). With energy in at one house and out
# at the other, sun alone and use alone are tried too.
ONE_WAYS = ((True, False), (False, True))
PAIR_WAYS = (*ONE_WAYS, (True, True), (False, False))


class PairGap(NamedTuple):
    """Per house: whether "charge" and "sell" are long enough after the other one."""

    may_buy: tuple[bool, ...] = (True, True)
    may_sell: tuple[bool, ...] = (True, True)

    def holds_back(self, k: int, mode: Mode) -> bool:
        """Return whether this mode comes too soon in this house."""
        return (mode == "sell" and not self.may_sell[k]) or (
            mode == "charge" and not self.may_buy[k]
        )

    def waits(self, choice: Choice) -> bool:
        """Return whether a choice comes too soon; a tested pair never does."""
        if choice.pair and {"charge", "sell"} <= set(choice.modes):
            return False
        return any(self.holds_back(k, mode) for k, mode in enumerate(choice.modes))


def pair_gap(tick: float, pasts: Sequence[HouseMemory]) -> PairGap:
    """Return what may begin now. What a house did in the last set may go on."""

    def over(*times: float | None) -> bool:
        return all(time is None or tick - time >= NEUTRAL_S for time in times)

    sold = over(*(past.last_sell_at for past in pasts))
    bought = over(*(past.last_charge_at for past in pasts))
    return PairGap(
        tuple(sold or past.mode == "charge" for past in pasts),
        tuple(bought or past.mode == "sell" for past in pasts),
    )


def _prices_since(
    slot: Slot | None, settings: Settings, kept: Kept, tick: float
) -> tuple[tuple[float | None, float | None], ...]:
    """Return since when each price is there, None for one that is missing."""
    result = []
    for name, (bought, sold) in zip(("first", "second"), kept.since):
        side, own = getattr(slot, name) if slot else None, getattr(settings, name)
        times = []
        for price, since in (
            (_price(side.buy, own) if side else None, bought),
            (_price(side.sell, own) if side else None, sold),
        ):
            times.append(None if price is None else tick if since is None else since)
        result.append((times[0], times[1]))
    return tuple(result)


def _flow_prices(
    side: Side, charge: float, discharge: float
) -> list[tuple[float | None, bool]]:
    """Return the real prices of a planned flow, and whether each is there for long.

    Own sun costs what selling it would bring. Energy that is used replaces buying.
    """
    seen, limits = side.seen, side.limits
    buy, sell = (seen.buy, side.long_known[0]), (seen.sell, side.long_known[1])
    sun, used = min(charge, limits.surplus), min(discharge, limits.base)
    parts = ((sun, sell), (charge - sun, buy), (used, buy), (discharge - used, sell))
    return [price for power, price in parts if power > 1.0]


def _asked(sides: Sequence[Side], choice: Choice) -> tuple[tuple[float, float], ...]:
    """Return the planned W in and out of each house, after rounding."""
    return tuple(
        _flows(side, mode, into, out, False)[:2]
        for side, mode, into, out in zip(
            sides, choice.modes, choice.charge, choice.discharge
        )
    )


def _one_way(flows: Sequence[tuple[float, float]]) -> bool:
    return not (any(into for into, _out in flows) and any(out for _into, out in flows))


def _verdict(scene: Scene, choice: Choice, one_way: float) -> str:
    """Judge a pair: "yes", "no", or "later" when only the prices are too new."""
    given = sum(out for _into, out in choice.flows) * scene.hours / 1000
    if choice.score - one_way < scene.losses.margin * given - _TINY:
        return "no"
    into: list[tuple[float | None, bool]] = []
    out: list[tuple[float | None, bool]] = []
    for side, (charge, discharge) in zip(scene.sides, choice.flows):
        into += _flow_prices(side, charge, 0.0)
        out += _flow_prices(side, 0.0, discharge)
    costs = [price for price, _long in into if price is not None]
    brings = [price for price, _long in out if price is not None]
    if len(costs) < len(into) or len(brings) < len(out) or not (costs and brings):
        return "no"
    if min(brings) - max(costs) < scene.losses.margin - _TINY:
        return "no"
    return "yes" if all(long for _price, long in into + out) else "later"


def _settle(scene: Scene, choice: Choice, buying: bool, selling: bool) -> Choice | None:
    """Round a pair to the powers that are really asked, and keep them in the battery.

    Together they never raise a full battery, and never take from the reserve, except
    for a load peak.
    """
    sides, losses = scene.sides, scene.losses
    i = next(k for k, power in enumerate(choice.charge) if power > 0)
    j = next(k for k, power in enumerate(choice.discharge) if power > 0)
    if i == j:
        return None
    giver, kwh = sides[j], scene.hours / 1000
    full = sum(energy for _worth, energy in scene.worth)
    taker = sides[i]
    buys = buying and taker.may_charge
    most_in = taker.limits.charge if buys else taker.limits.surplus
    sale = choice.discharge[j] > giver.limits.base + 1.0
    chosen = choice.discharge[j] > giver.peak + _TINY  # more than a load peak
    most_out = giver.limits.base + giver.limits.sell if sale else giver.limits.serve
    asked = choice.charge[i], choice.discharge[j]
    tries_in = [asked[0], min(_up(asked[0]), max(asked[0], most_in))]
    tries_out = [asked[1]]
    if chosen:
        tries_out.append(min(_up(asked[1]), max(asked[1], most_out)))
        if sale:
            tries_out[0] = float(_down(asked[1]))
    best = None
    for charge, discharge in product(tries_in, tries_out):
        while charge > 0 and discharge > 0:
            powers = [(0.0, 0.0), (0.0, 0.0)]
            powers[i], powers[j] = (charge, 0.0), (0.0, discharge)
            modes = tuple(
                _mode(side, role, *power)
                for side, role, power in zip(sides, choice.roles, powers)
            )
            flows = tuple(
                _flows(side, mode, *power, True)[:2]
                for side, mode, power in zip(sides, modes, powers)
            )
            into, out = flows[i][0], flows[j][1]
            if into <= 0 or out <= 0:
                break
            after = scene.stock + (into * losses.into - out / losses.out) * kwh
            if after > full + _TINY:
                charge -= STEP_W
            elif chosen and after < -_TINY:
                discharge -= STEP_W
            else:
                score = _score(scene, *zip(*flows))
                if best is None or score > best.score + _TINY:
                    best = replace(
                        choice,
                        charge=tuple(power[0] for power in powers),
                        discharge=tuple(power[1] for power in powers),
                        modes=modes,
                        score=score,
                        pair=True,
                        flows=flows,
                    )
                break
    return best


# -- by hand ---------------------------------------------------------------------------
NOT_AT_REST = "the private battery is not at rest"


@dataclass(frozen=True)
class Hand:
    """A choice by hand of one house, after the limits."""

    mode: Mode
    power: float  # W, AC side, the use of the house included for "sell"
    limits: Limits
    paused: str = ""  # why it cannot be followed now


def _hand_wishes(
    snapshot: Snapshot, settings: Settings, kept: Kept, level: float | None
) -> tuple[list[HandChoice | None], tuple[HandChoice | None, ...]]:
    """Return the choices that count, and the ones that have reached their level.

    One that reached its level stays ended, also when the level moves back.
    """
    battery, wishes, done = settings.battery, [], []
    for house, own, before in zip(
        (snapshot.first, snapshot.second), (settings.first, settings.second), kept.done
    ):
        wish = house.by_hand
        ended = wish is not None and wish == before
        if wish is not None and level is not None:
            target = _finite(wish.level)
            if target is None:
                ended = True
            elif wish.mode == "charge":
                ended = ended or level >= min(target, battery.highest_level)
            else:
                ended = ended or level <= max(target, battery.reserve_level)
        done.append(wish if ended else None)
        off = wish is not None and wish.mode == "sell" and not own.sell_from_battery
        wishes.append(None if ended or off else wish)
    if {wish.mode for wish in wishes if wish} == {"charge", "sell"}:
        wishes = [wish if wish and wish.mode == "charge" else None for wish in wishes]
    return wishes, tuple(done)


def _by_hand(wish: HandChoice, side: Side, limits: Limits) -> Hand:
    """Cut a choice by hand to its limits, or say why it pauses.

    ``limits``: of this house, as if no price were missing and no month peak had one.
    """
    seen, power = side.seen, 0.0
    highest = inf if wish.highest_w is None else _limit(wish.highest_w)
    if wish.mode == "charge":
        power = float(_down(min(limits.charge, highest - seen.use)))
        limits = replace(limits, aim=min(limits.aim, highest))
    elif (sale := min(limits.sell, highest + min(0.0, seen.use))) >= STEP_W:
        power = limits.base + sale
        limits = replace(limits, sell=sale)
    trial = replace(side, limits=limits)
    if power > 0 and side.per_phase:
        rows = _per_phase(
            trial,
            wish.mode,
            power * (wish.mode == "charge"),
            power * (wish.mode == "sell"),
            power,
            0.0,
        )[0]
        if wish.mode == "charge":
            works = any(row.max_charge_w for row in rows)
        else:
            works = sum(row.grid_target_w for row in rows) < 0
        power *= works
    if seen.unread:
        paused = f"missing or too old: {', '.join(dict.fromkeys(seen.unread))}"
    elif limits.peak > 0:
        paused = "the load above the import aim goes first"
    elif seen.car > CAR_W:
        paused = "a car is charging"
    elif power <= 0:
        paused = "the limits of this house leave no room for it"
    elif wish.mode == "charge" and not side.may_charge:
        paused = NOT_AT_REST
    else:
        paused = ""
    return Hand(wish.mode, 0.0 if paused else power, limits, paused)


def _agrees(scene: Scene, hands: Sequence[Hand | None], choice: Choice) -> bool:
    """Return whether a choice for money of one house may go beside one by hand.

    The opposite direction only when the price where the energy goes out is high enough.
    A load peak always may.
    """
    for k, hand in enumerate(hands):
        if hand is None or hand.power <= 0:
            continue
        side, other = scene.sides[k], scene.sides[1 - k]
        into, out = choice.charge[1 - k], choice.discharge[1 - k]
        if hand.mode == "charge":
            if out <= other.peak + _TINY:
                continue
            costs = _flow_prices(side, hand.power, 0.0)
            brings = _flow_prices(other, 0.0, out)
        else:
            if into <= 0:
                continue
            costs = _flow_prices(other, into, 0.0)
            brings = _flow_prices(side, 0.0, hand.power)
        prices = costs + brings
        if any(price is None or not long for price, long in prices):
            return False
        losses = scene.losses
        least = max((price for price, _long in costs), default=inf)
        least = least / losses.into / losses.out + losses.wear + losses.margin
        if min((price for price, _long in brings), default=-inf) < least - _TINY:
            return False
    return True


def follow_hand(
    scene: Scene, hands: Sequence[Hand | None], gap: PairGap
) -> tuple[Choice, bool, list[Hand | None]]:
    """Return the choice of both houses with the choices by hand in it."""
    hands = list(hands)
    # Beside a choice by hand the opposite one is tested by ``_agrees``, and needs no
    # interval when it passes.
    words = [hand.mode if hand and hand.power > 0 else None for hand in hands]
    beside = PairGap(
        tuple(may or words[1 - k] == "sell" for k, may in enumerate(gap.may_buy)),
        tuple(may or words[1 - k] == "charge" for k, may in enumerate(gap.may_sell)),
    )

    def money(blocked: Mode | None = None) -> tuple[Choice, bool]:
        return choose(
            scene,
            beside,
            lambda choice: blocked not in choice.modes
            and _agrees(scene, hands, choice),
        )

    choice, waits = money()
    for k, hand in enumerate(hands):
        if hand is None or hand.power <= 0 or not gap.holds_back(k, hand.mode):
            continue
        opposite: Mode = "sell" if hand.mode == "charge" else "charge"
        if opposite in choice.modes:
            continue  # the pair of both passed its test
        ended = "sold" if opposite == "sell" else "bought"
        text = f"the battery {ended} less than {NEUTRAL_S:.0f} s ago"
        hands[k] = replace(hand, power=0.0, paused=text)
        # Until then nobody does what it waits for.
        choice, waits = money(opposite)
    charge, discharge = list(choice.charge), list(choice.discharge)
    modes = list(choice.modes)
    for k, hand in enumerate(hands):
        if hand is not None and hand.power > 0:
            modes[k] = hand.mode
            charge[k] = hand.power if hand.mode == "charge" else 0.0
            discharge[k] = hand.power if hand.mode == "sell" else 0.0
    choice = replace(
        choice, charge=tuple(charge), discharge=tuple(discharge), modes=tuple(modes)
    )
    return choice, waits, hands


# -- 3. the worth of what is in the battery -------------------------------------------
@dataclass(frozen=True)
class Losses:
    """kWh DC per kWh AC and back, and what giving costs."""

    into: float
    out: float
    wear: float
    margin: float

    def cost(self, price: float) -> float:
        """Return what a kWh DC costs that is bought for this price."""
        return price / self.into

    def worth(self, price: float) -> float:
        """Return what a kWh DC brings that is given at this price."""
        return (price - self.wear) * self.out


def losses_of(battery: BatterySettings) -> Losses:
    """Return the losses for money. Nonsense in the settings never divides by zero."""

    def part(value: float) -> float:
        return min(1.0, max(0.01, _finite(value) or 0.01))

    return Losses(
        part(battery.charge_efficiency),
        part(battery.battery_efficiency) * part(battery.discharge_efficiency),
        _finite(battery.wear_cost) or 0.0,
        _limit(battery.margin),
    )


# The worth of each next kWh in the battery, falling: (EUR per kWh DC, kWh DC).
Worth = list[tuple[float, float]]


def earlier(
    after: Worth, uses: Worth, sources: Worth, room: float
) -> tuple[float, Worth]:
    """Return the worth at the start of a slot, from the worth at its end.

    That is the worth of an empty stock (EUR), and of each next kWh.

    With so much in the battery, the best uses are filled first: of this slot and of
    later. A source that costs less than a use replaces stock; so it is a use of stock
    itself, "not buying", and everything moves up by what the sources can give.
    """
    steps = sorted(
        (step for step in (*after, *uses, *sources) if step[1] > _TINY),
        key=lambda step: -step[0],
    )
    skip = sum(energy for _cost, energy in sources)
    empty = -sum(cost * energy for cost, energy in sources)
    result: Worth = []
    for price, energy in steps:
        gone = min(skip, energy)
        skip -= gone
        empty += gone * price
        energy = min(energy - gone, room)
        if energy <= _TINY:
            continue
        room -= energy
        if result and abs(result[-1][0] - price) < _TINY:
            result[-1] = (price, result[-1][1] + energy)
        else:
            result.append((price, energy))
    return empty, result


def better(*ways: tuple[float, Worth]) -> Worth:
    """Return the worth when at every level the best of these ways can be taken.

    Between two levels where the ways differ, the time is divided over both of them.
    """
    lines = []
    for total, steps in ways:
        line, at = [(0.0, total)], 0.0
        for price, energy in steps:
            at, total = at + energy, total + price * energy
            line.append((at, total))
        lines.append(line)
    points: dict[float, float] = {}
    for line in lines:
        places = [1] * len(lines)
        for at, total in line:
            for n, other in enumerate(lines):
                while places[n] < len(other) - 1 and other[places[n]][0] < at:
                    places[n] += 1
                (low, start), (high, end) = other[places[n] - 1], other[places[n]]
                part = min(1.0, (at - low) / (high - low)) if high > low else 0.0
                total = max(total, start + part * (end - start))
            points[at] = total
    hull: list[tuple[float, float]] = []
    for at, total in sorted(points.items()):
        if hull and at - hull[-1][0] < _TINY:
            continue
        while len(hull) > 1 and (hull[-1][1] - hull[-2][1]) * (at - hull[-1][0]) <= (
            total - hull[-1][1]
        ) * (hull[-1][0] - hull[-2][0]):
            hull.pop()
        hull.append((at, total))
    return [
        ((b[1] - a[1]) / (b[0] - a[0]), b[0] - a[0]) for a, b in zip(hull, hull[1:])
    ]


@dataclass(frozen=True)
class Ahead:
    """What is expected of one house in one later slot (W), private batteries served."""

    use: float  # the whole meter, without the shared battery
    base: float  # of it, without the car
    may_buy: bool


def expect(
    slots: Sequence[Slot],
    name: str,
    settings: HouseSettings,
    house: HouseSnapshot,
    losses: Losses,
) -> list[Ahead]:
    """Return the expected use. A private battery does what it does by itself."""
    stock = []
    for battery, state in zip(settings.private, house.private):
        level = reading("private_level", state.level)
        if state.off or level is None:
            continue
        size = _limit(battery.capacity_kwh)
        stock.append([battery, size * (level - battery.lowest_level) / 100])
    result = []
    for slot in slots:
        side: HouseSlot = getattr(slot, name)
        hours = _hours(slot)
        net = (_finite(side.load_w) or 0.0) - (_finite(side.solar_w) or 0.0)
        may_buy = True
        for item in stock:
            battery, energy = item
            energy = max(0.0, energy)
            if energy > 0.1 and not battery.can_rest:
                may_buy = False
            room = _limit(battery.capacity_kwh) * (1 - battery.lowest_level / 100)
            if net > 0:
                gives = min(net, _limit(battery.max_discharge_w))
                gives = min(gives, energy * losses.out * 1000 / hours)
                energy -= gives * hours / 1000 / losses.out
                net -= gives
            else:
                takes = min(-net, _limit(battery.max_charge_w))
                left = max(0.0, room - energy)
                takes = min(takes, left / losses.into * 1000 / hours)
                energy += takes * hours / 1000 * losses.into
                net += takes
            item[1] = energy
        car = max(0.0, _finite(side.car_w) or 0.0)
        result.append(Ahead(net + car, net, may_buy))
    return result


def stock_worth(
    slots: Sequence[Slot],
    houses: Sequence[tuple[str, HouseSettings, tuple[float, float], float | None]],
    ahead: Sequence[Sequence[Ahead]],
    usual: Sequence[float],
    losses: Losses,
    left_value: float,
    room: float,
) -> Worth:
    """Return what each next kWh above the reserve is worth at the end of this slot."""
    worth: Worth = [(left_value, room)]
    peak_hours = []
    for (_name, settings, _share, peak), use in zip(houses, ahead):
        aim = aim_of(settings, peak)
        peak_hours.append(
            sum(_hours(s) for s, a in zip(slots, use) if a.base > aim) or 1.0
        )
    for index in range(len(slots) - 1, -1, -1):
        slot = slots[index]

        def way(buying: Sequence[bool], selling: Sequence[bool]) -> tuple[float, Worth]:
            uses, sources = [], []
            for k, (name, settings, share, peak) in enumerate(houses):
                out, into = _later_steps(
                    slot,
                    getattr(slot, name),
                    settings,
                    share,
                    aim_of(settings, None if slot.next_month else peak),
                    usual[k],
                    ahead[k][index],
                    peak_hours[k],
                    losses,
                    buying[k],
                    selling[k],
                )
                uses.append(out)
                sources.append(into)
            # Both at once needs the margin: a source that misses it replaces nothing.
            margin = losses.margin * losses.out
            for k in range(len(houses)):
                best = max(
                    (w for j, u in enumerate(uses) if j != k for w, _q in u),
                    default=-inf,
                )
                sources[k] = [
                    (best if cost < best < cost + margin else cost, energy)
                    for cost, energy in sources[k]
                ]
            return earlier(worth, sum(uses, []), sum(sources, []), room)

        sides: list[HouseSlot] = [getattr(slot, name) for name, *_rest in houses]
        buys = [_price(side.buy, own) for side, (_, own, *_) in zip(sides, houses)]
        sales = [
            (
                _price(side.sell, settings)
                if settings.sell_from_battery and buy is not None
                else None
            )
            for side, buy, (_name, settings, *_rest) in zip(sides, buys, houses)
        ]
        every, none = [True] * len(houses), [False] * len(houses)

        def pays(buy: float | None, sale: float | None) -> bool:
            return None not in (buy, sale) and losses.cost(buy) < losses.worth(sale)

        if any(pays(buy, sale) for buy in buys for sale in sales):
            # Buying and selling both pay: all houses do the one or the other, or one
            # house buys while the other one sells.
            ways = [way(every, none), way(none, every)]
            for i, j in permutations(range(len(houses)), 2):
                if pays(buys[i], sales[j]) and (
                    sales[j] - buys[i] >= losses.margin - _TINY
                ):
                    ways.append(
                        way([k == i for k in range(2)], [k == j for k in range(2)])
                    )
            worth = better(*ways)
        else:
            worth = way(every, every)[1]
    return worth


def _later_steps(
    slot: Slot,
    side: HouseSlot,
    settings: HouseSettings,
    share: tuple[float, float],
    aim: float,
    usual: float,
    now: Ahead,
    peak_hours: float,
    losses: Losses,
    buying: bool,
    selling: bool,
) -> tuple[Worth, Worth]:
    """Return the uses and the sources of one house in a later slot (per kWh DC).

    The use of the house comes first, and a sale is only what the share and the export
    limit leave beside it. So no kWh is both used and sold.
    """
    hours = _hours(slot)
    buy, sell = _price(side.buy, settings), _price(side.sell, settings)
    if buy is None:
        return [], []
    free, rate = aim, _limit(settings.peak_price)
    if rate > 0:
        free = min(aim, max(0.0, now.use) if slot.next_month else usual)
    serve = min(max(0.0, now.base), share[1])
    above = min(serve, max(0.0, now.base - aim))
    out = [Steps(buy + rate / peak_hours, above), Steps(buy, serve - above)]
    if selling and settings.sell_from_battery and sell is not None:
        export = _limit(settings.export_limit_w) + min(0.0, now.use)
        if now.use - now.base <= CAR_W:
            out.append(Steps(sell, min(share[1] - serve, export)))
    surplus = min(max(0.0, -now.use), share[0])
    into = []
    if surplus > 0 and sell is not None:
        into.append(Steps(sell, surplus))
    if buying and now.may_buy and (surplus <= 0 or sell is not None):
        into.append(Steps(buy, min(share[0], free - now.use) - surplus))
    return (
        [
            (losses.worth(s.price), s.power * hours / 1000 / losses.out)
            for s in _in_order(out, falling=True)
            if losses.worth(s.price) > 0
        ],
        [
            (losses.cost(s.price), s.power * hours / 1000 * losses.into)
            for s in _in_order(into, falling=False)
        ],
    )


def _in_order(steps: Iterable[Steps], falling: bool) -> list[Steps]:
    """Return steps whose prices only fall (or rise), in the order of the meter.

    The use of the house comes before a sale, and the sun before the grid. Where the
    later step is the better one, both can only be had together, at the mean price.
    """
    result: list[Steps] = []
    for step in steps:
        if step.power <= _TINY:
            continue
        while result and (
            step.price > result[-1].price if falling else step.price < result[-1].price
        ):
            last = result.pop()
            power = last.power + step.power
            price = (last.price * last.power + step.price * step.power) / power
            step = Steps(price, power)
        result.append(step)
    return result


# -- 4. the money ---------------------------------------------------------------------
@dataclass(frozen=True)
class Side:
    """One house in the comparison."""

    seen: Seen
    limits: Limits
    peak: float  # W that is taken over in every choice
    may_charge: bool
    keep: Mode | None = None  # its mode may not change for money now
    per_phase: bool = False
    # Whether its buying and its selling price are there long enough for a pair.
    long_known: tuple[bool, bool] = (True, True)
    by_hand: bool = False  # a choice by hand counts here, also while it is paused


@dataclass(frozen=True)
class Choice:
    """One way to use the battery now: W into and out of it in each house."""

    roles: tuple[str, ...]
    charge: tuple[float, ...]
    discharge: tuple[float, ...]
    modes: tuple[Mode, ...]
    score: float  # EUR, higher is better; only differences have a meaning
    # Energy in at one house and out at the other, tested: then also the planned W in and
    # out of each house, after rounding.
    pair: bool = False
    flows: tuple[tuple[float, float], ...] = ()

    @property
    def both(self) -> bool:
        """Return whether energy goes in at one house and out at another."""
        return any(self.charge) and any(self.discharge)


@dataclass(frozen=True)
class Scene:
    """Everything that is the same for every choice."""

    sides: tuple[Side, ...]
    worth: Worth
    stock: float  # kWh DC above the reserve; below zero under it
    hours: float
    losses: Losses
    too_full: bool = False  # measured above the highest level: nothing goes in
    empty: bool = False  # measured at the lowest level: nothing goes out

    def value(self, stock: float) -> float:
        """Return the worth of this much in the battery."""
        if stock <= 0 or not self.worth:
            # What is missing of the reserve counts like the first kWh above it.
            return stock * (self.worth[0][0] if self.worth else 0.0)
        total = 0.0
        for price, energy in self.worth:
            part = min(stock, energy)
            total += part * price
            stock -= part
            if stock <= 0:
                return total
        return total + stock * self.worth[-1][0]


def _amounts(
    scene: Scene, roles: Sequence[str], peaks: bool, buy: bool, sell: bool, extra: float
) -> tuple[list[float], list[float]]:
    """Return the best W in and out for these roles.

    All uses, now and later, take from all sources, the best pair first. A use must
    bring ``extra`` more than it costs.
    """
    losses, hours = scene.losses, scene.hours
    uses: list[tuple[float, float, int]] = []
    sources: list[tuple[float, float, int]] = []
    stock = scene.stock
    for k, (side, role) in enumerate(zip(scene.sides, roles)):
        seen, limits = side.seen, side.limits
        peak = side.peak if peaks else 0.0
        stock -= peak * hours / 1000 / losses.out
        if role == "out" and seen.buy is not None:
            kept = KEEP if side.keep in ("serve", "sell") else 0.0
            above = max(0.0, seen.use - peak - limits.peak_from)
            above = min(above, limits.serve - peak)
            steps = [
                Steps(seen.buy + limits.peak_rate * 1000 / hours, above),
                Steps(seen.buy, limits.serve - peak - above),
            ]
            # A sale only after the whole use, or the meter would not go below zero.
            if sell and seen.sell is not None and limits.serve >= limits.base - _TINY:
                steps.append(Steps(seen.sell, limits.sell))
            for price, power in _in_order(steps, falling=True):
                worth = losses.worth(price + kept - extra)
                if losses.worth(price + kept) > 0:
                    uses.append((worth, power * hours / 1000 / losses.out, k))
        if role == "in" and seen.buy is not None:
            kept = KEEP if side.keep == "charge" else 0.0
            steps = []
            if limits.surplus > 0 and seen.sell is not None:
                steps.append(Steps(seen.sell, limits.surplus))
            if (
                buy
                and side.may_charge
                and (limits.surplus <= 0 or seen.sell is not None)
            ):
                steps.append(Steps(seen.buy - kept, limits.charge - limits.surplus))
            for price, power in _in_order(steps, falling=False):
                sources.append(
                    (losses.cost(price), power * hours / 1000 * losses.into, k)
                )

    into, out = [0.0] * len(roles), [0.0] * len(roles)
    first = scene.worth[0][0] if scene.worth else 0.0
    if stock < 0 or scene.empty:  # the reserve is not for money
        uses = []
    if scene.too_full:
        sources = []
    uses.extend((price, energy, -1) for price, energy in scene.worth)
    if stock < 0:
        uses.append((first, -stock, -1))
    elif (over := stock - sum(energy for _price, energy in scene.worth)) > _TINY:
        # Above the highest level it is worth what the last is.
        uses.append((scene.worth[-1][0] if scene.worth else 0.0, over, -1))
    sources.append((-inf, max(0.0, stock), -1))
    _match(_grouped(uses, True), _grouped(sources, False), into, out)
    return (
        [energy / hours * 1000 / losses.into for energy in into],
        [energy / hours * 1000 * losses.out for energy in out],
    )


Group = tuple[float, float, dict[int, float]]


def _grouped(steps: list[tuple[float, float, int]], falling: bool) -> list[Group]:
    """Sort by price. Houses with an equal price stay together and share equally.

    At an equal price, giving now comes before keeping, and keeping before buying.
    """
    sign = -1 if falling else 1
    result: list[Group] = []
    for price, energy, k in sorted(steps, key=lambda s: (sign * s[0], -s[2])):
        if energy <= _TINY:
            continue
        if result and k >= 0 and abs(result[-1][0] - price) < 1e-9:
            whole, parts = result[-1][1:]
            if -1 not in parts:
                parts = {**parts, k: parts.get(k, 0.0) + energy}
                result[-1] = (result[-1][0], whole + energy, parts)
                continue
        result.append((price, energy, {k: energy}))
    return result


def _match(
    uses: list[Group], sources: list[Group], into: list[float], out: list[float]
) -> None:
    """Give the cheapest source to the best use, as long as that pays.

    The stock is a source, and keeping it is a use. So what goes in and out now together
    never fills the battery above its highest level, or takes from the reserve.
    """
    left = [size for _cost, size, _givers in sources]
    for worth, wanted, takers in uses:
        need = wanted
        for number, (cost, size, givers) in enumerate(sources):
            if need <= _TINY or cost >= worth - _TINY:
                break
            part = min(need, left[number])
            need -= part
            left[number] -= part
            for k, energy in givers.items():
                if k >= 0:
                    into[k] += part * energy / size
        for k, energy in takers.items():
            if k >= 0:
                out[k] += (wanted - need) * energy / wanted


def _score(scene: Scene, into: Sequence[float], out: Sequence[float]) -> float:
    """Return what these powers bring in this slot: the bill, wear and the stock left."""
    losses, hours, total, stock = scene.losses, scene.hours, 0.0, scene.stock
    for side, charge, discharge in zip(scene.sides, into, out):
        seen, limits = side.seen, side.limits
        meter = seen.use + charge - discharge
        # Without a price the import is the same in every choice, except for a peak.
        price = seen.buy if seen.buy is not None else 0.0
        total -= max(0.0, meter) * hours / 1000 * price
        total += max(0.0, -meter) * hours / 1000 * (seen.sell or 0.0)
        total -= discharge * hours / 1000 * losses.wear
        if limits.peak_rate > 0:
            total -= max(0.0, meter - limits.peak_from) * limits.peak_rate
        stock += charge * hours / 1000 * losses.into
        stock -= discharge * hours / 1000 / losses.out
    return total + scene.value(stock)


def _roles(side: Side) -> tuple[str, ...]:
    """Return what a house may do with the battery now. The only place that says so."""
    if side.seen.status != "ok" or side.by_hand:
        return ("rest",)
    return ("rest", "in", "out")


def choose(
    scene: Scene, gap: PairGap, may: Callable[[Choice], bool] = lambda choice: True
) -> tuple[Choice, bool]:
    """Compare nothing, charge, serve and both in EUR: (the best, whether it waits).

    The best one waits when it sells too soon after a purchase, or the other way round,
    and until then the battery does neither. A pair also waits for its prices.
    ``may``: what a choice by hand in the other house leaves.
    """
    sides = scene.sides

    def make(
        roles: tuple[str, ...], peaks: bool, buy: bool, sell: bool, extra: float = 0.0
    ) -> Choice:
        into, out = _amounts(scene, roles, peaks, buy, sell, extra)
        for k, side in enumerate(sides):
            out[k] += side.peak if peaks else 0.0
        modes = tuple(
            _mode(side, role, c, d) for side, role, c, d in zip(sides, roles, into, out)
        )
        return Choice(roles, tuple(into), tuple(out), modes, _score(scene, into, out))

    combinations = list(product(*(_roles(side) for side in sides)))

    def found(peaks: bool) -> list[tuple[Choice, bool, bool]]:
        giving = peaks and any(side.peak for side in sides)
        return [
            (make(roles, peaks, buying, selling), buying, selling)
            for roles in combinations
            for buying, selling in (
                PAIR_WAYS if "in" in roles and ("out" in roles or giving) else ONE_WAYS
            )
            if "out" in roles or not selling
        ]

    every = found(True)
    # To compare with, a choice may also leave a load peak alone.
    plain = found(False) if any(side.peak for side in sides) else []
    # A pair is judged by what is really asked, and so are the choices beside it. What
    # is rounded to nothing is no flow.
    one_way = -inf
    if any(choice.both for choice, *_way in every):
        for choice, *_way in every + plain:
            flows = _asked(sides, choice)
            if _one_way(flows):
                one_way = max(one_way, _score(scene, *zip(*flows)))
    allowed, later = [], []
    for choice, *way in every:
        if not choice.both or _one_way(_asked(sides, choice)):
            allowed.append(choice)
            continue
        # When it misses the margin: only what brings the margin by itself.
        for extra in (0.0, scene.losses.margin):
            if extra:
                choice = make(choice.roles, True, *way, extra)
                if not choice.both:
                    allowed.append(choice)
                    break
            pair = _settle(scene, choice, *way)
            verdict = _verdict(scene, pair, one_way) if pair else "no"
            if verdict != "no":
                (allowed if verdict == "yes" else later).append(pair)
                break

    def rank(choice: Choice) -> tuple[int, bool, float]:
        changed = sum(
            side.keep is not None and side.seen.status == "ok" and mode != side.keep
            for side, mode in zip(sides, choice.modes)
        )
        # A pair that passed is better than each of the others, after rounding.
        return -changed, choice.pair, choice.score

    allowed = [choice for choice in allowed if may(choice)]
    best = max(allowed, key=rank)
    waits = any(rank(pair) > rank(best) for pair in later if may(pair))
    if gap.waits(best):
        waits = True
        calm = [
            choice
            for choice in allowed
            if all(
                mode not in ("charge", "sell")
                or (mode == wish and not gap.holds_back(k, mode))
                for k, (mode, wish) in enumerate(zip(choice.modes, best.modes))
            )
        ]
        best = max(calm, key=rank)
    return best, waits


def _mode(side: Side, role: str, charge: float, discharge: float) -> Mode:
    """Return the word for what a house does; less than a step is nothing."""
    limits = side.limits
    mode: Mode = "hold"
    if role == "in" and _down(charge) > limits.surplus:
        mode = "charge"
    elif role == "out" and discharge > side.peak + _TINY:
        if discharge > limits.base + 1.0 and _down(discharge - limits.base) > 0:
            mode = "sell"
        elif _serve_limit(side, discharge) > 0:
            mode = "serve"
    if mode != "hold" and side.per_phase:
        # Divided over the phases it may be less than a step in each of them.
        limit = _serve_limit(side, discharge) if mode == "serve" else 0.0
        rows = _per_phase(side, mode, charge, discharge, limit, 0.0)[0]
        if not any(row.max_charge_w or row.max_discharge_w for row in rows):
            return "hold"
        if mode == "sell" and sum(row.grid_target_w for row in rows) >= 0:
            return "hold"
    return mode


def _serve_limit(side: Side, discharge: float) -> float:
    """Return the discharge limit in "serve": the share, or only what is planned."""
    seen, limits = side.seen, side.limits
    if seen.car > CAR_W or seen.given > 0 or discharge < limits.serve - 1.0:
        return _down(discharge)
    return limits.share_discharge


# -- 6. the targets -------------------------------------------------------------------
def _down(value: float) -> int:
    """Round a limit down to a whole step."""
    return max(0, floor(value / STEP_W + _TINY)) * STEP_W


def _up(value: float) -> int:
    """Round a power up to a whole step."""
    return ceil(value / STEP_W - _TINY) * STEP_W


def _near(value: float, highest: float) -> int:
    """Round a grid target to the nearest step, never above its limit.

    A sale is rounded towards zero, so that it stays within its limit too.
    """
    if value < 0:
        return -_down(-value)
    return min(round(value / STEP_W) * STEP_W, _down(highest))


def _fill(total: float, sizes: Sequence[float]) -> list[float]:
    """Divide a power over the phases, in the proportion of what fits."""
    whole = sum(sizes)
    if whole <= 0:
        return [0.0] * len(sizes)
    part = min(1.0, max(0.0, total) / whole)
    return [size * part for size in sizes]


def _per_phase(
    side: Side, mode: Mode, charge: float, discharge: float, limit: float, store: float
) -> tuple[tuple[PhaseTarget, ...], float, float, float]:
    """Divide the targets over the phases: (phases, W in, W out, W short)."""
    limits, phases = side.limits, side.seen.phases
    into, out = [0.0] * len(phases), [0.0] * len(phases)
    max_in, max_out = [0] * len(phases), [0] * len(phases)
    if mode == "charge":
        fits = [max(0.0, min(p.max_charge, p.aim - p.use)) for p in phases]
        max_in = [_down(c) for c in _fill(charge, fits)]
        into = [float(c) for c in max_in]
    elif charge > 0:  # own sun
        sun = [min(max(0.0, -p.use), p.max_charge) for p in phases]
        fits = [p.max_charge if p.use < 0 else 0.0 for p in phases]
        max_in = [_down(c) for c in _fill(store, fits)]
        into = [min(a, b) for a, b in zip(_fill(charge, sun), max_in)]
    if discharge > 0:
        needs = [min(max(0.0, p.use - p.car), p.max_discharge) for p in phases]
        over = [min(n, max(0.0, p.use - p.car - p.aim)) for n, p in zip(needs, phases)]
        out = _fill(discharge, over)
        rest = [n - o for n, o in zip(needs, out)]
        out = [o + r for o, r in zip(out, _fill(discharge - sum(out), rest))]
        spare = [p.max_discharge - o for p, o in zip(phases, out)]
        if mode == "sell":
            more = _fill(discharge - sum(out), spare)
            out = [o + m for o, m in zip(out, more)]
            max_out = [_down(o) for o in out]
        elif mode == "serve":
            more = _fill(limit - sum(out), spare)
            max_out = [_down(o + m) for o, m in zip(out, more)]
        else:
            max_out = [_down(o) for o in out]
        out = [min(o, m) for o, m in zip(out, max_out)]
    grid, short = [], 0.0
    for p, c, d in zip(phases, into, out):
        meter = p.use + c - d
        lowest = meter if mode == "sell" and p.max_discharge > 0 else max(0.0, meter)
        grid.append(_near(lowest, p.aim))
        short += max(0.0, meter - p.aim)
    while sum(grid) > _down(limits.aim):  # the whole house counts too
        grid[grid.index(max(grid))] -= STEP_W
    targets = tuple(PhaseTarget(*row) for row in zip(grid, max_in, max_out))
    return targets, sum(into), sum(out), short


class Flows(NamedTuple):
    """A choice of one house in powers that are asked (W)."""

    charge: float  # planned
    discharge: float  # planned
    max_in: int
    max_out: int
    grid: int
    short: float
    phases: tuple[PhaseTarget, ...]


def _flows(
    side: Side, mode: Mode, charge: float, discharge: float, pair: bool
) -> Flows:
    """Round a choice to what is asked of one house, and say what comes of it."""
    seen, limits = side.seen, side.limits
    max_in = max_out = 0
    if mode == "hold":  # only own sun, and only the load peak
        charge, discharge = min(charge, limits.surplus), min(discharge, side.peak)
    if mode == "charge":
        max_in = _down(charge)
        charge = float(max_in)
    elif charge > 0:
        # In a pair the battery may be full: then no more sun than what goes out.
        part = pair and charge < limits.surplus - 1.0
        max_in = _down(charge if part else limits.share_charge)
        charge = min(charge, max_in)
    if mode == "serve":
        max_out = int(_serve_limit(side, discharge))
    elif mode == "sell" and not side.per_phase:
        # The level ends a sale that empties the stock, not this rounding.
        max_out = min(_up(discharge), _down(limits.base + limits.sell))
    elif discharge > 0:
        max_out = _down(discharge)
    planned_out = min(discharge, max_out)
    if side.per_phase:
        phases, charge, planned_out, short = _per_phase(
            side, mode, charge, discharge, max_out, max_in
        )
        return Flows(
            charge,
            planned_out,
            sum(phase.max_charge_w for phase in phases),
            sum(phase.max_discharge_w for phase in phases),
            sum(phase.grid_target_w for phase in phases),
            short,
            phases,
        )
    short, meter = 0.0, seen.use + charge - planned_out
    grid = _near(seen.use - max_out if mode == "sell" else max(0.0, meter), limits.aim)
    if seen.phases:
        part = (charge - planned_out) / len(seen.phases)
        short = sum(max(0.0, p.use + part - p.aim) for p in seen.phases)
    return Flows(charge, planned_out, max_in, max_out, grid, short, ())


def house_target(
    side: Side,
    settings: HouseSettings,
    mode: Mode,
    charge: float,
    discharge: float,
    rest: bool,
    second: bool,
    car_planned: bool | None,
    reason: str,
    pair: bool = False,
) -> HouseTarget:
    """Turn a choice into the targets of the contract."""
    seen, limits = side.seen, side.limits
    extra = {}
    if any(battery.can_rest for battery in settings.private):
        extra["private_rest"] = rest and mode != "safe"
    ceiling = 0
    if second and settings.has_car:
        if mode != "safe":
            free = limits.aim - (seen.use - seen.car)
            with_car = [p for p in seen.phases if p.car > 0]
            if with_car:
                least = min(p.aim - (p.use - p.car) for p in with_car)
                free = min(free, len(with_car) * least)
            ceiling = _down(free)
        extra["car_allowed"] = ceiling > 0 and car_planned is not False
        extra["car_limit_w"] = ceiling
    if mode == "safe":
        if settings.phase_control and settings.phases:
            extra["phases"] = tuple(PhaseTarget(0, 0, 0) for _ in settings.phases)
        meter = seen.use if seen.meter_known else 0.0
        return HouseTarget(
            "safe", 0, 0, 0, 0, reason, PlannedFlow(meter, 0.0, 0.0), **extra
        )

    flows = _flows(side, mode, charge, discharge, pair)
    if side.per_phase:
        extra["phases"] = flows.phases
    meter = seen.use + flows.charge - flows.discharge
    short = max(flows.short, meter - limits.aim, 0.0)
    if second and settings.has_car:
        # The limit of the car takes this away.
        short = max(0.0, short - max(0.0, seen.car - ceiling))
    return HouseTarget(
        mode,
        flows.grid,
        flows.max_in,
        flows.max_out,
        round(short),
        reason,
        PlannedFlow(meter, flows.charge, flows.discharge),
        **extra,
    )


# -- all together ---------------------------------------------------------------------
def _hours(slot: Slot) -> float:
    return max(1.0, (slot.end - slot.start).total_seconds()) / 3600


def _usable(
    slots: Sequence[Slot], snapshot: Snapshot
) -> tuple[Slot | None, list[Slot]]:
    """Return the slot of now, and the later ones."""
    now = snapshot.now
    here = next((slot for slot in slots if slot.start <= now < slot.end), None)
    return here, [slot for slot in slots if slot.start > now]


def decide(
    snapshot: Snapshot, settings: Settings, memory: Memory
) -> tuple[TargetSet, Memory]:
    """Return the targets for now, and the memory for the next call."""
    tick, battery = snapshot.tick_s, settings.battery
    names = ("first", "second")
    house_settings = (settings.first, settings.second)
    houses = (snapshot.first, snapshot.second)
    here, later = _usable(snapshot.slots, snapshot)

    looked = [
        see(house, own, getattr(here, name) if here else None, past, tick)
        for name, house, own, past in zip(
            names, houses, house_settings, (memory.first, memory.second)
        )
    ]
    seen = [item[0] for item in looked]
    pasts = [item[1] for item in looked]
    level = reading("level", snapshot.level)
    size = _limit(battery.capacity_kwh)
    missing = [name for one in seen for name in one.missing]
    if level is None or size <= 0:
        missing.insert(0, snapshot.level.name)
        level = None
        unread = (snapshot.level.name,)
        seen = [replace(one, status="safe", unread=unread + one.unread) for one in seen]

    losses = losses_of(battery)
    share = shares(settings)
    percent = size / 100
    stock = ((level or 0.0) - battery.reserve_level) * percent
    above_lowest = max(0.0, ((level or 0.0) - battery.lowest_level) * percent)
    room = max(0.0, (battery.highest_level - battery.reserve_level) * percent)

    # The time that this choice is for, and what is left of the quarter of an hour.
    gone = (snapshot.now.minute % 15) * 60 + snapshot.now.second
    gone += snapshot.now.microsecond / 1e6
    quarter_left = QUARTER_S - gone
    left = (here.end - snapshot.now).total_seconds() if here else quarter_left
    hours = max(1.0, left) / 3600

    # A silent house is left out of the plan: nothing is bought for it.
    ahead = [
        expect(later, name, own, house, losses)
        for name, own, house in zip(names, house_settings, houses)
    ]
    usual = []
    for own, one, use in zip(house_settings, seen, ahead):
        expected = [a.use for a, slot in zip(use, later) if not slot.next_month]
        known = one.month_peak
        if known is None:
            known = _limit(own.allowed_month_peak_w)
        usual.append(
            max(known, min(aim_of(own, one.month_peak), max(expected, default=0.0)))
        )
    talking = [k for k in range(2) if seen[k].status != "safe"]
    worth = stock_worth(
        later,
        [(names[k], house_settings[k], share[k], seen[k].month_peak) for k in talking],
        [ahead[k] for k in talking],
        [usual[k] for k in talking],
        losses,
        _finite(snapshot.left_value) or 0.0,
        room,
    )

    limits = [
        house_limits(
            one,
            own,
            part,
            peak,
            (quarter_left / QUARTER_S, _finite(house.quarter_import_w)),
            left > quarter_left + 1.0,
        )
        for one, own, part, peak, house in zip(
            seen, house_settings, share, usual, houses
        )
    ]
    # Load peaks may use everything above the lowest level; too little is divided.
    peaks = [
        limit.peak if one.status != "safe" else 0.0 for limit, one in zip(limits, seen)
    ]
    wanted = sum(peaks) * hours / 1000 / losses.out
    enough = min(1.0, above_lowest / wanted) if wanted > 0 else 1.0
    peaks = [peak * enough for peak in peaks]

    zone = sum(
        (level or 0.0) >= edge
        for edge in (
            battery.lowest_level + _TINY,
            battery.reserve_level + _TINY,
            battery.highest_level,
        )
    )
    prices = tuple(
        _rounded(price)
        for slot in ([here] if here else []) + later
        for side in (slot.first, slot.second)
        for price in (side.buy, side.sell)
    )
    because = (
        here.start if here else None,
        prices,
        zone,
        tuple(one.status for one in seen),
    )
    kept = (
        memory.plan
        if isinstance(memory.plan, Kept)
        else Kept(tuple(None if past.mode == "safe" else past.mode for past in pasts))
    )
    free = [
        kept.because[k] != because
        and (
            pasts[k].changed_for_money_at is None
            or tick - pasts[k].changed_for_money_at >= DWELL_S
        )
        for k in range(2)
    ]
    since = _prices_since(here, settings, kept, tick)
    wishes, done = _hand_wishes(snapshot, settings, kept, level)
    sides = tuple(
        Side(
            one,
            limit,
            peak,
            not one.private_active,
            None if free[k] else kept.modes[k],
            bool(one.phases) and house_settings[k].phase_control,
            tuple(
                time is not None and tick - time >= PAIR_PRICE_S for time in since[k]
            ),
            wishes[k] is not None,
        )
        for k, (one, limit, peak) in enumerate(zip(seen, limits, peaks))
    )
    scene = Scene(
        sides,
        worth,
        stock,
        hours,
        losses,
        (level or 0.0) > battery.highest_level,
        (level or 0.0) <= battery.lowest_level,
    )
    gap = pair_gap(tick, pasts)
    hands = [
        (
            _by_hand(
                wish,
                sides[k],
                house_limits(
                    replace(seen[k], sell=seen[k].sell or 0.0),
                    replace(house_settings[k], peak_price=0.0),
                    share[k],
                    usual[k],
                    (1.0, None),
                    False,
                ),
            )
            if wish
            else None
        )
        for k, wish in enumerate(wishes)
    ]
    choice, waits, hands = follow_hand(scene, hands, gap)
    rests = _rest_wanted(scene, choice, house_settings, gap, hands)

    modes: list[Mode] = [
        "safe" if one.status == "safe" else mode
        for one, mode in zip(seen, choice.modes)
    ]
    targets = [
        house_target(
            (
                replace(sides[k], limits=hands[k].limits)
                if hands[k] and hands[k].power > 0
                else sides[k]
            ),
            house_settings[k],
            modes[k],
            choice.charge[k],
            choice.discharge[k],
            rests[k],
            k == 1,
            houses[k].car_planned,
            _hand_reason(hands[k], houses[k].by_hand, house_settings[k], modes[k])
            or _reason(k, modes, sides, house_settings, choice, rests[k], level, here),
            choice.pair,
        )
        for k in range(2)
    ]
    again = [waits or rest and mode != "charge" for rest, mode in zip(rests, modes)]
    kept = replace(kept, since=since, done=done)
    new_memory = _remember(
        tick, pasts, kept, because, free, modes, sides, again, choice.pair
    )
    return (
        TargetSet(targets[0], targets[1], tuple(dict.fromkeys(missing))),
        new_memory,
    )


def _rounded(price: float | None) -> float | None:
    value = _finite(price)
    return None if value is None else round(value, 5)


def _rest_wanted(
    scene: Scene,
    choice: Choice,
    settings: Sequence[HouseSettings],
    gap: PairGap,
    hands: Sequence[Hand | None],
) -> list[bool]:
    """Return whether the private batteries of each house should rest.

    They rest while the shared one buys behind the same meter. That may begin only when
    the rest is measured, so it is asked for first.
    """
    result = []
    for k, (side, own) in enumerate(zip(scene.sides, settings)):
        if choice.modes[k] == "charge":
            result.append(True)
            continue
        hand = hands[k]
        if hand is not None:
            # Asked for, so that the choice by hand can begin.
            result.append(hand.paused == NOT_AT_REST)
            continue
        able = all(battery.can_rest for battery in own.private)
        if not (own.private and able and side.may_charge is False and gap.may_buy[k]):
            result.append(False)
            continue
        if side.seen.status != "ok":
            result.append(False)
            continue
        # What would be best if they did rest?
        resting = replace(
            side,
            may_charge=True,
            keep=None,
            seen=replace(side.seen, use=side.seen.use + side.seen.given, given=0.0),
            limits=replace(side.limits, charge=side.limits.charge_if_rest),
        )
        others = tuple(resting if j == k else s for j, s in enumerate(scene.sides))
        wanted = replace(scene, sides=others)
        best, _waits, _hands = follow_hand(wanted, hands, PairGap())
        result.append(best.modes[k] == "charge")
    return result


def _remember(
    tick: float,
    pasts: Sequence[HouseMemory],
    kept: Kept,
    because: object,
    free: Sequence[bool],
    modes: Sequence[Mode],
    sides: Sequence[Side],
    again: Sequence[bool],
    pair: bool,
) -> Memory:
    """Return the memory after this choice."""
    houses, chosen, reasons = [], list(kept.modes), list(kept.because)
    ended = kept.pair and not pair
    for k, (past, mode) in enumerate(zip(pasts, modes)):
        changed = past.changed_for_money_at
        if sides[k].by_hand:
            # Not for money: after it the next set is chosen without waiting.
            changed, chosen[k], reasons[k] = None, mode, None
        elif free[k] and sides[k].seen.status == "ok":
            if past.mode not in (None, "safe", mode):
                changed = tick
            chosen[k] = mode
            # Nothing to serve was no choice, and waiting is none: then look again.
            nothing = mode == "hold" and sides[k].limits.base <= 0
            reasons[k] = None if nothing or again[k] else because
        elif ended and mode != past.mode:
            # The end of a pair does not wait, but a new one does.
            changed, reasons[k] = tick, None
            chosen[k] = "hold" if mode == "safe" else mode
        houses.append(
            replace(
                past,
                mode=mode,
                changed_for_money_at=changed,
                last_charge_at=tick if mode == "charge" else past.last_charge_at,
                last_sell_at=tick if mode == "sell" else past.last_sell_at,
            )
        )

    plan = replace(kept, modes=tuple(chosen), because=tuple(reasons), pair=pair)
    return Memory(houses[0], houses[1], plan)


def _hand_reason(
    hand: Hand | None, wish: HandChoice | None, settings: HouseSettings, mode: Mode
) -> str:
    """Say what a choice by hand does, or why not. Empty: there is none."""
    if wish is None or mode == "safe" and hand is None:
        return ""
    if hand is None:
        if wish.mode == "sell" and not settings.sell_from_battery:
            return "By hand, paused: selling from the battery is off for this house."
        return ""
    if hand.paused:
        return f"By hand, paused: {hand.paused}."
    what = "charging up to" if hand.mode == "charge" else "selling down to"
    return f"By hand: {what} {wish.level:g} %."


def _reason(
    k: int,
    modes: Sequence[Mode],
    sides: Sequence[Side],
    settings: Sequence[HouseSettings],
    choice: Choice,
    rest: bool,
    level: float | None,
    here: Slot | None,
) -> str:
    """Say in one sentence why."""
    seen, mode, other = sides[k].seen, modes[k], 1 - k
    names = ", ".join(dict.fromkeys(seen.missing))
    until = f" until {here.end:%H:%M}" if here else ""
    if level is None:
        text = "The level of the battery is not known"
    elif mode == "safe":
        text = f"Missing or too old: {names}"
    elif seen.status == "hold":
        text = (
            f"The battery rests, because this is missing or not back for long: {names}"
        )
    elif mode == "charge":
        serves = choice.discharge[other] > 0
        text = (
            f"Buying here now and using it in {settings[other].name} pays"
            if serves
            else f"Buying now{until} is cheaper than buying later"
        )
    elif mode == "serve":
        text = f"The battery is cheaper than the grid{until}"
    elif mode == "sell":
        text = f"Selling from the battery pays{until}"
    elif choice.charge[k] > 0:
        text = "Own sun is stored, because it is worth more later"
    elif sides[k].peak > 0:
        text = "The battery only takes over the load above the import aim"
    elif rest:
        text = "The private battery must rest before the shared one can buy here"
    else:
        text = "Nothing that the battery can do here now pays"
    if level is not None and mode != "safe" and modes[other] == "safe":
        text += f"; {settings[other].name} is silent, so this house goes on alone"
    return text + "."
