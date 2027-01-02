"""One reading of a sensor: its value, when it was measured, and where it came from.

A value that is missing, no number or too old is no value; ``problem`` says why. The
age counts from the last report, not from the last change: a value may stand still.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .convert import finite_number

_FACTORS = {
    "level": {"%": 1.0},
    "energy": {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0},
    "power": {"W": 1.0, "kW": 1000.0, "MW": 1_000_000.0},
    "price": {"EUR/kWh": 1.0, "€/kWh": 1.0, "EUR/MWh": 0.001, "€/MWh": 0.001},
}


@dataclass(frozen=True)
class Reading:
    """A value, or the reason why there is none."""

    source: str | None
    value: float | None = None
    measured_at: datetime | None = None
    problem: str | None = None


# (entity, kind, maximum age) -> reading; kind is "power", "energy", "price" or None.
Reader = Callable[[str | None, str | None, timedelta | None], Reading]


def read(
    hass: Any,
    entity_id: str | None,
    kind: str | None,
    max_age: timedelta | None,
    now: datetime,
) -> Reading:
    """Read an entity, in W, kWh or €/kWh."""
    if not entity_id:
        return Reading(None)
    state = hass.states.get(entity_id)
    if state is None:
        return Reading(entity_id, problem="does not exist")
    measured = getattr(state, "last_reported", None) or getattr(
        state, "last_updated", None
    )
    measured = dt_util.as_utc(measured) if isinstance(measured, datetime) else None
    value = finite_number(state.state)
    if value is None:
        return Reading(entity_id, None, measured, "has no value")
    if kind is not None:
        unit = (state.attributes or {}).get("unit_of_measurement")
        factor = _FACTORS[kind].get(unit)
        if factor is None:
            return Reading(
                entity_id, None, measured, f"has the wrong unit ({unit or 'none'})"
            )
        value *= factor
    if max_age is not None and (measured is None or now - measured > max_age):
        return Reading(entity_id, None, measured, "is too old")
    return Reading(entity_id, value, measured)
