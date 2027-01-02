"""Number platform for Electricity Planner."""

from __future__ import annotations

import logging
import re
from math import isfinite
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ARBITRAGE_DEGRADATION_COST,
    CONF_ARBITRAGE_MINIMUM_PROFIT,
    CONF_ARBITRAGE_MODE_DEADLINE_HOUR,
    CONF_ARBITRAGE_MODE_RESERVE_SOC,
    CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
    CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
    CONF_MAX_SOC_THRESHOLD,
    CONF_MAX_SOC_THRESHOLD_SOLAR,
    CONF_MAX_SOC_THRESHOLD_SUNNY,
    CONF_NEGATIVE_BUY_THRESHOLD,
    CONF_SMART_CHARGE_EFFICIENCY,
    CONF_SMART_CHARGE_ENABLED,
    CONF_SMART_CHARGE_REST,
    CONF_SMART_CHARGE_FUTURE_VALUE,
    CONF_SMART_CHARGE_HISTORY_DAYS,
    CONF_SMART_CHARGE_MAX_SOC,
    CONF_SMART_CHARGE_MIN_RUN_MINUTES,
    CONF_SMART_CHARGE_RESERVE_SOC,
    CONF_SMART_CHARGE_SOLAR_CONFIDENCE,
    CONF_SMART_CHARGE_WEAR_COST,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
    CONF_SOLAR_FORECAST_START_HOUR,
    CONF_SOLAR_FORECAST_TODAY_ENTITY,
    CONF_SUNNY_FORECAST_THRESHOLD_KWH,
    DEFAULT_ARBITRAGE_DEGRADATION_COST,
    DEFAULT_ARBITRAGE_MINIMUM_PROFIT,
    DEFAULT_ARBITRAGE_MODE_DEADLINE_HOUR,
    DEFAULT_ARBITRAGE_MODE_RESERVE_SOC,
    DEFAULT_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
    DEFAULT_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
    DEFAULT_MAX_SOC,
    DEFAULT_MAX_SOC_SOLAR,
    DEFAULT_MAX_SOC_SUNNY,
    DEFAULT_NEGATIVE_BUY_THRESHOLD,
    DEFAULT_SOLAR_FORECAST_START_HOUR,
    DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH,
    DOMAIN,
    SMART_CHARGE_DEFAULTS,
    SMART_CHARGE_LIMITS,
)
from .coordinator import ElectricityPlannerCoordinator
from .entity_base import ControlEntity
from .force_entities import ForceTargetNumber, MainBreakerLimitNumber

_LOGGER = logging.getLogger(__name__)
_NUMERIC_PREFIX_RE = re.compile(r"^\s*([-+]?\d+(?:[.,]\d+)?)")
_LIVE_NUMBER_OPTION_KEYS = (
    CONF_ARBITRAGE_MODE_DEADLINE_HOUR,
    CONF_ARBITRAGE_MODE_RESERVE_SOC,
    CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
    CONF_MAX_SOC_THRESHOLD,
    CONF_MAX_SOC_THRESHOLD_SUNNY,
    CONF_MAX_SOC_THRESHOLD_SOLAR,
    CONF_NEGATIVE_BUY_THRESHOLD,
    CONF_SUNNY_FORECAST_THRESHOLD_KWH,
    CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
    CONF_ARBITRAGE_DEGRADATION_COST,
    CONF_ARBITRAGE_MINIMUM_PROFIT,
    CONF_SMART_CHARGE_ENABLED,
    CONF_SMART_CHARGE_REST,
    *SMART_CHARGE_DEFAULTS,
)

