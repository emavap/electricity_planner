"""Config flow for Electricity Planner integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.util import slugify

from . import const
from .connection_flow import ConnectionPages
from .connections import settings_to_save
from .const import (
    CAR_READY_ENTITIES,
    CONF_ARBITRAGE_DEGRADATION_COST,
    CONF_ARBITRAGE_MINIMUM_PROFIT,
    CONF_ARBITRAGE_MODE_DEADLINE_HOUR,
    CONF_ARBITRAGE_MODE_MAX_EXPORT_POWER,
    CONF_ARBITRAGE_MODE_RESERVE_SOC,
    CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
    CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
    CONF_BASE_GRID_SETPOINT,
    CONF_BATTERY_CAPACITIES,
    CONF_BATTERY_LEVEL_CHECK_ENTITY,
    CONF_BATTERY_PHASE_ASSIGNMENTS,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_BUY_VAT_MULTIPLIER,
    CONF_CAR_CHARGING_POWER_ENTITY,
    CONF_CAR_GUARD_ENTITY,
    CONF_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    CONF_CAR_READY_KWH_PER_PERCENT,
    CONF_CAR_USE_BATTERY_ARBITRAGE,
    CONF_CURRENT_PRICE_ENTITY,
    CONF_EMERGENCY_SOC_THRESHOLD,
    CONF_ENERGY_COST_GSC,
    CONF_ENERGY_COST_WKK,
    CONF_ENERGY_TAX_ACCIJNS,
    CONF_ENERGY_TAX_BIJDRAGE,
    CONF_FEEDIN_ADJUSTMENT_MULTIPLIER,
    CONF_FEEDIN_ADJUSTMENT_OFFSET,
    CONF_FEEDIN_PRICE_THRESHOLD,
    CONF_GRID_IMPORT_NEGATIVE_FEEDBACK,
    CONF_GRID_POWER_ENTITY,
    CONF_HIGHEST_PRICE_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
    CONF_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
    CONF_INVERTER_EXPORT_DEADBAND,
    CONF_INVERTER_EXPORT_LIMIT,
    CONF_LOWEST_PRICE_ENTITY,
    CONF_MAX_BATTERY_POWER,
    CONF_MAX_CAR_POWER,
    CONF_MAX_GRID_POWER,
    CONF_MAX_INVERTER_POWER,
    CONF_MAX_SOC_THRESHOLD,
    CONF_MAX_SOC_THRESHOLD_SOLAR,
    CONF_MAX_SOC_THRESHOLD_SUNNY,
    CONF_MIN_CAR_CHARGING_DURATION,
    CONF_MIN_CAR_CHARGING_THRESHOLD,
    CONF_MIN_SOC_THRESHOLD,
    CONF_MONTHLY_GRID_PEAK_ENTITY,
    CONF_NEGATIVE_BUY_THRESHOLD,
    CONF_NEXT_PRICE_ENTITY,
    CONF_NORDPOOL_CONFIG_ENTRY,
    CONF_OLD_INPUTS_ARE_MISSING,
    CONF_P1_TARIFF_ENTITY,
    CONF_PHASE_BATTERY_POWER_ENTITY,
    CONF_PHASE_CAR_ENTITY,
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_PHASE_GRID_POWER_ENTITY,
    CONF_PHASE_MODE,
    CONF_PHASE_NAME,
    CONF_PHASE_SOLAR_ENTITY,
    CONF_PHASES,
    CONF_PREDICTIVE_CHARGING_MIN_SOC,
    CONF_PRICE_ADJUSTMENT_MULTIPLIER,
    CONF_PRICE_ADJUSTMENT_OFFSET,
    CONF_PRICE_THRESHOLD,
    CONF_SIGNIFICANT_SOLAR_THRESHOLD,
    CONF_SOC_BUFFER_TARGET,
    CONF_SOC_PRICE_MULTIPLIER_MAX,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
    CONF_SOLAR_FORECAST_START_HOUR,
    CONF_SOLAR_FORECAST_TODAY_ENTITY,
    CONF_SOLAR_PRODUCTION_ENTITY,
    CONF_SUNNY_FORECAST_THRESHOLD_KWH,
    CONF_TRANSPORT_COST_DAY,
    CONF_TRANSPORT_COST_ENTITY,
    CONF_TRANSPORT_COST_NIGHT,
    CONF_USE_AVERAGE_THRESHOLD,
    DEFAULT_ARBITRAGE_DEGRADATION_COST,
    DEFAULT_ARBITRAGE_MINIMUM_PROFIT,
    DEFAULT_ARBITRAGE_MODE_DEADLINE_HOUR,
    DEFAULT_ARBITRAGE_MODE_MAX_EXPORT_POWER,
    DEFAULT_ARBITRAGE_MODE_RESERVE_SOC,
    DEFAULT_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
    DEFAULT_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
    DEFAULT_BASE_GRID_SETPOINT,
    DEFAULT_BUY_VAT_MULTIPLIER,
    DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    DEFAULT_CAR_READY_KWH_PER_PERCENT,
    DEFAULT_CAR_USE_BATTERY_ARBITRAGE,
    DEFAULT_EMERGENCY_SOC,
    DEFAULT_ENERGY_COST_GSC,
    DEFAULT_ENERGY_COST_WKK,
    DEFAULT_ENERGY_TAX_ACCIJNS,
    DEFAULT_ENERGY_TAX_BIJDRAGE,
    DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER,
    DEFAULT_FEEDIN_ADJUSTMENT_OFFSET,
    DEFAULT_FEEDIN_PRICE_THRESHOLD,
    DEFAULT_GRID_IMPORT_NEGATIVE_FEEDBACK,
    DEFAULT_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
    DEFAULT_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
    DEFAULT_INVERTER_EXPORT_DEADBAND,
    DEFAULT_INVERTER_EXPORT_LIMIT,
    DEFAULT_MAX_BATTERY_POWER,
    DEFAULT_MAX_CAR_POWER,
    DEFAULT_MAX_GRID_POWER,
    DEFAULT_MAX_INVERTER_POWER,
    DEFAULT_MAX_SOC,
    DEFAULT_MAX_SOC_SOLAR,
    DEFAULT_MAX_SOC_SUNNY,
    DEFAULT_MIN_CAR_CHARGING_DURATION,
    DEFAULT_MIN_CAR_CHARGING_THRESHOLD,
    DEFAULT_MIN_SOC,
    DEFAULT_NEGATIVE_BUY_THRESHOLD,
    DEFAULT_PHASE_NAMES,
    DEFAULT_PREDICTIVE_CHARGING_MIN_SOC,
    DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER,
    DEFAULT_PRICE_ADJUSTMENT_OFFSET,
    DEFAULT_PRICE_THRESHOLD,
    DEFAULT_SIGNIFICANT_SOLAR_THRESHOLD,
    DEFAULT_SOC_BUFFER_TARGET,
    DEFAULT_SOC_PRICE_MULTIPLIER_MAX,
    DEFAULT_SOLAR_FORECAST_START_HOUR,
    DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH,
    DEFAULT_TRANSPORT_COST_DAY,
    DEFAULT_TRANSPORT_COST_NIGHT,
    DEFAULT_USE_AVERAGE_THRESHOLD,
    DOMAIN,
    PHASE_IDS,
    PHASE_MODE_SINGLE,
    PHASE_MODE_THREE,
)
from .force_charge import car_guard_entity
from .helpers import coerce_integral_range
from .meter_flow import MeterPages
from .shared_flow import SharedPages
from .migrations import (
    CURRENT_VERSION,
    derive_sunny_forecast_threshold_kwh,
    exists,
)

_LOGGER = logging.getLogger(__name__)

# Entity keys that should be normalized (empty string -> None)
OPTIONAL_ENTITY_KEYS = {
    CONF_NORDPOOL_CONFIG_ENTRY,
    CONF_SOLAR_PRODUCTION_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_CAR_CHARGING_POWER_ENTITY,
    CONF_MONTHLY_GRID_PEAK_ENTITY,
    CONF_TRANSPORT_COST_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
    CONF_SOLAR_FORECAST_TODAY_ENTITY,
    CONF_P1_TARIFF_ENTITY,
}


def normalize_entity_values(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize empty strings to None for optional entity fields.

    Home Assistant entity selectors may return empty strings when left blank.
    This ensures we store None instead, which is properly handled downstream.
    """
    result = dict(data)
    for key in OPTIONAL_ENTITY_KEYS:
        if key in result and not result[key]:
            result[key] = None
    return result


