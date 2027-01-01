"""Time platform for Electricity Planner."""

from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .connection_car_entities import ConnectionCarTime, car_entities
from .const import DOMAIN
from .coordinator import ElectricityPlannerCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the time entities."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    others = car_entities(coordinator, entry, ConnectionCarTime)
    async_add_entities([CarReadyTime(coordinator, entry), *others])


class CarReadyTime(CoordinatorEntity, TimeEntity):
    """The time at which the car should be ready."""

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the time."""
        super().__init__(coordinator)
        self._attr_name = f"{entry.title} Car Ready Time"
        self._attr_unique_id = f"{entry.entry_id}_car_ready_time"
        slug = slugify(entry.title or "electricity_planner")
        self.entity_id = f"time.{slug}_car_ready_time"
        self._attr_icon = "mdi:clock-check-outline"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": entry.title,
            "manufacturer": "Electricity Planner",
            "model": "Smart Charging Controller",
        }

    @property
    def available(self) -> bool:
        """The chosen time stays readable when an update fails."""
        return True

    @property
    def native_value(self) -> time | None:
        """Return the chosen local time."""
        return dt_util.parse_time(self.coordinator.car_ready.ready_time)

    async def async_set_value(self, value: time) -> None:
        """Remember the time and plan again."""
        await self.coordinator.car_ready.async_set_ready_time(value)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