# key: (name, icon, description)
_SMART_CHARGE_NUMBERS: dict[str, tuple[str, str, str]] = {
    CONF_SMART_CHARGE_MAX_SOC: (
        "Max SOC",
        "mdi:battery-charging-100",
        "Highest level smart charging may reach from the grid.",
    ),
    CONF_SMART_CHARGE_RESERVE_SOC: (
        "Reserve SOC",
        "mdi:battery-20",
        "Kept for load peaks: at this level the grid supplies the house and "
        "the battery only covers what exceeds the import limit.",
    ),
    CONF_SMART_CHARGE_EFFICIENCY: (
        "Efficiency",
        "mdi:sync",
        "Share of the bought energy that comes back out of the battery.",
    ),
    CONF_SMART_CHARGE_WEAR_COST: (
        "Wear Cost",
        "mdi:battery-heart",
        "Battery wear counted for every charged kWh.",
    ),
    CONF_SMART_CHARGE_FUTURE_VALUE: (
        "Future Value",
        "mdi:chart-line",
        "Value of energy left after the known prices, as a share of the usual "
        "price level. Higher charges more on cheap days.",
    ),
    CONF_SMART_CHARGE_SOLAR_CONFIDENCE: (
        "Solar Confidence",
        "mdi:weather-partly-cloudy",
        "Share of the solar forecast to count on.",
    ),
    CONF_SMART_CHARGE_MIN_RUN_MINUTES: (
        "Minimum Run",
        "mdi:timer-outline",
        "Shortest charging period once started.",
    ),
    CONF_SMART_CHARGE_HISTORY_DAYS: (
        "Price History",
        "mdi:calendar-range",
        "Days of past prices that define the usual price level.",
    ),
}


def _parse_state_as_float(state_value: Any) -> float | None:
    """Parse Home Assistant state to float with tolerant formatting."""
    if state_value is None:
        return None
    raw_value = str(state_value).strip()
    try:
        return float(raw_value)
    except (TypeError, ValueError):
        match = _NUMERIC_PREFIX_RE.match(raw_value)
        if match:
            candidate = match.group(1).replace(",", ".")
            try:
                return float(candidate)
            except (TypeError, ValueError):
                return None
        return None


def _resolve_display_solar_forecast(
    coordinator: ElectricityPlannerCoordinator,
) -> float | None:
    """Best-effort forecast value for UI display when coordinator data is not populated yet."""
    if coordinator.data:
        from_data = coordinator.data.get("solar_forecast_production")
        if from_data is not None:
            return from_data

    now_local = dt_util.now()
    start_hour = int(
        coordinator.config.get(
            CONF_SOLAR_FORECAST_START_HOUR,
            DEFAULT_SOLAR_FORECAST_START_HOUR,
        )
    )

    primary_entity = (
        coordinator.config.get(CONF_SOLAR_FORECAST_ENTITY_TOMORROW)
        if now_local.hour >= start_hour
        else coordinator.config.get(CONF_SOLAR_FORECAST_TODAY_ENTITY)
    )

    if primary_entity:
        state = coordinator.hass.states.get(primary_entity)
        value = _parse_state_as_float(state.state if state else None)
        if value is not None:
            return value

    if now_local.hour < start_hour:
        cached_value = coordinator.kept_solar_forecast
        if cached_value is not None:
            return float(cached_value)

    return None