def _default_sunny_forecast_threshold_kwh(config: dict[str, Any]) -> float:
    """Derive default sunny-day forecast threshold from configured capacities."""
    if CONF_SUNNY_FORECAST_THRESHOLD_KWH in config:
        try:
            return max(0.0, float(config[CONF_SUNNY_FORECAST_THRESHOLD_KWH]))
        except (TypeError, ValueError):
            return DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH

    return derive_sunny_forecast_threshold_kwh(config)


def _number(
    low: float,
    high: float,
    step: float | str = 1,
    *,
    unit: str | None = None,
    mode: str = "slider",
) -> selector.NumberSelector:
    config: dict[str, Any] = {"min": low, "max": high, "step": step, "mode": mode}
    if unit is not None:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(selector.NumberSelectorConfig(**config))


def _sensor(**config: Any) -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(**{"domain": "sensor", **config})
    )


_SWITCH = selector.BooleanSelector()
_COST = _number(0, 1, "any", unit="€/kWh", mode="box")

# Every field: key, default, selector. A function as default gets the settings.
_COST_FIELDS = (
    (CONF_TRANSPORT_COST_DAY, DEFAULT_TRANSPORT_COST_DAY, _COST),
    (CONF_TRANSPORT_COST_NIGHT, DEFAULT_TRANSPORT_COST_NIGHT, _COST),
    (CONF_ENERGY_TAX_ACCIJNS, DEFAULT_ENERGY_TAX_ACCIJNS, _COST),
    (CONF_ENERGY_TAX_BIJDRAGE, DEFAULT_ENERGY_TAX_BIJDRAGE, _COST),
    (CONF_ENERGY_COST_GSC, DEFAULT_ENERGY_COST_GSC, _COST),
    (CONF_ENERGY_COST_WKK, DEFAULT_ENERGY_COST_WKK, _COST),
)
_SETTINGS_FIELDS = (
    (CONF_MIN_SOC_THRESHOLD, DEFAULT_MIN_SOC, _number(0, 100, unit="%")),
    (CONF_MAX_SOC_THRESHOLD, DEFAULT_MAX_SOC, _number(0, 100, unit="%")),
    (
        CONF_ARBITRAGE_MODE_RESERVE_SOC,
        DEFAULT_ARBITRAGE_MODE_RESERVE_SOC,
        _number(0, 100, unit="%"),
    ),
    (
        CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
        DEFAULT_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
        _number(0, 100, unit="%"),
    ),
    (
        CONF_ARBITRAGE_MODE_DEADLINE_HOUR,
        DEFAULT_ARBITRAGE_MODE_DEADLINE_HOUR,
        _number(0, 23, 1, unit="hour", mode="slider"),
    ),
    (
        CONF_NEGATIVE_BUY_THRESHOLD,
        DEFAULT_NEGATIVE_BUY_THRESHOLD,
        _number(-1, 1, 0.01, unit="€/kWh"),
    ),
    (
        CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
        DEFAULT_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
        _number(0.01, 1, 0.01),
    ),
    (
        CONF_ARBITRAGE_DEGRADATION_COST,
        DEFAULT_ARBITRAGE_DEGRADATION_COST,
        _number(0, 1, 0.01, unit="€/kWh"),
    ),
    (
        CONF_ARBITRAGE_MINIMUM_PROFIT,
        DEFAULT_ARBITRAGE_MINIMUM_PROFIT,
        _number(0, 1, 0.01, unit="€/kWh"),
    ),
    (
        CONF_SOLAR_FORECAST_START_HOUR,
        DEFAULT_SOLAR_FORECAST_START_HOUR,
        _number(12, 23, 1, mode="slider"),
    ),
    (CONF_MAX_SOC_THRESHOLD_SUNNY, DEFAULT_MAX_SOC_SUNNY, _number(0, 100, unit="%")),
    (CONF_MAX_SOC_THRESHOLD_SOLAR, DEFAULT_MAX_SOC_SOLAR, _number(0, 100, unit="%")),
    (
        CONF_SUNNY_FORECAST_THRESHOLD_KWH,
        _default_sunny_forecast_threshold_kwh,
        _number(0, 100, 0.5, unit="kWh", mode="slider"),
    ),
    (CONF_PRICE_THRESHOLD, DEFAULT_PRICE_THRESHOLD, _number(0, 1, 0.01, unit="€/kWh")),
    (
        CONF_PRICE_ADJUSTMENT_MULTIPLIER,
        DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER,
        _number(0, 5, 0.01),
    ),
    (
        CONF_PRICE_ADJUSTMENT_OFFSET,
        DEFAULT_PRICE_ADJUSTMENT_OFFSET,
        _number(-0.5, 0.5, 0.001, unit="€/kWh"),
    ),
    (CONF_EMERGENCY_SOC_THRESHOLD, DEFAULT_EMERGENCY_SOC, _number(5, 50, unit="%")),
    (CONF_SOC_BUFFER_TARGET, DEFAULT_SOC_BUFFER_TARGET, _number(30, 80, unit="%")),
    (
        CONF_SOC_PRICE_MULTIPLIER_MAX,
        DEFAULT_SOC_PRICE_MULTIPLIER_MAX,
        _number(1.0, 2.0, 0.05),
    ),
    (
        CONF_SIGNIFICANT_SOLAR_THRESHOLD,
        DEFAULT_SIGNIFICANT_SOLAR_THRESHOLD,
        _number(500, 5000, 100, unit="W"),
    ),
    (
        CONF_FEEDIN_PRICE_THRESHOLD,
        DEFAULT_FEEDIN_PRICE_THRESHOLD,
        _number(0.0, 1.0, 0.01, unit="€/kWh"),
    ),
    (
        CONF_FEEDIN_ADJUSTMENT_MULTIPLIER,
        DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER,
        _number(-1, 5, 0.01),
    ),
    (
        CONF_FEEDIN_ADJUSTMENT_OFFSET,
        DEFAULT_FEEDIN_ADJUSTMENT_OFFSET,
        _number(-0.5, 0.5, 0.001, unit="€/kWh"),
    ),
    (CONF_BUY_VAT_MULTIPLIER, DEFAULT_BUY_VAT_MULTIPLIER, _number(1.0, 2.0, 0.01)),
    (CONF_USE_AVERAGE_THRESHOLD, DEFAULT_USE_AVERAGE_THRESHOLD, _SWITCH),
    (
        CONF_MIN_CAR_CHARGING_DURATION,
        DEFAULT_MIN_CAR_CHARGING_DURATION,
        _number(1, 6, 1, unit="hours"),
    ),
    (
        CONF_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
        DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
        _number(1.1, 1.5, 0.1, mode="slider"),
    ),
    (CONF_CAR_USE_BATTERY_ARBITRAGE, DEFAULT_CAR_USE_BATTERY_ARBITRAGE, _SWITCH),
    (
        CONF_GRID_IMPORT_NEGATIVE_FEEDBACK,
        DEFAULT_GRID_IMPORT_NEGATIVE_FEEDBACK,
        _SWITCH,
    ),
    (
        CONF_MAX_INVERTER_POWER,
        DEFAULT_MAX_INVERTER_POWER,
        _number(500, 50000, 100, unit="W"),
    ),
    (
        CONF_INVERTER_EXPORT_LIMIT,
        DEFAULT_INVERTER_EXPORT_LIMIT,
        _number(0, 5000, 10, unit="W"),
    ),
    (
        CONF_INVERTER_EXPORT_DEADBAND,
        DEFAULT_INVERTER_EXPORT_DEADBAND,
        _number(0, 500, 5, unit="W"),
    ),
    (
        CONF_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
        DEFAULT_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
        _number(0, 120, 1, unit="minutes"),
    ),
    (
        CONF_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
        DEFAULT_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
        _number(0, 100, 1, unit="%"),
    ),
)
_SAFETY_FIELDS = (
    (
        CONF_MAX_BATTERY_POWER,
        DEFAULT_MAX_BATTERY_POWER,
        _number(1000, 10000, 500, unit="W"),
    ),
    (CONF_MAX_CAR_POWER, DEFAULT_MAX_CAR_POWER, _number(1000, 22000, 1000, unit="W")),
    (CONF_MAX_GRID_POWER, DEFAULT_MAX_GRID_POWER, _number(3000, 30000, 100, unit="W")),
    (
        CONF_ARBITRAGE_MODE_MAX_EXPORT_POWER,
        DEFAULT_ARBITRAGE_MODE_MAX_EXPORT_POWER,
        _number(0, 50000, 100, unit="W"),
    ),
    (
        CONF_MIN_CAR_CHARGING_THRESHOLD,
        DEFAULT_MIN_CAR_CHARGING_THRESHOLD,
        _number(50, 500, 50, unit="W"),
    ),
    (
        CONF_PREDICTIVE_CHARGING_MIN_SOC,
        DEFAULT_PREDICTIVE_CHARGING_MIN_SOC,
        _number(20, 60, unit="%"),
    ),
    (
        CONF_BASE_GRID_SETPOINT,
        DEFAULT_BASE_GRID_SETPOINT,
        _number(1000, 10000, 100, unit="W"),
    ),
)
_REQUIRED_PRICES = (
    CONF_CURRENT_PRICE_ENTITY,
    CONF_HIGHEST_PRICE_ENTITY,
    CONF_LOWEST_PRICE_ENTITY,
    CONF_NEXT_PRICE_ENTITY,
)
_POWER_ENTITIES = (
    CONF_SOLAR_PRODUCTION_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_CAR_CHARGING_POWER_ENTITY,
)
_PHASE_ENTITIES = (
    CONF_PHASE_SOLAR_ENTITY,
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_PHASE_CAR_ENTITY,
    CONF_PHASE_GRID_POWER_ENTITY,
    CONF_PHASE_BATTERY_POWER_ENTITY,
)


