"""Cheapest way to give the car its energy before a deadline.

Pure calculation without Home Assistant imports. A backward dynamic programme
over the energy still needed chooses the price slots in which the car charges
from the grid. The house battery may then add power: to make the deadline, or to
replace the dearest slots when its energy is worth less than their price.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

_STEP_KWH = 0.25
# Every extra start costs this much (€), so the charger does not switch on and
# off for a fraction of a cent.
START_COST = 0.05
# Missing energy at the deadline weighs more than any electricity price (€/kWh).
_SHORTAGE_COST = 10.0
# The last slot before the deadline is a reserve for delays (€/kWh).
_LAST_SLOT_COST = 0.02
# Equal prices: the earlier slot (€/kWh per slot).
_WAIT_COST = 0.0001
# Below this the battery is not worth the trouble (€/kWh, kWh).
_HELP_MARGIN = 0.01
_SMALL_KWH = 0.05


@dataclass(frozen=True)
class CarSlot:
    """One price slot: what the car can take from the grid and the battery."""

    price: float  # €/kWh, all-in
    grid_kwh: float  # within the import limit, next to the house
    help_kwh: float = 0.0  # extra room for the house battery


@dataclass(frozen=True)
class CarPlan:
    """Energy per slot, in the order of the slots."""

    grid: tuple[float, ...]
    battery: tuple[float, ...]
    cost: float
    short_kwh: float

    @property
    def total(self) -> float:
        """Return the energy the car gets."""
        return sum(self.grid) + sum(self.battery)


def _grid_plan(slots: Sequence[CarSlot], needed: float, running: bool) -> list[float]:
    """Return the grid energy per slot of the cheapest plan."""
    points = max(1, round(needed / _STEP_KWH + 0.499))
    width = needed / points
    last = len(slots) - 1

    def price(index: int) -> float:
        reserve = _LAST_SLOT_COST if index == last and last > 0 else 0.0
        return slots[index].price + reserve + index * _WAIT_COST

    def interpolate(values: list[float], remaining: float) -> float:
        position = remaining / width
        index = min(int(position), points - 1)
        share = position - index
        return values[index] + share * (values[index + 1] - values[index])

    end = [index * width * _SHORTAGE_COST for index in range(points + 1)]
    # after[number] = cost from that slot on, (while off, while on)
    after = [(end, end)]
    for number in range(last, -1, -1):
        off, on = after[-1]
        energy, cost = slots[number].grid_kwh, price(number)
        new_off, new_on = [0.0], [0.0]
        for index in range(1, points + 1):
            remaining = index * width
            given = min(energy, remaining)
            charge = given * cost + interpolate(on, remaining - given)
            new_on.append(min(off[index], charge))
            new_off.append(min(off[index], charge + START_COST))
        after.append((new_off, new_on))
    after.reverse()

    plan, remaining = [], needed
    for number, slot in enumerate(slots):
        off, on = after[number + 1]
        given = min(slot.grid_kwh, remaining)
        charge = given * price(number) + interpolate(on, remaining - given)
        if not running:
            charge += START_COST
        running = given > 0 and charge <= interpolate(off, remaining)
        plan.append(given if running else 0.0)
        remaining = max(0.0, remaining - plan[-1])
    return plan


def plan_car(
    slots: Sequence[CarSlot],
    needed: float,
    *,
    running: bool = False,
    battery_kwh: float = 0.0,
    battery_value: float | None = None,
) -> CarPlan:
    """Return the plan for ``needed`` kWh.

    ``battery_kwh`` is what the house battery may give. ``battery_value`` is what
    that energy is worth to the house (€/kWh, after losses and wear); None means
    that the battery only helps when the grid alone misses the deadline.
    """
    empty = (0.0,) * len(slots)
    if needed <= 0 or not slots:
        return CarPlan(empty, empty, 0.0, max(0.0, needed))
    grid = _grid_plan(slots, needed, running)
    battery = [0.0] * len(slots)
    short = needed - sum(grid)

    def give(energy: float) -> None:
        """Add battery energy to the first slots that charge anyway."""
        nonlocal battery_kwh
        for index, slot in enumerate(slots):
            if grid[index] <= 0:
                continue
            part = min(energy, slot.help_kwh - battery[index])
            if part > 0:
                battery[index] += part
                battery_kwh -= part
                energy -= part

    def room(without: int | None = None) -> float:
        return sum(
            slot.help_kwh - battery[index]
            for index, slot in enumerate(slots)
            if grid[index] > 0 and index != without
        )

    if short > _SMALL_KWH:
        # Below the full power of a slot the plan may have left some out.
        give(min(short, battery_kwh, room()))
    elif battery_value is not None:
        while True:
            used = [index for index in range(len(slots)) if grid[index] > 0]
            if len(used) < 2:
                break
            dear = max(used, key=lambda index: slots[index].price)
            energy = grid[dear]
            saving = energy * (slots[dear].price - battery_value - _HELP_MARGIN)
            if (
                saving <= START_COST
                or energy > battery_kwh
                or energy > room(dear)
                or battery[dear] > 0
            ):
                break
            grid[dear] = 0.0
            give(energy)
    short = max(0.0, needed - sum(grid) - sum(battery))
    cost = sum(
        e * slot.price + b * (slot.price if battery_value is None else battery_value)
        for e, b, slot in zip(grid, battery, slots)
    )
    return CarPlan(
        tuple(grid), tuple(battery), cost, short if short > _SMALL_KWH else 0.0
    )


def cost_at_once(slots: Sequence[CarSlot], needed: float) -> float:
    """Return the cost of charging from now on without waiting."""
    cost = 0.0
    for slot in slots:
        given = min(slot.grid_kwh, needed)
        cost += given * slot.price
        needed -= given
    return cost
