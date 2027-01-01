"""The site: one battery bank on one or more grid connections.

A grid connection is a meter with its own contract and limits. The present settings
describe exactly one; the rules read it from here, so that a second one needs no
second set of rules. A house with a battery of its own is not a second connection:
it is a site of its own, with its own config entry.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .const import (
    CONF_BASE_GRID_SETPOINT,
    CONF_CAR_CHARGING_POWER_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_MAX_BATTERY_POWER,
    CONF_MAX_GRID_POWER,
    CONF_MONTHLY_GRID_PEAK_ENTITY,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
    CONF_SOLAR_FORECAST_TODAY_ENTITY,
    CONF_SOLAR_PRODUCTION_ENTITY,
    DEFAULT_BASE_GRID_SETPOINT,
    DEFAULT_MAX_BATTERY_POWER,
    DEFAULT_MAX_GRID_POWER,
)
from .contracts import Contracts, contracts_from_config

MAIN_CONNECTION = "main"


@dataclass(frozen=True)
class GridConnection:
    """One meter: its contracts, its sensors, its limit and its inverter."""

    key: str
    contracts: Contracts
    grid_power_entity: str | None
    month_peak_entity: str | None
    max_grid_power: float
    # Of the inverter between this connection and the battery bank.
    max_battery_power: float
    name: str = ""
    # Whether the power sensor counts import below zero, like the main meter does.
    import_is_negative: bool = True
    base_grid_setpoint: float = DEFAULT_BASE_GRID_SETPOINT
    # The use of the house, without cars.
    load_entity: str | None = None
    solar_entity: str | None = None
    solar_today_entity: str | None = None
    solar_tomorrow_entity: str | None = None
    car_entity: str | None = None
    inverter_online_entity: str | None = None

    def import_w(self, reading: float) -> float:
        """Return a reading of the meter with import above zero (W)."""
        return -reading if self.import_is_negative else reading


@dataclass(frozen=True)
class Site:
    """All grid connections; the first one is the main connection."""

    connections: tuple[GridConnection, ...]

    def __post_init__(self) -> None:
        """Refuse a site without a connection, or with the same one twice."""
        keys = [connection.key for connection in self.connections]
        if not keys or len(set(keys)) != len(keys):
            raise ValueError("a site needs grid connections with different keys")

    @property
    def main(self) -> GridConnection:
        """Return the connection that the present settings describe."""
        return self.connections[0]


def site_from_config(config: Mapping[str, Any]) -> Site:
    """Return the site of the settings. Read each time: numbers change them live."""
    return Site(
        (
            GridConnection(
                key=MAIN_CONNECTION,
                contracts=contracts_from_config(config),
                grid_power_entity=config.get(CONF_GRID_POWER_ENTITY),
                month_peak_entity=config.get(CONF_MONTHLY_GRID_PEAK_ENTITY),
                max_grid_power=config.get(CONF_MAX_GRID_POWER, DEFAULT_MAX_GRID_POWER),
                max_battery_power=config.get(
                    CONF_MAX_BATTERY_POWER, DEFAULT_MAX_BATTERY_POWER
                ),
                base_grid_setpoint=config.get(
                    CONF_BASE_GRID_SETPOINT, DEFAULT_BASE_GRID_SETPOINT
                ),
                load_entity=config.get(CONF_HOUSE_CONSUMPTION_ENTITY),
                solar_entity=config.get(CONF_SOLAR_PRODUCTION_ENTITY),
                solar_today_entity=config.get(CONF_SOLAR_FORECAST_TODAY_ENTITY),
                solar_tomorrow_entity=config.get(CONF_SOLAR_FORECAST_ENTITY_TOMORROW),
                car_entity=config.get(CONF_CAR_CHARGING_POWER_ENTITY),
            ),
        )
    )
