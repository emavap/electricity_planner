"""What each connection buys and uses, and what the energy in the battery cost.

Pure calculation. The battery holds one stock with an average cost, or one stock per
connection when they do not share. A house that is served pays that average. So the cost
of a house is right, whichever meter the energy came through.

It lives in memory and starts at zero with every start. What was in the battery then has a
cost that nobody knows.

Without a price the kWh are booked and the money is not: every amount has a field that
tells how many kWh are missing in it. Nothing is filled in later.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from .joint_plan import SideFlow

_FIELDS = (
    "bought_kwh",  # everything through this meter, also for the battery
    "bought_eur",
    "sold_kwh",
    "sold_eur",
    "into_battery_kwh",
    "from_battery_kwh",
    "house_eur",  # what the house itself cost: grid, battery and wear
    "measured_eur",  # what the real meter cost, without this plan
)
# Per amount: the kWh of which the cost is not known, so not in that amount.
UNKNOWN = {
    "bought_eur": "bought_unknown_kwh",
    "sold_eur": "sold_unknown_kwh",
    "house_eur": "house_unknown_kwh",
    "measured_eur": "measured_unknown_kwh",
}
# For how long the use of the connection was known. The rest of the time a sensor was
# silent, and that time is not in the other fields.
_KNOWN = "known_h"
_ROW = (*_FIELDS, _KNOWN, *UNKNOWN.values())
# The last Wh of unknown cost in a battery go to the house that is served then. Else a
# stock would stay "partly unknown" for ever. No euro and no kWh changes by that.
_TRACE_KWH = 0.001
_KEEP_DAYS = 62
_ALL = "all"


def _book(row: dict[str, float], field: str, kwh: float, price: float | None) -> None:
    """Book an amount, or the kWh when the price is not known."""
    if price is None:
        row[UNKNOWN[field]] += abs(kwh)
    else:
        row[field] += kwh * price


class BankAccount:
    """The stock and the totals per day."""

    def __init__(self, keys: Sequence[str], sharing: bool = True) -> None:
        self.keys = tuple(keys)
        self.sharing = sharing
        stocks = (_ALL,) if sharing else self.keys
        # [kWh, €]
        self.stock: dict[str, list[float]] = {name: [0.0, 0.0] for name in stocks}
        # The part of those kWh of which the cost is not known, so not in those €.
        self.unknown: dict[str, float] = dict.fromkeys(stocks, 0.0)
        self.days: dict[str, dict[str, dict[str, float]]] = {}
        # The days that are not kept apart any more.
        self._older: dict[str, dict[str, float]] = {}
        # Per day: [kWh, €, kWh of unknown cost] that came or went because a level was
        # measured, not because of a flow. With these the books always agree.
        self.corrections: dict[str, list[float]] = {}

    def _name(self, key: str) -> str:
        return _ALL if self.sharing else key

    def _stock(self, key: str) -> list[float]:
        return self.stock[self._name(key)]

    @property
    def energy(self) -> float:
        """Return the energy in the battery (kWh)."""
        return sum(kwh for kwh, _eur in self.stock.values())

    def energy_of(self, key: str) -> float:
        """Return the energy that a connection may use (kWh)."""
        return self._stock(key)[0]

    def whole(self) -> tuple[float, float, float]:
        """Return all energy, its cost, and the part of which the cost is not known."""
        cost = sum(eur for _kwh, eur in self.stock.values())
        return self.energy, cost, sum(self.unknown.values())

    def set_energy(
        self, energy: float, price: float | None, day: date | None = None
    ) -> None:
        """Take over a measured level.

        More energy than known counts at the given price; None: nobody knows its cost.
        Less keeps the cost of what is left per kWh; the difference is a loss that nobody
        used. With a day it is a correction, which is booked; without one it is the start.
        """
        before = self.whole()
        known, energy = self.energy, max(0.0, energy)
        if energy >= known:
            part = (energy - known) / len(self.stock)
            for name, stock in self.stock.items():
                stock[0] += part
                if price is None:
                    self.unknown[name] += part
                else:
                    stock[1] += part * price
        else:
            for name, stock in self.stock.items():
                stock[0] *= energy / known
                stock[1] *= energy / known
                self.unknown[name] *= energy / known
        moved = [new - old for new, old in zip(self.whole(), before)]
        if day is not None and any(moved):
            row = self.corrections.setdefault(day.isoformat(), [0.0, 0.0, 0.0])
            row[:] = [old + more for old, more in zip(row, moved)]

    def step(
        self,
        day: date,
        hours: float,
        flows: Sequence[SideFlow],
        prices: Sequence[tuple[float | None, float | None]],
        efficiency: float,
        wear_cost: float,
        known: Sequence[bool] | None = None,
    ) -> None:
        """Book what happened; ``prices`` are (buying, selling) per connection.

        None: not known. Then the kWh count, and the amount is marked. ``known``: whether
        the use of each connection was; left out: all of it.
        """
        one_way = efficiency**0.5
        today = self.days.setdefault(day.isoformat(), {})
        for old in sorted(self.days)[:-_KEEP_DAYS]:
            for key, row in self.days.pop(old).items():
                self._add(self._older.setdefault(key, dict.fromkeys(_ROW, 0.0)), row)
        booked = []
        seen = known or [True] * len(self.keys)
        for key, flow, (buy, sell), sure in zip(self.keys, flows, prices, seen):
            row = today.setdefault(key, dict.fromkeys(_ROW, 0.0))
            row[_KNOWN] += hours if sure else 0.0
            grid, sun = flow.grid_charge_kw * hours, flow.solar_charge_kw * hours
            stock = self._stock(key)
            stock[0] += (grid + sun) * one_way
            # Own sun costs what selling it would have brought.
            paid = 0.0
            for kwh, price in ((grid, buy), (sun, sell)):
                if price is None:
                    self.unknown[self._name(key)] += kwh * one_way
                else:
                    paid += kwh * price
            stock[1] += paid
            row["into_battery_kwh"] += grid + sun
            row["bought_kwh"] += flow.import_kw * hours
            _book(row, "bought_eur", flow.import_kw * hours, buy)
            row["sold_kwh"] += flow.export_kw * hours
            _book(row, "sold_eur", flow.export_kw * hours, sell)
            _book(row, "house_eur", flow.import_kw * hours - grid, buy)
            _book(row, "house_eur", -(flow.export_kw * hours + sun), sell)
            booked.append((key, flow, row))
        for key, flow, row in booked:
            stock = self._stock(key)
            taken = min(stock[0], flow.discharge_kw * hours / one_way)
            if taken <= 0:
                continue
            name = self._name(key)
            cost = stock[1] * taken / stock[0]
            unknown = self.unknown[name] * taken / stock[0]
            if self.unknown[name] - unknown < _TRACE_KWH:
                unknown = self.unknown[name]
            stock[0] -= taken
            stock[1] -= cost
            self.unknown[name] -= unknown
            row["house_unknown_kwh"] += unknown
            row["from_battery_kwh"] += flow.discharge_kw * hours
            row["house_eur"] += cost + taken * wear_cost

    def add_measured(
        self, day: date, key: str, eur: float, unknown_kwh: float = 0.0
    ) -> None:
        """Book what really went through a meter, to compare with."""
        today = self.days.setdefault(day.isoformat(), {})
        row = today.setdefault(key, dict.fromkeys(_ROW, 0.0))
        row["measured_eur"] += eur
        row["measured_unknown_kwh"] += unknown_kwh

    @staticmethod
    def _add(total: dict[str, float], row: dict[str, float]) -> None:
        for field, value in row.items():
            total[field] += value

    def totals(self, prefix: str) -> dict[str, dict[str, float]]:
        """Return the totals per connection of a day or month ("2026-12"); "": of all."""
        result = {key: dict.fromkeys(_ROW, 0.0) for key in self.keys}
        rows = [days for day, days in self.days.items() if day.startswith(prefix)]
        for days in rows if prefix else [self._older, *rows]:
            for key, row in days.items():
                self._add(result[key], row)
        return result

    def corrected(self, prefix: str) -> list[float]:
        """Return the corrections of a day or month: [kWh, €, kWh of unknown cost]."""
        rows = [row for day, row in self.corrections.items() if day.startswith(prefix)]
        return [sum(values) for values in zip([0.0] * 3, *rows)]
