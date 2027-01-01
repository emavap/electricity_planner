"""Migration utilities for Electricity Planner configuration.

Schema Version History
----------------------
v1  → v2:  Added ``base_grid_setpoint`` option.
v2  → v3:  Added ``use_dynamic_threshold`` and ``dynamic_threshold_confidence``.
v3  → v4:  Removed deprecated ``emergency_soc_override`` / ``winter_night_soc_override``.
v4  → v5:  Removed unused ``grid_battery_charging_limit_soc``.
v5  → v6:  Added price/feed-in adjustment multipliers and offsets.
v6  → v7:  Added optional ``nordpool_config_entry`` field (no data migration needed).
v7  → v8:  Added ``car_permissive_threshold_multiplier``.
v8  → v9:  Added ``phase_mode``, ``phases``, and ``battery_phase_assignments`` for
           three-phase support.
v9  → v10: Added optional ``battery_power_entity`` per phase (no data migration needed).
v10 → v11: Added ``soc_price_multiplier_max`` and ``soc_buffer_target`` for
           SOC-based dynamic price threshold adjustments.
v11 → v12: Added ``solar_forecast_entity`` and ``max_soc_threshold_sunny`` for
           sunny-day grid charging limits.
v13 → v14: Added ``sunny_forecast_threshold_kwh`` trigger for sunny-day mode.
v14 → v15: Preserved legacy SOC defaults for sparse older entries after the
           default values changed for new installs.
v15 → v16: Replaced external ``transport_cost_entity`` with built-in cost
           components (P1 tariff entity, day/night network tariffs, taxes,
           GSC, WKK).  Removes the legacy ``transport_cost_entity`` key.
v16 → v17: Added ``max_inverter_power``, ``inverter_export_limit``, and
           ``inverter_derating_soc_bypass_threshold`` for inverter derating
           guidance.
v17 → v18: Added ``inverter_export_deadband`` so the derating hold window is
           configurable.
v18 → v19: Added ``inverter_derating_unused_release_minutes`` so the planner
           can release an unused cap after a configurable delay.
v19 → v20: Added ``battery_dump_deadline_hour`` so the arbitrage mode cutoff can
           be configured instead of always using noon.
v20 → v21: Added ``max_soc_threshold_solar`` so the solar-charging ceiling is
           independent from the grid-charging ``max_soc_threshold``.
v21 → v22: Added ``negative_buy_threshold`` for the Negative Arbitrage Buy mode
           (force grid-charge battery when net buy price drops below the
           threshold). The cutoff hour is shared with arbitrage selling via
           ``battery_dump_deadline_hour``; defensively removes the in-progress
           ``negative_buy_deadline_hour`` key from data and options if it was
           ever stored by a pre-release dev install.
v22 → v23: Renamed legacy ``battery_dump_*`` storage keys in ``entry.data`` and
           ``entry.options`` to their ``arbitrage_mode_*`` equivalents
           (``battery_dump_target_soc`` → ``arbitrage_mode_reserve_soc``,
           ``battery_dump_deadline_hour`` → ``arbitrage_mode_deadline_hour``,
           ``battery_dump_max_export_power`` → ``arbitrage_mode_max_export_power``).
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_ARBITRAGE_MODE_DEADLINE_HOUR,
    CONF_ARBITRAGE_MODE_MAX_EXPORT_POWER,
    CONF_ARBITRAGE_MODE_RESERVE_SOC,
    CONF_BASE_GRID_SETPOINT,
    CONF_BATTERY_CAPACITIES,
    CONF_BATTERY_PHASE_ASSIGNMENTS,
    CONF_BUY_VAT_MULTIPLIER,
    CONF_CAR_GUARD_ENTITY,
    CONF_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    CONF_DYNAMIC_THRESHOLD_CONFIDENCE,
    CONF_ENERGY_COST_GSC,
    CONF_ENERGY_COST_WKK,
    CONF_ENERGY_TAX_ACCIJNS,
    CONF_ENERGY_TAX_BIJDRAGE,
    CONF_FEEDIN_ADJUSTMENT_MULTIPLIER,
    CONF_FEEDIN_ADJUSTMENT_OFFSET,
    CONF_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
    CONF_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
    CONF_INVERTER_EXPORT_DEADBAND,
    CONF_INVERTER_EXPORT_LIMIT,
    CONF_MAX_INVERTER_POWER,
    CONF_MAX_SOC_THRESHOLD,
    CONF_MAX_SOC_THRESHOLD_SOLAR,
    CONF_MAX_SOC_THRESHOLD_SUNNY,
    CONF_NEGATIVE_BUY_THRESHOLD,
    CONF_PHASE_MODE,
    CONF_PHASES,
    CONF_PRICE_ADJUSTMENT_MULTIPLIER,
    CONF_PRICE_ADJUSTMENT_OFFSET,
    CONF_SOC_BUFFER_TARGET,
    CONF_SOC_PRICE_MULTIPLIER_MAX,
    CONF_SOLAR_FORECAST_START_HOUR,
    CONF_SUNNY_FORECAST_THRESHOLD_KWH,
    CONF_TRANSPORT_COST_DAY,
    CONF_TRANSPORT_COST_ENTITY,
    CONF_TRANSPORT_COST_NIGHT,
    CONF_USE_DYNAMIC_THRESHOLD,
    DEFAULT_ARBITRAGE_MODE_DEADLINE_HOUR,
    DEFAULT_BASE_GRID_SETPOINT,
    DEFAULT_BUY_VAT_MULTIPLIER,
    DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    DEFAULT_DYNAMIC_THRESHOLD_CONFIDENCE,
    DEFAULT_ENERGY_COST_GSC,
    DEFAULT_ENERGY_COST_WKK,
    DEFAULT_ENERGY_TAX_ACCIJNS,
    DEFAULT_ENERGY_TAX_BIJDRAGE,
    DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER,
    DEFAULT_FEEDIN_ADJUSTMENT_OFFSET,
    DEFAULT_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
    DEFAULT_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
    DEFAULT_INVERTER_EXPORT_DEADBAND,
    DEFAULT_INVERTER_EXPORT_LIMIT,
    DEFAULT_MAX_INVERTER_POWER,
    DEFAULT_MAX_SOC_SOLAR,
    DEFAULT_NEGATIVE_BUY_THRESHOLD,
    DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER,
    DEFAULT_PRICE_ADJUSTMENT_OFFSET,
    DEFAULT_SOC_BUFFER_TARGET,
    DEFAULT_SOC_PRICE_MULTIPLIER_MAX,
    DEFAULT_SOLAR_FORECAST_START_HOUR,
    DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH,
    DEFAULT_TRANSPORT_COST_DAY,
    DEFAULT_TRANSPORT_COST_NIGHT,
    DEFAULT_USE_DYNAMIC_THRESHOLD,
    LEGACY_CAR_GUARD_ENTITY,
    PHASE_MODE_SINGLE,
)
from .helpers import coerce_integral_range

_LOGGER = logging.getLogger(__name__)

_LEGACY_DEFAULT_MAX_SOC = 90
_LEGACY_DEFAULT_MAX_SOC_SUNNY = 50

# Current config version
CURRENT_VERSION = 24


def _validate_numeric_config(
    config: dict[str, Any],
    key: str,
    min_val: float,
    max_val: float,
    default: float,
    name: str,
) -> None:
    """Validate and clamp numeric configuration values."""
    if key in config:
        try:
            value = float(config[key])
            if not min_val <= value <= max_val:
                _LOGGER.warning(
                    "Migration: %s value %.2f out of range [%.2f, %.2f], resetting to default %.2f",
                    name,
                    value,
                    min_val,
                    max_val,
                    default,
                )
                config[key] = default
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Migration: %s value %s invalid, resetting to default %.2f",
                name,
                config[key],
                default,
            )
            config[key] = default


def _normalize_integral_config(
    config: dict[str, Any],
    key: str,
    min_val: int,
    max_val: int,
    default: int,
    name: str,
) -> None:
    """Validate an integral config value and reset invalid values to the default."""
    if key not in config:
        return

    normalized = coerce_integral_range(
        config[key],
        min_value=min_val,
        max_value=max_val,
    )
    if normalized is None:
        _LOGGER.warning(
            "Migration: %s value %s invalid, resetting to default %d",
            name,
            config[key],
            default,
        )
        config[key] = default
        return

    config[key] = normalized


def derive_sunny_forecast_threshold_kwh(config: dict[str, Any]) -> float:
    """Derive kWh trigger from configured battery capacities."""
    capacities = config.get(CONF_BATTERY_CAPACITIES, {}) or {}
    total_capacity = 0.0
    for raw_value in capacities.values():
        try:
            capacity = float(raw_value)
        except (TypeError, ValueError):
            continue
        if capacity > 0:
            total_capacity += capacity

    if total_capacity > 0:
        return round(total_capacity / 2.0, 1)
    return DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH


# New settings per version (the version they were added to, not the one after).
_ADDED: dict[int, dict[str, Any]] = {
    1: {CONF_BASE_GRID_SETPOINT: DEFAULT_BASE_GRID_SETPOINT},
    2: {
        CONF_USE_DYNAMIC_THRESHOLD: DEFAULT_USE_DYNAMIC_THRESHOLD,
        CONF_DYNAMIC_THRESHOLD_CONFIDENCE: DEFAULT_DYNAMIC_THRESHOLD_CONFIDENCE,
    },
    5: {
        CONF_PRICE_ADJUSTMENT_MULTIPLIER: DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER,
        CONF_PRICE_ADJUSTMENT_OFFSET: DEFAULT_PRICE_ADJUSTMENT_OFFSET,
        CONF_FEEDIN_ADJUSTMENT_MULTIPLIER: DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER,
        CONF_FEEDIN_ADJUSTMENT_OFFSET: DEFAULT_FEEDIN_ADJUSTMENT_OFFSET,
    },
    7: {
        CONF_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER: (
            DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER
        )
    },
    8: {
        CONF_PHASE_MODE: PHASE_MODE_SINGLE,
        CONF_PHASES: {},
        CONF_BATTERY_PHASE_ASSIGNMENTS: {},
    },
    10: {
        CONF_SOC_PRICE_MULTIPLIER_MAX: DEFAULT_SOC_PRICE_MULTIPLIER_MAX,
        CONF_SOC_BUFFER_TARGET: DEFAULT_SOC_BUFFER_TARGET,
    },
    11: {CONF_MAX_SOC_THRESHOLD_SUNNY: _LEGACY_DEFAULT_MAX_SOC_SUNNY},
    12: {CONF_SOLAR_FORECAST_START_HOUR: DEFAULT_SOLAR_FORECAST_START_HOUR},
    15: {
        CONF_TRANSPORT_COST_DAY: DEFAULT_TRANSPORT_COST_DAY,
        CONF_TRANSPORT_COST_NIGHT: DEFAULT_TRANSPORT_COST_NIGHT,
        CONF_ENERGY_TAX_ACCIJNS: DEFAULT_ENERGY_TAX_ACCIJNS,
        CONF_ENERGY_TAX_BIJDRAGE: DEFAULT_ENERGY_TAX_BIJDRAGE,
        CONF_ENERGY_COST_GSC: DEFAULT_ENERGY_COST_GSC,
        CONF_ENERGY_COST_WKK: DEFAULT_ENERGY_COST_WKK,
    },
    16: {
        CONF_MAX_INVERTER_POWER: DEFAULT_MAX_INVERTER_POWER,
        CONF_INVERTER_EXPORT_LIMIT: DEFAULT_INVERTER_EXPORT_LIMIT,
        CONF_INVERTER_DERATING_SOC_BYPASS_THRESHOLD: (
            DEFAULT_INVERTER_DERATING_SOC_BYPASS_THRESHOLD
        ),
    },
    17: {CONF_INVERTER_EXPORT_DEADBAND: DEFAULT_INVERTER_EXPORT_DEADBAND},
    18: {
        CONF_INVERTER_DERATING_UNUSED_RELEASE_MINUTES: (
            DEFAULT_INVERTER_DERATING_UNUSED_RELEASE_MINUTES
        )
    },
    # Stored under its old name; version 23 renames it.
    19: {"battery_dump_deadline_hour": DEFAULT_ARBITRAGE_MODE_DEADLINE_HOUR},
    20: {CONF_MAX_SOC_THRESHOLD_SOLAR: DEFAULT_MAX_SOC_SOLAR},
    21: {CONF_NEGATIVE_BUY_THRESHOLD: DEFAULT_NEGATIVE_BUY_THRESHOLD},
    23: {CONF_BUY_VAT_MULTIPLIER: DEFAULT_BUY_VAT_MULTIPLIER},
}
_REMOVED: dict[int, tuple[str, ...]] = {
    3: ("emergency_soc_override", "winter_night_soc_override"),
    4: ("grid_battery_charging_limit_soc",),
    15: (CONF_TRANSPORT_COST_ENTITY,),
    21: ("negative_buy_deadline_hour",),
}
_RENAMED = {
    "battery_dump_target_soc": CONF_ARBITRAGE_MODE_RESERVE_SOC,
    "battery_dump_deadline_hour": CONF_ARBITRAGE_MODE_DEADLINE_HOUR,
    "battery_dump_max_export_power": CONF_ARBITRAGE_MODE_MAX_EXPORT_POWER,
}


def _upgrade(version: int, data: dict[str, Any], options: dict[str, Any]) -> None:
    """Bring the settings of ``version`` to the next one, in place."""
    for key, default in _ADDED.get(version, {}).items():
        # Each entry gets its own empty dict.
        data.setdefault(key, dict(default) if isinstance(default, dict) else default)
    for key in _REMOVED.get(version, ()):
        data.pop(key, None)

    if version == 1:
        _validate_numeric_config(
            data,
            CONF_BASE_GRID_SETPOINT,
            1000,
            15000,
            DEFAULT_BASE_GRID_SETPOINT,
            "base_grid_setpoint",
        )
    elif version == 13:
        data.setdefault(
            CONF_SUNNY_FORECAST_THRESHOLD_KWH,
            derive_sunny_forecast_threshold_kwh({**data, **options}),
        )
    elif version == 14:
        # Keep the old 90/50 for entries that never stored these values.
        for key, old_default in (
            (CONF_MAX_SOC_THRESHOLD, _LEGACY_DEFAULT_MAX_SOC),
            (CONF_MAX_SOC_THRESHOLD_SUNNY, _LEGACY_DEFAULT_MAX_SOC_SUNNY),
        ):
            if key not in options:
                data.setdefault(key, old_default)
    elif version == 19:
        _normalize_integral_config(
            data,
            "battery_dump_deadline_hour",
            0,
            23,
            DEFAULT_ARBITRAGE_MODE_DEADLINE_HOUR,
            "battery_dump_deadline_hour",
        )
    elif version == 20:
        _validate_numeric_config(
            data,
            CONF_MAX_SOC_THRESHOLD_SOLAR,
            0,
            100,
            DEFAULT_MAX_SOC_SOLAR,
            "max_soc_threshold_solar",
        )
    elif version == 21:
        options.pop("negative_buy_deadline_hour", None)
    elif version == 22:
        for settings in (data, options):
            for old_key, new_key in _RENAMED.items():
                if old_key in settings:
                    value = settings.pop(old_key)
                    settings.setdefault(new_key, value)
    elif version == 23:
        options.setdefault(CONF_BUY_VAT_MULTIPLIER, DEFAULT_BUY_VAT_MULTIPLIER)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate configuration entry to latest version."""
    _LOGGER.info("Migrating configuration from version %s", entry.version)
    while 1 <= entry.version < CURRENT_VERSION:
        data, options = {**entry.data}, {**entry.options}
        _upgrade(entry.version, data, options)
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, version=entry.version + 1
        )
        _LOGGER.info("Migration to version %s complete", entry.version)
    return True


def exists(hass: HomeAssistant, entity_id: str) -> bool:
    """Return whether Home Assistant knows the entity, with or without a state."""
    try:
        # A helper may be registered before it has a state.
        return (
            hass.states.get(entity_id) is not None
            or er.async_get(hass).async_get(entity_id) is not None
        )
    except (AttributeError, KeyError):
        return False


def keep_car_guard(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Write the breaker guard an installation already uses into its settings.

    Within the present format, so an older version still reads them. A planner set
    up since the setting exists has it stored, empty or not, and is left alone.
    A helper that is not there yet is no answer: ``car_guard_entity`` looks again.
    """
    if CONF_CAR_GUARD_ENTITY in {**entry.data, **entry.options}:
        return
    entity_id = LEGACY_CAR_GUARD_ENTITY
    if not exists(hass, entity_id):
        return
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_CAR_GUARD_ENTITY: entity_id}
    )
    _LOGGER.info("The breaker guard %s is now a setting of the planner", entity_id)
