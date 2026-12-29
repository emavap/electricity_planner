"""Cheapest possible battery use when every price and load is known in advance.

A yardstick for finding logic errors, not a reachable saving: no planner can
know tomorrow's load, sun and unpublished prices. It has the same battery,
reserve, import limit and commands as the planner: follow the house (setpoint
zero), let the battery rest, or charge at full or half power. It never exports
from the battery, and surplus sun always fills the battery first.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .closed_loop import SLOT, Plant, RunResult, Site, buy_price, feedin_price


@dataclass
class Best:
    cost: float  # EUR, energy left valued as in closed_loop.score
    slots: list[dict[str, float]]


def _setpoints(net: float, car: float, limit: float) -> list[float]:
    """Return the import (kWh per slot) of every command the planner can give."""
    follow = min(car, max(net, 0.0))
    rest = min(max(net, 0.0), limit)
    return [follow, rest, max(limit, follow), max((limit + rest) / 2, follow)]


def best_possible(
    site: Site,
    result: RunResult,
    *,
    plant: Plant = Plant(),
    start_soc: float,
    limit_kw: float,
    end_price: float,
    reserve_soc: float = 20.0,
    wear_cost: float = 0.0,
    points: int = 241,
) -> Best:
    """Dynamic programme over the same slots as ``result``."""
    slots = sorted({r["t"] - r["t"] % SLOT for r in result.rows})
    cars: dict[int, list[float]] = {}
    for r in result.rows:
        cars.setdefault(r["t"] - r["t"] % SLOT, []).append(r["car_kw"])
    levels = np.linspace(0, plant.capacity_kwh, points)
    one_way = plant.efficiency**0.5
    hours = SLOT / 3600
    floor = plant.capacity_kwh * reserve_soc / 100
    most = plant.max_kw * hours

    def outcome(level, setpoint, net, buy, sell):
        """Return (new level, cost); ``level`` may be an array."""
        want = setpoint - net
        if want >= 0:
            ac = np.minimum(min(want, most), (plant.capacity_kwh - level) / one_way)
            new, grid = level + ac * one_way, net + ac
        else:
            ac = np.minimum(min(-want, most), np.maximum(0, level - floor) * one_way)
            new, grid = level - ac / one_way, net - ac
        cost = np.where(grid > 0, grid * buy, grid * sell)
        return new, cost + (wear_cost * ac if want >= 0 and setpoint > 0 else 0.0)

    inputs = []
    for t in slots:
        parts = [
            (site.at(site.house, x) or 0) - (site.at(site.solar, x) or 0)
            for x in range(t, t + SLOT, site.step)
        ]
        car = sum(cars[t]) / len(cars[t]) * hours  # as in the replay
        net = sum(parts) / len(parts) / 1000 * hours + car
        buy = buy_price(site.config, site.prices[t], t)
        sell = max(0.0, feedin_price(site.config, site.prices[t]))
        inputs.append((net, buy, sell, _setpoints(net, car, limit_kw * hours)))

    after = -levels * one_way * end_price
    values = [after]
    for net, buy, sell, commands in reversed(inputs):
        options = []
        for command in commands:
            new, cost = outcome(levels, command, net, buy, sell)
            options.append(cost + np.interp(new, levels, after))
        after = np.min(options, axis=0)
        values.append(after)
    values.reverse()

    level = plant.capacity_kwh * start_soc / 100
    out, money = [], 0.0
    for t, (net, buy, sell, commands), after in zip(slots, inputs, values[1:]):
        tried = []
        for command in commands:
            new, cost = outcome(level, command, net, buy, sell)
            tried.append(
                (float(cost + np.interp(new, levels, after)), float(new), float(cost))
            )
        _, new, cost = min(tried)
        out.append(
            {
                "t": t,
                "cost": cost,
                "battery_kwh": new - level,
                "soc": new / plant.capacity_kwh * 100,
            }
        )
        level = new
        money += cost
    stored = level - plant.capacity_kwh * start_soc / 100
    return Best(money - stored * one_way * end_price, out)
