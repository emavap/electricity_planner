"""Binary sensor platform for Electricity Planner."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    CONF_FEEDIN_PRICE_THRESHOLD,
    DEFAULT_FEEDIN_PRICE_THRESHOLD,
    DOMAIN,
)
from .entity_base import ReportEntity, pick
from .force_entities import CarForceChargeBinarySensor


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the binary sensor platform."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    # AUTOMATION SENSORS: Essential binary sensors for automations (3/5 total automation sensors)
    automation_entities = [
        BatteryGridChargingBinarySensor(coordinator, entry, "_automation"),
        CarGridChargingBinarySensor(coordinator, entry, "_automation"),
        FeedinSolarBinarySensor(coordinator, entry, "_automation"),
        InverterDeratingAlarmBinarySensor(coordinator, entry, "_automation"),
    ]

    # DIAGNOSTIC SENSORS: For monitoring and troubleshooting only
    diagnostic_entities = [
        LowPriceBinarySensor(coordinator, entry, "_diagnostic"),
        SolarProductionBinarySensor(coordinator, entry, "_diagnostic"),
        DataAvailabilityBinarySensor(coordinator, entry, "_diagnostic"),
    ]

    entities = automation_entities + diagnostic_entities
    entities.append(CarForceChargeBinarySensor(coordinator, entry))

    async_add_entities(entities, False)


class ElectricityPlannerBinarySensorBase(ReportEntity, BinarySensorEntity):
    """Base class for Electricity Planner binary sensors."""

    _domain = "binary_sensor"


class _GridPermission(ElectricityPlannerBinarySensorBase):
    """Permission to charge from the grid, not a measurement.

    Off without data. The entity id does not follow the name.
    """

    _attr_device_class = BinarySensorDeviceClass.POWER

    @property
    def is_on(self) -> bool | None:
        """Return whether charging from the grid is allowed."""
        return self._data.get(self._suffix, False)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the reason, and the result per phase with three phases."""
        if not self.coordinator.data:
            return {}
        attributes = {"reason": self._data.get(f"{self._suffix}_reason")}
        if phase_results := self._data.get("phase_results"):
            attributes["phase_results"] = phase_results
            attributes["phase_mode"] = self._data.get("phase_mode")
        return attributes


class BatteryGridChargingBinarySensor(_GridPermission):
    """AUTOMATION SENSOR (1/5): Battery grid charging decision."""

    _suffix = "battery_grid_charging"
    _slug = "battery_charge_from_grid"
    _attr_name = "Battery: May Charge from Grid"
    _attr_icon = "mdi:battery-charging"


class CarGridChargingBinarySensor(_GridPermission):
    """AUTOMATION SENSOR (2/5): Car grid charging decision."""

    _suffix = "car_grid_charging"
    _slug = "car_charge_from_grid"
    _attr_name = "Car: May Charge from Grid"
    _attr_icon = "mdi:car-electric"


class LowPriceBinarySensor(ElectricityPlannerBinarySensorBase):
    """DIAGNOSTIC SENSOR: Low electricity price indicator."""

    _suffix = "low_price"
    _attr_name = "Price: Below Threshold"
    _attr_icon = "mdi:currency-eur-off"
    _attr_device_class = BinarySensorDeviceClass.POWER

    @property
    def is_on(self) -> bool | None:
        """Return true if electricity price is low."""
        return self._part("price_analysis").get("is_low_price", False)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if "price_analysis" not in self._data:
            return {}
        price = self._part("price_analysis")
        now, limit = price.get("current_price"), price.get("price_threshold")
        return {
            **pick(price, "current_price", "price_threshold"),
            "price_ratio": round(now / limit, 3) if now is not None and limit else None,
        }


class SolarProductionBinarySensor(ElectricityPlannerBinarySensorBase):
    """DIAGNOSTIC SENSOR: Solar production status indicator."""

    _unrecorded_attributes = frozenset(
        {
            "current_production",
            "house_consumption",
            "available_surplus",
        }
    )

    _suffix = "solar_production"
    _attr_name = "Solar: Producing Power"
    _attr_icon = "mdi:solar-power"
    _attr_device_class = BinarySensorDeviceClass.POWER

    @property
    def is_on(self) -> bool | None:
        """Return true if solar panels are producing power."""
        return self._part("solar_analysis").get("is_producing", False)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if "solar_analysis" not in self._data:
            return {}
        return pick(
            self._part("solar_analysis"),
            "current_production",
            "house_consumption",
            "available_surplus",
            "production_efficiency",
        )


