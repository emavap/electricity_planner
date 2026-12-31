"""Decision engine for electricity planning."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, TypedDict

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .battery_analysis import BatteryAnalysisCalculator
from .battery_charging import BatteryChargingDecisionCalculator
from .car_charging import CarChargingDecisionCalculator
from .charger_limit import ChargerLimitCalculator
from .const import (
    CAR_CHARGING_LOCKED_THRESHOLD_KEY,
    CONF_ARBITRAGE_MODE_RESERVE_SOC,
    CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
    CONF_BASE_GRID_SETPOINT,
    CONF_BATTERY_CAPACITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_BUY_VAT_MULTIPLIER,
    CONF_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    CONF_CAR_USE_BATTERY_ARBITRAGE,
    CONF_EMERGENCY_SOC_THRESHOLD,
    CONF_FEEDIN_ADJUSTMENT_MULTIPLIER,
    CONF_FEEDIN_ADJUSTMENT_OFFSET,
    CONF_FEEDIN_PRICE_THRESHOLD,
    CONF_GRID_IMPORT_NEGATIVE_FEEDBACK,
    CONF_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
    CONF_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
    CONF_INVERTER_EXPORT_DEADBAND,
    CONF_INVERTER_EXPORT_LIMIT,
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
    CONF_PHASE_CAR_ENTITY,
    CONF_PHASE_MODE,
    CONF_PHASES,
    CONF_PREDICTIVE_CHARGING_MIN_SOC,
    CONF_PRICE_ADJUSTMENT_MULTIPLIER,
    CONF_PRICE_ADJUSTMENT_OFFSET,
    CONF_PRICE_THRESHOLD,
    CONF_SIGNIFICANT_SOLAR_THRESHOLD,
    CONF_SOC_BUFFER_TARGET,
    CONF_SOC_PRICE_MULTIPLIER_MAX,
    CONF_SUNNY_FORECAST_THRESHOLD_KWH,
    CONF_USE_AVERAGE_THRESHOLD,
    DEFAULT_ARBITRAGE_MODE_RESERVE_SOC,
    DEFAULT_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
    DEFAULT_BASE_GRID_SETPOINT,
    DEFAULT_BUY_VAT_MULTIPLIER,
    DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    DEFAULT_CAR_USE_BATTERY_ARBITRAGE,
    DEFAULT_EMERGENCY_SOC,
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
    DEFAULT_PREDICTIVE_CHARGING_MIN_SOC,
    DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER,
    DEFAULT_PRICE_ADJUSTMENT_OFFSET,
    DEFAULT_PRICE_THRESHOLD,
    DEFAULT_SIGNIFICANT_SOLAR_THRESHOLD,
    DEFAULT_SOC_BUFFER_TARGET,
    DEFAULT_SOC_PRICE_MULTIPLIER_MAX,
    DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH,
    DEFAULT_USE_AVERAGE_THRESHOLD,
    MAX_CAR_POWER_VALIDATION_W,
    MAX_POWER_VALIDATION_W,
    PERMISSIVE_MULTIPLIER_MAX,
    PERMISSIVE_MULTIPLIER_MIN,
    PHASE_MODE_SINGLE,
    PHASE_MODE_THREE,
)
from .convert import optional_datetime, optional_float
from .defaults import (
    DEFAULT_POWER_ESTIMATES,
    DEFAULT_SYSTEM_LIMITS,
    calculate_soc_price_multiplier,
    relax_price_threshold,
    soc_for_price_limit,
)
from .feedin_decision import FeedInDecisionCalculator
from .grid_setpoint import GridSetpointCalculator
from .helpers import (
    DataValidator,
    PowerAllocationValidator,
    PriceCalculator,
    TimeContext,
)
from .inverter_derating import InverterDeratingCalculator
from .override_recalculator import OverrideRecalculator
from .phase_distributor import PhaseDistributor
from .price_analysis import PriceAnalysisCalculator
from .solar_allocation import SolarAllocationCalculator
from .strategies import StrategyManager

_LOGGER = logging.getLogger(__name__)

# Internal state keys
_PREVIOUS_CAR_CHARGING_KEY = "previous_car_charging"
_HAS_MIN_CHARGING_WINDOW_KEY = "has_min_charging_window"
_PREVIOUS_BATTERY_GRID_CHARGING_KEY = "previous_battery_grid_charging"
_BATTERY_GRID_CHARGING_STATE_AGE_SECONDS_KEY = "battery_grid_charging_state_age_seconds"
_BATTERY_GRID_CHARGING_LOCKED_THRESHOLD_KEY = "battery_grid_charging_locked_threshold"
_SUNNY_DAY_GRID_SOC_HYSTERESIS_PERCENT = 2.0


class CarChargingDecision(TypedDict, total=False):
    """Type definition for car charging decision results."""

    car_grid_charging: bool
    car_grid_import_allowed: bool
    car_grid_charging_reason: str
    car_solar_only: bool


@dataclass
class ConfigExtractor:
    """Helper to extract and validate configuration values."""

    config: dict[str, Any]
    validator: DataValidator

    def get_power_setting(
        self,
        key: str,
        default: int,
        min_val: int,
        max_val: int,
    ) -> int:
        """Extract and validate a power setting (W)."""
        return int(
            self.validator.sanitize_config_value(
                self.config.get(key, default),
                min_val=min_val,
                max_val=max_val,
                default=default,
                name=key,
            )
        )

    def get_float(
        self,
        key: str,
        default: float,
    ) -> float:
        """Extract and coerce a float value."""
        value = self.config.get(key, default)
        try:
            return float(value)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "%s value %s invalid, using default %s", key, value, default
            )
            return float(default)

    def get_int(
        self,
        key: str,
        default: int,
        minimum: int | None = None,
        maximum: int | None = None,
    ) -> int:
        """Extract and coerce an int value with optional bounds."""
        coerced = self.get_float(key, default)
        if minimum is not None and coerced < minimum:
            _LOGGER.warning(
                "%s value %s below minimum %s, using %s",
                key,
                coerced,
                minimum,
                default,
            )
            return int(default)
        if maximum is not None and coerced > maximum:
            _LOGGER.warning(
                "%s value %s above maximum %s, using %s",
                key,
                coerced,
                maximum,
                default,
            )
            return int(default)
        return int(coerced)

    def get_bool(self, key: str, default: bool) -> bool:
        """Extract a boolean value."""
        return bool(self.config.get(key, default))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(value, high))


def _usable_capacities(config: dict[str, Any]) -> dict[str, float]:
    """Return the configured battery capacities (kWh) that make sense."""
    battery_capacity_config = config.get(CONF_BATTERY_CAPACITIES, {}) or {}
    sanitized_capacities: dict[str, float] = {}
    for entity_id, raw_capacity in battery_capacity_config.items():
        try:
            capacity = float(raw_capacity)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Battery capacity for %s invalid (%s) - skipping",
                entity_id,
                raw_capacity,
            )
            continue
        if capacity <= 0:
            _LOGGER.warning(
                "Battery capacity for %s non-positive (%s) - skipping",
                entity_id,
                capacity,
            )
            continue
        sanitized_capacities[entity_id] = capacity
    return sanitized_capacities


def _car_phases(config: dict[str, Any]) -> int:
    """Return on how many phases the car is measured, one when not known."""
    phases = config.get(CONF_PHASES) or {}
    if config.get(CONF_PHASE_MODE) != PHASE_MODE_THREE:
        return 1
    return max(1, sum(bool(p.get(CONF_PHASE_CAR_ENTITY)) for p in phases.values()))


@dataclass(frozen=True)
class EngineSettings:
    """Sanitized configuration values used by the decision engine."""

    max_grid_power: int
    base_grid_setpoint: int
    max_inverter_power: int
    inverter_export_limit: int
    inverter_export_deadband: int
    inverter_derating_unused_release_minutes: int
    inverter_derating_soc_bypass_threshold: float
    max_battery_power: int
    max_car_power: int
    car_phases: int
    min_car_charging_threshold: int
    min_car_charging_duration: int
    car_permissive_threshold_multiplier: float
    car_use_battery_arbitrage: bool
    grid_import_negative_feedback: bool
    price_adjustment_multiplier: float
    price_adjustment_offset: float
    feedin_adjustment_multiplier: float
    feedin_adjustment_offset: float
    buy_vat_multiplier: float
    price_threshold: float
    feedin_threshold: float
    significant_solar_threshold: int
    min_soc_threshold: float
    max_soc_threshold: float
    arbitrage_mode_reserve_soc: float
    arbitrage_mode_reserve_soc_sunny: float
    max_soc_threshold_sunny: float
    max_soc_threshold_solar: float
    sunny_forecast_threshold_kwh: float
    emergency_soc_threshold: float
    predictive_min_soc: float
    use_average_threshold: bool
    soc_price_multiplier_max: float
    soc_buffer_target: float
    battery_capacities: dict[str, float]

    @classmethod
    def from_config(
        cls, config: dict[str, Any], validator: DataValidator
    ) -> "EngineSettings":
        """Create sanitized settings from raw configuration."""
        read = ConfigExtractor(config, validator)
        power, number = read.get_power_setting, read.get_float

        max_car_power = power(
            CONF_MAX_CAR_POWER,
            DEFAULT_MAX_CAR_POWER,
            500,
            DEFAULT_SYSTEM_LIMITS.max_car_charger_power * 2,
        )
        emergency_soc = number(CONF_EMERGENCY_SOC_THRESHOLD, DEFAULT_EMERGENCY_SOC)
        # The buffer must lie above the emergency level.
        buffer_target = max(
            emergency_soc + 10,
            min(number(CONF_SOC_BUFFER_TARGET, DEFAULT_SOC_BUFFER_TARGET), 80),
        )

        return cls(
            max_grid_power=power(
                CONF_MAX_GRID_POWER,
                DEFAULT_MAX_GRID_POWER,
                1000,
                MAX_POWER_VALIDATION_W,
            ),
            base_grid_setpoint=power(
                CONF_BASE_GRID_SETPOINT, DEFAULT_BASE_GRID_SETPOINT, 1000, 15000
            ),
            max_inverter_power=power(
                CONF_MAX_INVERTER_POWER,
                DEFAULT_MAX_INVERTER_POWER,
                0,
                MAX_POWER_VALIDATION_W,
            ),
            inverter_export_limit=power(
                CONF_INVERTER_EXPORT_LIMIT, DEFAULT_INVERTER_EXPORT_LIMIT, 0, 5000
            ),
            inverter_export_deadband=power(
                CONF_INVERTER_EXPORT_DEADBAND, DEFAULT_INVERTER_EXPORT_DEADBAND, 0, 1000
            ),
            inverter_derating_unused_release_minutes=read.get_int(
                CONF_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
                DEFAULT_INVERTER_DERATING_UNUSED_RELEASE_MINUTES,
                minimum=0,
                maximum=120,
            ),
            inverter_derating_soc_bypass_threshold=_clamp(
                number(
                    CONF_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
                    DEFAULT_INVERTER_DERATING_SOC_BYPASS_THRESHOLD,
                ),
                0.0,
                100.0,
            ),
            max_battery_power=power(
                CONF_MAX_BATTERY_POWER,
                DEFAULT_MAX_BATTERY_POWER,
                500,
                MAX_POWER_VALIDATION_W,
            ),
            max_car_power=max_car_power,
            car_phases=_car_phases(config),
            min_car_charging_threshold=power(
                CONF_MIN_CAR_CHARGING_THRESHOLD,
                DEFAULT_MIN_CAR_CHARGING_THRESHOLD,
                0,
                max_car_power,
            ),
            min_car_charging_duration=read.get_int(
                CONF_MIN_CAR_CHARGING_DURATION,
                DEFAULT_MIN_CAR_CHARGING_DURATION,
                minimum=0,
                maximum=24,
            ),
            car_permissive_threshold_multiplier=number(
                CONF_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
                DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
            ),
            car_use_battery_arbitrage=read.get_bool(
                CONF_CAR_USE_BATTERY_ARBITRAGE, DEFAULT_CAR_USE_BATTERY_ARBITRAGE
            ),
            grid_import_negative_feedback=read.get_bool(
                CONF_GRID_IMPORT_NEGATIVE_FEEDBACK,
                DEFAULT_GRID_IMPORT_NEGATIVE_FEEDBACK,
            ),
            price_adjustment_multiplier=number(
                CONF_PRICE_ADJUSTMENT_MULTIPLIER, DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER
            ),
            price_adjustment_offset=number(
                CONF_PRICE_ADJUSTMENT_OFFSET, DEFAULT_PRICE_ADJUSTMENT_OFFSET
            ),
            feedin_adjustment_multiplier=number(
                CONF_FEEDIN_ADJUSTMENT_MULTIPLIER, DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER
            ),
            feedin_adjustment_offset=number(
                CONF_FEEDIN_ADJUSTMENT_OFFSET, DEFAULT_FEEDIN_ADJUSTMENT_OFFSET
            ),
            buy_vat_multiplier=number(
                CONF_BUY_VAT_MULTIPLIER, DEFAULT_BUY_VAT_MULTIPLIER
            ),
            price_threshold=number(CONF_PRICE_THRESHOLD, DEFAULT_PRICE_THRESHOLD),
            feedin_threshold=number(
                CONF_FEEDIN_PRICE_THRESHOLD, DEFAULT_FEEDIN_PRICE_THRESHOLD
            ),
            significant_solar_threshold=power(
                CONF_SIGNIFICANT_SOLAR_THRESHOLD,
                DEFAULT_SIGNIFICANT_SOLAR_THRESHOLD,
                0,
                MAX_POWER_VALIDATION_W,
            ),
            min_soc_threshold=number(CONF_MIN_SOC_THRESHOLD, DEFAULT_MIN_SOC),
            max_soc_threshold=number(CONF_MAX_SOC_THRESHOLD, DEFAULT_MAX_SOC),
            arbitrage_mode_reserve_soc=number(
                CONF_ARBITRAGE_MODE_RESERVE_SOC, DEFAULT_ARBITRAGE_MODE_RESERVE_SOC
            ),
            arbitrage_mode_reserve_soc_sunny=_clamp(
                number(
                    CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
                    DEFAULT_ARBITRAGE_MODE_RESERVE_SOC_SUNNY,
                ),
                0.0,
                100.0,
            ),
            max_soc_threshold_sunny=number(
                CONF_MAX_SOC_THRESHOLD_SUNNY, DEFAULT_MAX_SOC_SUNNY
            ),
            max_soc_threshold_solar=_clamp(
                number(CONF_MAX_SOC_THRESHOLD_SOLAR, DEFAULT_MAX_SOC_SOLAR), 0.0, 100.0
            ),
            sunny_forecast_threshold_kwh=max(
                0.0,
                number(
                    CONF_SUNNY_FORECAST_THRESHOLD_KWH,
                    DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH,
                ),
            ),
            emergency_soc_threshold=emergency_soc,
            predictive_min_soc=number(
                CONF_PREDICTIVE_CHARGING_MIN_SOC, DEFAULT_PREDICTIVE_CHARGING_MIN_SOC
            ),
            use_average_threshold=read.get_bool(
                CONF_USE_AVERAGE_THRESHOLD, DEFAULT_USE_AVERAGE_THRESHOLD
            ),
            soc_price_multiplier_max=_clamp(
                number(CONF_SOC_PRICE_MULTIPLIER_MAX, DEFAULT_SOC_PRICE_MULTIPLIER_MAX),
                1.0,
                2.0,
            ),
            soc_buffer_target=buffer_target,
            battery_capacities=_usable_capacities(config),
        )


@dataclass(frozen=True, slots=True)
class CycleContext:
    """Read-only snapshot of shared decision inputs for one cycle snapshot.

    Populate it from the raw coordinator/decision data once for the snapshot
    that a group of decisions should read.
    Keep every shared signal here so downstream methods stop re-reading the
    mutable `data` dict.
    Compute derived flags and thresholds in `from_data`.
    Rebuild a fresh instance if upstream outputs or manual overrides mutate
    the underlying data for a later decision step.
    Never mutate a CycleContext instance.
    """

    current_price: float | None
    raw_current_price: float | None
    highest_price: float | None
    lowest_price: float | None
    next_price: float | None
    average_threshold: float | None
    transport_cost: float
    resolved_price_threshold: float
    effective_battery_price_threshold: float
    soc_price_multiplier: float
    threshold_relaxed: bool
    locked_car_threshold: float | None
    car_threshold_floor: float
    effective_car_price_threshold: float
    car_permissive_multiplier: float
    effective_car_permissive_multiplier: float
    has_price_data: bool
    battery_analysis: dict[str, Any]
    battery_average_soc: float | None
    battery_soc: tuple[dict[str, Any], ...]
    battery_stable_threshold: float | None
    battery_forecast_prices: tuple[tuple[datetime, datetime, float], ...]
    solar_production: float
    solar_surplus: float
    house_consumption: float
    grid_tracking_average_power: float | None
    monthly_grid_peak: float | None
    car_charging_power: float
    car_solar_only: bool
    car_grid_import_allowed: bool
    car_permissive_mode_active: bool
    car_peak_limited: bool
    previous_battery_grid_charging: bool
    battery_grid_charging_state_age_seconds: float | None
    battery_grid_charging_locked_threshold: float | None
    previous_car_charging: bool
    has_min_charging_window: bool
    battery_grid_charging: bool
    car_grid_charging: bool
    charger_limit: int
    grid_tracking_charger_limit: int | None
    grid_tracking_last_adjustment: datetime | None
    grid_tracking_waiting_for_application: bool
    arbitrage_mode_active: bool
    arbitrage_mode_export_power: int
    arbitrage_mode_reserve_soc: float
    arbitrage_mode_export_active: bool
    arbitrage_pending_power: int
    negative_buy_mode_active: bool
    negative_buy_import_power: int
    allocated_car_solar: float
    remaining_solar: float
    car_arbitrage_power: int
    phase_mode: str | None
    phase_capacity_map: dict[str, float]
    arbitrage_mode_reason: str | None
    smart_charge_plan: dict[str, Any]
    battery_reserve_hold: bool
    # Car ready by a time: the plan charges now, with this much battery power.
    car_ready_charge: bool
    car_ready_help_w: int
    # Battery forced: what it leaves for the car (W); None when nothing is shared.
    forced_share_extra_w: float | None
    main_battery_missing: bool
    # False when a load sensor gives nothing: the load is then not zero.
    house_known: bool
    main_battery_wrong: dict[str, Any] | None
    # The car may charge, but waits for room: that is not a "no".
    car_no_room: bool

    @classmethod
    def from_data(
        cls,
        data: dict[str, Any],
        settings: EngineSettings,
        battery_analysis: dict[str, Any],
        price_analysis: dict[str, Any],
        power_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
    ) -> "CycleContext":
        """Create an immutable snapshot from the current decision data."""
        price_analysis = price_analysis or {}
        battery_analysis = battery_analysis or {}
        power_analysis = power_analysis or {}
        power_allocation = power_allocation or {}

        resolved_price_threshold = optional_float(price_analysis.get("price_threshold"))
        if resolved_price_threshold is None:
            resolved_price_threshold = float(settings.price_threshold)

        battery_stable_threshold = optional_float(data.get("battery_stable_threshold"))
        battery_threshold_floor = (
            battery_stable_threshold
            if battery_stable_threshold is not None
            else resolved_price_threshold
        )

        battery_average_soc = optional_float(battery_analysis.get("average_soc"))
        if battery_average_soc is not None:
            soc_price_multiplier = calculate_soc_price_multiplier(
                current_soc=soc_for_price_limit(
                    battery_average_soc,
                    bool(data.get(_PREVIOUS_BATTERY_GRID_CHARGING_KEY)),
                ),
                emergency_soc=settings.emergency_soc_threshold,
                buffer_target_soc=settings.soc_buffer_target,
                max_multiplier=settings.soc_price_multiplier_max,
            )
        else:
            soc_price_multiplier = 1.0
        effective_battery_price_threshold = relax_price_threshold(
            battery_threshold_floor, soc_price_multiplier
        )

        previous_car_charging = bool(data.get(_PREVIOUS_CAR_CHARGING_KEY))
        battery_grid_charging_state_age_seconds = optional_float(
            data.get(_BATTERY_GRID_CHARGING_STATE_AGE_SECONDS_KEY)
        )
        battery_grid_charging_locked_threshold = optional_float(
            data.get(_BATTERY_GRID_CHARGING_LOCKED_THRESHOLD_KEY)
        )
        locked_car_threshold = optional_float(
            data.get(CAR_CHARGING_LOCKED_THRESHOLD_KEY)
        )
        car_threshold_floor = (
            max(locked_car_threshold, resolved_price_threshold)
            if previous_car_charging and locked_car_threshold is not None
            else resolved_price_threshold
        )

        car_permissive_multiplier = settings.car_permissive_threshold_multiplier
        effective_car_permissive_multiplier = car_permissive_multiplier
        car_permissive_mode_active = bool(data.get("car_permissive_mode_active", False))
        effective_car_price_threshold = car_threshold_floor
        if car_permissive_mode_active and car_permissive_multiplier > 1.0:
            effective_car_permissive_multiplier = max(
                PERMISSIVE_MULTIPLIER_MIN,
                min(car_permissive_multiplier, PERMISSIVE_MULTIPLIER_MAX),
            )
            effective_car_price_threshold = relax_price_threshold(
                car_threshold_floor, effective_car_permissive_multiplier
            )

        battery_grid_charging = bool(data.get("battery_grid_charging", False))
        car_grid_charging = bool(data.get("car_grid_charging", False))
        arbitrage_mode_export_power = max(
            0,
            int(optional_float(data.get("arbitrage_mode_export_power")) or 0),
        )
        arbitrage_mode_reserve_soc = optional_float(
            data.get("arbitrage_mode_reserve_soc")
        )
        if arbitrage_mode_reserve_soc is None:
            arbitrage_mode_reserve_soc = settings.arbitrage_mode_reserve_soc
        arbitrage_mode_reserve_soc = max(
            0.0, min(100.0, float(arbitrage_mode_reserve_soc))
        )

        arbitrage_mode_active = bool(data.get("arbitrage_mode_active"))
        arbitrage_mode_export_active = (
            arbitrage_mode_active and arbitrage_mode_export_power > 0
        )

        allocated_car_solar = (
            optional_float(power_allocation.get("solar_for_car")) or 0.0
        ) + (optional_float(power_allocation.get("car_current_solar_usage")) or 0.0)

        arbitrage_plan = data.get("arbitrage_mode_plan") or {}
        arbitrage_pending_power = 0
        if arbitrage_mode_active and arbitrage_mode_export_power > 0:
            arbitrage_pending_power = arbitrage_mode_export_power
        elif (
            not arbitrage_mode_active
            and int(arbitrage_plan.get("selected_slots_count") or 0) > 0
            and float(arbitrage_plan.get("available_energy_kwh") or 0.0) > 0.0
        ):
            arbitrage_pending_power = max(
                0,
                int(optional_float(arbitrage_plan.get("configured_export_cap_w")) or 0),
            )

        car_arbitrage_power = 0
        if (
            settings.car_use_battery_arbitrage
            and arbitrage_pending_power > 0
            and not battery_grid_charging
            and battery_average_soc is not None
            and battery_average_soc >= arbitrage_mode_reserve_soc
        ):
            car_arbitrage_power = arbitrage_pending_power

        return cls(
            current_price=optional_float(price_analysis.get("current_price")),
            raw_current_price=optional_float(price_analysis.get("raw_current_price")),
            highest_price=optional_float(price_analysis.get("highest_price")),
            lowest_price=optional_float(price_analysis.get("lowest_price")),
            next_price=optional_float(price_analysis.get("next_price")),
            average_threshold=optional_float(data.get("average_threshold")),
            transport_cost=float(
                optional_float(
                    price_analysis.get("transport_cost", data.get("transport_cost"))
                )
                or 0.0
            ),
            resolved_price_threshold=float(resolved_price_threshold),
            effective_battery_price_threshold=float(effective_battery_price_threshold),
            soc_price_multiplier=float(soc_price_multiplier),
            threshold_relaxed=soc_price_multiplier > 1.0,
            locked_car_threshold=locked_car_threshold,
            car_threshold_floor=float(car_threshold_floor),
            effective_car_price_threshold=float(effective_car_price_threshold),
            car_permissive_multiplier=float(car_permissive_multiplier),
            effective_car_permissive_multiplier=float(
                effective_car_permissive_multiplier
            ),
            has_price_data=bool(price_analysis.get("data_available", False)),
            battery_analysis=dict(battery_analysis),
            battery_average_soc=battery_average_soc,
            battery_soc=tuple(data.get("battery_soc", []) or []),
            battery_stable_threshold=battery_stable_threshold,
            battery_forecast_prices=tuple(data.get("battery_forecast_prices") or ()),
            solar_production=float(
                optional_float(
                    power_analysis.get("solar_production", data.get("solar_production"))
                )
                or 0.0
            ),
            solar_surplus=float(
                optional_float(
                    power_analysis.get("solar_surplus", data.get("solar_surplus"))
                )
                or 0.0
            ),
            house_consumption=float(
                optional_float(
                    power_analysis.get(
                        "house_consumption", data.get("house_consumption")
                    )
                )
                or 0.0
            ),
            grid_tracking_average_power=optional_float(
                data.get("grid_tracking_average_power")
            ),
            monthly_grid_peak=optional_float(data.get("monthly_grid_peak")),
            car_charging_power=float(
                optional_float(
                    power_analysis.get(
                        "car_charging_power", data.get("car_charging_power")
                    )
                )
                or 0.0
            ),
            car_solar_only=bool(data.get("car_solar_only", False)),
            car_grid_import_allowed=bool(
                data.get("car_grid_import_allowed", car_grid_charging)
            ),
            car_permissive_mode_active=car_permissive_mode_active,
            car_peak_limited=bool(data.get("car_peak_limited")),
            previous_battery_grid_charging=bool(
                data.get(_PREVIOUS_BATTERY_GRID_CHARGING_KEY, False)
            ),
            battery_grid_charging_state_age_seconds=battery_grid_charging_state_age_seconds,
            battery_grid_charging_locked_threshold=battery_grid_charging_locked_threshold,
            previous_car_charging=previous_car_charging,
            has_min_charging_window=bool(data.get(_HAS_MIN_CHARGING_WINDOW_KEY)),
            battery_grid_charging=battery_grid_charging,
            car_grid_charging=car_grid_charging,
            charger_limit=max(
                0,
                int(optional_float(data.get("charger_limit")) or 0),
            ),
            grid_tracking_charger_limit=(
                max(
                    0,
                    int(optional_float(data.get("grid_tracking_charger_limit"))),
                )
                if optional_float(data.get("grid_tracking_charger_limit")) is not None
                else None
            ),
            grid_tracking_last_adjustment=optional_datetime(
                data.get("grid_tracking_last_adjustment")
            ),
            grid_tracking_waiting_for_application=bool(
                data.get("grid_tracking_waiting_for_application")
            ),
            arbitrage_mode_active=arbitrage_mode_active,
            arbitrage_mode_export_power=arbitrage_mode_export_power,
            arbitrage_mode_reserve_soc=arbitrage_mode_reserve_soc,
            arbitrage_mode_export_active=arbitrage_mode_export_active,
            arbitrage_pending_power=arbitrage_pending_power,
            negative_buy_mode_active=bool(data.get("negative_buy_mode_active")),
            negative_buy_import_power=max(
                0,
                int(optional_float(data.get("negative_buy_import_power")) or 0),
            ),
            allocated_car_solar=float(allocated_car_solar),
            remaining_solar=float(
                optional_float(power_allocation.get("remaining_solar")) or 0.0
            ),
            car_arbitrage_power=car_arbitrage_power,
            phase_mode=data.get(CONF_PHASE_MODE),
            phase_capacity_map=dict(data.get("phase_capacity_map") or {}),
            arbitrage_mode_reason=data.get("arbitrage_mode_reason"),
            smart_charge_plan=dict(data.get("smart_charge_plan") or {}),
            battery_reserve_hold=bool(data.get("battery_reserve_hold", False)),
            main_battery_missing=bool(data.get("main_battery_missing", False)),
            house_known=data.get("house_consumption") is not None
            and not data.get("house_consumption_incomplete"),
            main_battery_wrong=data.get("main_battery_wrong"),
            car_no_room=bool(data.get("car_no_room")),
            car_ready_charge=bool((data.get("car_ready_plan") or {}).get("charge")),
            # The battery never charges and helps at the same moment.
            forced_share_extra_w=optional_float(data.get("forced_share_extra_w")),
            car_ready_help_w=(
                0
                if battery_grid_charging or not car_grid_charging
                else int((data.get("car_ready_plan") or {}).get("battery_help_w") or 0)
            ),
        )


@dataclass(frozen=True)
class CarDecisionContext:
    """Immutable snapshot of the variables that drive car charging decisions."""

    current_price: float | None
    base_threshold: float
    effective_threshold: float
    previous_charging: bool
    has_min_window: bool
    min_duration: int
    allocated_solar: float
    is_low_price_flag: bool
    effective_low_price: bool
    permissive_mode_active: bool
    permissive_multiplier: float

    @property
    def display_price(self) -> float:
        """Safe value for string formatting when price is missing."""
        return self.current_price if self.current_price is not None else 0.0

    @property
    def has_allocated_solar(self) -> bool:
        """Whether any solar power is earmarked for the car."""
        return self.allocated_solar > 0

    def format_price_comparison(self, operator: str = "≤") -> str:
        """Format price vs threshold comparison for logging."""
        return f"{self.display_price:.3f}€/kWh {operator} {self.effective_threshold:.3f}€/kWh"

    def format_solar_watts(self) -> str:
        """Format allocated solar power as string."""
        return f"{int(self.allocated_solar)}W"


class ChargingDecisionEngine:
    """Engine for making charging decisions based on multiple factors."""

    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        """Initialize the decision engine."""
        self.hass = hass
        self.config = config
        self.validator = DataValidator()
        self.price_calculator = PriceCalculator()
        self._settings = EngineSettings.from_config(config, self.validator)
        self._inverter_derating = InverterDeratingCalculator(self._settings)
        self._feedin_decision = FeedInDecisionCalculator(self._settings)
        self._battery_analysis = BatteryAnalysisCalculator(
            self._settings, self.validator
        )
        self._price_analysis = PriceAnalysisCalculator(
            self._settings, self.price_calculator
        )
        self._car_charging = CarChargingDecisionCalculator(self._settings)
        self._solar_allocation = SolarAllocationCalculator(
            self._settings, self.validator
        )

        self.strategy_manager = StrategyManager()

        self._battery_charging = BatteryChargingDecisionCalculator(
            self._settings, self.strategy_manager, self.config
        )
        self._grid_setpoint = GridSetpointCalculator(
            self._settings, self._get_car_arbitrage_power
        )
        self._charger_limit = ChargerLimitCalculator(
            self._settings, self._grid_setpoint
        )
        self._override_recalculator = OverrideRecalculator(self)
        self._phase_distributor = PhaseDistributor(self._normalize_grid_components)
        self.power_validator = PowerAllocationValidator()
        self._price_outage_logged = False

    def refresh_settings(self, config: dict[str, Any]) -> None:
        """Refresh engine settings from updated config.

        Call this after config changes to apply new thresholds immediately
        without recreating the entire decision engine.

        Args:
            config: The updated configuration dictionary.
        """
        self.config = config
        self._settings = EngineSettings.from_config(config, self.validator)
        self._inverter_derating = InverterDeratingCalculator(self._settings)
        self._feedin_decision = FeedInDecisionCalculator(self._settings)
        # Carry the held-SOC cache over so a settings refresh during a sensor
        # dropout does not reintroduce the re-weighting it exists to prevent.
        previous_soc_hold = self._battery_analysis.soc_hold_state
        self._battery_analysis = BatteryAnalysisCalculator(
            self._settings, self.validator
        )
        self._battery_analysis.restore_soc_hold_state(previous_soc_hold)
        self._price_analysis = PriceAnalysisCalculator(
            self._settings, self.price_calculator
        )
        self._car_charging = CarChargingDecisionCalculator(self._settings)
        self._solar_allocation.refresh(self._settings)
        self._battery_charging.refresh(self._settings, self.config)
        self._grid_setpoint.refresh(self._settings)
        self._charger_limit.refresh(self._settings)
        _LOGGER.debug("Decision engine settings refreshed")

    async def evaluate_charging_decision(self, data: dict[str, Any]) -> dict[str, Any]:
        """Evaluate whether to charge batteries and car from grid."""
        phase_mode = data.get(CONF_PHASE_MODE)
        if phase_mode == PHASE_MODE_THREE:
            return await self._evaluate_three_phase(data)
        return await self._evaluate_single_phase(data)

    @property
    def feedin_threshold(self) -> float:
        """Return the feed-in price below which solar export is stopped."""
        return self._settings.feedin_threshold

    def grid_charge_limit(self, monthly_peak: float | None) -> int:
        """Return the import limit (W) that also bounds the grid setpoint."""
        return min(
            self._get_safe_grid_setpoint(monthly_peak),
            self._grid_setpoint.get_max_grid_power(),
        )

    def _get_safe_grid_setpoint(self, monthly_peak: float | None) -> int:
        """Delegate to the grid setpoint calculator."""
        return self._grid_setpoint.get_safe_setpoint(monthly_peak)

    async def _evaluate_single_phase(self, data: dict[str, Any]) -> dict[str, Any]:
        """Evaluate charging decisions for a single logical phase."""
        decision_data = self._initialize_decision_data()

        # Validate critical data availability
        current_price = data.get("current_price")
        if current_price is None:
            return self._car_ready_without_price(
                self._create_no_data_decision(decision_data), data
            )
        self._price_outage_logged = False

        # Analyze all aspects
        price_analysis = self._analyze_comprehensive_pricing(data)
        decision_data["price_analysis"] = price_analysis

        battery_analysis = self._analyze_battery_status(data.get("battery_soc", []))
        decision_data["battery_analysis"] = battery_analysis

        power_analysis = self._analyze_power_flow(data)
        decision_data["power_analysis"] = power_analysis

        solar_analysis = self._analyze_solar_production(data)
        decision_data["solar_analysis"] = solar_analysis

        time_context = TimeContext.get_current_context()
        decision_data["time_context"] = time_context

        # Allocate solar power
        power_allocation = self._allocate_solar_power(power_analysis, battery_analysis)
        decision_data["power_allocation"] = power_allocation

        # Validate power allocation
        is_valid, error = self.power_validator.validate_allocation(
            power_allocation,
            power_analysis.get("solar_surplus", 0),
            self._settings.max_battery_power,
            self._settings.max_car_power,
        )
        if not is_valid:
            _LOGGER.warning("Power allocation validation failed: %s", error)

        # Resolve effective max SOC for grid charging (sunny day logic)
        grid_battery_analysis = self._apply_sunny_day_grid_limit(battery_analysis, data)
        decision_data["sunny_day_active"] = bool(
            grid_battery_analysis.get("sunny_day_grid_limit_active", False)
        )

        def context() -> CycleContext:
            # A decision reads what was decided before it.
            return CycleContext.from_data(
                {**data, **decision_data},
                self._settings,
                grid_battery_analysis,
                price_analysis,
                power_analysis,
                power_allocation,
            )

        cycle_ctx = context()
        if _LOGGER.isEnabledFor(logging.DEBUG):
            # asdict() deep-copies the whole price forecast, which took about
            # half of every update even with debug logging switched off.
            cycle_ctx_log = asdict(cycle_ctx)
            for field_name in (
                "battery_analysis",
                "phase_capacity_map",
            ):
                cycle_ctx_log.pop(field_name, None)
            _LOGGER.debug("Cycle context: %s", cycle_ctx_log)

        # Make charging decisions (use grid-specific battery analysis)
        battery_decision = self._decide_battery_grid_charging(
            price_analysis,
            grid_battery_analysis,
            power_allocation,
            power_analysis,
            time_context,
            data,
            ctx=cycle_ctx,
        )
        # Surface the effective battery price threshold so the coordinator can
        # capture it at OFF->ON transitions (used to lock the anti-flap hold).
        battery_decision.setdefault(
            "battery_effective_threshold",
            cycle_ctx.effective_battery_price_threshold,
        )
        decision_data.update(battery_decision)

        cycle_ctx = context()

        car_decision_input = {**data, **decision_data}
        car_decision = self._decide_car_grid_charging(
            price_analysis,
            grid_battery_analysis,
            power_allocation,
            car_decision_input,
            ctx=cycle_ctx,
        )
        data[CAR_CHARGING_LOCKED_THRESHOLD_KEY] = car_decision_input.get(
            CAR_CHARGING_LOCKED_THRESHOLD_KEY
        )
        decision_data.update(car_decision)

        cycle_ctx = context()

        charger_limit_decision = self._calculate_charger_limit(
            price_analysis,
            grid_battery_analysis,
            power_allocation,
            {**data, **decision_data},
            ctx=cycle_ctx,
        )
        decision_data.update(charger_limit_decision)
        self.stop_car_without_room(decision_data, cycle_ctx)

        cycle_ctx = context()

        grid_setpoint_decision = self._calculate_grid_setpoint(
            price_analysis,
            grid_battery_analysis,
            power_allocation,
            {**data, **decision_data},
            decision_data.get("charger_limit", 0),
            ctx=cycle_ctx,
        )
        decision_data.update(grid_setpoint_decision)

        # Preserve the calculated ESS target while correcting the EV cap from
        # the live P1 reading. This is opt-in for meters where negative means
        # import; the common positive-import convention remains unchanged.
        decision_data = self._charger_limit.apply_negative_import_feedback(
            decision_data, cycle_ctx
        )
        if self.stop_car_without_room(decision_data, cycle_ctx):
            decision_data.update(
                self._calculate_grid_setpoint(
                    price_analysis,
                    grid_battery_analysis,
                    power_allocation,
                    {**data, **decision_data},
                    0,
                    ctx=context(),
                )
            )

        feedin_decision = self._decide_feedin_solar(
            price_analysis, power_allocation, cycle_ctx
        )
        decision_data.update(feedin_decision)

        decision_data_for_downstream = {**data, **decision_data}

        inverter_derating_decision = self._calculate_inverter_derating_target(
            decision_data_for_downstream
        )
        decision_data.update(inverter_derating_decision)

        return decision_data

    async def _evaluate_three_phase(self, data: dict[str, Any]) -> dict[str, Any]:
        """Evaluate charging decisions when operating in three-phase mode."""
        # Run the standard single-phase evaluation on aggregated totals
        aggregated_data = dict(data)
        aggregated_data["phase_mode"] = PHASE_MODE_SINGLE
        overall_decision = await self._evaluate_single_phase(aggregated_data)
        # The lock is written to the input dict, which is a copy here.
        data[CAR_CHARGING_LOCKED_THRESHOLD_KEY] = aggregated_data.get(
            CAR_CHARGING_LOCKED_THRESHOLD_KEY
        )

        phase_results = self._distribute_phase_decisions(overall_decision, data)
        overall_decision["phase_results"] = phase_results
        overall_decision["phase_mode"] = PHASE_MODE_THREE
        return overall_decision

    def _distribute_phase_decisions(
        self,
        overall_decision: dict[str, Any],
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """Delegate to the phase distributor.

        This method takes the overall charging decision (which was computed on
        aggregated system totals) and distributes power allocations across the
        three phases based on battery assignments and capacity weighting.

        Algorithm:
        1. Battery power is distributed proportionally by capacity
           - Each phase with assigned batteries receives power based on its
             share of total battery capacity
           - If phase 1 has 10kWh and phase 2 has 5kWh, phase 1 gets 66.7%
             and phase 2 gets 33.3% of battery charging power

        2. Car power is distributed equally across phases with car sensors
           - Each phase gets 1/N of the total car power allocation
           - If car power is 11kW and 2 phases have car sensors, each gets 5.5kW

        3. Grid setpoint = battery allocation + car allocation per phase
           - Each phase gets a grid_setpoint value for grid import control
           - Phases without assignments get 0W setpoint

        Returns:
            Dict mapping phase_id -> {
                "battery_allowed": bool,
                "car_allowed": bool,
                "grid_setpoint": int (W),
                "grid_components": {"battery": int, "car": int},
                "charger_limit": int (W),
                "battery_entities": list[str],
                "capacity_share": float (0-1)
            }
        """
        return self._phase_distributor.distribute_phase_decisions(
            overall_decision, data
        )

    def _initialize_decision_data(self) -> dict[str, Any]:
        """Initialize the decision data structure."""
        evaluated_at = dt_util.utcnow()
        return {
            "battery_grid_charging": False,
            "car_grid_charging": False,
            "car_grid_import_allowed": False,
            # car_solar_only MUST be seeded here so that a stale True from a
            # prior solar-only cycle stored in coordinator state (passed back as
            # `data`) is overwritten by the current cycle's decision even when
            # the car-decision path (e.g. arbitrage) does not set the key
            # explicitly.  Without this seed the stale flag leaks into
            # decision_data_for_downstream and causes _calculate_charger_limit
            # and _calculate_grid_setpoint to use the solar-only branch instead
            # of the arbitrage branch.
            "car_solar_only": False,
            "sunny_day_active": False,
            "battery_grid_charging_reason": "No decision made",
            "car_grid_charging_reason": "No decision made",
            "charger_limit": 0,
            "grid_setpoint": 0,
            "grid_components": {"battery": 0, "car": 0},
            "inverter_derating_target": None,
            "charger_limit_reason": "No decision made",
            "grid_setpoint_reason": "No decision made",
            "inverter_derating_reason": "No decision made",
            "inverter_derating_alarm": False,
            "inverter_derating_alarm_reason": "No alarm",
            "feedin_solar": False,
            "feedin_solar_reason": "No decision made",
            "evaluated_at": evaluated_at,
            "next_evaluation": evaluated_at
            + timedelta(minutes=DEFAULT_SYSTEM_LIMITS.evaluation_interval),
            "price_analysis": {},
            "power_analysis": {},
            "battery_analysis": {},
            "solar_analysis": {},
            "phase_results": {},
            "phase_mode": PHASE_MODE_SINGLE,
        }

    def _create_no_data_decision(self, decision_data: dict[str, Any]) -> dict[str, Any]:
        """Create decision when no price data is available."""
        reason = (
            "No current price data available - all grid charging disabled for safety"
        )
        decision_data["battery_grid_charging_reason"] = reason
        decision_data["car_grid_charging_reason"] = reason
        decision_data["charger_limit_reason"] = "No price data - limiting to solar only"
        decision_data["grid_setpoint_reason"] = "No price data - grid setpoint set to 0"
        decision_data["feedin_solar_reason"] = (
            "No price data - feed-in decision disabled"
        )
        decision_data["inverter_derating_reason"] = (
            "No price data - inverter derating target unavailable"
        )
        decision_data["inverter_derating_alarm_reason"] = (
            "No price data - derating alarm unavailable"
        )
        # Refreshes run every 10-30 s; report the outage once, not every time.
        _LOGGER.log(
            logging.DEBUG if self._price_outage_logged else logging.WARNING,
            "Critical price data unavailable - disabling all grid charging",
        )
        self._price_outage_logged = True
        return decision_data

    def _car_ready_without_price(
        self, decision_data: dict[str, Any], data: dict[str, Any]
    ) -> dict[str, Any]:
        """Let a car that must be ready in time charge also without any price.

        The owner asked for a ready car. The import limit, and at the reserve the
        house, count as always. Nothing else is bought without a price.
        """
        plan = data.get("car_ready_plan") or {}
        if not (plan.get("control") and plan.get("charge")):
            self._charger_limit.refuse()
            return decision_data
        decision_data.update(
            car_grid_charging=True,
            car_grid_import_allowed=True,
            car_solar_only=False,
            car_grid_charging_reason=f"Car ready by: {plan.get('reason')}",
            battery_reserve_hold=bool(
                (data.get("smart_charge_plan") or {}).get("hold")
            ),
        )
        battery = self._analyze_battery_status(data.get("battery_soc", []))
        decision_data["battery_analysis"] = battery
        power = self._analyze_power_flow(data)

        def context() -> CycleContext:
            return CycleContext.from_data(
                {**data, **decision_data}, self._settings, battery, {}, power, {}
            )

        decision_data.update(self._charger_limit.calculate(battery, context()))
        self.stop_car_without_room(decision_data, context())
        decision_data.update(
            self._grid_setpoint.calculate(
                {}, battery, {}, decision_data["charger_limit"], context()
            )
        )
        return decision_data

    def stop_car_without_room(
        self, decision: dict[str, Any], ctx: CycleContext
    ) -> bool:
        """Forbid the car when the lost main battery leaves it no grid power.

        A charger may read "allowed, 0 W" as "keep the present power".
        """
        if not (
            ctx.main_battery_missing
            and ctx.car_grid_charging
            and ctx.car_grid_import_allowed
        ):
            return False
        self._charger_limit.stop_below_minimum(decision, ctx)
        if decision["charger_limit"]:
            return False
        decision.update(
            car_grid_charging=False,
            car_grid_import_allowed=False,
            car_no_room=True,
            car_grid_charging_reason=f"{decision['car_grid_charging_reason']} | "
            "no room for the car on the grid connection",
        )
        return True

    def _analyze_comprehensive_pricing(self, data: dict[str, Any]) -> dict[str, Any]:
        """Delegate to the price analysis calculator collaborator."""
        return self._price_analysis.analyze(data)

    def _analyze_power_flow(self, data: dict[str, Any]) -> dict[str, Any]:
        """Analyze current power flow and consumption."""
        solar_production = data.get("solar_production", 0) or 0
        house_consumption = data.get("house_consumption", 0) or 0
        solar_surplus = data.get("solar_surplus", 0) or 0
        car_charging_power = data.get("car_charging_power", 0) or 0

        # Validate power values
        solar_production = self.validator.validate_power_value(
            solar_production, name="solar_production", max_value=MAX_POWER_VALIDATION_W
        )
        house_consumption = self.validator.validate_power_value(
            house_consumption,
            name="house_consumption",
            max_value=MAX_POWER_VALIDATION_W,
        )
        car_charging_power = self.validator.validate_power_value(
            car_charging_power,
            name="car_charging",
            max_value=MAX_CAR_POWER_VALIDATION_W,
        )

        significant_solar_threshold = self._settings.significant_solar_threshold

        house_consumption_without_car = max(0, house_consumption - car_charging_power)
        solar_coverage_ratio = (
            (solar_production / house_consumption) if house_consumption > 0 else 0
        )

        return {
            "solar_production": solar_production,
            "house_consumption": house_consumption,
            "house_consumption_without_car": house_consumption_without_car,
            "solar_surplus": solar_surplus,
            "car_charging_power": car_charging_power,
            "has_solar_production": solar_production > 0,
            "has_solar_surplus": solar_surplus > 0,
            "significant_solar_surplus": solar_surplus > significant_solar_threshold,
            "car_currently_charging": car_charging_power > 0,
            "available_surplus_for_batteries": max(
                0, solar_surplus - car_charging_power
            ),
            "significant_solar_threshold": significant_solar_threshold,
            "solar_coverage_ratio": solar_coverage_ratio,
            "has_excess_solar_available": solar_surplus > 0,
        }

    def _analyze_solar_production(self, data: dict[str, Any]) -> dict[str, Any]:
        """Analyze solar production status."""
        solar_production = data.get("solar_production", 0) or 0
        house_consumption = data.get("house_consumption", 0) or 0
        solar_surplus = data.get("solar_surplus", 0) or 0

        is_producing = solar_production > 0
        has_available_surplus = solar_surplus > 0
        production_efficiency = (
            min(1.0, solar_production / DEFAULT_POWER_ESTIMATES.max_solar_production)
            if solar_production > 0
            else 0
        )

        return {
            "current_production": solar_production,
            "house_consumption": house_consumption,
            "available_surplus": solar_surplus,
            "is_producing": is_producing,
            "has_available_surplus": has_available_surplus,
            "production_efficiency": production_efficiency,
        }

    def _allocate_solar_power(
        self,
        power_analysis: dict[str, Any],
        battery_analysis: dict[str, Any],
    ) -> dict[str, Any]:
        """Delegate to the solar allocation calculator."""
        return self._solar_allocation.allocate(power_analysis, battery_analysis)

    def _analyze_battery_status(
        self, battery_soc_data: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Delegate to the battery analysis calculator collaborator."""
        configured = self.config.get(CONF_BATTERY_SOC_ENTITIES) or []
        if not battery_soc_data and configured:
            # Unusable readings are dropped before publication, so an empty
            # list means "all unavailable", not "none configured".
            return self._create_unavailable_battery_result(len(configured))
        return self._battery_analysis.analyze(battery_soc_data)

    def resolve_held_battery_soc(
        self, battery_soc_data: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Replace unavailable SOC readings with recently-held values.

        Called by the coordinator before publishing battery data so diagnostics
        and downstream consumers see the same SOC the decision engine uses.
        Batteries with no usable reading are dropped, preserving the previous
        contract that published entries always carry a numeric ``soc``.
        """
        return self._battery_analysis.resolve_for_publication(battery_soc_data)

    def _create_unavailable_battery_result(self, count: int) -> dict[str, Any]:
        """Delegate to the battery analysis calculator collaborator."""
        return self._battery_analysis._create_unavailable_battery_result(count)

    def _apply_sunny_day_grid_limit(
        self,
        battery_analysis: dict[str, Any],
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """Apply sunny day max SOC limit for grid charging decisions.

        When the solar forecast for the upcoming period exceeds the configured
        sunny forecast threshold (kWh), reduce the grid charging max SOC to the
        sunny-day threshold so that grid charging stops earlier and leaves room
        for free solar charging.

        Returns a (possibly modified) copy of battery_analysis.
        """
        solar_forecast = optional_float(data.get("solar_forecast_production"))
        sunny_threshold = self._settings.max_soc_threshold_sunny
        normal_threshold = self._settings.max_soc_threshold

        # If sunny threshold >= normal, feature effectively disabled
        if sunny_threshold >= normal_threshold:
            return battery_analysis

        sunny_production_threshold = self._settings.sunny_forecast_threshold_kwh

        # Without a forecast it is an ordinary day, with the ordinary margin.
        if solar_forecast is not None and solar_forecast >= sunny_production_threshold:
            _LOGGER.debug(
                "Sunny day detected: forecast %.1f kWh >= %.1f kWh threshold - "
                "grid max SOC reduced from %.0f%% to %.0f%%",
                solar_forecast,
                sunny_production_threshold,
                normal_threshold,
                sunny_threshold,
            )
            # Create modified copy for grid charging decisions only
            grid_analysis = dict(battery_analysis)
            grid_analysis["max_soc_threshold"] = sunny_threshold
            grid_analysis["sunny_day_grid_limit_active"] = True
            grid_analysis["sunny_day_grid_soc_hysteresis_percent"] = (
                _SUNNY_DAY_GRID_SOC_HYSTERESIS_PERCENT
            )
            average_soc = grid_analysis.get("average_soc")
            if average_soc is not None:
                stop_threshold = sunny_threshold
                if data.get(_PREVIOUS_BATTERY_GRID_CHARGING_KEY):
                    stop_threshold = min(
                        sunny_threshold + _SUNNY_DAY_GRID_SOC_HYSTERESIS_PERCENT,
                        100.0,
                    )
                grid_analysis["max_soc_threshold"] = stop_threshold
                grid_analysis["grid_charge_stop_soc_threshold"] = stop_threshold
                grid_analysis["batteries_full"] = average_soc >= (stop_threshold - 1e-9)
                grid_analysis["remaining_capacity_percent"] = (
                    stop_threshold - average_soc
                )
            return grid_analysis

        _LOGGER.debug(
            "Not a sunny day: forecast %s kWh, threshold %.1f kWh",
            solar_forecast,
            sunny_production_threshold,
        )
        # Apply general SOC hysteresis to prevent boundary oscillation.
        # Once charging reaches the max threshold, raise the stop point by 2%
        # so small SOC fluctuations don't toggle charging on/off.
        grid_analysis = dict(battery_analysis)
        average_soc = grid_analysis.get("average_soc")
        if average_soc is not None:
            stop_threshold = normal_threshold
            if data.get(_PREVIOUS_BATTERY_GRID_CHARGING_KEY):
                stop_threshold = min(
                    normal_threshold + _SUNNY_DAY_GRID_SOC_HYSTERESIS_PERCENT,
                    100.0,
                )
            grid_analysis["max_soc_threshold"] = stop_threshold
            grid_analysis["grid_charge_stop_soc_threshold"] = stop_threshold
            grid_analysis["batteries_full"] = average_soc >= (stop_threshold - 1e-9)
            grid_analysis["remaining_capacity_percent"] = stop_threshold - average_soc
        return grid_analysis

    def _decide_battery_grid_charging(
        self,
        price_analysis: dict[str, Any],
        battery_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        power_analysis: dict[str, Any],
        time_context: dict[str, Any],
        data: dict[str, Any],
        ctx: CycleContext | None = None,
    ) -> dict[str, Any]:
        """Delegate to the battery charging decision calculator."""
        ctx = ctx or CycleContext.from_data(
            data,
            self._settings,
            battery_analysis,
            price_analysis,
            power_analysis,
            power_allocation,
        )
        return self._battery_charging.decide(
            price_analysis,
            battery_analysis,
            power_allocation,
            power_analysis,
            time_context,
            ctx,
        )

    def _decide_car_grid_charging(
        self,
        price_analysis: dict[str, Any],
        battery_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        data: dict[str, Any],
        ctx: CycleContext | None = None,
    ) -> dict[str, Any]:
        """Delegate to the car charging decision calculator."""
        ctx = ctx or CycleContext.from_data(
            data,
            self._settings,
            battery_analysis,
            price_analysis,
            {},
            power_allocation,
        )
        return self._car_charging.decide(
            price_analysis, battery_analysis, power_allocation, data, ctx
        )

    def _decide_feedin_solar(
        self,
        price_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        ctx: CycleContext | None = None,
    ) -> dict[str, Any]:
        """Delegate to the feed-in decision calculator collaborator."""
        ctx = ctx or CycleContext.from_data(
            {},
            self._settings,
            {},
            price_analysis,
            {},
            power_allocation,
        )
        return self._feedin_decision.decide(ctx)

    def _calculate_inverter_derating_target(
        self,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """Delegate to the inverter-derating calculator collaborator."""
        return self._inverter_derating.calculate(data)

    def _get_car_arbitrage_power(self, ctx: CycleContext) -> int:
        """Delegate to the charger limit calculator."""
        return self._charger_limit.get_car_arbitrage_power(ctx)

    def _calculate_charger_limit(
        self,
        price_analysis: dict[str, Any],
        battery_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        data: dict[str, Any],
        ctx: CycleContext | None = None,
    ) -> dict[str, Any]:
        """Delegate to the charger limit calculator."""
        ctx = ctx or CycleContext.from_data(
            data,
            self._settings,
            battery_analysis,
            price_analysis,
            {},
            power_allocation,
        )
        return self._charger_limit.calculate(battery_analysis, ctx)

    def _calculate_grid_setpoint(
        self,
        price_analysis: dict[str, Any],
        battery_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        data: dict[str, Any],
        charger_limit: int,
        ctx: CycleContext | None = None,
    ) -> dict[str, Any]:
        """Delegate to the grid setpoint calculator."""
        ctx = ctx or CycleContext.from_data(
            data,
            self._settings,
            battery_analysis,
            price_analysis,
            {},
            power_allocation,
        )
        return self._grid_setpoint.calculate(
            price_analysis, battery_analysis, power_allocation, charger_limit, ctx
        )

    def _normalize_grid_components(
        self,
        decision: dict[str, Any],
        ctx: CycleContext | None = None,
    ) -> dict[str, int]:
        """Delegate to the override recalculator."""
        return self._override_recalculator.normalize_grid_components(decision, ctx)

    def recalculate_after_override(
        self,
        baseline_data: dict[str, Any],
        decision: dict[str, Any],
        override_targets: set[str],
    ) -> dict[str, Any]:
        """Delegate to the override recalculator."""
        return self._override_recalculator.recalculate_after_override(
            baseline_data, decision, override_targets
        )