def _build_updated_number_options(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: ElectricityPlannerCoordinator,
    option_key: str,
    option_value: Any,
) -> tuple[ConfigEntry, dict[str, Any]]:
    """Build an options payload without dropping sibling live number values."""
    latest_entry = hass.config_entries.async_get_entry(entry.entry_id) or entry

    merged_config: dict[str, Any] = dict(latest_entry.data)
    merged_config.update(latest_entry.options)
    for live_key in _LIVE_NUMBER_OPTION_KEYS:
        if live_key in coordinator.config:
            merged_config[live_key] = coordinator.config[live_key]
    merged_config[option_key] = option_value

    new_options = dict(latest_entry.options)
    for live_key in _LIVE_NUMBER_OPTION_KEYS:
        if live_key not in merged_config:
            new_options.pop(live_key, None)
            continue

        merged_value = merged_config[live_key]
        data_value = latest_entry.data.get(live_key)
        if (
            merged_value != data_value
            or live_key in latest_entry.options
            or live_key == option_key
        ):
            new_options[live_key] = merged_value
        else:
            new_options.pop(live_key, None)

    return latest_entry, new_options


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Electricity Planner number entities."""
    coordinator: ElectricityPlannerCoordinator = hass.data[DOMAIN][entry.entry_id]

    numbers = (
        MaxSocThresholdNumber,
        MaxSocThresholdSunnyNumber,
        MaxSocThresholdSolarNumber,
        SunnyForecastThresholdNumber,
        ArbitrageModeReserveSocNumber,
        ArbitrageModeReserveSocSunnyNumber,
        ArbitrageModeDeadlineHourNumber,
        NegativeBuyThresholdNumber,
        RoundTripEfficiencyNumber,
        DegradationCostNumber,
        MinimumProfitNumber,
    )
    async_add_entities(
        [
            *(number(coordinator, entry) for number in numbers),
            *(
                SmartChargeNumber(coordinator, entry, key)
                for key in _SMART_CHARGE_NUMBERS
            ),
            ForceTargetNumber(coordinator, entry),
            MainBreakerLimitNumber(coordinator, entry),
        ]
    )
    # Two houses add their numbers by hand later, when the targets are on.
    if (meters := getattr(coordinator, "meters", None)) is not None:
        meters.shared.adders["number"] = async_add_entities


class SettingNumber(ControlEntity, NumberEntity):
    """One setting of the planner: stored as an option, and used at once."""

    _domain = "number"
    _key: str
    _default: float

    _attr_native_unit_of_measurement: str | None = "%"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the setting; its key is the end of both ids."""
        self._slug = self._key
        self._suffix = getattr(self, "_suffix", self._key)
        super().__init__(coordinator, entry)

    def _setting(self, key: str, default: Any) -> Any:
        return self.coordinator.config.get(key, default)

    @property
    def native_value(self) -> float:
        """Return the value the planner uses."""
        return self._setting(self._key, self._default)

    def _checked(self, value: float) -> float:
        """Return the value to store; raise when it cannot be used."""
        return int(value)

    def _apply(self) -> None:
        self.coordinator.decision_engine.refresh_settings(self.coordinator.config)

    def _between_limits(self, value: float | None) -> float:
        low, high = self._attr_native_min_value, self._attr_native_max_value
        if value is None or not low <= value <= high:
            raise HomeAssistantError(
                f"{self._attr_name} must be between {low} and {high}"
            )
        return value

    async def async_set_native_value(self, value: float) -> None:
        """Validate, persist and apply the value immediately."""
        new_value = self._checked(value)
        _LOGGER.info("%s set to %s", self._attr_name, new_value)
        self._entry, new_options = _build_updated_number_options(
            self.hass, self._entry, self.coordinator, self._key, new_value
        )
        self.hass.config_entries.async_update_entry(self._entry, options=new_options)
        self.coordinator.config[self._key] = new_value
        self._apply()
        await self.coordinator.async_request_refresh()


class SmartChargeNumber(SettingNumber):
    """One setting of smart grid charging."""

    _attr_mode = NumberMode.BOX

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        """Initialize the setting."""
        label, icon, description = _SMART_CHARGE_NUMBERS[key]
        self._key, self._label = key, f"Smart Charge {label}"
        super().__init__(coordinator, entry)
        minimum, maximum, step, unit = SMART_CHARGE_LIMITS[key]
        self._attr_icon = icon
        self._attr_native_unit_of_measurement = unit
        self._attr_native_min_value = minimum
        self._attr_native_max_value = maximum
        self._attr_native_step = step
        self._attr_extra_state_attributes = {"description": description}

    @property
    def native_value(self) -> float:
        """Return the value the planner uses."""
        return self.coordinator.smart_charge_setting(self._key)

    def _checked(self, value: float) -> float:
        return round(self._between_limits(_parse_state_as_float(value)), 3)

    def _apply(self) -> None:
        """Do nothing: the smart plan reads its settings itself."""


