"""The all-in purchase price: one formula for every part of the planner.

``(raw * multiplier + offset + transport) * VAT``. The order of calculation is
fixed, so that equal inputs give the same number everywhere. What to do without a
known transport cost differs per caller and stays with the caller.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .const import (
    CONF_BUY_VAT_MULTIPLIER,
    CONF_PRICE_ADJUSTMENT_MULTIPLIER,
    CONF_PRICE_ADJUSTMENT_OFFSET,
    DEFAULT_BUY_VAT_MULTIPLIER,
    DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER,
    DEFAULT_PRICE_ADJUSTMENT_OFFSET,
)


@dataclass(frozen=True)
class BuyPrice:
    """The settings that turn a raw Nord Pool price into the price paid."""

    multiplier: float
    offset: float
    vat: float

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "BuyPrice":
        """Read the settings as they are; sensors and plans use them unchecked."""
        return cls(
            config.get(
                CONF_PRICE_ADJUSTMENT_MULTIPLIER, DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER
            ),
            config.get(CONF_PRICE_ADJUSTMENT_OFFSET, DEFAULT_PRICE_ADJUSTMENT_OFFSET),
            config.get(CONF_BUY_VAT_MULTIPLIER, DEFAULT_BUY_VAT_MULTIPLIER),
        )

    def energy(self, raw: float) -> float:
        """Return the supplier's price (€/kWh), before transport and VAT."""
        return raw * self.multiplier + self.offset

    def all_in(self, raw: float, transport: float) -> float:
        """Return the price paid (€/kWh)."""
        return (self.energy(raw) + transport) * self.vat
