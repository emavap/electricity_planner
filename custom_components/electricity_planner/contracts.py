"""Energy contracts: what a kWh costs on one grid connection, and what it yields.

The price paid is ``(energy + transport) * VAT`` for every kind of contract; only the
energy part differs. The order of calculation is fixed, so that equal inputs give the
same number everywhere. What to do without a known transport cost differs per caller
and stays with the caller.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from homeassistant.util import dt as dt_util

from .const import (
    CONF_BUY_VAT_MULTIPLIER,
    CONF_FEEDIN_ADJUSTMENT_MULTIPLIER,
    CONF_FEEDIN_ADJUSTMENT_OFFSET,
    CONF_PRICE_ADJUSTMENT_MULTIPLIER,
    CONF_PRICE_ADJUSTMENT_OFFSET,
    DEFAULT_BUY_VAT_MULTIPLIER,
    DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER,
    DEFAULT_FEEDIN_ADJUSTMENT_OFFSET,
    DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER,
    DEFAULT_PRICE_ADJUSTMENT_OFFSET,
)
from .helpers import apply_price_adjustment, is_day_tariff


class EnergyPrice(Protocol):
    """The supplier's part of the price (€/kWh), before transport and VAT."""

    def energy(self, raw: float | None, start: datetime) -> float | None:
        """Return the price of a slot; None when it is not known."""


@dataclass(frozen=True)
class DynamicPrice:
    """Follows the price of every slot: ``raw * multiplier + offset``."""

    multiplier: float
    offset: float

    def energy(self, raw: float | None, start: datetime) -> float | None:
        """Return the price of a slot; None without the exchange price."""
        return None if raw is None else raw * self.multiplier + self.offset


@dataclass(frozen=True)
class FixedPrice:
    """One price, or one for the day and one for the night."""

    day: float
    night: float | None = None

    def energy(self, raw: float | None, start: datetime) -> float | None:
        """Return the price of a slot."""
        if self.night is None or is_day_tariff(start):
            return self.day
        return self.night


@dataclass(frozen=True)
class MonthlyPrice:
    """Follows the index of the month (€/kWh): ``index * multiplier + offset``."""

    multiplier: float
    offset: float
    # ("2026-12", 0.238), ...
    index: tuple[tuple[str, float], ...] = ()
    # The index is the mean exchange price of the month, so it can be estimated.
    follows_exchange: bool = True

    def with_index(self, start: datetime, value: float) -> MonthlyPrice:
        """Return this price with another index for the month of a moment."""
        month = dt_util.as_local(start).strftime("%Y-%m")
        others = tuple(item for item in self.index if item[0] != month)
        return replace(self, index=(*others, (month, value)))

    def energy(self, raw: float | None, start: datetime) -> float | None:
        """Return the price of a slot; None for a month without an index."""
        month = dt_util.as_local(start).strftime("%Y-%m")
        for name, value in self.index:
            if name == month:
                return value * self.multiplier + self.offset
        return None


@dataclass(frozen=True)
class Contract:
    """The prices of one supplier, for as long as the contract lasts."""

    buy: EnergyPrice
    vat: float
    # Selling is per slot, without VAT and transport.
    sell_multiplier: float
    sell_offset: float
    # First and last local day; None is open.
    first_day: date | None = None
    last_day: date | None = None
    name: str = ""
    # Grid costs and taxes of this contract itself, before VAT. None: the caller knows.
    grid_costs: FixedPrice | None = None

    def covers(self, day: date) -> bool:
        """Return whether the contract is valid on a local day."""
        return (self.first_day is None or self.first_day <= day) and (
            self.last_day is None or day <= self.last_day
        )

    def buy_price(
        self, raw: float | None, transport: float, start: datetime
    ) -> float | None:
        """Return the price paid (€/kWh); None when it is not known."""
        energy = self.buy.energy(raw, start)
        if self.grid_costs is not None:
            transport = self.grid_costs.energy(raw, start) or 0.0
        return None if energy is None else (energy + transport) * self.vat

    def sell_price(self, raw: float | None) -> float | None:
        """Return the price for a sold kWh (€/kWh); None when it is not known."""
        if raw is None and not self.sell_multiplier:
            return self.sell_offset  # it does not follow the exchange
        return apply_price_adjustment(raw, self.sell_multiplier, self.sell_offset)


@dataclass(frozen=True)
class Contracts:
    """The contracts of one connection; at most one is valid on a day."""

    contracts: tuple[Contract, ...]

    def __post_init__(self) -> None:
        """Refuse two contracts for the same day."""
        ordered = sorted(self.contracts, key=lambda c: c.first_day or date.min)
        for one, following in zip(ordered, ordered[1:]):
            if (one.last_day or date.max) >= (following.first_day or date.min):
                raise ValueError("two contracts are valid on the same day")

    def at(self, moment: datetime) -> Contract | None:
        """Return the contract at a moment; None in a gap."""
        if len(self.contracts) == 1:
            only = self.contracts[0]
            if only.first_day is None and only.last_day is None:
                return only
        day = dt_util.as_local(moment).date()
        return next((c for c in self.contracts if c.covers(day)), None)

    def first_gap(self, day: date, days: int) -> date | None:
        """Return the first day without a contract within some days, if any."""
        coming = (day + timedelta(days=number) for number in range(days))
        return next(
            (d for d in coming if not any(c.covers(d) for c in self.contracts)), None
        )

    def buy_price(
        self, raw: float | None, transport: float, start: datetime
    ) -> float | None:
        """Return the price paid in a slot; None when no contract tells it."""
        contract = self.at(start)
        return None if contract is None else contract.buy_price(raw, transport, start)

    def sell_price(self, raw: float | None, start: datetime) -> float | None:
        """Return the price for a kWh sold in a slot."""
        contract = self.at(start)
        return None if contract is None else contract.sell_price(raw)


def contracts_from_config(config: Mapping[str, Any]) -> Contracts:
    """Return the one contract of the settings: hourly prices, without an end."""
    return Contracts(
        (
            Contract(
                buy=DynamicPrice(
                    config.get(
                        CONF_PRICE_ADJUSTMENT_MULTIPLIER,
                        DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER,
                    ),
                    config.get(
                        CONF_PRICE_ADJUSTMENT_OFFSET, DEFAULT_PRICE_ADJUSTMENT_OFFSET
                    ),
                ),
                vat=config.get(CONF_BUY_VAT_MULTIPLIER, DEFAULT_BUY_VAT_MULTIPLIER),
                sell_multiplier=config.get(
                    CONF_FEEDIN_ADJUSTMENT_MULTIPLIER,
                    DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER,
                ),
                sell_offset=config.get(
                    CONF_FEEDIN_ADJUSTMENT_OFFSET, DEFAULT_FEEDIN_ADJUSTMENT_OFFSET
                ),
            ),
        )
    )