class ArbitrageCostNumber(SettingNumber):
    """One term of the arbitrage export break-even price.

    Arbitrage mode sells stored energy only when the feed-in price covers the
    lot's recorded all-in buy price divided by the round-trip efficiency, plus
    the degradation cost and the required profit. These three entities expose
    those terms live, without an options-flow round trip.
    """

    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = "€/kWh"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 1.0
    _attr_native_step = 0.01

    @property
    def native_value(self) -> float:
        """Return the configured value, falling back to the safe default."""
        value = _parse_state_as_float(self.coordinator.config.get(self._key))
        if value is None or not isfinite(value):
            return float(self._default)
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose why the current arbitrage export is or is not eligible."""
        plan = self._part("arbitrage_mode_plan")
        return {
            key: plan.get(key)
            for key in (
                "ledger_status",
                "ledger_total_kwh",
                "ledger_reserve_kwh",
                "ledger_eligible_stored_kwh",
                "ledger_exportable_kwh",
            )
        }

    def _checked(self, value: float) -> float:
        try:
            number = round(float(value), 2)
        except (TypeError, ValueError) as err:
            raise HomeAssistantError(f"{self._attr_name} must be a number") from err
        return self._between_limits(number)


class RoundTripEfficiencyNumber(ArbitrageCostNumber):
    """Share of the stored energy that comes back out."""

    _key = CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY
    _default = DEFAULT_ARBITRAGE_ROUND_TRIP_EFFICIENCY
    _label = "Arbitrage Round Trip Efficiency"
    _attr_icon = "mdi:sync"
    _attr_native_unit_of_measurement = None
    _attr_native_min_value = 0.01


class DegradationCostNumber(ArbitrageCostNumber):
    """Battery wear per sold kWh."""

    _key = CONF_ARBITRAGE_DEGRADATION_COST
    _default = DEFAULT_ARBITRAGE_DEGRADATION_COST
    _label = "Arbitrage Degradation Cost"
    _attr_icon = "mdi:battery-heart"


class MinimumProfitNumber(ArbitrageCostNumber):
    """Profit that selling must bring at least."""

    _key = CONF_ARBITRAGE_MINIMUM_PROFIT
    _default = DEFAULT_ARBITRAGE_MINIMUM_PROFIT
    _label = "Arbitrage Minimum Export Profit"
    _attr_icon = "mdi:cash-plus"


class MaxSocThresholdNumber(SettingNumber):
    """Battery level at which grid charging stops, without a smart plan."""

    _key = CONF_MAX_SOC_THRESHOLD
    _default = DEFAULT_MAX_SOC
    _label = "Battery Max SOC Threshold"
    _attr_icon = "mdi:battery-charging-high"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        value = self.native_value
        attrs = {
            "description": (
                "Only without a smart plan: highest level from the grid "
                f"({value:.0f}%), all batteries together."
            ),
        }
        average_soc = self._part("battery_analysis").get("average_soc")
        if average_soc is not None:
            attrs["current_battery_soc"] = f"{average_soc:.1f}%"
            attrs["remaining_to_threshold"] = f"{max(0, value - average_soc):.1f}%"
        return attrs

    def _checked(self, value: float) -> float:
        sunny = int(self._setting(CONF_MAX_SOC_THRESHOLD_SUNNY, DEFAULT_MAX_SOC_SUNNY))
        if int(value) < sunny:
            raise HomeAssistantError(
                "Battery Max SOC Threshold must be greater than or equal to "
                f"High Solar Max SOC ({sunny}%)"
            )
        return int(value)


class MaxSocThresholdSunnyNumber(SettingNumber):
    """The same level before a sunny day: lower, to leave room for the sun."""

    _key = CONF_MAX_SOC_THRESHOLD_SUNNY
    _default = DEFAULT_MAX_SOC_SUNNY
    _label = "Battery Max SOC Threshold (High Solar)"
    _attr_icon = "mdi:weather-sunny"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        normal = self._setting(CONF_MAX_SOC_THRESHOLD, DEFAULT_MAX_SOC)
        attrs = {
            "description": (
                "Only without a smart plan: highest level from the grid before a "
                f"sunny day ({self.native_value:.0f}% instead of {normal:.0f}%)."
            ),
            "sunny_day_active": self._data.get("sunny_day_active", False),
            "normal_threshold": f"{normal:.0f}%",
            "sunny_forecast_trigger_kwh": self._setting(
                CONF_SUNNY_FORECAST_THRESHOLD_KWH, DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH
            ),
        }
        solar_forecast = _resolve_display_solar_forecast(self.coordinator)
        if solar_forecast is not None:
            attrs["solar_forecast_kwh"] = f"{solar_forecast:.1f} kWh"
        return attrs

    def _checked(self, value: float) -> float:
        normal = int(self._setting(CONF_MAX_SOC_THRESHOLD, DEFAULT_MAX_SOC))
        if int(value) > normal:
            raise HomeAssistantError(
                "High Solar Max SOC must be less than or equal to "
                f"Battery Max SOC Threshold ({normal}%)"
            )
        return int(value)


class MaxSocThresholdSolarNumber(SettingNumber):
    """Battery level from which extra sun may go to the car or be sold."""

    _key = CONF_MAX_SOC_THRESHOLD_SOLAR
    _default = DEFAULT_MAX_SOC_SOLAR
    _label = "Battery Max SOC Threshold (Solar)"
    _attr_icon = "mdi:solar-power-variant"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        value = self.native_value
        grid = self._setting(CONF_MAX_SOC_THRESHOLD, DEFAULT_MAX_SOC)
        attrs = {
            "description": (
                f"Above {value:.0f}%, all batteries together, extra sun may go "
                "to the car. The battery still takes sun above this level."
            ),
            "grid_threshold": f"{grid:.0f}%",
        }
        average_soc = self._part("battery_analysis").get("average_soc")
        if average_soc is not None:
            attrs["current_battery_soc"] = f"{average_soc:.1f}%"
            attrs["solar_absorbing"] = average_soc < value
        return attrs


class SunnyForecastThresholdNumber(SettingNumber):
    """Forecast from which a day counts as sunny."""

    _key = CONF_SUNNY_FORECAST_THRESHOLD_KWH
    _default = DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH
    _label = "Sunny Forecast Trigger"
    _attr_icon = "mdi:weather-partly-cloudy"
    _attr_native_unit_of_measurement = "kWh"
    _attr_native_step = 0.5

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        threshold = self.native_value
        solar_forecast = _resolve_display_solar_forecast(self.coordinator)
        attrs = {
            "description": (
                f"A day counts as sunny from {threshold:.1f} kWh of forecast sun. Only "
                "used without a smart plan, and for selling from the battery."
            ),
        }
        if solar_forecast is not None:
            attrs["solar_forecast_kwh"] = f"{solar_forecast:.1f} kWh"
            attrs["above_threshold"] = solar_forecast >= threshold
        return attrs

    def _checked(self, value: float) -> float:
        return max(0.0, float(value))


class ArbitrageModeReserveSocNumber(SettingNumber):
    """Battery level that selling leaves in the battery."""

    _key = CONF_ARBITRAGE_MODE_RESERVE_SOC
    _default = DEFAULT_ARBITRAGE_MODE_RESERVE_SOC
    _label = "Arbitrage Reserve SOC"
    # Preserve the legacy unique_id so historical statistics survive the
    # v22→v23 rename; the entity_id slug is updated in lockstep with
    # _async_migrate_entity_ids().
    _suffix = "battery_dump_target_soc"
    _attr_icon = "mdi:battery-arrow-down-outline"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        attrs: dict[str, Any] = {
            "description": (
                "When arbitrage mode is enabled, the planner exports the portion of "
                "battery energy above this reserve target while the current feed-in price "
                "is at or above the derived arbitrage threshold."
            ),
        }
        average_soc = self._part("battery_analysis").get("average_soc")
        if average_soc is not None:
            attrs["current_battery_soc"] = f"{average_soc:.1f}%"
            attrs["available_to_export_percent"] = (
                f"{max(0, average_soc - self.native_value):.1f}%"
            )
        plan = self._part("arbitrage_mode_plan")
        if plan:
            attrs["arbitrage_mode_enabled"] = plan.get("enabled", False)
            attrs["arbitrage_price_threshold"] = plan.get("arbitrage_price_threshold")
            attrs["current_slot_price"] = plan.get("current_slot_price")
            attrs["selected_slots_count"] = plan.get("selected_slots_count", 0)
            attrs["slots_cover_full_arbitrage"] = plan.get(
                "slots_cover_full_arbitrage", False
            )
        return attrs


class ArbitrageModeReserveSocSunnyNumber(SettingNumber):
    """The same level when tomorrow's solar forecast is high.

    Lets the planner sell more battery the day before a sunny day so there is
    room to absorb incoming solar without triggering inverter derating.
    """

    _key = CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY
    _default = DEFAULT_ARBITRAGE_MODE_RESERVE_SOC_SUNNY
    _label = "Arbitrage Reserve SOC (Sunny)"
    _attr_icon = "mdi:weather-sunny"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        base = self._setting(
            CONF_ARBITRAGE_MODE_RESERVE_SOC, DEFAULT_ARBITRAGE_MODE_RESERVE_SOC
        )
        return {
            "description": (
                f"When solar forecast is high, the arbitrage reserve is "
                f"lowered to {self.native_value:.0f}% (vs base {base:.0f}%) "
                "so more battery can be sold ahead of a sunny day."
            ),
            "base_reserve_soc": f"{base:.0f}%",
            "active_source": self._part("arbitrage_mode_plan").get(
                "reserve_soc_source"
            ),
        }


class ArbitrageModeDeadlineHourNumber(SettingNumber):
    """Local hour until which selling and paid buying are planned."""

    _key = CONF_ARBITRAGE_MODE_DEADLINE_HOUR
    _default = DEFAULT_ARBITRAGE_MODE_DEADLINE_HOUR
    _label = "Arbitrage Deadline Hour"
    _attr_icon = "mdi:clock-end"
    _attr_native_unit_of_measurement = "h"
    _attr_native_max_value = 23
    _attr_native_step = 1
    _attr_extra_state_attributes = {
        "description": (
            "Local hour of the next arbitrage cutoff (shared by arbitrage selling "
            "and Negative Arbitrage Buy). Before it the planner targets today; "
            "after it, tomorrow."
        ),
    }

    def _checked(self, value: float) -> float:
        hour = int(value)
        if not 0 <= hour <= 23:
            raise HomeAssistantError(
                f"Arbitrage Deadline Hour must be between 0 and 23 (got {hour})"
            )
        return hour


class NegativeBuyThresholdNumber(SettingNumber):
    """Price at or below which the planner is paid to use power.

    Any upcoming slot with a net buy price ``<= threshold`` counts, and the planner
    imports during it.
    """

    _key = CONF_NEGATIVE_BUY_THRESHOLD
    _default = DEFAULT_NEGATIVE_BUY_THRESHOLD
    _label = "Negative Arbitrage Buy Threshold"
    _attr_icon = "mdi:cash-minus"
    _attr_native_unit_of_measurement = "€/kWh"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = -1.0
    _attr_native_max_value = 1.0
    _attr_native_step = 0.01

    @property
    def native_value(self) -> float:
        """Return the current Negative Arbitrage Buy price threshold."""
        return float(super().native_value)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        attrs: dict[str, Any] = {
            "description": (
                f"Negative Arbitrage Buy mode requests peak-limited grid import for any "
                f"upcoming slot whose net buy price is at or below "
                f"{self.native_value:.3f} €/kWh, up to the shared arbitrage deadline."
            ),
        }
        plan = self._part("negative_buy_plan")
        if plan:
            attrs["mode_enabled"] = plan.get("enabled", False)
            attrs["currently_buying"] = plan.get("active", False)
            attrs["selected_slots_count"] = plan.get("selected_slots_count", 0)
            attrs["buy_price_threshold"] = plan.get("buy_price_threshold")
            attrs["current_slot_price"] = plan.get("current_slot_price")
            attrs["deadline"] = plan.get("deadline")
        return attrs

    def _checked(self, value: float) -> float:
        return round(float(value), 3)
