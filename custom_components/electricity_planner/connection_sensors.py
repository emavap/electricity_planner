"""Sensors of an extra grid connection. Without one there are none."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower, UnitOfTime
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .bank_account import SharedAccount
from .connection_car import car_settings_of
from .connection_car_entities import ConnectionCarPlan, car_entities
from .connections import settings_of
from .const import DOMAIN
from .entity_base import PlannerEntity
from .shared_plan import inverter_from_settings
from .shared_types import Settings, Snapshot
from .site import MAIN_CONNECTION

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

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


def remove_old_connection_sensors(
    hass: Any, entry: Any, config: Any, others: Collection[str] = ()
) -> None:
    """Remove the sensors of a connection that is no longer in the settings.

    ``others``: ids that belong to a meter, so they stay.
    """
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
            and found.unique_id not in others
            and found.unique_id.startswith(f"{entry.entry_id}_{_PREFIX}")
            and (
                not found.unique_id.startswith(keep) or found.unique_id.startswith(gone)
            )
        ):
            registry.async_remove(found.entity_id)


# -- the balance between two houses -----------------------------------------------
_HOURS = UnitOfTime.HOURS
# Per house: (field of its account, name, unit, decimals).
_MONEY = (
    ("paid_in", "paid into the shared battery", CURRENCY_EURO_CODE, 5),
    ("taken_out", "taken out of the shared battery", CURRENCY_EURO_CODE, 5),
    ("wear", "wear of the shared battery", CURRENCY_EURO_CODE, 5),
    ("in_unknown", "put in without a price", UnitOfEnergy.KILO_WATT_HOUR, 4),
    ("out_unknown", "taken out of unknown cost", UnitOfEnergy.KILO_WATT_HOUR, 4),
    ("gap", "time without measurement", _HOURS, 4),
)
_CLASSES = {
    CURRENCY_EURO_CODE: SensorDeviceClass.MONETARY,
    UnitOfEnergy.KILO_WATT_HOUR: SensorDeviceClass.ENERGY,
    _HOURS: SensorDeviceClass.DURATION,
}
_ROLES = ("first", "second")


class _BalanceSensor(SensorEntity):
    """A total since the last start; ``last_reset`` tells when that was."""

    _attr_should_poll = False
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2

    def __init__(self, entry: Any, slug: str, unit: str) -> None:
        """Set the ids. They never follow the name of a house."""
        self._there = self._gone = False
        self._attr_available = False
        self._attr_unique_id = f"{entry.entry_id}_{slug}"
        self.entity_id = f"sensor.{slugify(entry.title or DOMAIN)}_{slug}"
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = _CLASSES[unit]

    async def async_added_to_hass(self) -> None:
        """From now on it can show something, unless it is not wanted any more."""
        self._there = True
        if self._gone:
            # A moment later: Home Assistant still writes its first state after this.
            registry = er.async_get(self.hass)
            self.hass.loop.call_soon(registry.async_remove, self.entity_id)

    async def async_will_remove_from_hass(self) -> None:
        """Be quiet again."""
        self._there = False

    def leave(self) -> None:
        """Not wanted any more, also when Home Assistant is still adding it."""
        self._gone = True

    def show(self, account: SharedAccount | None, since: datetime) -> None:
        """Show the account; without one nothing is known."""
        self._attr_available = account is not None
        if account is not None:
            self._attr_last_reset = since
            self._take(account, since)
        if self._there:
            self.async_write_ha_state()

    def _take(self, account: SharedAccount, since: datetime) -> None:
        raise NotImplementedError


class HouseMoneySensor(_BalanceSensor):
    """One amount of one house."""

    def __init__(self, entry: Any, number: int, item: tuple[str, str, str, int]):
        """Set which amount of which house: 0 or 1."""
        self._number = number
        self._field, self._label, unit, self._digits = item
        super().__init__(entry, f"shared_{_ROLES[number]}_{self._field}", unit)

    def take_name(self, title: str, names: tuple[str, str]) -> None:
        """Take the name from the settings."""
        self._attr_name = f"{title} {names[self._number]} {self._label}"

    def _take(self, account: SharedAccount, since: datetime) -> None:
        value = getattr(account.houses[self._number], self._field)
        self._attr_native_value = round(value, self._digits)


class SharedBalanceSensor(_BalanceSensor):
    """Who owes whom. Above zero: the second house owes the first."""

    _attr_icon = "mdi:scale-balance"
    _unrecorded_attributes = frozenset(
        {
            "counting_since",
            "unknown_cost_kwh",
            *(f"{role}_in_battery" for role in _ROLES),
            *(f"{role}_corrections" for role in _ROLES),
        }
    )

    def __init__(self, entry: Any) -> None:
        """Set the ids."""
        super().__init__(entry, "shared_balance", CURRENCY_EURO_CODE)

    def take_name(self, title: str, names: tuple[str, str]) -> None:
        """Take the name from the settings."""
        self._attr_name = f"{title} balance between the houses"

    def _take(self, account: SharedAccount, since: datetime) -> None:
        self._attr_native_value = round(account.balance, 5)
        # What the page needs so that the check per house comes out.
        shown: dict[str, Any] = {
            "counting_since": since.isoformat(),
            "unknown_cost_kwh": round(account.unknown, 4),
        }
        for role, house in zip(_ROLES, account.houses):
            shown[f"{role}_in_battery"] = round(house.in_pool, 5)
            shown[f"{role}_corrections"] = round(house.corrected, 5)
        self._attr_extra_state_attributes = shown


class SharedBalance:
    """HOOK for the publisher of the shared targets, which calls three things.

    * ``apply`` at every start and change of its settings: ``on`` is True only for the
      position on, never for the trial. Off removes the sensors.
    * ``follow`` with every snapshot that it makes for the decision.
    * ``stop`` when it stops, so at an unload. The sensors stay known.

    Nothing comes back, so no decision can look at the account, and ``follow`` never
    raises. Every ``apply`` with ``on`` begins a new account.
    """

    def __init__(self, hass: Any, entry: Any) -> None:
        """Nothing exists until ``apply``."""
        self._hass, self._entry = hass, entry
        self._since = dt_util.utcnow()
        self.account: SharedAccount | None = None
        self.sensors: list[HouseMoneySensor | SharedBalanceSensor] = []

    def _new(self) -> list[HouseMoneySensor | SharedBalanceSensor]:
        return [
            SharedBalanceSensor(self._entry),
            *(
                HouseMoneySensor(self._entry, n, item)
                for n in (0, 1)
                for item in _MONEY
            ),
        ]

    def apply(
        self,
        on: bool,
        settings: Settings | None = None,
        add_entities: Callable[..., None] | None = None,
    ) -> None:
        """Begin again, or go. ``settings`` is None when they are not complete."""
        if not on:
            self._remove()
            return
        fresh = [] if self.sensors else self._new()
        self.sensors = self.sensors or fresh
        self._since = dt_util.utcnow()
        self.account = None if settings is None else SharedAccount(settings)
        names = ("first house", "second house")
        if settings is not None:
            names = (settings.first.name, settings.second.name)
        for sensor in self.sensors:
            sensor.take_name(self._entry.title, names)
        self._show()
        if fresh and add_entities is not None:
            add_entities(fresh, False)

    def follow(self, snapshot: Snapshot) -> None:
        """Book until this moment, and show it. Never raises."""
        if self.account is None:
            return
        try:
            self.account.follow(snapshot)
            self._show()
        except Exception:
            _LOGGER.exception("The balance between the houses stops until a new start")
            self.account = None
            with suppress(Exception):
                self._show()

    def stop(self) -> None:
        """Be quiet; what was shown last stays in the statistics."""
        self.account, self.sensors = None, []

    def _show(self) -> None:
        for sensor in self.sensors:
            sensor.show(self.account, self._since)

    def _remove(self) -> None:
        """Remove the sensors, also those of an earlier run."""
        for sensor in self.sensors:
            sensor.leave()
        self.stop()
        registry = er.async_get(self._hass)
        for sensor in self._new():
            found = registry.async_get_entity_id("sensor", DOMAIN, sensor.unique_id)
            if found:
                registry.async_remove(found)
