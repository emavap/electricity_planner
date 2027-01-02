"""More grid connections: their settings, and what they measure. Watching only.

Nothing here takes part in a decision of the main connection. A mistake in these
settings or a silent sensor is reported and changes nothing else.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import const
from .const import (
    CONF_EXTRA_CONNECTIONS,
    CONF_ONLY_METER,
    CONF_PRIVATE_BATTERIES,
    CONF_SHARED_BATTERY,
    DEFAULT_BASE_GRID_SETPOINT,
    DEFAULT_MAX_BATTERY_POWER,
    DEFAULT_MAX_GRID_POWER,
)
from .contracts import Contract, Contracts, DynamicPrice, FixedPrice, MonthlyPrice
from .convert import finite_number
from .inputs import Reader, read
from .site import GridConnection

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

DYNAMIC, FIXED, DAY_NIGHT = "dynamic", "fixed", "day_night"
MONTHLY, FROM_SENSOR = "monthly", "sensor"
CONTRACT_TYPES = (DYNAMIC, FIXED, DAY_NIGHT, MONTHLY, FROM_SENSOR)

# The settings of the targets for two houses (shared_settings.py). Like a meter, they are
# not for the planner of the first house.
CONF_SHARED_TARGETS = "shared_targets"

METER_MAX_AGE = timedelta(seconds=60)
LOAD_MAX_AGE = timedelta(minutes=5)
PEAK_MAX_AGE = timedelta(hours=24)
# Warn this long before a day without a contract.
_GAP_DAYS = 30


def _day(value: Any) -> date | None:
    if not value:
        return None
    day = dt_util.parse_date(str(value))
    if day is None:
        raise ValueError(f"no date: {value}")
    return day


def _amount(item: Mapping[str, Any], key: str, default: float | None = None) -> float:
    value = finite_number(item.get(key, default))
    if value is None:
        raise ValueError(f"{key} is missing")
    return value


def contract_from_settings(
    item: Mapping[str, Any], reader: Reader, now: datetime
) -> tuple[Contract, str | None]:
    """Return a contract and what is wrong with its sensor, if anything."""
    kind, problem = item.get("type"), None
    costs = FixedPrice(
        _amount(item, "grid_day", 0.0), finite_number(item.get("grid_night"))
    )
    vat = _amount(item, "vat", 1.0)
    offset = _amount(item, "offset", 0.0)
    if kind == DYNAMIC:
        buy: Any = DynamicPrice(_amount(item, "multiplier", 1.0), offset)
    elif kind == FIXED:
        buy = FixedPrice(_amount(item, "day"))
    elif kind == DAY_NIGHT:
        buy = FixedPrice(_amount(item, "day"), _amount(item, "night"))
    elif kind in (MONTHLY, FROM_SENSOR):
        # An index or a price by hand is not reported again, so it has no age limit.
        reading = reader(item.get("price_entity"), "price", None)
        if reading.problem or (reading.source is None and kind == FROM_SENSOR):
            problem = (
                f"{reading.source or 'price sensor'} {reading.problem or 'is missing'}"
            )
        value = reading.value
        if kind == FROM_SENSOR:
            # The sensor holds the whole price, with taxes and VAT.
            costs, vat = FixedPrice(0.0), 1.0
            buy = MonthlyPrice(1.0, 0.0, _this_and_next(value, now), False)
        else:
            buy = MonthlyPrice(
                _amount(item, "multiplier", 1.0), offset, _this_and_next(value, now)
            )
    else:
        raise ValueError(f"unknown type of contract: {kind}")
    return (
        Contract(
            buy=buy,
            vat=vat,
            sell_multiplier=_amount(item, "sell_multiplier", 0.0),
            sell_offset=_amount(item, "sell_offset", 0.0),
            first_day=_day(item.get("first_day")),
            last_day=_day(item.get("last_day")),
            name=str(item.get("name") or kind),
            grid_costs=costs,
        ),
        problem,
    )


def _this_and_next(value: float | None, now: datetime) -> tuple[tuple[str, float], ...]:
    """Use the last known price for this month, and for tomorrow in the next one."""
    if value is None:
        return ()
    today = dt_util.as_local(now).date()
    months = {f"{day:%Y-%m}" for day in (today, today + timedelta(days=2))}
    return tuple((month, value) for month in sorted(months))


def connection_from_settings(
    item: Mapping[str, Any], reader: Reader, now: datetime
) -> tuple[GridConnection, list[str]]:
    """Return a connection and the problems of its contracts."""
    contracts, problems = [], []
    today = dt_util.as_local(now).date()
    for settings in item.get("contracts") or ():
        contract, problem = contract_from_settings(settings, reader, now)
        contracts.append(contract)
        if problem and contract.covers(today):
            problems.append(problem)
    connection = GridConnection(
        key=str(item["key"]),
        contracts=Contracts(tuple(contracts)),
        grid_power_entity=item.get("grid_power_entity"),
        month_peak_entity=item.get("month_peak_entity"),
        max_grid_power=_amount(item, "max_grid_power", DEFAULT_MAX_GRID_POWER),
        max_battery_power=_amount(item, "max_battery_power", DEFAULT_MAX_BATTERY_POWER),
        name=str(item.get("name") or item["key"]),
        import_is_negative=item.get("import_is_negative") is True,
        base_grid_setpoint=_amount(
            item, "base_grid_setpoint", DEFAULT_BASE_GRID_SETPOINT
        ),
        load_entity=item.get("load_entity"),
        solar_entity=item.get("solar_entity"),
        solar_today_entity=item.get("solar_today_entity"),
        solar_tomorrow_entity=item.get("solar_tomorrow_entity"),
        car_entity=item.get("car_entity"),
        inverter_online_entity=item.get("inverter_online_entity"),
    )
    return connection, problems


_LOCKED_KEYS = (CONF_EXTRA_CONNECTIONS, CONF_SHARED_BATTERY, CONF_PRIVATE_BATTERIES)
_OWN_PAGES = (*_LOCKED_KEYS, CONF_SHARED_TARGETS)


def _is_meter(item: Any) -> bool:
    return isinstance(item, Mapping) and item.get(CONF_ONLY_METER) is True


def settings_in_use(entry: Any) -> dict[str, Any]:
    """Return the settings the planner works with; the stored ones are not changed.

    What is left out here exists for no other part: a connection that is only a meter,
    and while locked everything about more connections.
    """
    config = {**entry.data, **(entry.options or {})}
    config.pop(CONF_SHARED_TARGETS, None)
    if const.MORE_CONNECTIONS_LOCKED:
        for key in _LOCKED_KEYS:
            config.pop(key, None)
    items = config.get(CONF_EXTRA_CONNECTIONS)
    if isinstance(items, (list, tuple)):
        # None left is the same as never any: a meter that comes or goes is no change.
        config[CONF_EXTRA_CONNECTIONS] = [i for i in items if not _is_meter(i)]
        if not config[CONF_EXTRA_CONNECTIONS]:
            del config[CONF_EXTRA_CONNECTIONS]
    return config


def stored_connections(entry: Any) -> list[Any]:
    """Return all connections as the entry holds them now."""
    items = {**entry.data, **(entry.options or {})}.get(CONF_EXTRA_CONNECTIONS)
    return list(items) if isinstance(items, (list, tuple)) else []


def targets_of(entry: Any) -> Mapping[str, Any]:
    """Return the settings of the shared targets as the entry holds them now."""
    block = {**entry.data, **(entry.options or {})}.get(CONF_SHARED_TARGETS)
    return block if isinstance(block, Mapping) else {}


def meters_of(entry: Any) -> list[Mapping[str, Any]]:
    """Return the connections that are only a meter; the planner never sees them."""
    return [i for i in stored_connections(entry) if _is_meter(i) and i.get("key")]


def settings_to_save(
    settings: Mapping[str, Any], entry: Any = None, pages: bool = False
) -> dict[str, Any]:
    """Return the settings of a form as they may be stored.

    ``pages``: the form had the pages of more connections, so it decides about them. Any
    other form does not: their options are those of the entry at this moment, not those
    of when the form was opened. The meters have pages of their own.
    """
    if not const.MORE_CONNECTIONS_LOCKED:
        if entry is None:
            return dict(settings)
        if pages:
            items = [
                *settings_of(settings),
                *filter(_is_meter, stored_connections(entry)),
            ]
            kept = {CONF_EXTRA_CONNECTIONS: items}
            if CONF_SHARED_TARGETS in entry.options:
                kept[CONF_SHARED_TARGETS] = entry.options[CONF_SHARED_TARGETS]
            return {
                **{k: v for k, v in settings.items() if k != CONF_SHARED_TARGETS},
                **kept,
            }
    now = {} if entry is None else entry.options
    return {
        **{key: value for key, value in settings.items() if key not in _OWN_PAGES},
        **{key: now[key] for key in _OWN_PAGES if key in now},
    }


def settings_of(config: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return the settings of the extra connections that have a key; no bare meters."""
    items = config.get(CONF_EXTRA_CONNECTIONS)
    if not isinstance(items, (list, tuple)):
        return []
    return [
        i for i in items if isinstance(i, Mapping) and i.get("key") and not _is_meter(i)
    ]


