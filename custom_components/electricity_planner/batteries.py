"""Which battery the grid can charge, decided in one place."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .const import CONF_BATTERY_CAPACITIES, CONF_BATTERY_SOC_ENTITIES
from .convert import finite_number


def main_battery(config: Mapping[str, Any]) -> str | None:
    """Return the largest battery: it feeds the house and the grid charges it.

    Chosen by configuration only: a lost reading must not move the role to a
    smaller battery.
    """
    capacities = config.get(CONF_BATTERY_CAPACITIES) or {}
    return max(
        config.get(CONF_BATTERY_SOC_ENTITIES) or [],
        key=lambda entity_id: finite_number(capacities.get(entity_id)) or 0,
        default=None,
    )


def main_battery_capacity(config: Mapping[str, Any]) -> float | None:
    """Return the configured capacity of the main battery (kWh)."""
    capacities = config.get(CONF_BATTERY_CAPACITIES) or {}
    return finite_number(capacities.get(main_battery(config)))


def main_battery_level(
    config: Mapping[str, Any], readings: Iterable[Mapping[str, Any]] | None
) -> float | None:
    """Return the level of the main battery (%), or None when it is missing."""
    main = main_battery(config)
    for item in readings or ():
        if item.get("entity_id") == main:
            level = finite_number(item.get("soc"))
            return level if level is not None and 0 <= level <= 100 else None
    return None
