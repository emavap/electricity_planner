"""Sensor platform for Electricity Planner."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL

try:
    from homeassistant.const import EntityCategory
except ImportError:

    class EntityCategory(str, Enum):
        """Fallback entity-category enum for older Home Assistant test deps."""

        CONFIG = "config"
        DIAGNOSTIC = "diagnostic"


from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .connection_sensors import connection_sensors
from .const import (
    CONF_BASE_GRID_SETPOINT,
    CONF_BUY_VAT_MULTIPLIER,
    CONF_EMERGENCY_SOC_THRESHOLD,
    CONF_FEEDIN_ADJUSTMENT_MULTIPLIER,
    CONF_FEEDIN_ADJUSTMENT_OFFSET,
    CONF_FEEDIN_PRICE_THRESHOLD,
    CONF_INVERTER_EXPORT_LIMIT,
    CONF_PHASE_MODE,
    CONF_PRICE_THRESHOLD,
    CONF_SIGNIFICANT_SOLAR_THRESHOLD,
    DEFAULT_BASE_GRID_SETPOINT,
    DEFAULT_BUY_VAT_MULTIPLIER,
    DEFAULT_EMERGENCY_SOC,
    DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER,
    DEFAULT_FEEDIN_ADJUSTMENT_OFFSET,
    DEFAULT_FEEDIN_PRICE_THRESHOLD,
    DEFAULT_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
    DEFAULT_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
    DEFAULT_INVERTER_EXPORT_DEADBAND,
    DEFAULT_INVERTER_EXPORT_LIMIT,
    DEFAULT_MAX_INVERTER_POWER,
    DEFAULT_MAX_SOC,
    DEFAULT_MAX_SOC_SOLAR,
    DEFAULT_MAX_SOC_SUNNY,
    DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN,
    DEFAULT_PHASE_NAMES,
    DEFAULT_PRICE_THRESHOLD,
    DEFAULT_SIGNIFICANT_SOLAR_THRESHOLD,
    DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH,
    DOMAIN,
    PHASE_IDS,
    PHASE_MODE_SINGLE,
    PHASE_MODE_THREE,
)
from .convert import optional_float
from .coordinator import ElectricityPlannerCoordinator
from .entity_base import ReportEntity, pick
from .explanation import ATTRIBUTES as EXPLANATION_ATTRIBUTES
from .explanation import STATES as EXPLANATION_STATES
from .force_entities import ForceChargeSensor
from .grid_signs import sensor_grid_export_w, sensor_grid_import_w
from .helpers import (
    extract_price_from_interval,
    is_in_month_peak_transition_window,
    parse_datetime_cached,
)
from .site import site_from_config

_LOGGER = logging.getLogger(__name__)

# Home Assistant's recorder silently drops state attributes > 16 KB. A trimmed
# Nord Pool interval (start + 3 floats) is ~95 bytes, so 150 intervals plus
# ~200 bytes of summary headers stays well under the limit while still giving
# the dashboard chart 6h of history plus the forward-looking forecast.
_MAX_RECORDER_INTERVALS = 150


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensor platform."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    # AUTOMATION SENSORS: Essential power sensors for automations
    automation_entities = [
        ChargerLimitSensor(coordinator, entry, "_automation"),
        GridSetpointSensor(coordinator, entry, "_automation"),
        InverterDeratingTargetSensor(coordinator, entry, "_automation"),
        CarReadyPlanSensor(coordinator, entry, "_automation"),
        PlanSensor(coordinator, entry, "_automation"),
    ]
    if coordinator.config.get(CONF_PHASE_MODE, PHASE_MODE_SINGLE) == PHASE_MODE_THREE:
        automation_entities.extend(
            PhaseGridSetpointSensor(coordinator, entry, phase_id, "_automation")
            for phase_id in PHASE_IDS
        )

    # DIAGNOSTIC SENSORS: For monitoring and troubleshooting only
    diagnostic_entities = [
        ChargingDecisionSensor(coordinator, entry, "_diagnostic"),
        BatteryAnalysisSensor(coordinator, entry, "_diagnostic"),
        PriceAnalysisSensor(coordinator, entry, "_diagnostic"),
        PowerAnalysisSensor(coordinator, entry, "_diagnostic"),
        DataAvailabilitySensor(coordinator, entry, "_diagnostic"),
        EntityStatusSensor(coordinator, entry, "_diagnostic"),
        DecisionDiagnosticsSensor(coordinator, entry, "_diagnostic"),
        ForecastInsightsSensor(coordinator, entry, "_diagnostic"),
        PriceThresholdSensor(coordinator, entry, "_diagnostic"),
        FeedinPriceThresholdSensor(coordinator, entry, "_diagnostic"),
        BuyPriceMarginSensor(coordinator, entry, "_diagnostic"),
        FeedinPriceMarginSensor(coordinator, entry, "_diagnostic"),
        FeedinPriceSensor(coordinator, entry, "_diagnostic"),
        BuyVatMultiplierSensor(coordinator, entry, "_diagnostic"),
        SignificantSolarThresholdSensor(coordinator, entry, "_diagnostic"),
        EmergencySOCThresholdSensor(coordinator, entry, "_diagnostic"),
        NordPoolPricesSensor(coordinator, entry, "_diagnostic"),
    ]

    entities = automation_entities + diagnostic_entities
    entities.append(ForceChargeSensor(coordinator, entry))
    entities.extend(connection_sensors(coordinator, entry))

    async_add_entities(entities, False)
    # A meter beside the planner adds its own sensors later, whenever it is set up.
    if (meters := getattr(coordinator, "meters", None)) is not None:
        meters.add_entities = async_add_entities


class ElectricityPlannerSensorBase(ReportEntity, SensorEntity):
    """Base class for Electricity Planner sensors."""

    _domain = "sensor"

    def _override(self, key: str) -> dict[str, Any]:
        """Say whether this value was typed by hand."""
        override = self._part("manual_overrides").get(key)
        if override is None:
            return {"is_overridden": False}
        return {
            "is_overridden": True,
            "override_value": override.get("value"),
            "override_reason": override.get("reason"),
            "override_expires_at": override.get("expires_at"),
        }


class ChargingDecisionSensor(ElectricityPlannerSensorBase):
    """Sensor for grid charging decision status."""

    _unrecorded_attributes = frozenset(
        {
            "next_evaluation",
        }
    )

    _suffix = "grid_charging_decision"
    _attr_name = "Charging Recommendation & Reason"
    _attr_icon = "mdi:transmission-tower"

    @property
    def native_value(self) -> str:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return "no_data_available"

        battery_grid = self._data.get("battery_grid_charging", False)
        car_grid = self._data.get("car_grid_charging", False)

        if battery_grid and car_grid:
            return "charge_both_from_grid"
        elif battery_grid:
            battery_reason = self._data.get("battery_grid_charging_reason", "")
            return f"charge_battery: {battery_reason}"
        elif car_grid:
            car_reason = self._data.get("car_grid_charging_reason", "")
            return f"charge_car: {car_reason}"
        else:
            # Show the most relevant reason for not charging
            battery_reason = self._data.get("battery_grid_charging_reason", "")
            return f"no_charging: {battery_reason}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if not self.coordinator.data:
            return {"data_available": False}

        price_data_available = self._part("price_analysis").get("data_available", False)

        attributes = {
            "battery_grid_charging": self._data.get("battery_grid_charging"),
            "car_grid_charging": self._data.get("car_grid_charging"),
            "battery_grid_charging_reason": self._data.get(
                "battery_grid_charging_reason"
            ),
            "car_grid_charging_reason": self._data.get("car_grid_charging_reason"),
            "next_evaluation": self._data.get("next_evaluation"),
            "data_available": True,
            "price_data_available": price_data_available,
            "phase_mode": self._data.get("phase_mode", PHASE_MODE_SINGLE),
        }

        phase_results = self._data.get("phase_results") or {}
        if phase_results:
            attributes["phase_results"] = phase_results

        return attributes


class BatteryAnalysisSensor(ElectricityPlannerSensorBase):
    """Sensor for battery analysis."""

    _suffix = "battery_analysis"
    _attr_name = "Battery SOC Average"
    _attr_icon = "mdi:battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = "%"

    @property
    def native_value(self) -> float | None:
        """Return the average battery SOC."""
        return self._part("battery_analysis").get("average_soc")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if "battery_analysis" not in self._data:
            return {}

        return pick(
            self._data["battery_analysis"],
            "min_soc",
            "max_soc",
            "batteries_count",
            "batteries_full",
            "min_soc_threshold",
            "max_soc_threshold",
            "remaining_capacity_percent",
        )


class PriceAnalysisSensor(ElectricityPlannerSensorBase):
    """Sensor for price analysis."""

    _suffix = "price_analysis"
    _attr_name = "Current Electricity Price"
    _attr_icon = "mdi:currency-eur"
    _attr_native_unit_of_measurement = "€/kWh"
    _attr_device_class = SensorDeviceClass.MONETARY

    @property
    def native_value(self) -> float | None:
        """Return the current electricity price."""
        return self._part("price_analysis").get("current_price")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if "price_analysis" not in self._data:
            return {}

        return pick(
            self._data["price_analysis"],
            "highest_price",
            "lowest_price",
            "next_price",
            "raw_current_price",
            "raw_highest_price",
            "raw_lowest_price",
            "raw_next_price",
            "price_adjustment_multiplier",
            "price_adjustment_offset",
            "transport_cost",
            "price_threshold",
            "is_low_price",
            "is_lowest_price",
            "price_position",
            "next_price_higher",
            "price_trend_improving",
        )


class PowerAnalysisSensor(ElectricityPlannerSensorBase):
    """Sensor for power flow analysis."""

    _unrecorded_attributes = frozenset(
        {
            "solar_production",
            "house_consumption",
            "house_consumption_without_car",
            "solar_surplus",
            "car_charging_power",
            "grid_power",
            "grid_import",
            "grid_export",
            "available_surplus_for_batteries",
            "solar_coverage_ratio",
        }
    )

    _suffix = "power_analysis"
    _attr_name = "Solar Surplus Power"
    _attr_icon = "mdi:transmission-tower"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER

    @property
    def native_value(self) -> float | None:
        """Return the solar surplus."""
        return self._part("power_analysis").get("solar_surplus")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if "power_analysis" not in self._data:
            return {}

        attributes = pick(
            self._data["power_analysis"],
            "solar_production",
            "house_consumption",
            "house_consumption_without_car",
            "solar_surplus",
            "car_charging_power",
            "has_solar_production",
            "has_solar_surplus",
            "significant_solar_surplus",
            "car_currently_charging",
            "available_surplus_for_batteries",
            "solar_coverage_ratio",
            "has_excess_solar_available",
        )

        # Add grid power snapshot (if configured)
        grid_power = self._data.get("grid_power")
        if grid_power is not None:
            attributes["grid_power"] = grid_power
            attributes["grid_import"] = sensor_grid_import_w(float(grid_power))
            attributes["grid_export"] = sensor_grid_export_w(float(grid_power))

        # Expose peak import limiting status
        attributes["car_peak_limited"] = bool(self._data.get("car_peak_limited", False))
        peak_threshold = self._data.get("car_peak_limit_threshold")
        if peak_threshold is not None:
            attributes["car_peak_limit_threshold_w"] = peak_threshold

        return attributes


class DataAvailabilitySensor(ElectricityPlannerSensorBase):
    """Sensor for data availability duration tracking."""

    _unrecorded_attributes = frozenset(
        {
            "last_successful_update",
        }
    )

    _suffix = "data_unavailable_duration"
    _attr_name = "Data Unavailable Duration"
    _attr_icon = "mdi:database-clock"
    _attr_native_unit_of_measurement = "s"
    _attr_device_class = SensorDeviceClass.DURATION

    @property
    def native_value(self) -> int | None:
        """Return the duration in seconds that data has been unavailable."""
        if not self.coordinator.data_unavailable_since:
            return 0  # Data is available or never was unavailable

        unavailable_duration = (
            dt_util.utcnow() - self.coordinator.data_unavailable_since
        )
        return int(unavailable_duration.total_seconds())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if not self.coordinator.data:
            return {}

        attributes = {}

        # Add availability information
        if self.coordinator.last_successful_update:
            attributes["last_successful_update"] = (
                self.coordinator.last_successful_update.isoformat()
            )

        if self.coordinator.data_unavailable_since:
            attributes["data_unavailable_since"] = (
                self.coordinator.data_unavailable_since.isoformat()
            )

        attributes.update(
            {
                "notification_sent": self.coordinator.notification_sent,
                "data_currently_available": self.coordinator.is_data_available(),
            }
        )

        return attributes


class EntityStatusSensor(ElectricityPlannerSensorBase):
    """Sensor showing availability status of all configured entities.

    Shows at a glance which entities are available/unavailable,
    helping users understand which data the planner is considering.
    """

    _unrecorded_attributes = frozenset(
        {
            MATCH_ALL,
        }
    )

    _suffix = "entity_status"
    _attr_name = "Entity Status"
    _attr_icon = "mdi:check-network"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str | None:
        """Return summary status of configured entities."""
        if not self.coordinator.data:
            return "unknown"

        entity_status = self._part("entity_status")
        summary = entity_status.get("summary", {})

        available = summary.get("available", 0)
        unavailable = summary.get("unavailable", 0)
        total = summary.get("total_configured", 0)

        if total == 0:
            return "no_entities"
        if unavailable == 0:
            return "all_available"
        if available == 0:
            return "all_unavailable"
        return f"{unavailable}_unavailable"

    @property
    def icon(self) -> str:
        """Return icon based on status."""
        if not self.coordinator.data:
            return "mdi:help-network-outline"

        entity_status = self._part("entity_status")
        summary = entity_status.get("summary", {})
        unavailable = summary.get("unavailable", 0)
        required_unavailable = summary.get("required_unavailable", [])

        if required_unavailable:
            return "mdi:alert-circle"  # Red alert - required entities missing
        if unavailable > 0:
            return "mdi:alert"  # Warning - optional entities missing
        return "mdi:check-network"  # All good

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return detailed entity status as attributes."""
        if not self.coordinator.data:
            return {}

        entity_status = self._part("entity_status")

        # Flatten the entity status for easy reading
        attributes = {
            "summary": entity_status.get("summary", {}),
        }

        # Add flat lists of unavailable entities for quick visibility
        unavailable_entities = []
        available_entities = []

        for category_name in [
            "price_entities",
            "battery_entities",
            "power_entities",
            "optional_entities",
            "car_entities",
        ]:
            category = entity_status.get(category_name, {})
            for name, status in category.items():
                if not status.get("configured"):
                    continue
                entity_id = status.get("entity_id", name)
                entity_state = status.get("status", "unknown")

                if entity_state == "available":
                    available_entities.append(entity_id)
                else:
                    unavailable_entities.append(
                        {
                            "entity_id": entity_id,
                            "status": entity_state,
                            "reason": status.get("reason", "Unknown"),
                            "is_required": status.get("is_required", False),
                        }
                    )

        attributes["available_entities"] = available_entities
        attributes["unavailable_entities"] = unavailable_entities

        # Add detailed breakdown by category for diagnostics
        attributes["price_entities"] = entity_status.get("price_entities", {})
        attributes["battery_entities"] = entity_status.get("battery_entities", {})
        attributes["power_entities"] = entity_status.get("power_entities", {})
        attributes["optional_entities"] = entity_status.get("optional_entities", {})
        attributes["car_entities"] = entity_status.get("car_entities", {})
        if old := entity_status.get("old_inputs"):
            attributes["old_inputs"] = old

        return attributes


