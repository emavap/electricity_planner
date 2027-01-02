"""What each connection buys and uses, and what the energy in the battery cost.

Pure calculation. The battery holds one stock with an average cost, or one stock per
connection when they do not share. A house that is served pays that average. So the cost
of a house is right, whichever meter the energy came through.

It lives in memory and starts at zero with every start. What was in the battery then has a
cost that nobody knows.

Without a price the kWh are booked and the money is not: every amount has a field that
tells how many kWh are missing in it. Nothing is filled in later.

At the end: the balance between two houses on one battery, which needs the money of each
house apart. ``PoolAccount`` books, ``SharedAccount`` feeds it from the snapshots.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from .joint_plan import SideFlow
from .shared_types import HouseSlot, HouseSnapshot, Input, Settings, Snapshot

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
# Per amount: the kWh of which the cost is known. The amount itself cannot tell: what was
# bought and sold, or a price of zero, can add up to exactly zero.
PRICED = {
    "bought_eur": "bought_priced_kwh",
    "sold_eur": "sold_priced_kwh",
    "house_eur": "house_priced_kwh",
    "measured_eur": "measured_priced_kwh",
}
# For how long the use of the connection was known. The rest of the time a sensor was
# silent, and that time is not in the other fields.
_KNOWN = "known_h"
_ROW = (*_FIELDS, _KNOWN, *UNKNOWN.values(), *PRICED.values())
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
        row[PRICED[field]] += abs(kwh)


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
            row["house_priced_kwh"] += max(0.0, taken - unknown)
            row["from_battery_kwh"] += flow.discharge_kw * hours
            row["house_eur"] += cost + taken * wear_cost

    def add_measured(
        self,
        day: date,
        key: str,
        eur: float,
        unknown_kwh: float = 0.0,
        priced_kwh: float | None = None,
    ) -> None:
        """Book what really went through a meter, to compare with.

        ``priced_kwh``: the energy behind the amount. Left out: an amount that is not
        zero had a price.
        """
        today = self.days.setdefault(day.isoformat(), {})
        row = today.setdefault(key, dict.fromkeys(_ROW, 0.0))
        row["measured_eur"] += eur
        row["measured_unknown_kwh"] += unknown_kwh
        row["measured_priced_kwh"] += abs(eur) if priced_kwh is None else priced_kwh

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


# -- the balance between two houses ---------------------------------------------------
# The most seconds between two looks. Longer: nobody saw what happened meanwhile.
_LONGEST_LOOK_S = 60.0
# How old a measured power may be (s): of the meter, of the inverter. And the level.
_METER_AGE_S, _INVERTER_AGE_S, _LEVEL_AGE_S = 60.0, 180.0, 300.0
# A level is often a whole percent. A smaller difference is rounding, not energy.
_LEVEL_STEP = 1.0
# The round trip: so small must the change of the level be against what went in.
_SMALL_PART = 0.1


@dataclass(frozen=True)
class HouseFlow:
    """What one house did in one step: kWh at the AC side, zero or more; EUR/kWh."""

    charge_kwh: float = 0.0
    discharge_kwh: float = 0.0
    import_kwh: float = 0.0  # of the meter, with the charge in it
    # With their sign; zero is a price. None: not known.
    buy: float | None = None
    sell: float | None = None


@dataclass
class HouseMoney:
    """The account of one house since the start. Always:

    paid_in - taken_out = what it is owed + in_pool + corrected.
    """

    paid_in: float = 0.0  # EUR
    taken_out: float = 0.0  # EUR, the money of both houses that came out with it
    in_pool: float = 0.0  # EUR, its own money that is still in the battery
    corrected: float = 0.0  # EUR, its own money that a lower level took away
    wear: float = 0.0  # EUR, in none of the other amounts
    in_unknown: float = 0.0  # kWh put in without a price, AC
    out_unknown: float = 0.0  # kWh taken out of unknown cost, AC
    gap: float = 0.0  # hours without measured power; nothing is booked then


class PoolAccount:
    """Whose money is in the shared battery, and who owes whom. An estimate.

    One pool of energy. Who takes a part of the ENERGY takes the same part of the money of
    each house, and owes the other one its share. Pure calculation: no clock, no files.
    """

    def __init__(self, into: float, out: float, wear_cost: float) -> None:
        """Begin empty. ``into``: kWh stored per kWh put in; ``out``: given per stored."""
        self._into, self._out, self._wear_cost = into, out, wear_cost
        self.houses = (HouseMoney(), HouseMoney())  # first, second
        self.energy = 0.0  # kWh in the battery
        self.unknown = 0.0  # the part of it without a known cost
        self.balance = 0.0  # EUR; above zero: the second house owes the first

    def set_energy(self, energy: float) -> None:
        """Take over a measured level (kWh). More: unknown cost. Less: nobody owes it."""
        energy = max(0.0, energy)
        if energy >= self.energy:
            self.unknown += energy - self.energy
        else:
            first, second = self._take(1.0 - energy / self.energy)[:2]
            self.houses[0].corrected += first
            self.houses[1].corrected += second
        self.energy = energy

    def step(
        self, hours: float, flows: tuple[HouseFlow | None, HouseFlow | None]
    ) -> None:
        """Book one step of the first and the second house. None: not measured."""
        for house, flow in zip(self.houses, flows):
            if flow is None:
                house.gap += hours
            else:
                self._put_in(house, flow)
        for number, flow in enumerate(flows):
            if flow is not None and flow.discharge_kwh > 0:
                self._give(number, flow.discharge_kwh)

    def _put_in(self, house: HouseMoney, flow: HouseFlow) -> None:
        bought = min(flow.charge_kwh, flow.import_kwh)
        # The rest could have been sold.
        for kwh, price in ((bought, flow.buy), (flow.charge_kwh - bought, flow.sell)):
            self.energy += kwh * self._into
            if price is None:
                house.in_unknown += kwh
                self.unknown += kwh * self._into
            else:
                house.paid_in += kwh * price
                house.in_pool += kwh * price

    def _give(self, number: int, given: float) -> None:
        house, needed = self.houses[number], given / self._out
        taken = min(needed, self.energy)
        first, second, unknown = self._take(taken / self.energy if taken else 0.0)
        house.taken_out += first + second
        self.balance += first if number == 1 else -second
        # More than was booked: that energy was there, and nobody knows its cost.
        house.out_unknown += (unknown + needed - taken) * self._out
        house.wear += given * self._wear_cost

    def _take(self, part: float) -> tuple[float, float, float]:
        """Take a part of all: EUR of the first, of the second, kWh of unknown cost."""
        euros = [house.in_pool * part for house in self.houses]
        for house, eur in zip(self.houses, euros):
            house.in_pool -= eur
        unknown = self.unknown * part
        self.unknown -= unknown
        self.energy = self.energy * (1.0 - part)
        return euros[0], euros[1], unknown


def _measured(reading: Input, oldest: float) -> float | None:
    """Return a value that is there and not too old."""
    old = reading.age_s is not None and reading.age_s > oldest
    return None if old else reading.value


class RoundTrip:
    """What came out of the shared battery per kWh that went in, AC side. An estimate.

    Only information: nothing decides with it. It begins again when the power of an
    inverter is missing, because then nobody knows what went in or out.
    """

    def __init__(self, capacity: float, out: float) -> None:
        """``out``: kWh given per kWh stored, only for what the level changed."""
        self._capacity, self._out = capacity, out
        self._begin()

    def _begin(self) -> None:
        self._from: float | None = None  # the level (%) it began at
        self._in = self._given = 0.0
        # Also above 1, which cannot be. None: not enough measured yet.
        self.value: float | None = None

    def follow(self, last: Snapshot | None, now: Snapshot) -> None:
        """Count from the last snapshot until this one, with the powers of the last."""
        seconds = 0.0 if last is None else now.tick_s - last.tick_s
        if last is None or not 0 < seconds <= _LONGEST_LOOK_S:
            self._begin()
            return
        for house in (last.first, last.second):
            power = _measured(house.inverter_w, _INVERTER_AGE_S)
            if power is None:
                self._begin()
                return
            kwh = power / 1000 * seconds / 3600
            self._in += max(0.0, kwh)
            self._given += max(0.0, -kwh)
        # Only a level that was just reported belongs to what was counted until now.
        level = None if now.level.age_s is None else _measured(now.level, seconds)
        if level is None or not 0 <= level <= 100:
            return
        if self._from is None:
            self._from, self._in, self._given = level, 0.0, 0.0
            return
        stored = (level - self._from) / 100 * self._capacity
        if self._in >= self._capacity and abs(stored) <= _SMALL_PART * self._in:
            self.value = (self._given + stored * self._out) / self._in


class SharedAccount(PoolAccount):
    """The account of both houses, fed with the snapshots of the decision."""

    def __init__(self, settings: Settings) -> None:
        """Begin: what is in the battery now has an unknown cost."""
        bank = settings.battery
        super().__init__(
            bank.charge_efficiency * bank.battery_efficiency,
            bank.discharge_efficiency,
            bank.wear_cost,
        )
        self._capacity = bank.capacity_kwh
        self._last: Snapshot | None = None
        self._level_seen = False
        self.round_trip = RoundTrip(self._capacity, self._out)

    def follow(self, now: Snapshot) -> None:
        """Book from the last snapshot until this one, with the powers of the last."""
        last, self._last = self._last, now
        self.round_trip.follow(last, now)
        seconds = 0.0 if last is None else max(0.0, now.tick_s - last.tick_s)
        if last is not None and seconds:
            hours = seconds / 3600
            seen = seconds <= _LONGEST_LOOK_S
            slot = last.slots[0] if last.slots else None
            first = self._flow(last.first, slot and slot.first, hours) if seen else None
            second = (
                self._flow(last.second, slot and slot.second, hours) if seen else None
            )
            self.step(hours, (first, second))
        self._look_at_level(now.level, seconds)

    @staticmethod
    def _flow(
        house: HouseSnapshot, price: HouseSlot | None, hours: float
    ) -> HouseFlow | None:
        meter = _measured(house.meter_w, _METER_AGE_S)
        inverter = _measured(house.inverter_w, _INVERTER_AGE_S)
        if meter is None or inverter is None:
            return None
        kwh = hours / 1000
        return HouseFlow(
            charge_kwh=max(0.0, inverter) * kwh,
            discharge_kwh=max(0.0, -inverter) * kwh,
            import_kwh=max(0.0, meter) * kwh,
            buy=None if price is None else price.buy,
            sell=None if price is None else price.sell,
        )

    def _look_at_level(self, level: Input, seconds: float) -> None:
        """Correct by a level that was just reported; an older one is of before."""
        new = self._level_seen and level.age_s is not None
        value = _measured(level, seconds if new else _LEVEL_AGE_S)
        if value is None or not 0 <= value <= 100:
            return
        measured = self._capacity * value / 100
        rounding = self._capacity * _LEVEL_STEP / 100 if self._level_seen else 0.0
        if abs(measured - self.energy) > rounding + 1e-9:
            self.set_energy(measured)
        self._level_seen = True