class DataAvailabilityBinarySensor(ElectricityPlannerBinarySensorBase):
    """DIAGNOSTIC SENSOR: Nord Pool data availability status."""

    _unrecorded_attributes = frozenset(
        {
            "last_successful_update",
        }
    )

    _suffix = "data_availability"
    _attr_name = "Data: Nord Pool Available"
    _attr_icon = "mdi:database-check"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    @property
    def is_on(self) -> bool | None:
        """Return true if critical data is available."""
        if not self.coordinator.data:
            return False

        return self.coordinator.is_data_available()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if not self.coordinator.data:
            return {
                "last_successful_update": None,
                "data_unavailable_since": None,
                "unavailable_duration_seconds": None,
            }

        attributes = {}

        # Add availability timestamps from coordinator
        if self.coordinator.last_successful_update:
            attributes["last_successful_update"] = (
                self.coordinator.last_successful_update.isoformat()
            )

        if self.coordinator.data_unavailable_since:
            attributes["data_unavailable_since"] = (
                self.coordinator.data_unavailable_since.isoformat()
            )
            unavailable_duration = (
                dt_util.utcnow() - self.coordinator.data_unavailable_since
            ).total_seconds()
            attributes["unavailable_duration_seconds"] = int(unavailable_duration)

        # Add data source status
        price_analysis = self._part("price_analysis")
        attributes.update(
            {
                "current_price_available": self._data.get("current_price") is not None,
                "highest_price_available": self._data.get("highest_price") is not None,
                "lowest_price_available": self._data.get("lowest_price") is not None,
                "next_price_available": self._data.get("next_price") is not None,
                "price_analysis_available": price_analysis.get("data_available", False),
                "notification_sent": self.coordinator.notification_sent,
            }
        )

        return attributes


class FeedinSolarBinarySensor(ElectricityPlannerBinarySensorBase):
    """AUTOMATION SENSOR (3/5): Solar feed-in decision."""

    _suffix = "feedin_solar"
    _attr_name = "Solar: Feed-in Grid"
    _attr_icon = "mdi:solar-power-variant"
    _attr_device_class = BinarySensorDeviceClass.POWER

    @property
    def is_on(self) -> bool | None:
        """Return true if solar feed-in should be enabled."""
        return self._data.get("feedin_solar", False)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if not self.coordinator.data:
            return {}

        power_allocation = self._part("power_allocation")
        coordinator_config = self.coordinator.config
        feedin_threshold = coordinator_config.get(
            CONF_FEEDIN_PRICE_THRESHOLD, DEFAULT_FEEDIN_PRICE_THRESHOLD
        )
        return {
            "reason": self._data.get("feedin_solar_reason", "No reason available"),
            "current_price": self._data.get("feedin_effective_price"),
            "feedin_threshold": feedin_threshold,
            "remaining_solar": power_allocation.get("remaining_solar", 0),
            "total_solar_allocated": power_allocation.get("total_allocated", 0),
        }


class InverterDeratingAlarmBinarySensor(ElectricityPlannerBinarySensorBase):
    """AUTOMATION SENSOR: Alarm when low-SOC bypass still needs derating."""

    _unrecorded_attributes = frozenset(
        {
            "grid_power",
        }
    )

    _suffix = "inverter_derating_alarm"
    _attr_name = "Solar: Derating Alarm"
    _attr_icon = "mdi:alert-circle"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def is_on(self) -> bool | None:
        """Return true if the planner had to derate despite low battery SOC."""
        return self._data.get("inverter_derating_alarm", False)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if not self.coordinator.data:
            return {}

        return {
            "reason": self._data.get("inverter_derating_alarm_reason", "No alarm"),
            "inverter_derating_target": self._data.get("inverter_derating_target"),
            "grid_power": self._data.get("grid_power"),
            "battery_soc_average": self._part("battery_analysis").get("average_soc"),
        }