class ChargerLimitSensor(ElectricityPlannerSensorBase):
    """AUTOMATION SENSOR (4/5): Car charger power limit in Watts."""

    _suffix = "charger_limit"
    _attr_name = "Car Charger Limit"
    _attr_icon = "mdi:ev-station"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER

    @property
    def native_value(self) -> int:
        """Return the recommended charger power limit."""
        if not self.coordinator.data:
            return 0

        return self._data.get("charger_limit", 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if not self.coordinator.data:
            return {}

        attributes = {
            "charger_limit_reason": self._data.get("charger_limit_reason", ""),
            "current_car_power": self._part("power_analysis").get(
                "car_charging_power", 0
            ),
            "solar_surplus": self._part("power_analysis").get("solar_surplus", 0),
            "car_currently_charging": self._part("power_analysis").get(
                "car_currently_charging", False
            ),
        }

        return attributes | self._override("charger_limit")


class CarReadyPlanSensor(ElectricityPlannerSensorBase):
    """The charging plan of the car session."""

    _STATES = (
        "off",
        "not_connected",
        "blocked",
        "waiting",
        "charging",
        "late",
        "done",
        "unknown_battery",
    )
    _ATTRIBUTES = (
        "ready_at",
        "target_soc",
        "battery_soc",
        "battery_age_min",
        "battery_warning",
        "needed_kwh",
        "planned_windows",
        "next_start",
        "expected_soc_at_ready",
        "estimated_cost_eur",
        "estimated_cost_now_eur",
        "battery_kwh_planned",
        "reason",
    )
    # These change with every reading; the state and its reason are kept.
    _unrecorded_attributes = frozenset(_ATTRIBUTES) - {
        "reason",
        "ready_at",
        "battery_warning",
    }

    _suffix = "car_ready_plan"
    _attr_name = "Car Ready Plan"
    _slug = "car_ready_plan"
    _attr_icon = "mdi:car-clock"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(_STATES)

    @property
    def _plan(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("car_ready_plan") or {}

    @property
    def native_value(self) -> str | None:
        """Return what the plan is doing."""
        return self._plan.get("state")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the plan."""
        values = {name: self._plan.get(name) for name in self._ATTRIBUTES}
        if isinstance(values["ready_at"], datetime):
            values["ready_at"] = dt_util.as_local(values["ready_at"]).isoformat()
        return values


class PlanSensor(ElectricityPlannerSensorBase):
    """What the planner does, why and what comes next, in plain words."""

    # Only the state is kept in the history.
    _unrecorded_attributes = frozenset(EXPLANATION_ATTRIBUTES)

    _suffix = "plan"
    _attr_name = "Plan"
    _slug = "plan"
    _attr_icon = "mdi:text-box-check-outline"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(EXPLANATION_STATES)

    @property
    def _explanation(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("explanation") or {}

    @property
    def native_value(self) -> str | None:
        """Return what the battery does, as measured."""
        return self._explanation.get("state")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the explanation."""
        return {name: self._explanation.get(name) for name in EXPLANATION_ATTRIBUTES}


class GridSetpointSensor(ElectricityPlannerSensorBase):
    """AUTOMATION SENSOR (5/5): Grid power setpoint in Watts."""

    _suffix = "grid_setpoint"
    _attr_name = "Grid Setpoint"
    _attr_icon = "mdi:transmission-tower"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER

    @property
    def native_value(self) -> int:
        """Return the recommended grid setpoint."""
        if not self.coordinator.data:
            return 0

        return self._data.get("grid_setpoint", 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if not self.coordinator.data:
            return {}

        monthly_peak = self._data.get("monthly_grid_peak", 0)
        base_grid_setpoint = self.coordinator.config.get(
            CONF_BASE_GRID_SETPOINT, DEFAULT_BASE_GRID_SETPOINT
        )
        try:
            monthly_peak_value = max(0, int(float(monthly_peak or 0)))
        except (TypeError, ValueError):
            monthly_peak_value = 0
        month_peak_transition_active = is_in_month_peak_transition_window(
            now=dt_util.utcnow()
        )
        applied_monthly_peak = 0 if month_peak_transition_active else monthly_peak_value
        controlling_peak = max(applied_monthly_peak, base_grid_setpoint)
        peak_based_grid_setpoint = int(
            controlling_peak * DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN
        )
        max_grid_setpoint = peak_based_grid_setpoint

        attributes = {
            "grid_setpoint_reason": self._data.get("grid_setpoint_reason", ""),
            "charger_limit": self._data.get("charger_limit", 0),
            "current_car_power": self._part("power_analysis").get(
                "car_charging_power", 0
            ),
            "solar_surplus": self._part("power_analysis").get("solar_surplus", 0),
            "battery_average_soc": self._part("battery_analysis").get("average_soc", 0),
            "arbitrage_mode_active": self._data.get("arbitrage_mode_active", False),
            "arbitrage_mode_export_power": self._data.get(
                "arbitrage_mode_export_power", 0
            ),
            "arbitrage_mode_configured_export_cap_w": (
                self._part("arbitrage_mode_plan").get("configured_export_cap_w")
            ),
            "monthly_grid_peak": monthly_peak,
            "applied_monthly_grid_peak": applied_monthly_peak,
            "month_peak_transition_active": month_peak_transition_active,
            "base_grid_setpoint": base_grid_setpoint,
            "controlling_peak": controlling_peak,
            "peak_based_grid_setpoint": peak_based_grid_setpoint,
            "max_grid_setpoint": max_grid_setpoint,
        }

        attributes["phase_mode"] = self._data.get("phase_mode", PHASE_MODE_SINGLE)

        phase_results = self._data.get("phase_results") or {}
        if phase_results:
            attributes["phase_results"] = phase_results
            attributes["phase_grid_setpoints"] = {
                phase: result.get("grid_setpoint")
                for phase, result in phase_results.items()
            }
            attributes["phase_grid_components"] = {
                phase: result.get("grid_components")
                for phase, result in phase_results.items()
            }

        return attributes | self._override("grid_setpoint")


class PhaseGridSetpointSensor(ElectricityPlannerSensorBase):
    """AUTOMATION SENSOR: Per-phase grid power setpoint in Watts."""

    _attr_icon = "mdi:transmission-tower"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER

    def __init__(
        self,
        coordinator: ElectricityPlannerCoordinator,
        entry: ConfigEntry,
        phase_id: str,
        device_suffix: str = "",
    ) -> None:
        """Initialize the phase grid setpoint sensor."""
        self._phase_id = phase_id
        self._phase_label = DEFAULT_PHASE_NAMES.get(phase_id, phase_id)
        self._suffix = f"grid_setpoint_{phase_id}"
        self._attr_name = f"Grid Setpoint {self._phase_label}"
        super().__init__(coordinator, entry, device_suffix)

    @property
    def native_value(self) -> int:
        """Return the recommended grid setpoint for this phase."""
        if not self.coordinator.data:
            return 0

        phase_results = self._data.get("phase_results") or {}
        phase_result = phase_results.get(self._phase_id) or {}
        return int(phase_result.get("grid_setpoint", 0) or 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return phase-specific setpoint attributes."""
        if not self.coordinator.data:
            return {}

        phase_results = self._data.get("phase_results") or {}
        phase_result = phase_results.get(self._phase_id) or {}
        phase_details = self._data.get("phase_details") or {}
        details = phase_details.get(self._phase_id) or {}
        grid_components = phase_result.get("grid_components") or {}

        return {
            "phase_id": self._phase_id,
            "phase_name": details.get("name", self._phase_label),
            "aggregate_grid_setpoint": self._data.get("grid_setpoint", 0),
            "actual_grid_power": details.get("grid_power"),
            "battery_component": grid_components.get("battery", 0),
            "car_component": grid_components.get("car", 0),
            "charger_limit": phase_result.get("charger_limit", 0),
            "battery_grid_charging": phase_result.get("battery_grid_charging", False),
            "car_grid_charging": phase_result.get("car_grid_charging", False),
            "battery_grid_charging_reason": phase_result.get(
                "battery_grid_charging_reason"
            ),
            "car_grid_charging_reason": phase_result.get("car_grid_charging_reason"),
            "battery_entities": phase_result.get("battery_entities", []),
            "capacity_share": phase_result.get("capacity_share"),
            "capacity_share_kwh": phase_result.get("capacity_share_kwh"),
        }


class InverterDeratingTargetSensor(ElectricityPlannerSensorBase):
    """AUTOMATION SENSOR: Recommended inverter derating target in Watts."""

    _unrecorded_attributes = frozenset(
        {
            "grid_power",
            "solar_production",
            "house_consumption",
        }
    )

    _suffix = "inverter_derating_target"
    _attr_name = "Inverter Derating Target"
    _attr_icon = "mdi:solar-power-variant-outline"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER

    @property
    def native_value(self) -> int | None:
        """Return the recommended inverter derating target."""
        if not self.coordinator.data:
            return None

        return self._data.get("inverter_derating_target")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if not self.coordinator.data:
            return {}

        return {
            "inverter_derating_reason": self._data.get("inverter_derating_reason", ""),
            "inverter_derating_alarm": self._data.get("inverter_derating_alarm", False),
            "inverter_derating_alarm_reason": self._data.get(
                "inverter_derating_alarm_reason", ""
            ),
            "feedin_allowed": self._data.get("feedin_solar", False),
            "feedin_reason": self._data.get("feedin_solar_reason", ""),
            "grid_power": self._data.get("grid_power"),
            "solar_production": self._data.get("solar_production"),
            "house_consumption": self._data.get("house_consumption"),
            "export_limit_w": self.coordinator.config.get(
                CONF_INVERTER_EXPORT_LIMIT, DEFAULT_INVERTER_EXPORT_LIMIT
            ),
        }


class DecisionDiagnosticsSensor(ElectricityPlannerSensorBase):
    """Comprehensive diagnostics sensor exposing all decision parameters for validation."""

    _unrecorded_attributes = frozenset(
        {
            "strategy_trace",
            "forecast_summary",
            "phase_details",
            "phase_capacity_map",
            "phase_batteries",
            "price_analysis",
            "battery_analysis",
            "power_analysis",
            "power_allocation",
            "time_context",
            "configured_limits",
            "solar_forecast",
            "validation_flags",
            "last_evaluation",
            "next_evaluation",
        }
    )

    _suffix = "decision_diagnostics"
    _attr_name = "Decision Diagnostics"
    _attr_icon = "mdi:bug-check"

    @property
    def native_value(self) -> str:
        """Return a summary of the decision state."""
        if not self.coordinator.data:
            return "no_data"

        battery_charging = self._data.get("battery_grid_charging", False)
        car_charging = self._data.get("car_grid_charging", False)

        if battery_charging and car_charging:
            return "charging_both"
        elif battery_charging:
            return "charging_battery"
        elif car_charging:
            return "charging_car"
        else:
            return "no_charging"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return comprehensive diagnostics data for decision validation."""
        if not self.coordinator.data:
            return {"error": "No coordinator data available"}

        price = self._part("price_analysis")
        battery = self._part("battery_analysis")
        power = self._part("power_analysis")
        allocation = self._part("power_allocation")
        config = self.coordinator.config
        phase_results = self._part("phase_results")
        phase_grid_setpoints = {
            phase: result.get("grid_setpoint", 0)
            for phase, result in phase_results.items()
        }

        return {
            "decisions": {
                **pick(
                    self._data,
                    battery_grid_charging=False,
                    car_grid_charging=False,
                    feedin_solar=False,
                    arbitrage_mode_enabled=False,
                    arbitrage_mode_active=False,
                    manual_overrides={},
                ),
                "battery_reason": self._data.get("battery_grid_charging_reason", ""),
                "car_reason": self._data.get("car_grid_charging_reason", ""),
                "feedin_reason": self._data.get("feedin_solar_reason", ""),
                "arbitrage_reason": self._data.get("arbitrage_mode_reason", ""),
                "phase_grid_setpoints": phase_grid_setpoints,
            },
            "power_outputs": {
                **pick(
                    self._data,
                    charger_limit=0,
                    grid_setpoint=0,
                    inverter_derating_target=0,
                    charger_limit_reason="",
                    grid_setpoint_reason="",
                    inverter_derating_reason="",
                    inverter_derating_alarm=False,
                    inverter_derating_alarm_reason="",
                    arbitrage_mode_plan={},
                    grid_components={},
                    phase_mode=PHASE_MODE_SINGLE,
                ),
                "phase_results": phase_results,
                "phase_grid_setpoints": phase_grid_setpoints,
            },
            **pick(
                self._data,
                strategy_trace=[],
                forecast_summary={},
                phase_details={},
                phase_capacity_map={},
                phase_batteries={},
            ),
            "price_analysis": {
                **pick(
                    price,
                    "current_price",
                    "highest_price",
                    "lowest_price",
                    "next_price",
                    "raw_current_price",
                    "raw_highest_price",
                    "raw_lowest_price",
                    "raw_next_price",
                    "price_adjustment_multiplier",
                    "price_adjustment_offset",
                    "price_threshold",
                    "price_position",
                    is_low_price=False,
                    significant_price_drop=False,
                    data_available=False,
                ),
                **pick(
                    self._data,
                    "average_threshold",
                    "battery_stable_threshold",
                    "battery_effective_threshold",
                ),
            },
            "battery_analysis": pick(
                battery,
                "average_soc",
                "min_soc",
                "max_soc",
                "min_soc_threshold",
                "max_soc_threshold",
                batteries_count=0,
                batteries_full=False,
                batteries_available=True,
                soc_hold_active=False,
                soc_held_entity_ids=[],
            ),
            "power_analysis": pick(
                power,
                "solar_surplus",
                "car_charging_power",
                has_solar_surplus=False,
                significant_solar_surplus=False,
                car_currently_charging=False,
            ),
            "power_allocation": pick(
                allocation,
                solar_for_batteries=0,
                solar_for_car=0,
                car_current_solar_usage=0,
                remaining_solar=0,
                total_allocated=0,
                allocation_reason="",
            ),
            "time_context": pick(self._part("time_context"), "current_hour"),
            "configured_limits": {
                "emergency_soc": config.get("emergency_soc_threshold", 15),
                **pick(
                    config,
                    max_battery_power=3000,
                    max_car_power=11000,
                    max_grid_power=15000,
                    max_inverter_power=DEFAULT_MAX_INVERTER_POWER,
                    min_car_charging_threshold=100,
                    min_car_charging_duration=2,
                    predictive_charging_min_soc=30,
                    significant_solar_threshold=1000,
                    price_threshold=0.15,
                    feedin_price_threshold=0.05,
                    inverter_export_limit=DEFAULT_INVERTER_EXPORT_LIMIT,
                    inverter_export_deadband=DEFAULT_INVERTER_EXPORT_DEADBAND,
                    inverter_derating_unused_release_minutes=(
                        DEFAULT_INVERTER_DERATING_UNUSED_RELEASE_MINUTES
                    ),
                    inverter_derating_soc_bypass_threshold=(
                        DEFAULT_INVERTER_DERATING_SOC_BYPASS_THRESHOLD
                    ),
                    max_soc_threshold=DEFAULT_MAX_SOC,
                    max_soc_threshold_sunny=DEFAULT_MAX_SOC_SUNNY,
                    max_soc_threshold_solar=DEFAULT_MAX_SOC_SOLAR,
                    sunny_forecast_threshold_kwh=DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH,
                ),
            },
            "solar_forecast": {
                "solar_forecast_kwh": self._data.get("solar_forecast_production"),
                **pick(self._data, "solar_forecast_source", sunny_day_active=False),
                **pick(config, "solar_forecast_entity", "solar_forecast_today_entity"),
            },
            # For quick problem identification
            "validation_flags": {
                "price_data_valid": price.get("data_available", False),
                "battery_data_valid": battery.get("batteries_available", True),
                "power_allocation_valid": allocation.get("total_allocated", 0)
                <= power.get("solar_surplus", 0),
                "emergency_override_active": self._check_emergency_override(
                    battery, config
                ),
                "predictive_logic_active": self._check_predictive_logic(
                    price, battery, config
                ),
            },
            "last_evaluation": self._data.get("evaluated_at"),
            "next_evaluation": self._data.get("next_evaluation"),
        }

    def _check_emergency_override(self, battery_analysis: dict, config: dict) -> bool:
        """Check if any emergency overrides are currently active."""
        average_soc = battery_analysis.get("average_soc")
        if average_soc is None:
            return False

        emergency_soc = config.get("emergency_soc_threshold", 15)
        return average_soc <= emergency_soc

    def _check_predictive_logic(
        self, price_analysis: dict, battery_analysis: dict, config: dict
    ) -> bool:
        """Check if predictive charging logic is active."""
        significant_price_drop = price_analysis.get("significant_price_drop", False)
        is_low_price = price_analysis.get("is_low_price", False)
        average_soc = battery_analysis.get("average_soc")
        predictive_min_soc = config.get("predictive_charging_min_soc", 30)

        if average_soc is None:
            return False

        return (
            is_low_price and significant_price_drop and average_soc > predictive_min_soc
        )


class ForecastInsightsSensor(ElectricityPlannerSensorBase):
    """Sensor exposing upcoming price forecast insights."""

    _unrecorded_attributes = frozenset(
        {
            "evaluated_at",
            "timeline_generated_at",
        }
    )

    _suffix = "forecast_insights"
    _attr_name = "Price Forecast Insights"
    _attr_icon = "mdi:chart-line"
    _attr_native_unit_of_measurement = "€/kWh"

    @property
    def native_value(self) -> float | None:
        """Return the cheapest upcoming interval price."""
        if not self.coordinator.data:
            return None
        summary = self._data.get("forecast_summary")
        if not summary or not summary.get("available"):
            return None
        return summary.get("cheapest_interval_price")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return detailed forecast data."""
        if not self.coordinator.data:
            return {}
        summary = self._data.get("forecast_summary")
        if not summary:
            return {}
        return summary.copy()


class PriceThresholdSensor(ElectricityPlannerSensorBase):
    """Sensor displaying the configured price threshold for charging decisions."""

    _suffix = "price_threshold"
    _attr_name = "Price Threshold"
    _attr_icon = "mdi:currency-eur"
    _attr_native_unit_of_measurement = "€/kWh"

    @property
    def native_value(self) -> float:
        """Return the configured price threshold."""
        return self.coordinator.config.get(
            CONF_PRICE_THRESHOLD, DEFAULT_PRICE_THRESHOLD
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        if not self.coordinator.data:
            return {}

        current_price = self._part("price_analysis").get("current_price")
        threshold = self.native_value

        return {
            "description": (
                "Configured fallback price ceiling; resolved and battery-effective "
                "ceilings are exposed separately and other charging guards still apply"
            ),
            "configured_threshold": threshold,
            "resolved_price_threshold": self._part("price_analysis").get(
                "price_threshold"
            ),
            "battery_stable_threshold": self._data.get("battery_stable_threshold"),
            "battery_effective_threshold": self._data.get(
                "battery_effective_threshold"
            ),
            "current_price": current_price,
            "price_below_threshold": (
                current_price <= threshold if current_price is not None else None
            ),
            "margin": (
                round(current_price - threshold, 3)
                if current_price is not None
                else None
            ),
        }


class FeedinPriceThresholdSensor(ElectricityPlannerSensorBase):
    """Sensor displaying the configured feed-in price threshold."""

    _suffix = "feedin_price_threshold"
    _attr_name = "Feed-in Price Threshold"
    _attr_icon = "mdi:solar-power"
    _attr_native_unit_of_measurement = "€/kWh"

    @property
    def native_value(self) -> float:
        """Return the configured feed-in price threshold."""
        return self.coordinator.config.get(
            CONF_FEEDIN_PRICE_THRESHOLD, DEFAULT_FEEDIN_PRICE_THRESHOLD
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        if not self.coordinator.data:
            return {}

        effective_price = self._data.get("feedin_effective_price")
        threshold = self.native_value

        return {
            "description": "Price above which solar export to grid is enabled",
            "current_price": effective_price,
            "effective_price": effective_price,
            "price_above_threshold": (
                effective_price >= threshold if effective_price is not None else None
            ),
            "margin": (
                round(effective_price - threshold, 3)
                if effective_price is not None
                else None
            ),
            "feedin_enabled": self._data.get("feedin_solar", False),
        }


class FeedinPriceSensor(ElectricityPlannerSensorBase):
    """Sensor showing the effective feed-in price used for decisions."""

    _suffix = "feedin_price"
    _attr_name = "Current Feed-in Price"
    _attr_icon = "mdi:solar-power"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "€/kWh"

    @property
    def native_value(self) -> float | None:
        """Return the effective feed-in price (after adjustments)."""
        if not self.coordinator.data:
            return None
        return self._data.get("feedin_effective_price")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return diagnostic information for feed-in pricing."""
        if not self.coordinator.data:
            return {}

        price_analysis = self._part("price_analysis")
        power_allocation = self._part("power_allocation")

        return {
            "raw_market_price": price_analysis.get("raw_current_price"),
            "consumption_multiplier": price_analysis.get("price_adjustment_multiplier"),
            "consumption_offset": price_analysis.get("price_adjustment_offset"),
            "feedin_multiplier": self.coordinator.config.get(
                CONF_FEEDIN_ADJUSTMENT_MULTIPLIER, DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER
            ),
            "feedin_offset": self.coordinator.config.get(
                CONF_FEEDIN_ADJUSTMENT_OFFSET, DEFAULT_FEEDIN_ADJUSTMENT_OFFSET
            ),
            "feedin_threshold": self.coordinator.config.get(
                CONF_FEEDIN_PRICE_THRESHOLD, DEFAULT_FEEDIN_PRICE_THRESHOLD
            ),
            "feedin_enabled": self._data.get("feedin_solar", False),
            "feedin_reason": self._data.get("feedin_solar_reason", ""),
            "remaining_solar": power_allocation.get("remaining_solar"),
        }


class BuyVatMultiplierSensor(ElectricityPlannerSensorBase):
    """Sensor exposing the configured buy-side VAT multiplier."""

    _suffix = "buy_vat_multiplier"
    _attr_name = "Buy VAT Multiplier"
    _attr_icon = "mdi:percent"
    _attr_suggested_display_precision = 2

    @property
    def native_value(self) -> float:
        """Return the configured buy-side VAT multiplier."""
        return self.coordinator.config.get(
            CONF_BUY_VAT_MULTIPLIER, DEFAULT_BUY_VAT_MULTIPLIER
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return VAT-related diagnostic information."""
        multiplier = self.native_value
        return {
            "description": (
                "VAT multiplier applied to the buy/import price only "
                "(feed-in/sell prices are not multiplied by VAT)"
            ),
            "vat_percentage": round((multiplier - 1.0) * 100, 1),
        }


class BuyPriceMarginSensor(ElectricityPlannerSensorBase):
    """Sensor exposing the difference between current price and threshold."""

    _suffix = "buy_price_margin"
    _attr_name = "Buy Price Margin"
    _attr_icon = "mdi:currency-eur"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        price_analysis = self._part("price_analysis")
        current_price = price_analysis.get("current_price")
        threshold = price_analysis.get("price_threshold")

        if current_price is None or threshold is None:
            return None
        margin = current_price - threshold
        if current_price <= threshold:
            return "favorable"
        if margin <= 0.02:
            return "watch"
        return "expensive"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        price_analysis = self._part("price_analysis")
        threshold = price_analysis.get("price_threshold")
        current_price = price_analysis.get("current_price")
        margin = (
            (current_price - threshold)
            if (current_price is not None and threshold is not None)
            else None
        )
        return {
            "current_price": current_price,
            "price_threshold": threshold,
            "margin": round(margin, 4) if margin is not None else None,
        }


class FeedinPriceMarginSensor(ElectricityPlannerSensorBase):
    """Sensor exposing the difference between feed-in price and threshold."""

    _suffix = "feedin_price_margin"
    _attr_name = "Feed-in Price Margin"
    _attr_icon = "mdi:solar-power"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        threshold = self.coordinator.config.get(
            CONF_FEEDIN_PRICE_THRESHOLD, DEFAULT_FEEDIN_PRICE_THRESHOLD
        )
        effective_price = self._data.get("feedin_effective_price")

        if effective_price is None:
            return None
        margin = threshold - effective_price
        if effective_price >= threshold:
            return "profitable"
        if margin <= 0.02:
            return "near"
        return "loss"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        threshold = self.coordinator.config.get(
            CONF_FEEDIN_PRICE_THRESHOLD, DEFAULT_FEEDIN_PRICE_THRESHOLD
        )
        effective_price = self._data.get("feedin_effective_price")
        margin = (threshold - effective_price) if effective_price is not None else None
        return {
            "threshold": threshold,
            "effective_price": effective_price,
            "margin": round(margin, 4) if margin is not None else None,
        }


class SignificantSolarThresholdSensor(ElectricityPlannerSensorBase):
    """Sensor displaying the significant solar threshold."""

    _suffix = "significant_solar_threshold"
    _attr_name = "Significant Solar Threshold"
    _attr_icon = "mdi:solar-power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = "W"

    @property
    def native_value(self) -> int:
        """Return the configured significant solar threshold."""
        return self.coordinator.config.get(
            CONF_SIGNIFICANT_SOLAR_THRESHOLD, DEFAULT_SIGNIFICANT_SOLAR_THRESHOLD
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        if not self.coordinator.data:
            return {}

        power_analysis = self._part("power_analysis")
        solar_surplus = power_analysis.get("solar_surplus", 0)
        has_significant_surplus = power_analysis.get("significant_solar_surplus", False)

        return {
            "description": "Solar surplus power level considered significant enough to prefer over grid",
            "current_solar_surplus": solar_surplus,
            "has_significant_surplus": has_significant_surplus,
            "margin": solar_surplus - self.native_value,
        }


class EmergencySOCThresholdSensor(ElectricityPlannerSensorBase):
    """Sensor displaying the emergency SOC threshold."""

    _suffix = "emergency_soc_threshold"
    _attr_name = "Emergency SOC Threshold"
    _attr_icon = "mdi:battery-alert"
    _attr_native_unit_of_measurement = "%"

    @property
    def native_value(self) -> int:
        """Return the configured emergency SOC threshold."""
        return self.coordinator.config.get(
            CONF_EMERGENCY_SOC_THRESHOLD, DEFAULT_EMERGENCY_SOC
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        if not self.coordinator.data:
            return {}

        battery_analysis = self._part("battery_analysis")
        average_soc = battery_analysis.get("average_soc")
        is_emergency = (
            average_soc < self.native_value if average_soc is not None else None
        )

        return {
            "description": "SOC level below which emergency charging is triggered regardless of price",
            "average_soc": average_soc,
            "is_emergency": is_emergency,
            "margin": (
                average_soc - self.native_value if average_soc is not None else None
            ),
        }


class NordPoolPricesSensor(ElectricityPlannerSensorBase):
    """Sensor exposing Nord Pool prices for today and tomorrow for dashboard visualization."""

    _suffix = "nordpool_prices"
    _attr_name = "Nord Pool Prices"
    _attr_icon = "mdi:chart-line"

    def __init__(
        self,
        coordinator: ElectricityPlannerCoordinator,
        entry: ConfigEntry,
        device_suffix: str = "",
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, device_suffix)
        self._cached_attribute_signature: tuple[Any, ...] | None = None
        # Keeps the source containers alive: ``id()`` values are reused.
        self._cached_sources: tuple[Any, ...] = ()
        self._cached_attributes: dict[str, Any] | None = None
        self._cached_attributes_last_update: str | None = None

    @property
    def native_value(self) -> str | None:
        """Return the sensor state (summary of available data)."""
        if not self.coordinator.data:
            return "unavailable"
        prices_today = self._data.get("nordpool_prices_today")
        prices_tomorrow = self._data.get("nordpool_prices_tomorrow")

        if not prices_today and not prices_tomorrow:
            return "unavailable"

        # Count total entries across all areas
        today_count = (
            sum(len(v) for v in prices_today.values() if isinstance(v, list))
            if prices_today
            else 0
        )
        tomorrow_count = (
            sum(len(v) for v in prices_tomorrow.values() if isinstance(v, list))
            if prices_tomorrow
            else 0
        )

        if today_count > 0 and tomorrow_count > 0:
            return f"today+tomorrow ({today_count + tomorrow_count} intervals)"
        elif today_count > 0:
            return f"today only ({today_count} intervals)"
        elif tomorrow_count > 0:
            return f"tomorrow only ({tomorrow_count} intervals)"
        return "unavailable"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return price data as attributes for use in dashboard cards."""
        if not self.coordinator.data:
            return {}
        prices_today = self._data.get("nordpool_prices_today")
        prices_tomorrow = self._data.get("nordpool_prices_tomorrow")

        # Transport cost lookup/status provided by coordinator
        transport_lookup = self._data.get("transport_cost_lookup") or []
        transport_status = self._data.get("transport_cost_status", "not_configured")
        now = dt_util.now()

        signature = self._attribute_cache_signature(
            prices_today,
            prices_tomorrow,
            transport_lookup,
            transport_status,
            now,
        )
        if (
            signature == self._cached_attribute_signature
            and self._cached_attributes is not None
        ):
            return dict(self._cached_attributes)

        combined_prices = [
            entry
            for price_map in (prices_today, prices_tomorrow)
            for interval in next(iter((price_map or {}).values()), None) or ()
            if (entry := self._price_entry(interval, transport_lookup)) is not None
        ]

        # Calculate some useful statistics
        price_values = [price_entry["price"] for price_entry in combined_prices]

        if price_values:
            min_price = min(price_values)
            max_price = max(price_values)
            avg_price = sum(price_values) / len(price_values)
        else:
            min_price = max_price = avg_price = None

        # Trim historical intervals to keep recorder-friendly payload size while
        # preserving the forward-looking forecast used by dashboards/thresholds.
        # HA's recorder silently drops state attributes larger than 16 KB, so
        # we cap both time window (~6h history) and interval count to fit that
        # budget even for 15-minute Nord Pool data (~180 intervals across two
        # days otherwise). Dashboard chart only reads the ``data`` array, so
        # the cap preferentially retains the most recent + forward intervals.
        # Aligned to the quarter hour so refetched prices give the same window.
        history_cutoff = now - timedelta(hours=6, seconds=now.timestamp() % 900)
        recent_prices: list[dict[str, Any]] = []
        for price_entry in combined_prices:
            start_raw = price_entry.get("start")
            if not start_raw:
                continue
            start_dt = parse_datetime_cached(start_raw)
            if start_dt and start_dt >= history_cutoff:
                recent_prices.append(price_entry)
        limited_prices = recent_prices if recent_prices else combined_prices
        # Hard ceiling on total intervals (~14 KB worst case with four
        # fields per interval). Keeps the tail closest to NOW: for forward
        # forecasts that means dropping the oldest history entries first.
        if len(limited_prices) > _MAX_RECORDER_INTERVALS:
            limited_prices = limited_prices[-_MAX_RECORDER_INTERVALS:]

        attributes = {
            "data": limited_prices,  # Limited price data for ApexCharts (already in €/kWh)
            "today_available": prices_today is not None,
            "tomorrow_available": prices_tomorrow is not None,
            "total_intervals": len(combined_prices),
            "displayed_intervals": len(limited_prices),
            "min_price": round(min_price, 4) if min_price is not None else None,
            "max_price": round(max_price, 4) if max_price is not None else None,
            "avg_price": round(avg_price, 4) if avg_price is not None else None,
            "price_range": (
                round(max_price - min_price, 4)
                if (max_price is not None and min_price is not None)
                else None
            ),
            "transport_cost_applied": (
                True
                if transport_status in ("applied", "fallback_current", "builtin")
                else False if transport_status in ("pending_history", "error") else None
            ),
            "transport_cost_status": transport_status,
        }
        # The recorder stores a new copy of this ~14 kB payload whenever any
        # attribute differs, so the timestamp only moves with the prices.
        previous = {
            key: value
            for key, value in (self._cached_attributes or {}).items()
            if key != "last_update"
        }
        if self._cached_attributes_last_update is None or previous != attributes:
            self._cached_attributes_last_update = now.isoformat()
        attributes["last_update"] = self._cached_attributes_last_update
        self._cached_attribute_signature = signature
        self._cached_sources = (
            prices_today,
            prices_tomorrow,
            self._data.get("transport_cost_lookup"),
        )
        self._cached_attributes = attributes
        return dict(attributes)

    def _attribute_cache_signature(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]],
        transport_status: str,
        now,
    ) -> tuple[Any, ...]:
        """Return a cheap identity-based key for the rendered attribute payload.

        The price service returns the same objects until its cache expires, so
        their ids detect new prices without serialising any contents. The
        quarter hour is included because the history window moves with it.
        Mutable scalars on the data dict that the test suite may
        flip in-place (transport status / current cost) are included as
        plain values so they still trigger a recompute.
        ``transport_lookup`` here can be a freshly-allocated empty list (the
        ``or []`` fallback in the caller), so we read the raw stored value to
        keep identity stable across calls when no lookup is configured.
        """
        coordinator_data = self.coordinator.data
        # An empty lookup is a new list on every refresh; treat it as "none".
        stored_lookup = coordinator_data.get("transport_cost_lookup") or None
        return (
            int(now.timestamp() // 900),
            id(prices_today),
            id(prices_tomorrow),
            id(stored_lookup),
            transport_status,
            coordinator_data.get("transport_cost"),
        )

    def _price_entry(
        self, interval: Any, transport_lookup: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Return a slot for the chart: the price paid (€/kWh), and its parts.

        Only what the chart uses, so that 48 hours of quarters stay below the 16 kB
        that the recorder accepts. VAT and transport count exactly like in the
        decisions, so the chart compares like with like.
        """
        if not isinstance(interval, dict) or interval.get("start") is None:
            return None
        price = extract_price_from_interval(interval)
        if price is None:
            return None
        raw_price = price / 1000

        start = parse_datetime_cached(interval["start"]) if interval["start"] else None
        transport = None
        if start is not None:
            transport = self.coordinator._resolve_transport_cost(
                transport_lookup,
                dt_util.as_utc(start),
                reference_now=dt_util.utcnow(),
            )
        if transport is None:
            transport = self._data.get("transport_cost")
        if transport is None:
            transport = 0.0

        moment = dt_util.utcnow() if start is None else dt_util.as_utc(start)
        contract = site_from_config(self.coordinator.config).main.contracts.at(moment)
        if contract is None:
            return None
        vat = optional_float(contract.vat)
        contract = replace(
            contract, vat=DEFAULT_BUY_VAT_MULTIPLIER if vat is None else vat
        )
        paid = contract.buy_price(raw_price, transport, moment)
        if paid is None:
            return None
        return {
            "start": interval["start"],
            "price": round(float(paid), 6),
            "raw_price": round(float(raw_price), 6),
            "transport_cost": round(float(transport), 6),
        }