class ConnectionWatcher:
    """Read the extra connections in every update."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        # What was built last, for the shared plan.
        self.connections: dict[str, GridConnection] = {}

    def update(self, data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Return what every extra connection measures and pays; never raises."""
        now = dt_util.utcnow()
        self.connections = {}
        result = {}
        for item in settings_of(self._coordinator.config):
            key = str(item["key"])
            try:
                result[key] = self._watch(item, data, now)
            except Exception as err:
                _LOGGER.debug("Grid connection %s", key, exc_info=True)
                result[key] = {
                    "name": item.get("name") or key,
                    "problems": [f"settings are wrong: {err}"],
                }
        return result

    def _watch(
        self, item: Mapping[str, Any], data: dict[str, Any], now: datetime
    ) -> dict[str, Any]:
        def reader(entity_id: str | None, kind: str | None, age: timedelta | None):
            return read(self._coordinator.hass, entity_id, kind, age, now)

        connection, problems = connection_from_settings(item, reader, now)
        meter = reader(connection.grid_power_entity, "power", METER_MAX_AGE)
        peak = reader(connection.month_peak_entity, "power", PEAK_MAX_AGE)
        load = reader(connection.load_entity, "power", LOAD_MAX_AGE)
        solar = reader(connection.solar_entity, "power", LOAD_MAX_AGE)
        car = reader(connection.car_entity, "power", LOAD_MAX_AGE)
        for reading in (meter, peak, load, solar, car):
            if reading.problem:
                problems.append(f"{reading.source} {reading.problem}")
        if meter.source is None:
            problems.append("no meter chosen")
        today = dt_util.as_local(now).date()
        gap = connection.contracts.first_gap(today, _GAP_DAYS)
        if gap is not None:
            problems.append(f"no contract on {gap:%d %b %Y}")

        contract = connection.contracts.at(now)
        analysis = data.get("price_analysis") or {}
        raw = finite_number(analysis.get("raw_current_price"))
        if raw is None:
            raw = finite_number(data.get("current_price"))
        # Only an hourly contract needs the price of the hour.
        needs_raw = contract is not None and isinstance(contract.buy, DynamicPrice)
        price = sell = None
        if contract is not None and (raw is not None or not needs_raw):
            price = contract.buy_price(raw or 0.0, 0.0, now)
        if contract is not None and raw is not None:
            sell = contract.sell_price(raw)
        self.connections[connection.key] = connection
        import_w = None if meter.value is None else connection.import_w(meter.value)
        return {
            "name": connection.name,
            "import_w": import_w,
            "month_peak_w": peak.value,
            # Without an inverter there the house uses what the meter shows.
            "load_w": load.value if connection.load_entity else import_w,
            "solar_w": solar.value,
            "car_w": car.value,
            "price": price,
            "sell_price": sell,
            "contract": None if contract is None else contract.name,
            "contract_ends": (
                None
                if contract is None or contract.last_day is None
                else contract.last_day.isoformat()
            ),
            "problems": problems,
        }
