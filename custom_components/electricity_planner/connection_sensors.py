"""Sensors of an extra grid connection. Without one there are none."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .connection_car import car_settings_of
from .connection_car_entities import ConnectionCarPlan, car_entities
from .connections import settings_of
from .const import DOMAIN
from .entity_base import PlannerEntity
from .shared_plan import inverter_from_settings
from .site import MAIN_CONNECTION

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_PREFIX = "connection_"
# The unit of money must be a code; the sign is not allowed.
CURRENCY_EURO_CODE = "EUR"


class ConnectionSensor(PlannerEntity, SensorEntity):
    """One value of one connection."""

    _domain = "sensor"
    _attr_entity_registry_enabled_default = True

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: Any, item: Any
    ) -> None:
        """Set the ids from the key, which never changes, and the name."""
        self._key = str(item["key"])
        self._suffix = f"{_PREFIX}{self._key}_{self._value}"
        self._slug = f"{slugify(self._key)}_{self._value}"
        super().__init__(coordinator, entry)
        self._attr_name = f"{entry.title} {item.get('name') or self._key} {self._label}"

    _value: str
    _label: str

    @property
    def _watched(self) -> dict[str, Any]:
        connections = (self.coordinator.data or {}).get("connections") or {}
        return connections.get(self._key) or {}

    @property
    def native_value(self) -> Any:
        """Return the value; None when it is not known."""
        value = self._watched.get(self._value)
        return round(value, 5) if isinstance(value, float) else value


class ConnectionPrice(ConnectionSensor):
    """What a kWh costs there now."""

    _value, _label = "price", "electricity price"
    _attr_native_unit_of_measurement = "EUR/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:currency-eur"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the contract."""
        return {
            key: self._watched.get(key)
            for key in ("contract", "contract_ends", "sell_price")
        }


class ConnectionImport(ConnectionSensor):
    """What the meter takes from the grid now."""

    _value, _label = "import_w", "grid import"
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT


class ConnectionStatus(ConnectionSensor):
    """Whether everything needed is known."""

    _value, _label = "status", "status"
    _attr_icon = "mdi:transmission-tower"

    @property
    def native_value(self) -> str:
        """Return ok, attention or unknown."""
        if not self._watched:
            return "unknown"
        return "attention" if self._watched.get("problems") else "ok"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Name every problem."""
        return {
            "problems": self._watched.get("problems") or [],
            "month_peak_w": self._watched.get("month_peak_w"),
            "load_w": self._watched.get("load_w"),
        }


class SharedPlanSensor(PlannerEntity, SensorEntity):
    """What the plan for the shared battery would do. It controls nothing."""

    _domain = "sensor"
    _suffix = f"{_PREFIX}shared_plan"
    _slug = "shared_battery_plan"
    _attr_icon = "mdi:battery-sync"
    _unrecorded_attributes = frozenset(
        {"since_start", "today", "month", "next_change", "level_corrections"}
    )

    def __init__(self, coordinator: ElectricityPlannerCoordinator, entry: Any) -> None:
        """Set the name."""
        super().__init__(coordinator, entry)
        self._attr_name = f"{entry.title} shared battery plan (only watching)"

    @property
    def _plan(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("shared_plan") or {}

    @property
    def native_value(self) -> str:
        """Return active, resting or waiting."""
        return self._plan.get("state") or "waiting"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the modes, the limits and the account."""
        return {key: value for key, value in self._plan.items() if key != "state"}


# What the shared plan counts per connection: (field, name, unit, decimals).
_COUNTED = (
    ("bought_kwh", "bought", UnitOfEnergy.KILO_WATT_HOUR, 4),
    ("sold_kwh", "sold", UnitOfEnergy.KILO_WATT_HOUR, 4),
    ("into_battery_kwh", "into the battery", UnitOfEnergy.KILO_WATT_HOUR, 4),
    ("from_battery_kwh", "from the battery", UnitOfEnergy.KILO_WATT_HOUR, 4),
    ("house_unknown_kwh", "use of unknown cost", UnitOfEnergy.KILO_WATT_HOUR, 4),
    ("house_eur", "cost", CURRENCY_EURO_CODE, 5),
    ("measured_eur", "cost of the real meter", CURRENCY_EURO_CODE, 5),
)