def _value_fields(
    config: dict[str, Any], rows: tuple[tuple[str, Any, Any], ...]
) -> dict[Any, Any]:
    """Return the form fields of a table, with the present values filled in."""
    return {
        vol.Optional(
            key,
            default=(
                default(config) if callable(default) else config.get(key, default)
            ),
        ): field
        for key, default, field in rows
    }


def _entity_fields(values: dict[str, Any]) -> dict[Any, Any]:
    """Return optional sensor fields; without a value there is no default at all.

    Entity selectors do not handle a default of None.
    """
    return {
        vol.Optional(key, default=value) if value else vol.Optional(key): _sensor()
        for key, value in values.items()
    }


def _battery_key(prefix: str, entity_id: str) -> str:
    return f"{prefix}_{entity_id.replace('.', '_')}"


def _phases_from_input(
    submitted: dict[str, Any], existing: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Take the sensors per phase out of the input.

    An empty field clears the sensor; a field that is missing keeps it.
    """
    phases: dict[str, dict[str, Any]] = {}
    for phase_id in PHASE_IDS:
        before = existing.get(phase_id, {})
        entities = {
            key: submitted.pop(f"{phase_id}_{key}", before.get(key)) or None
            for key in _PHASE_ENTITIES
        }
        entities = {key: value for key, value in entities.items() if value is not None}
        if entities:
            name = before.get(CONF_PHASE_NAME, DEFAULT_PHASE_NAMES[phase_id])
            phases[phase_id] = {CONF_PHASE_NAME: name, **entities}
    return phases


class _PlannerSteps:
    """The screens that first setup and changing the settings have in common."""

    data: dict[str, Any]

    def _phase_mode_schema(self) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(
                    CONF_PHASE_MODE,
                    default=self.data.get(CONF_PHASE_MODE, PHASE_MODE_SINGLE),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            {
                                "label": "Single-phase system",
                                "value": PHASE_MODE_SINGLE,
                            },
                            {
                                "label": "Three-phase system (L1/L2/L3)",
                                "value": PHASE_MODE_THREE,
                            },
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )

    async def async_step_entities(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Collect the sensors, per phase with three phases."""
        phase_mode = self.data.get(CONF_PHASE_MODE, PHASE_MODE_SINGLE)
        phases = self.data.get(CONF_PHASES, {})

        if user_input is not None:
            submitted = dict(user_input)
            if phase_mode == PHASE_MODE_THREE:
                self.data[CONF_PHASES] = _phases_from_input(submitted, phases)
            else:
                self.data.pop(CONF_PHASES, None)
                self.data.pop(CONF_BATTERY_PHASE_ASSIGNMENTS, None)
            self.data.update(normalize_entity_values(submitted))
            return await self.async_step_battery_capacities()

        nordpool = self.data.get(CONF_NORDPOOL_CONFIG_ENTRY)
        fields: dict[Any, Any] = {
            (
                vol.Optional(CONF_NORDPOOL_CONFIG_ENTRY, default=nordpool)
                if nordpool
                else vol.Optional(CONF_NORDPOOL_CONFIG_ENTRY)
            ): selector.ConfigEntrySelector(
                selector.ConfigEntrySelectorConfig(integration="nordpool")
            )
        }
        for key in _REQUIRED_PRICES:
            fields[vol.Required(key, default=self.data.get(key))] = _sensor()
        fields[
            vol.Required(
                CONF_BATTERY_SOC_ENTITIES,
                default=self.data.get(CONF_BATTERY_SOC_ENTITIES, []),
            )
        ] = _sensor(multiple=True)

        if phase_mode == PHASE_MODE_SINGLE:
            power = {key: self.data.get(key) for key in _POWER_ENTITIES}
        else:
            power = {
                f"{phase_id}_{key}": phases.get(phase_id, {}).get(key)
                for phase_id in PHASE_IDS
                for key in _PHASE_ENTITIES
            }
        before_costs = (CONF_MONTHLY_GRID_PEAK_ENTITY, CONF_P1_TARIFF_ENTITY)
        after_costs = (
            CONF_GRID_POWER_ENTITY,
            CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
            CONF_SOLAR_FORECAST_TODAY_ENTITY,
        )
        fields.update(_entity_fields(power))
        fields.update(_entity_fields({key: self.data.get(key) for key in before_costs}))
        fields.update(_value_fields(self.data, _COST_FIELDS))
        fields.update(_entity_fields({key: self.data.get(key) for key in after_costs}))
        return self.async_show_form(step_id="entities", data_schema=vol.Schema(fields))

    def _more_battery_fields(self) -> dict[Any, Any]:
        """Return the fields below the capacities."""
        return {}

    def _take_battery_input(self, user_input: dict[str, Any]) -> None:
        """Keep the input of ``_more_battery_fields``."""

    async def async_step_battery_capacities(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask the capacity of each battery."""
        batteries = self.data.get(CONF_BATTERY_SOC_ENTITIES, [])
        present = self.data.get(CONF_BATTERY_CAPACITIES, {}) or {}
        if user_input is not None:
            submitted = {
                entity_id: user_input.get(
                    _battery_key("capacity", entity_id), present.get(entity_id)
                )
                for entity_id in batteries
            }
            self.data[CONF_BATTERY_CAPACITIES] = {
                entity_id: capacity
                for entity_id, capacity in submitted.items()
                if capacity is not None
            }
            self._take_battery_input(user_input)
            if self.data.get(CONF_PHASE_MODE) == PHASE_MODE_THREE and batteries:
                return await self.async_step_battery_phase_assignment()
            return await self.async_step_settings()

        if not batteries:
            self.data[CONF_BATTERY_CAPACITIES] = {}
            return await self.async_step_settings()

        capacity = _number(1.0, 200.0, 0.5, unit="kWh", mode="box")
        fields: dict[Any, Any] = {
            vol.Optional(
                _battery_key("capacity", entity_id),
                default=present.get(entity_id, 10.0),
            ): capacity
            for entity_id in batteries
        }
        fields.update(self._more_battery_fields())
        return self.async_show_form(
            step_id="battery_capacities", data_schema=vol.Schema(fields)
        )

    async def async_step_battery_phase_assignment(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Assign batteries to phases for three-phase operation."""
        if self.data.get(CONF_PHASE_MODE) != PHASE_MODE_THREE:
            return await self.async_step_settings()

        batteries = self.data.get(CONF_BATTERY_SOC_ENTITIES, [])
        if not batteries:
            self.data[CONF_BATTERY_PHASE_ASSIGNMENTS] = {}
            return await self.async_step_settings()

        present = self.data.get(CONF_BATTERY_PHASE_ASSIGNMENTS, {})
        first = [PHASE_IDS[0]]
        if user_input is not None:
            self.data[CONF_BATTERY_PHASE_ASSIGNMENTS] = {
                entity_id: list(
                    user_input.get(_battery_key("phase_assignment", entity_id))
                    or present.get(entity_id)
                    or first
                )
                for entity_id in batteries
            }
            return await self.async_step_settings()

        phases = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    {"value": phase_id, "label": DEFAULT_PHASE_NAMES[phase_id]}
                    for phase_id in PHASE_IDS
                ],
                multiple=True,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )
        fields = {
            vol.Optional(
                _battery_key("phase_assignment", entity_id),
                default=present.get(entity_id, first),
            ): phases
            for entity_id in batteries
        }
        return self.async_show_form(
            step_id="battery_phase_assignment", data_schema=vol.Schema(fields)
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask the thresholds and the strategy values."""
        if user_input is not None:
            self.data.update(user_input)
            return await self.async_step_safety_limits()
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(_value_fields(self.data, _SETTINGS_FIELDS)),
        )

    # The export limit is not asked during first setup.
    _safety_fields = tuple(
        row for row in _SAFETY_FIELDS if row[0] != CONF_ARBITRAGE_MODE_MAX_EXPORT_POWER
    )

    async def _finish(self) -> FlowResult:
        raise NotImplementedError

    async def async_step_safety_limits(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask the limits, and check that all settings fit together."""
        problems: list[str] = []
        if user_input is not None:
            self.data = normalize_entity_values({**self.data, **user_input})
            problems = validate_config_consistency(self.data)
            if not problems:
                return await self._finish()
            _LOGGER.warning("Configuration validation errors: %s", problems)

        return self.async_show_form(
            step_id="safety_limits",
            data_schema=vol.Schema(_value_fields(self.data, self._safety_fields)),
            errors={"base": "invalid_config"} if problems else {},
            description_placeholders={
                "validation_errors": (
                    f"Validation error: {'; '.join(problems)}" if problems else ""
                ),
            },
        )


class ConfigFlow(_PlannerSteps, config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Electricity Planner."""

    VERSION = CURRENT_VERSION

    def __init__(self) -> None:
        """Initialize the config flow."""
        self.data: dict[str, Any] = {}
        self._title = "Electricity Planner"

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step - topology selection.

        A second planner also gets a name: its entity ids are made from it.
        """
        taken = {slugify(entry.title) for entry in self._async_current_entries()}
        free, number = "Electricity Planner", 1
        while slugify(free) in taken:
            number += 1
            free = f"Electricity Planner {number}"
        errors: dict[str, str] = {}
        name = free
        if user_input is not None and taken:
            name = str(user_input.get(CONF_NAME, free)).strip()
            if not slugify(name) or slugify(name) in taken:
                errors[CONF_NAME] = "name_in_use"
        if user_input is not None and not errors:
            self._title = name
            self.data[CONF_PHASE_MODE] = user_input.get(
                CONF_PHASE_MODE, PHASE_MODE_SINGLE
            )
            return await self.async_step_entities()
        schema = self._phase_mode_schema()
        if taken:
            schema = schema.extend({vol.Required(CONF_NAME, default=name): str})
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def _finish(self) -> FlowResult:
        # Stored empty: a new planner takes no helper over by itself.
        self.data.setdefault(CONF_CAR_GUARD_ENTITY, None)
        return self.async_create_entry(
            title=self._title, data=settings_to_save(self.data)
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        """Return the options flow."""
        return OptionsFlowHandler()


def validate_config_consistency(config: dict[str, Any]) -> list[str]:
    """Validate configuration for logical consistency.

    Args:
        config: Configuration dictionary to validate

    Returns:
        List of error messages (empty if valid)
    """
    errors = []

    # SOC threshold validation
    min_soc = config.get(CONF_MIN_SOC_THRESHOLD, DEFAULT_MIN_SOC)
    max_soc = config.get(CONF_MAX_SOC_THRESHOLD, DEFAULT_MAX_SOC)
    max_soc_sunny = config.get(CONF_MAX_SOC_THRESHOLD_SUNNY, DEFAULT_MAX_SOC_SUNNY)
    emergency_soc = config.get(CONF_EMERGENCY_SOC_THRESHOLD, DEFAULT_EMERGENCY_SOC)

    if min_soc >= max_soc:
        errors.append(f"min_soc ({min_soc}%) must be less than max_soc ({max_soc}%)")

    if max_soc_sunny > max_soc:
        errors.append(
            "max_soc_threshold_sunny "
            f"({max_soc_sunny}%) must be less than or equal to max_soc ({max_soc}%)"
        )

    max_soc_solar = config.get(CONF_MAX_SOC_THRESHOLD_SOLAR, DEFAULT_MAX_SOC_SOLAR)
    if not 0 <= max_soc_solar <= 100:
        errors.append(
            "max_soc_threshold_solar " f"({max_soc_solar}%) must be between 0 and 100"
        )
    if max_soc_solar < min_soc:
        errors.append(
            "max_soc_threshold_solar "
            f"({max_soc_solar}%) must be greater than or equal to min_soc ({min_soc}%)"
        )

    if emergency_soc > min_soc:
        errors.append(
            f"emergency_soc ({emergency_soc}%) should be below min_soc ({min_soc}%)"
        )

    # Power limit validation
    max_battery_power = config.get(CONF_MAX_BATTERY_POWER, DEFAULT_MAX_BATTERY_POWER)
    max_grid_power = config.get(CONF_MAX_GRID_POWER, DEFAULT_MAX_GRID_POWER)

    if max_battery_power > max_grid_power:
        errors.append(
            f"max_battery_power ({max_battery_power}W) cannot exceed max_grid_power ({max_grid_power}W)"
        )

    # Price threshold validation
    price_threshold = config.get(CONF_PRICE_THRESHOLD, DEFAULT_PRICE_THRESHOLD)
    if price_threshold < 0:
        errors.append(f"price_threshold ({price_threshold}€/kWh) cannot be negative")

    sunny_forecast_threshold_kwh = config.get(
        CONF_SUNNY_FORECAST_THRESHOLD_KWH,
        DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH,
    )
    if sunny_forecast_threshold_kwh < 0:
        errors.append(
            "sunny_forecast_threshold_kwh "
            f"({sunny_forecast_threshold_kwh}kWh) cannot be negative"
        )

    arbitrage_mode_deadline_hour = config.get(
        CONF_ARBITRAGE_MODE_DEADLINE_HOUR,
        DEFAULT_ARBITRAGE_MODE_DEADLINE_HOUR,
    )
    normalized_deadline_hour = coerce_integral_range(
        arbitrage_mode_deadline_hour,
        min_value=0,
        max_value=23,
    )
    if normalized_deadline_hour is None:
        errors.append(
            "arbitrage_mode_deadline_hour "
            f"({arbitrage_mode_deadline_hour}) must be an integer between 0 and 23"
        )

    return errors


class OptionsFlowHandler(
    ConnectionPages,
    MeterPages,
    SharedPages,
    _PlannerSteps,
    config_entries.OptionsFlow,
):
    """Handle options flow for Electricity Planner."""

    _safety_fields = _SAFETY_FIELDS

    def __init__(self) -> None:
        """Initialize the options flow."""
        self.data: dict[str, Any] = {}
        self._more_connections = False
        # The entry itself, not a copy: what it holds at the save counts.
        self._entry: Any = None
        # Whether the form showed the breaker guard that is in use.
        self._guard_shown = False

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle topology selection for options flow."""
        self._entry = self.config_entry
        if not self.data:
            self.data = {**self.config_entry.data, **self.config_entry.options}
        if (user_input or {}).get("second_meter") is True:
            return await self.async_step_meters()
        if (user_input or {}).get("shared_targets") is True:
            return await self.async_step_shared_targets()
        if user_input is not None:
            self.data[CONF_PHASE_MODE] = user_input.get(
                CONF_PHASE_MODE, PHASE_MODE_SINGLE
            )
            self._more_connections = (
                not const.MORE_CONNECTIONS_LOCKED
                and user_input.get("more_connections") is True
            )
            if CONF_OLD_INPUTS_ARE_MISSING in user_input:
                self.data[CONF_OLD_INPUTS_ARE_MISSING] = user_input[
                    CONF_OLD_INPUTS_ARE_MISSING
                ]
            return await self.async_step_entities()
        old = self.data.get(CONF_OLD_INPUTS_ARE_MISSING) is True
        more = {
            vol.Optional("more_connections", default=False): _SWITCH,
            vol.Optional(CONF_OLD_INPUTS_ARE_MISSING, default=old): _SWITCH,
        }
        if const.MORE_CONNECTIONS_LOCKED:
            del more["more_connections"]
        more[vol.Optional("second_meter", default=False)] = _SWITCH
        more[vol.Optional("shared_targets", default=False)] = _SWITCH
        return self.async_show_form(
            step_id="init", data_schema=self._phase_mode_schema().extend(more)
        )

    def _more_battery_fields(self) -> dict[Any, Any]:
        suggested = {"suggested_value": self.data.get(CONF_BATTERY_LEVEL_CHECK_ENTITY)}
        return {
            vol.Optional(
                CONF_BATTERY_LEVEL_CHECK_ENTITY, description=suggested
            ): _sensor()
        }

    def _take_battery_input(self, user_input: dict[str, Any]) -> None:
        # A cleared selector is missing from the input.
        self.data[CONF_BATTERY_LEVEL_CHECK_ENTITY] = (
            user_input.get(CONF_BATTERY_LEVEL_CHECK_ENTITY) or None
        )

    async def _finish(self) -> FlowResult:
        return await self.async_step_car_ready()

    def _guard_in_use(self) -> str | None:
        """Return the breaker guard to show; the old helper only when it is there."""
        entity_id = car_guard_entity(self.data)
        known = CONF_CAR_GUARD_ENTITY in self.data
        self._guard_shown = known or exists(self.hass, entity_id)
        return entity_id if self._guard_shown else None

    def _take_guard(self, entity_id: str | None) -> None:
        """Store the choice. A field that was empty because the old helper is not there
        yet, and is left empty, is no choice: then the planner keeps looking for it."""
        if entity_id or self._guard_shown:
            self.data[CONF_CAR_GUARD_ENTITY] = entity_id

    async def async_step_car_ready(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose the sensors of the car that must be ready by a time."""
        if user_input is not None:
            # A cleared selector is missing from the input.
            for key in CAR_READY_ENTITIES:
                self.data[key] = user_input.get(key) or None
            self._take_guard(user_input.get(CONF_CAR_GUARD_ENTITY) or None)
            self.data[CONF_CAR_READY_KWH_PER_PERCENT] = user_input.get(
                CONF_CAR_READY_KWH_PER_PERCENT, DEFAULT_CAR_READY_KWH_PER_PERCENT
            )
            if self._more_connections:
                return await self.async_step_connections()
            return self.async_create_entry(
                title="", data=settings_to_save(self.data, self._entry)
            )

        fields: dict[Any, Any] = {
            vol.Optional(
                key, description={"suggested_value": self.data.get(key)}
            ): _sensor(domain=domains)
            for key, domains in CAR_READY_ENTITIES.items()
        }
        kwh_per_percent = (
            CONF_CAR_READY_KWH_PER_PERCENT,
            DEFAULT_CAR_READY_KWH_PER_PERCENT,
            _number(0.1, 2, 0.01, unit="kWh/%"),
        )
        fields.update(_value_fields(self.data, (kwh_per_percent,)))
        guard = {"suggested_value": self._guard_in_use()}
        fields[vol.Optional(CONF_CAR_GUARD_ENTITY, description=guard)] = _sensor(
            domain=["input_number", "number", "sensor"]
        )
        return self.async_show_form(step_id="car_ready", data_schema=vol.Schema(fields))
