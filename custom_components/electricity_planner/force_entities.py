"""Entities of the force charge: status, percentage, start and stop."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfPower
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import CONF_MAIN_BREAKER_LIMIT, DEFAULT_MAIN_BREAKER_LIMIT, DOMAIN
from .coordinator import ElectricityPlannerCoordinator

# (key, name, icon)
_BUTTONS = (
    ("force_battery_start", "Force Charge Battery", "mdi:battery-charging-high"),
    ("force_car_start", "Force Charge Car", "mdi:car-electric"),
    ("force_stop", "Stop Force Charge", "mdi:stop-circle-outline"),
)


class _ForceEntity(CoordinatorEntity):
    """Name, identifier and device of a force charge entity."""

    _domain: str

    def __init__(
        self,
        coordinator: ElectricityPlannerCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._attr_name = f"{entry.title} {name}"
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_icon = icon
        slug = slugify(entry.title or "electricity_planner")
        self.entity_id = f"{self._domain}.{slug}_{key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": entry.title,
            "manufacturer": "Electricity Planner",
            "model": "Smart Charging Controller",
        }

    @property
    def _status(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("force_charge") or {}


class ForceChargeSensor(_ForceEntity, SensorEntity):
    """What is forced: off, battery, car, both or paused; the words are attributes."""

    _domain = "sensor"
    _unrecorded_attributes = frozenset({"batteries", "battery_detail", "detail"})

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(
            coordinator, entry, "force_charge", "Force Charge", "mdi:lightning-bolt"
        )

    @property
    def native_value(self) -> str | None:
        """Return what is forced."""
        return self._status.get("state")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the sentences and numbers for the pages."""
        return {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in self._status.items()
            if key != "state"
        }


class CarForceChargeBinarySensor(_ForceEntity, BinarySensorEntity):
    """On while the car is forced; an automation switches the charger on with it."""

    _domain = "binary_sensor"

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(
            coordinator,
            entry,
            "car_force_charge",
            "Car Force Charge",
            "mdi:car-electric",
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether the car is forced."""
        return self._status.get("car_active")


class ForceTargetNumber(_ForceEntity, NumberEntity):
    """The percentage of the next force charge of the battery."""

    _domain = "number"
    _attr_native_min_value = 5
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the number."""
        super().__init__(
            coordinator,
            entry,
            "force_charge_target",
            "Force Charge Battery To",
            "mdi:battery-arrow-up",
        )

    @property
    def native_value(self) -> float:
        """Return the chosen percentage, or the normal maximum."""
        return self.coordinator.force.target

    async def async_set_native_value(self, value: float) -> None:
        """Remember the percentage; a running force keeps its own until restarted."""
        await self.coordinator.async_set_force_target(value)
        self.async_write_ha_state()


class MainBreakerLimitNumber(_ForceEntity, NumberEntity):
    """Highest grid import a forced charge may ask for."""

    _domain = "number"
    _attr_native_min_value = 1000
    _attr_native_max_value = 50000
    _attr_native_step = 100
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_mode = NumberMode.BOX
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the number."""
        super().__init__(
            coordinator,
            entry,
            CONF_MAIN_BREAKER_LIMIT,
            "Main Breaker Limit",
            "mdi:fuse",
        )
        self._entry = entry

    @property
    def native_value(self) -> float:
        """Return the limit in watts."""
        return self.coordinator.config.get(
            CONF_MAIN_BREAKER_LIMIT, DEFAULT_MAIN_BREAKER_LIMIT
        )

    async def async_set_native_value(self, value: float) -> None:
        """Store the limit as an option and calculate again."""
        self.hass.config_entries.async_update_entry(
            self._entry,
            options={**self._entry.options, CONF_MAIN_BREAKER_LIMIT: int(value)},
        )
        self.coordinator.config[CONF_MAIN_BREAKER_LIMIT] = int(value)
        self.coordinator.decision_engine.refresh_settings(self.coordinator.config)
        await self.coordinator.async_request_refresh()


class ForceButton(_ForceEntity, ButtonEntity):
    """Start or stop a force charge."""

    _domain = "button"

    def __init__(
        self,
        coordinator: ElectricityPlannerCoordinator,
        entry: ConfigEntry,
        description: tuple[str, str, str],
        action: Callable[[], Awaitable[None]],
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator, entry, *description)
        self._action = action

    @property
    def available(self) -> bool:
        """Stopping must stay possible when an update fails."""
        return True

    async def async_press(self) -> None:
        """Do it and calculate again."""
        await self._action()
        await self.coordinator.async_request_refresh()


def force_buttons(
    coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry
) -> list[ForceButton]:
    """Return the start and stop buttons."""
    actions = (
        lambda: coordinator.async_start_force_charge("battery"),
        lambda: coordinator.async_start_force_charge("car"),
        coordinator.async_stop_force_charge,
    )
    return [
        ForceButton(coordinator, entry, description, action)
        for description, action in zip(_BUTTONS, actions, strict=True)
    ]
