"""Cost-optimal grid charging of one battery over the known prices.

Pure calculation without Home Assistant imports. A backward dynamic programme
over the stored energy decides, for every price slot, whether buying energy now
lowers the total cost of supplying the house. Losses, wear, the grid limit, the
car, solar and the value of energy left after the known prices are included.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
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
class SmartChargeResult:
    """Decision for the first slot plus the resulting schedule."""

    charge: bool
    # Saving of charging in the first slot compared with waiting, €/bought kWh.
    # Close to zero means that a later slot is just as good.
    gain_per_kwh: float
    target_soc: float
    charge_slots: tuple[int, ...]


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


def optimize(
    energy: float, slots: Sequence[SmartChargeSlot], params: SmartChargeParams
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
            )
            for index in range(points + 1)
        ]
    after_slot[0] = value

    # Follow the plan from the present level for the schedule and its target.
    level = highest = energy
    gain = 0.0
    planned: list[int] = []
    for number, slot in enumerate(slots):
        idle_cost, idle_level = option_cost(level, False, slot, after_slot[number])
        charge_cost, charge_level = option_cost(level, True, slot, after_slot[number])
        saving = idle_cost - charge_cost
        if number == 0:
            bought = simulate_slot(level, True, slot, params)[1]
            gain = saving / bought if bought > 0 else -inf
        if saving > _EPSILON:
            planned.append(number)
            level = charge_level
            highest = max(highest, level)
        else:
            level = idle_level
    return SmartChargeResult(
        charge=bool(planned) and planned[0] == 0,
        gain_per_kwh=gain,
        target_soc=min(100.0, highest / capacity * 100),
        charge_slots=tuple(planned),
    )


def follow_plan(
    energy: float,
    slots: Sequence[SmartChargeSlot],
    params: SmartChargeParams,
    charge_slots: Collection[int],
    start_below_kwh: float = inf,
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
        after, bought, cost = simulate_slot(energy, running, slot, params)
        if bought > _EPSILON:
            rows.append((number, energy, after, bought))
        energy, total = after, total + cost
    return rows, total - energy * params.efficiency**0.5 * params.future_price
