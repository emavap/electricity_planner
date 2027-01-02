"""The sensors of a grid connection that is only a meter."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.util import slugify

from .const import DOMAIN

if TYPE_CHECKING:
    from .meter_connection import MeterWatch

# The unit of money must be a code; the sign is not allowed.
_EURO = "EUR"


class MeterSensor(SensorEntity):
    """One value. It does not follow the planner, only its own meter."""

    _attr_should_poll = False
    _value: str
    _label: str

    def __init__(self, watch: MeterWatch) -> None:
        """Set the ids from the key, which never changes."""
        self._watch = watch
        self._there = False
        entry = watch.entry
        self._attr_unique_id = _unique_id(entry, watch.key, self._value)
        title = slugify(entry.title or DOMAIN)
        self.entity_id = f"sensor.{title}_{slugify(watch.key)}_{self._value}"
        self.take_name()

    def take_name(self) -> None:
        """Take the name from the settings."""
        name = self._watch.item.get("name") or self._watch.key
        self._attr_name = f"{self._watch.entry.title} {name} {self._label}"

    async def async_added_to_hass(self) -> None:
        """From now on it can show something."""
        self._there = True

    async def async_will_remove_from_hass(self) -> None:
        """Be quiet again."""
        self._there = False

    def show(self) -> None:
        """Write the state, when it is in use."""
        if self._there:
            self.async_write_ha_state()


class MeterPrice(MeterSensor):
    """What a kWh costs there now."""

    _value, _label = "price", "electricity price"
    _attr_native_unit_of_measurement = "EUR/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:currency-eur"

    @property
    def native_value(self) -> float | None:
        """Return the price with everything in it."""
        price = self._watch.price
        return None if price is None else round(price, 5)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the contract."""
        return {
            "contract": self._watch.contract,
            "contract_ends": self._watch.contract_ends,
        }


class MeterPower(MeterSensor):
    """What the meter takes from the grid now; below zero it gives back."""

    _value, _label = "import_w", "grid import"
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the power."""
        power = self._watch.power
        return None if power is None else round(power, 1)


class MeterStatus(MeterSensor):
    """Whether everything needed is known."""

    _value, _label = "status", "status"
    _attr_icon = "mdi:transmission-tower"

    @property
    def native_value(self) -> str:
        """Return ok, attention or starting."""
        if self._watch.problems:
            return "attention" if self._watch.hass.is_running else "starting"
        return "ok"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Name every problem."""
        limit = self._watch.item.get("max_grid_power")
        power = self._watch.power
        return {
            "problems": self._watch.problems,
            "above_limit": None if power is None or not limit else power > limit,
        }


class _DayTotal(MeterSensor):
    """A total of today. ``last_reset`` lets the statistics go on over midnight."""

    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2

    @property
    def last_reset(self) -> datetime | None:
        """Return since when it counts."""
        return None if self._watch.account is None else self._watch.account.since


class MeterUse(_DayTotal):
    """What was used today."""

    _value, _label = "use_today", "use today"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY

    @property
    def native_value(self) -> float | None:
        """Return the energy."""
        account = self._watch.account
        return None if account is None else round(account.use_kwh, 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Tell how it was measured, and what is missing."""
        account = self._watch.account
        if account is None:
            return {}
        return {
            "since": account.since.isoformat(),
            "measured_with": (
                "energy meter" if self._watch.by_counter else "power sensor, added up"
            ),
            "not_measured_h": round(account.missing_h, 2),
            "returned_kwh": round(account.returned_kwh, 3),
        }


class MeterCost(_DayTotal):
    """What the use of today costs, as far as its price was known."""

    _value, _label = "cost_today", "cost today"
    _attr_native_unit_of_measurement = _EURO
    _attr_device_class = SensorDeviceClass.MONETARY

    @property
    def native_value(self) -> float | None:
        """Return the cost; None when no price was known for any use."""
        account = self._watch.account
        cost = None if account is None else account.cost
        return None if cost is None else round(cost, 5)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Name the use that has no price, so is not in the cost."""
        account = self._watch.account
        if account is None:
            return {}
        return {
            "since": account.since.isoformat(),
            "use_without_price_kwh": round(account.unpriced_kwh, 4),
        }


_SENSORS = (MeterPrice, MeterPower, MeterStatus, MeterUse, MeterCost)


def _unique_id(entry: Any, key: str, value: str) -> str:
    return f"{entry.entry_id}_connection_{key}_{value}"


def unique_ids(entry: Any, key: str) -> set[str]:
    """Return the ids of the sensors of a meter."""
    return {_unique_id(entry, key, kind._value) for kind in _SENSORS}


def meter_sensors(watch: MeterWatch) -> list[MeterSensor]:
    """Return the sensors of a meter."""
    return [kind(watch) for kind in _SENSORS]
