"""Cost-optimal grid charging of one battery over the known prices.

Pure calculation without Home Assistant imports. A backward dynamic programme
over the stored energy decides, for every price slot, whether buying energy now
lowers the total cost of supplying the house. Losses, wear, the grid limit, the
car, solar and the value of energy left after the known prices are included.

With a ``RestRule`` a third action is weighed: the battery rests and the grid
feeds the house, up to the import limit.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from math import inf

# Energy resolution of the value function; interpolated in between.
GRID_STEP_KWH = 0.5
_MIN_GRID_POINTS = 10
_MAX_GRID_POINTS = 120
# Cost of being below the reserve, €/kWh missing per hour. It gives refilling
# extra weight without buying during price peaks.
RESERVE_SHORTFALL_COST = 0.02
# Above this solar surplus the battery is charged by the sun, not by the grid.
SOLAR_SURPLUS_KW = 0.3
_EPSILON = 1e-9
# A rest starts when it saves this much per kWh that stays in the battery (€/kWh),
# and goes on until it costs the second amount, so equal prices do not switch it.
REST_START_MARGIN = 0.01
REST_STOP_MARGIN = 0.005


@dataclass(frozen=True)
class SmartChargeParams:
    """Battery and cost model."""

    capacity_kwh: float
    # The battery supplies the house down to this level; the rest is for peaks.
    reserve_soc: float
    max_soc: float
    efficiency: float
    wear_cost: float
    max_charge_kw: float
    grid_limit_kw: float
    future_price: float


@dataclass(frozen=True)
class SmartChargeSlot:
    """Known price interval with the expected power flows (kW)."""

    hours: float
    buy_price: float
    feedin_price: float
    load_kw: float
    solar_kw: float
    car_kw: float = 0.0
    # Import limit in this slot; None uses the limit of the parameters.
    grid_limit_kw: float | None = None


@dataclass(frozen=True)
class RestRule:
    """Allow rest; the state of a rest that runs now."""

    # Shortest rest, and how long the present one lasts (None: no rest now).
    min_hours: float
    running_hours: float | None = None

    @property
    def unfinished(self) -> bool:
        """Return whether a rest runs that has not lasted long enough."""
        return (
            self.running_hours is not None
            and self.running_hours < self.min_hours - 1 / 60
        )


@dataclass(frozen=True)
class SmartChargeResult:
    """Decision for the first slot plus the resulting schedule."""

    charge: bool
    # Saving of charging in the first slot compared with waiting, €/bought kWh.
    # Close to zero means that a later slot is just as good.
    gain_per_kwh: float
    target_soc: float
    charge_slots: tuple[int, ...]
    # Only with a RestRule: rest now, and what it saves per kWh that is kept.
    rest: bool = False
    rest_gain_per_kwh: float = -inf
    rest_slots: tuple[int, ...] = ()


def simulate_slot(
    energy: float, charge: bool, slot: SmartChargeSlot, params: SmartChargeParams
) -> tuple[float, float, float]:
    """Move the battery through one slot: (energy, bought kWh, net cost)."""
    one_way = params.efficiency**0.5
    hours = slot.hours
    net = slot.load_kw - slot.solar_kw
    limit = params.grid_limit_kw if slot.grid_limit_kw is None else slot.grid_limit_kw
    if charge and net > -SOLAR_SURPLUS_KW:
        room = params.capacity_kwh * params.max_soc / 100 - energy
        power = min(
            # The setpoint is total import, so the house comes out of the charge.
            min(params.max_charge_kw, limit - slot.car_kw) - max(net, 0.0),
            room / one_way / hours,
        )
        if power > _EPSILON:
            bought = power * hours
            grid = (slot.car_kw + max(net, 0.0)) * hours + bought
            cost = grid * slot.buy_price + bought * params.wear_cost
            return energy + bought * one_way, bought, cost
    if net > 0:
        floor = params.capacity_kwh * params.reserve_soc / 100
        power = min(
            net, params.max_charge_kw, max(0.0, energy - floor) * one_way / hours
        )
        grid = (slot.car_kw + net - power) * hours
        return energy - power * hours / one_way, 0.0, grid * slot.buy_price
    power = min(
        -net,
        params.max_charge_kw,
        max(0.0, params.capacity_kwh - energy) / one_way / hours,
    )
    cost = slot.car_kw * hours * slot.buy_price
    cost -= (-net - power) * hours * slot.feedin_price
    return energy + power * hours * one_way, 0.0, cost


def simulate_rest(
    energy: float, slot: SmartChargeSlot, params: SmartChargeParams
) -> tuple[float, float, float] | None:
    """Move a resting battery through one slot, or None when rest changes nothing.

    The grid feeds the house with what the car leaves of the import limit. The
    battery gives only what is above it. Surplus sun is not a matter of rest.
    """
    net = slot.load_kw - slot.solar_kw
    limit = params.grid_limit_kw if slot.grid_limit_kw is None else slot.grid_limit_kw
    from_grid = min(net, max(0.0, limit - slot.car_kw))
    if from_grid <= _EPSILON:
        return None
    above = replace(slot, load_kw=net - from_grid, solar_kw=0.0)
    after, _, cost = simulate_slot(energy, False, above, params)
    if after - simulate_slot(energy, False, slot, params)[0] <= _EPSILON:
        return None
    return after, 0.0, cost + from_grid * slot.hours * slot.buy_price


def _rest_now(
    rule: RestRule,
    gain: float,
    rest_slots: Collection[int],
    slots: Sequence[SmartChargeSlot],
) -> bool:
    """Return whether the battery rests in the first slot."""
    if rule.unfinished:
        # Also with surplus sun for a moment: a rest then changes nothing.
        return True
    if rule.running_hours is not None:
        return gain > -REST_STOP_MARGIN
    # No start that the plan itself ends too soon.
    planned = 0.0
    for number, slot in enumerate(slots):
        if number not in rest_slots:
            break
        planned += slot.hours
    return planned >= rule.min_hours - 1 / 60


def optimize(
    energy: float,
    slots: Sequence[SmartChargeSlot],
    params: SmartChargeParams,
    rest: RestRule | None = None,
) -> SmartChargeResult:
    """Return whether charging during the first slot lowers the total cost."""
    if not slots:
        raise ValueError("at least one price slot is required")
    capacity = params.capacity_kwh
    points = max(
        _MIN_GRID_POINTS, min(_MAX_GRID_POINTS, round(capacity / GRID_STEP_KWH))
    )
    width = capacity / points
    reserve = capacity * params.reserve_soc / 100
    one_way = params.efficiency**0.5
    energy = max(0.0, min(capacity, energy))

    def interpolate(values: list[float], level: float) -> float:
        position = max(0.0, min(capacity, level)) / width
        index = min(int(position), points - 1)
        share = position - index
        return values[index] + share * (values[index + 1] - values[index])

    def option_cost(
        level: float, charge: bool, slot: SmartChargeSlot, after: list[float]
    ) -> tuple[float, float]:
        new_level, bought, cost = simulate_slot(level, charge, slot, params)
        if charge and bought <= 0:
            return inf, level
        shortfall = max(0.0, reserve - new_level)
        cost += shortfall * slot.hours * RESERVE_SHORTFALL_COST
        return cost + interpolate(after, new_level), new_level

    def rest_cost(
        level: float, slot: SmartChargeSlot, after: list[float]
    ) -> tuple[float, float]:
        rested = None if rest is None else simulate_rest(level, slot, params)
        if rested is None:
            return inf, level
        new_level, _, cost = rested
        cost += max(0.0, reserve - new_level) * slot.hours * RESERVE_SHORTFALL_COST
        return cost + interpolate(after, new_level), new_level

    value = [
        -index * width * one_way * params.future_price for index in range(points + 1)
    ]
    after_slot: list[list[float]] = [value] * len(slots)
    for number in range(len(slots) - 1, 0, -1):
        after_slot[number] = value
        slot = slots[number]
        value = [
            min(
                option_cost(index * width, False, slot, after_slot[number])[0],
                option_cost(index * width, True, slot, after_slot[number])[0],
                rest_cost(index * width, slot, after_slot[number])[0],
            )
            for index in range(points + 1)
        ]
    after_slot[0] = value

    # Follow the plan from the present level for the schedule and its target.
    level = highest = energy
    gain = 0.0
    planned: list[int] = []
    resting: list[int] = []
    rest_gain = -inf
    for number, slot in enumerate(slots):
        idle_cost, idle_level = option_cost(level, False, slot, after_slot[number])
        charge_cost, charge_level = option_cost(level, True, slot, after_slot[number])
        kept_cost, kept_level = rest_cost(level, slot, after_slot[number])
        kept_gain = -inf
        if kept_cost < inf:
            kept_gain = (idle_cost - kept_cost) / ((kept_level - idle_level) * one_way)
        saving = min(idle_cost, kept_cost) - charge_cost
        if number == 0:
            bought = simulate_slot(level, True, slot, params)[1]
            gain = saving / bought if bought > 0 else -inf
            rest_gain = kept_gain
        if saving > _EPSILON:
            planned.append(number)
            level = charge_level
            highest = max(highest, level)
        elif kept_gain > REST_START_MARGIN:
            resting.append(number)
            level = kept_level
        else:
            level = idle_level
    return SmartChargeResult(
        charge=bool(planned) and planned[0] == 0,
        gain_per_kwh=gain,
        target_soc=min(100.0, highest / capacity * 100),
        charge_slots=tuple(planned),
        rest=rest is not None and _rest_now(rest, rest_gain, resting, slots),
        rest_gain_per_kwh=rest_gain,
        rest_slots=tuple(resting),
    )


def follow_plan(
    energy: float,
    slots: Sequence[SmartChargeSlot],
    params: SmartChargeParams,
    charge_slots: Collection[int],
    start_below_kwh: float = inf,
    rest_slots: Collection[int] = (),
) -> tuple[list[tuple[int, float, float, float]], float]:
    """Return what a plan does, with the model that made it.

    The rows are (slot, energy before, energy after, bought kWh) of every slot
    that buys; the second value is the total cost in €, with losses, wear and the
    value of what is left. A charge does not start above ``start_below_kwh``.
    """
    rows: list[tuple[int, float, float, float]] = []
    total, running = 0.0, False
    for number, slot in enumerate(slots):
        running = number in charge_slots and (running or energy <= start_below_kwh)
        rested = None
        if number in rest_slots and not running:
            rested = simulate_rest(energy, slot, params)
        after, bought, cost = rested or simulate_slot(energy, running, slot, params)
        if bought > _EPSILON:
            rows.append((number, energy, after, bought))
        energy, total = after, total + cost
    return rows, total - energy * params.efficiency**0.5 * params.future_price


def kept_for(
    energy: float,
    slots: Sequence[SmartChargeSlot],
    params: SmartChargeParams,
    charge_slots: Collection[int],
    rest_slots: Collection[int],
) -> int | None:
    """Return the dearest slot in which a battery that rests now gives its energy.

    Only until the next charge; None when it is kept for after the known prices.
    """
    best: int | None = None
    for number, slot in enumerate(slots):
        if number in charge_slots:
            break
        rested = simulate_rest(energy, slot, params) if number in rest_slots else None
        after = (rested or simulate_slot(energy, False, slot, params))[0]
        if (
            number not in rest_slots
            and after < energy - _EPSILON
            and (best is None or slot.buy_price > slots[best].buy_price)
        ):
            best = number
        energy = after
    return best