class SharedPlanTotal(PlannerEntity, SensorEntity):
    """A total of the shared plan since the last start.

    It begins at zero with every start, and ``last_reset`` tells when. With that the
    statistics of Home Assistant go on counting. Money can also go down, and for money
    Home Assistant only allows this state class.
    """

    _domain = "sensor"
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(
        self,
        coordinator: ElectricityPlannerCoordinator,
        entry: Any,
        connection: tuple[str, str],
        counted: tuple[str, str, str, int],
    ) -> None:
        """Set what it counts, and for which connection."""
        self._key, name = connection
        self._field, label, unit, digits = counted
        self._suffix = f"{_PREFIX}{self._key}_plan_{self._field}"
        self._slug = f"{slugify(self._key)}_plan_{self._field}"
        super().__init__(coordinator, entry)
        self._attr_name = f"{entry.title} {name} plan: {label}"
        self._attr_native_unit_of_measurement = unit
        self._attr_suggested_display_precision = 2
        self._digits = digits
        money = unit == CURRENCY_EURO_CODE
        self._attr_device_class = (
            SensorDeviceClass.MONETARY if money else SensorDeviceClass.ENERGY
        )

    @property
    def _plan(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("shared_plan") or {}

    @property
    def native_value(self) -> float | None:
        """Return the total; None before the start, or when no cost is known."""
        row = (self._plan.get("since_start") or {}).get(self._key)
        if row is None:
            return None
        value = row.get(self._field, 0.0)
        return None if value is None else round(value, self._digits)

    @property
    def last_reset(self) -> datetime | None:
        """Return since when it counts."""
        since = self._plan.get("counting_since")
        return dt_util.parse_datetime(since) if since else None


def _shared_connections(config: Any) -> list[tuple[str, str]]:
    """Return the connections in the shared plan, with their names."""
    others = [
        (str(item["key"]), str(item.get("name") or item["key"]))
        for item in settings_of(config)
        if inverter_from_settings(item)
    ]
    return [(MAIN_CONNECTION, "first connection"), *others] if others else []


def connection_sensors(
    coordinator: ElectricityPlannerCoordinator, entry: Any
) -> list[SensorEntity]:
    """Return the sensors of every extra connection."""
    sensors: list[SensorEntity] = [
        kind(coordinator, entry, item)
        for item in settings_of(coordinator.config)
        for kind in (ConnectionPrice, ConnectionImport, ConnectionStatus)
    ]
    sensors.extend(car_entities(coordinator, entry, ConnectionCarPlan))
    if coordinator.shared_plan.wanted:
        sensors.append(SharedPlanSensor(coordinator, entry))
        sensors.extend(
            SharedPlanTotal(coordinator, entry, connection, counted)
            for connection in _shared_connections(coordinator.config)
            for counted in _COUNTED
        )
    return sensors


def remove_old_connection_sensors(hass: Any, entry: Any, config: Any) -> None:
    """Remove the sensors of a connection that is no longer in the settings."""
    items = settings_of(config)
    keep = tuple(f"{entry.entry_id}_{_PREFIX}{item['key']}_" for item in items)
    if any(inverter_from_settings(item) for item in items):
        keep += (f"{entry.entry_id}_{SharedPlanSensor._suffix}",)
        keep += (f"{entry.entry_id}_{_PREFIX}{MAIN_CONNECTION}_plan_",)
    cars = {str(item["key"]) for item in car_settings_of(config)}
    shared = {key for key, _name in _shared_connections(config)}
    gone = tuple(
        f"{entry.entry_id}_{_PREFIX}{item['key']}_plan_"
        for item in items
        if str(item["key"]) not in shared
    )
    gone += tuple(
        f"{entry.entry_id}_{_PREFIX}{item['key']}_car_"
        for item in items
        if str(item["key"]) not in cars
    )
    registry = er.async_get(hass)
    for found in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            found.platform == DOMAIN
            and found.unique_id.startswith(f"{entry.entry_id}_{_PREFIX}")
            and (
                not found.unique_id.startswith(keep) or found.unique_id.startswith(gone)
            )
        ):
            registry.async_remove(found.entity_id)
