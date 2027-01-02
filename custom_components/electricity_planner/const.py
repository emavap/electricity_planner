"""Constants for the Electricity Planner integration."""

DOMAIN = "electricity_planner"

CONF_PHASE_MODE = "phase_mode"
PHASE_MODE_SINGLE = "single_phase"
PHASE_MODE_THREE = "three_phase"
CONF_PHASES = "phases"
PHASE_IDS = ("phase_1", "phase_2", "phase_3")
DEFAULT_PHASE_NAMES = {
    "phase_1": "Phase 1",
    "phase_2": "Phase 2",
    "phase_3": "Phase 3",
}
CONF_PHASE_NAME = "name"
CONF_PHASE_SOLAR_ENTITY = "solar_entity"
CONF_PHASE_CONSUMPTION_ENTITY = "consumption_entity"
CONF_PHASE_CAR_ENTITY = "car_entity"
CONF_PHASE_GRID_POWER_ENTITY = "grid_power_entity"
CONF_PHASE_BATTERY_POWER_ENTITY = "battery_power_entity"  # Actual battery power on this phase (W, negative = charging)

CONF_NORDPOOL_CONFIG_ENTRY = "nordpool_config_entry"
CONF_CURRENT_PRICE_ENTITY = "current_price_entity"
CONF_HIGHEST_PRICE_ENTITY = "highest_price_entity"
CONF_LOWEST_PRICE_ENTITY = "lowest_price_entity"
CONF_NEXT_PRICE_ENTITY = "next_price_entity"
CONF_BATTERY_SOC_ENTITIES = "battery_soc_entities"
CONF_BATTERY_CAPACITIES = "battery_capacities"
CONF_BATTERY_PHASE_ASSIGNMENTS = "battery_phase_assignments"
CONF_SOLAR_PRODUCTION_ENTITY = "solar_production_entity"
CONF_HOUSE_CONSUMPTION_ENTITY = "house_consumption_entity"
CONF_CAR_CHARGING_POWER_ENTITY = "car_charging_power_entity"
CONF_CAR_GUARD_ENTITY = "car_guard_entity"
# Only a compatibility alias: up to 6.11 the planner read this helper without a setting.
# It counts only for an installation that has never stored the setting. A new planner
# stores it empty, so this is never a default.
LEGACY_CAR_GUARD_ENTITY = "input_number.car_guard_limit_w"
CONF_MONTHLY_GRID_PEAK_ENTITY = "monthly_grid_peak_entity"
CONF_TRANSPORT_COST_ENTITY = "transport_cost_entity"  # Legacy — kept for migration
CONF_GRID_POWER_ENTITY = "grid_power_entity"

# Built-in transport cost components (replaces external transport_cost_entity)
CONF_P1_TARIFF_ENTITY = "p1_tariff_entity"
CONF_TRANSPORT_COST_DAY = "transport_cost_day"
CONF_TRANSPORT_COST_NIGHT = "transport_cost_night"
CONF_ENERGY_TAX_ACCIJNS = "energy_tax_accijns"
CONF_ENERGY_TAX_BIJDRAGE = "energy_tax_bijdrage"
CONF_ENERGY_COST_GSC = "energy_cost_gsc"
CONF_ENERGY_COST_WKK = "energy_cost_wkk"

CONF_MIN_SOC_THRESHOLD = "min_soc_threshold"
CONF_MAX_SOC_THRESHOLD = "max_soc_threshold"
CONF_ARBITRAGE_MODE_RESERVE_SOC = "arbitrage_mode_reserve_soc"
CONF_ARBITRAGE_MODE_RESERVE_SOC_SUNNY = "arbitrage_mode_reserve_soc_sunny"
CONF_ARBITRAGE_MODE_DEADLINE_HOUR = "arbitrage_mode_deadline_hour"
CONF_ARBITRAGE_MODE_MAX_EXPORT_POWER = "arbitrage_mode_max_export_power"
CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY = "arbitrage_round_trip_efficiency"
CONF_ARBITRAGE_DEGRADATION_COST = "arbitrage_degradation_cost"
CONF_ARBITRAGE_MINIMUM_PROFIT = "arbitrage_minimum_profit"
CONF_NEGATIVE_BUY_THRESHOLD = "negative_buy_threshold"
CONF_PRICE_THRESHOLD = "price_threshold"
CONF_EMERGENCY_SOC_THRESHOLD = "emergency_soc_threshold"
CONF_SIGNIFICANT_SOLAR_THRESHOLD = "significant_solar_threshold"
CONF_FEEDIN_PRICE_THRESHOLD = "feedin_price_threshold"
CONF_SOLAR_FORECAST_ENTITY_TOMORROW = "solar_forecast_entity"
CONF_SOLAR_FORECAST_TODAY_ENTITY = "solar_forecast_today_entity"
CONF_SOLAR_FORECAST_START_HOUR = "solar_forecast_start_hour"
CONF_SUNNY_FORECAST_THRESHOLD_KWH = "sunny_forecast_threshold_kwh"
CONF_MAX_SOC_THRESHOLD_SUNNY = "max_soc_threshold_sunny"
CONF_MAX_SOC_THRESHOLD_SOLAR = "max_soc_threshold_solar"

# Smart grid charging (cost-optimal plan instead of a price threshold)
CONF_SMART_CHARGE_ENABLED = "smart_charge_enabled"
# The grid may feed the house while power is cheap and the battery waits.
CONF_SMART_CHARGE_REST = "smart_charge_rest"
CONF_SMART_CHARGE_MAX_SOC = "smart_charge_max_soc"
CONF_SMART_CHARGE_RESERVE_SOC = "smart_charge_reserve_soc"
CONF_SMART_CHARGE_EFFICIENCY = "smart_charge_efficiency"
CONF_SMART_CHARGE_WEAR_COST = "smart_charge_wear_cost"
CONF_SMART_CHARGE_FUTURE_VALUE = "smart_charge_future_value"
CONF_SMART_CHARGE_SOLAR_CONFIDENCE = "smart_charge_solar_confidence"
CONF_SMART_CHARGE_MIN_RUN_MINUTES = "smart_charge_min_run_minutes"
CONF_SMART_CHARGE_HISTORY_DAYS = "smart_charge_history_days"
SMART_CHARGE_DEFAULTS: dict[str, float] = {
    CONF_SMART_CHARGE_MAX_SOC: 100,
    CONF_SMART_CHARGE_RESERVE_SOC: 20,
    CONF_SMART_CHARGE_EFFICIENCY: 82,
    CONF_SMART_CHARGE_WEAR_COST: 0.02,
    CONF_SMART_CHARGE_FUTURE_VALUE: 90,
    CONF_SMART_CHARGE_SOLAR_CONFIDENCE: 100,
    CONF_SMART_CHARGE_MIN_RUN_MINUTES: 30,
    CONF_SMART_CHARGE_HISTORY_DAYS: 14,
}
# key: (minimum, maximum, step, unit)
SMART_CHARGE_LIMITS: dict[str, tuple[float, float, float, str]] = {
    CONF_SMART_CHARGE_MAX_SOC: (20, 100, 5, "%"),
    CONF_SMART_CHARGE_RESERVE_SOC: (0, 60, 5, "%"),
    CONF_SMART_CHARGE_EFFICIENCY: (50, 100, 1, "%"),
    CONF_SMART_CHARGE_WEAR_COST: (0, 0.2, 0.005, "€/kWh"),
    CONF_SMART_CHARGE_FUTURE_VALUE: (0, 120, 5, "%"),
    CONF_SMART_CHARGE_SOLAR_CONFIDENCE: (0, 150, 5, "%"),
    CONF_SMART_CHARGE_MIN_RUN_MINUTES: (15, 120, 15, "min"),
    CONF_SMART_CHARGE_HISTORY_DAYS: (3, 30, 1, "d"),
}

# Car ready by a time (one charging session)
CONF_CAR_READY_CONNECTED_ENTITY = "car_ready_connected_entity"
CONF_CAR_READY_ENERGY_ENTITY = "car_ready_energy_entity"
# Optional second reading of the main battery's level, to notice a wrong one.
CONF_BATTERY_LEVEL_CHECK_ENTITY = "battery_level_check_entity"
CONF_CAR_READY_SOC_ENTITY = "car_ready_soc_entity"
CONF_CAR_READY_LIMIT_ENTITY = "car_ready_limit_entity"
CONF_CAR_READY_REPORT_ENTITY = "car_ready_report_entity"
CONF_CAR_READY_CHARGER_ENTITY = "car_ready_charger_entity"
CONF_CAR_READY_LOCATION_ENTITY = "car_ready_location_entity"
CONF_CAR_READY_SCHEDULE_ENTITY = "car_ready_schedule_entity"
CONF_CAR_READY_SCHEDULE_START_ENTITY = "car_ready_schedule_start_entity"
CONF_CAR_READY_SCHEDULE_END_ENTITY = "car_ready_schedule_end_entity"
CONF_CAR_READY_KWH_PER_PERCENT = "car_ready_kwh_per_percent"
# config key: domains of the entity selector
CAR_READY_ENTITIES: dict[str, list[str]] = {
    CONF_CAR_READY_CONNECTED_ENTITY: ["binary_sensor"],
    CONF_CAR_READY_ENERGY_ENTITY: ["sensor"],
    CONF_CAR_READY_SOC_ENTITY: ["sensor"],
    CONF_CAR_READY_LIMIT_ENTITY: ["sensor", "number"],
    CONF_CAR_READY_REPORT_ENTITY: ["sensor"],
    CONF_CAR_READY_CHARGER_ENTITY: ["input_boolean", "switch", "binary_sensor"],
    CONF_CAR_READY_LOCATION_ENTITY: ["device_tracker"],
    CONF_CAR_READY_SCHEDULE_ENTITY: ["switch", "binary_sensor"],
    CONF_CAR_READY_SCHEDULE_START_ENTITY: ["sensor", "time"],
    CONF_CAR_READY_SCHEDULE_END_ENTITY: ["sensor", "time"],
}
# Energy at the charger meter for 1 % of the car battery, losses included.
DEFAULT_CAR_READY_KWH_PER_PERCENT = 0.80
DEFAULT_CAR_READY_TIME = "07:00"

# Safety Limits Configuration Keys
CONF_MAX_BATTERY_POWER = "max_battery_power"
CONF_MAX_CAR_POWER = "max_car_power"
CONF_MAX_GRID_POWER = "max_grid_power"
CONF_MIN_CAR_CHARGING_THRESHOLD = "min_car_charging_threshold"
CONF_PREDICTIVE_CHARGING_MIN_SOC = "predictive_charging_min_soc"
CONF_BASE_GRID_SETPOINT = "base_grid_setpoint"
CONF_MAX_INVERTER_POWER = "max_inverter_power"
CONF_INVERTER_EXPORT_LIMIT = "inverter_export_limit"
CONF_INVERTER_EXPORT_DEADBAND = "inverter_export_deadband"
CONF_INVERTER_DERATING_UNUSED_RELEASE_MINUTES = (
    "inverter_derating_unused_release_minutes"
)
CONF_INVERTER_DERATING_SOC_BYPASS_THRESHOLD = "inverter_derating_soc_bypass_threshold"
CONF_USE_DYNAMIC_THRESHOLD = "use_dynamic_threshold"
CONF_DYNAMIC_THRESHOLD_CONFIDENCE = "dynamic_threshold_confidence"
CONF_USE_AVERAGE_THRESHOLD = "use_average_threshold"
CONF_MIN_CAR_CHARGING_DURATION = "min_car_charging_duration"
CONF_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER = "car_permissive_threshold_multiplier"
CONF_CAR_USE_BATTERY_ARBITRAGE = "car_use_battery_arbitrage"
CONF_PRICE_ADJUSTMENT_MULTIPLIER = "price_adjustment_multiplier"
CONF_PRICE_ADJUSTMENT_OFFSET = "price_adjustment_offset"
CONF_FEEDIN_ADJUSTMENT_MULTIPLIER = "feedin_adjustment_multiplier"
CONF_FEEDIN_ADJUSTMENT_OFFSET = "feedin_adjustment_offset"
CONF_BUY_VAT_MULTIPLIER = "buy_vat_multiplier"
CONF_SOC_PRICE_MULTIPLIER_MAX = "soc_price_multiplier_max"
CONF_SOC_BUFFER_TARGET = "soc_buffer_target"
CONF_GRID_IMPORT_NEGATIVE_FEEDBACK = "grid_import_negative_feedback"

# Default Threshold Values
DEFAULT_MIN_SOC = 20
DEFAULT_MAX_SOC = 70
DEFAULT_ARBITRAGE_MODE_RESERVE_SOC = 40
DEFAULT_ARBITRAGE_MODE_RESERVE_SOC_SUNNY = 30
DEFAULT_ARBITRAGE_MODE_DEADLINE_HOUR = 12
DEFAULT_ARBITRAGE_MODE_MAX_EXPORT_POWER = (
    0  # 0 = automatic cap based on battery/grid limits
)
DEFAULT_ARBITRAGE_ROUND_TRIP_EFFICIENCY = 0.90
DEFAULT_ARBITRAGE_DEGRADATION_COST = 0.00
DEFAULT_ARBITRAGE_MINIMUM_PROFIT = 0.02
DEFAULT_NEGATIVE_BUY_THRESHOLD = (
    -0.05
)  # €/kWh - only buy when net price ≤ this (truly paid-to-consume)
DEFAULT_PRICE_THRESHOLD = 0.15
DEFAULT_EMERGENCY_SOC = 15
DEFAULT_BUY_VAT_MULTIPLIER = 1.06  # 6% Belgian VAT on electricity buy price
DEFAULT_SIGNIFICANT_SOLAR_THRESHOLD = 1000  # 1kW
DEFAULT_FEEDIN_PRICE_THRESHOLD = 0.05  # €0.05/kWh - export only above this price
DEFAULT_MAX_SOC_SUNNY = 35  # Lower grid charge target when sunny day expected
DEFAULT_MAX_SOC_SOLAR = (
    50  # Cap solar allocation to batteries above this SOC (diverts rest to EV/export)
)
DEFAULT_SOLAR_FORECAST_START_HOUR = 20  # Start reading tomorrow's forecast at 8 PM
DEFAULT_SUNNY_FORECAST_THRESHOLD_KWH = (
    5.0  # kWh forecast that enables sunny-day SOC limit
)

# Default Safety Limits (W)
DEFAULT_MAX_BATTERY_POWER = 3000  # 3kW typical home battery inverter limit
DEFAULT_MAX_CAR_POWER = 11000  # 11kW typical home car charger limit
DEFAULT_MAX_GRID_POWER = 15000  # 15kW typical home grid connection limit
DEFAULT_MIN_CAR_CHARGING_THRESHOLD = 100  # Minimum power to consider car "charging"
DEFAULT_PREDICTIVE_CHARGING_MIN_SOC = 30  # Minimum SOC for predictive charging logic
DEFAULT_USE_DYNAMIC_THRESHOLD = (
    False  # Use intelligent dynamic threshold logic (opt-in)
)
DEFAULT_DYNAMIC_THRESHOLD_CONFIDENCE = (
    75  # Default confidence threshold (75% - more aggressive)
)
DEFAULT_USE_AVERAGE_THRESHOLD = (
    False  # Use average of future prices as threshold (opt-in)
)
DEFAULT_MIN_CAR_CHARGING_DURATION = (
    2  # Minimum hours of low prices to start car charging
)
DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER = (
    1.2  # 20% higher threshold when permissive mode active
)
DEFAULT_CAR_USE_BATTERY_ARBITRAGE = (
    True  # Let EV consume scheduled arbitrage export locally
)
DEFAULT_GRID_IMPORT_NEGATIVE_FEEDBACK = False
DEFAULT_PRICE_ADJUSTMENT_MULTIPLIER = (
    1.04  # Energie.be dynamic buy formula coefficient (Apr 2026)
)
DEFAULT_PRICE_ADJUSTMENT_OFFSET = 0.005  # €/kWh, excl. VAT market basis
DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER = (
    1.0  # Energie.be dynamic feed-in formula coefficient (Apr 2026)
)
DEFAULT_FEEDIN_ADJUSTMENT_OFFSET = -0.0098  # €/kWh, excl. VAT market basis
DEFAULT_SOC_PRICE_MULTIPLIER_MAX = (
    1.3  # Accept prices up to 130% of threshold when battery is critically low
)
DEFAULT_SOC_BUFFER_TARGET = (
    50  # Target SOC % above which no price relaxation is applied
)

# Built-in transport cost defaults (€/kWh, excl. VAT — Energie.be / Fluvius Apr 2026)
DEFAULT_TRANSPORT_COST_DAY = 0.0599  # Fluvius West "excl. nacht" digital meter
DEFAULT_TRANSPORT_COST_NIGHT = 0.0498  # Fluvius West night/weekend digital meter
DEFAULT_ENERGY_TAX_ACCIJNS = 0.050329  # Bijzondere accijns op Energie
DEFAULT_ENERGY_TAX_BIJDRAGE = 0.002042  # Bijdrage op de Energie
DEFAULT_ENERGY_COST_GSC = 0.0117  # Groene stroom certificaten
DEFAULT_ENERGY_COST_WKK = 0.0039  # Warmte-krachtkoppeling

# Belgian day/night tariff schedule (Fluvius standard)
TARIFF_DAY_START_HOUR = 7  # Day tariff starts at 07:00 local
TARIFF_DAY_END_HOUR = 22  # Day tariff ends at 22:00 local
# Night tariff: Mon-Fri 22:00-07:00 + all day Saturday and Sunday
# P1 meter tariff codes: "1" = day/peak, "2" = night/off-peak

# Algorithm Constants
DEFAULT_BASE_GRID_SETPOINT = 2500  # Conservative base grid limit (W)
DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN = 0.9  # Use 90% of monthly peak
DEFAULT_MAX_INVERTER_POWER = (
    4400  # 4.4kW common residential single-phase inverter limit
)
DEFAULT_INVERTER_EXPORT_LIMIT = 80  # Target about 80W export when feed-in is disabled
DEFAULT_INVERTER_EXPORT_DEADBAND = (
    40  # Hold derating steady within +/-40W of export target
)
DEFAULT_INVERTER_DERATING_UNUSED_RELEASE_MINUTES = (
    5  # Wait this many minutes before raising the cap by one step
)
DEFAULT_INVERTER_DERATING_SOC_BYPASS_THRESHOLD = (
    95  # Below this SOC, keep PV unrestricted
)

# Cache and Performance Constants
NORDPOOL_CACHE_MAX_SIZE = 10  # Maximum number of cached Nord Pool price entries
NORDPOOL_CACHE_TTL_MINUTES = 5  # Cache time-to-live in minutes

# Time-based Constants (extracted from magic numbers)
PRICE_INTERVAL_LOOKBACK_HOURS = 1  # How far back to look for price intervals
PEAK_MONITORING_DURATION_MINUTES = 5  # Duration to monitor before triggering peak limit
PEAK_LIMIT_DURATION_MINUTES = 15  # Duration of peak limit once triggered
MONTH_PEAK_TRANSITION_LEAD_MINUTES = (
    30  # Start using next month's peak baseline before month end
)
PRICE_INTERVAL_MINUTES = 15  # Default price interval duration
PRICE_INTERVAL_GAP_TOLERANCE_SECONDS = (
    30  # Tolerance for gaps between intervals (increased from 5s)
)

# Validation Constants
PRICE_VALUE_MIN_EUR_MWH = (
    -1000
)  # Minimum reasonable price in €/MWh (negative prices are valid)
PRICE_VALUE_MAX_EUR_MWH = 10000  # Maximum reasonable price in €/MWh
PERMISSIVE_MULTIPLIER_MIN = 1.0  # Minimum permissive mode multiplier
PERMISSIVE_MULTIPLIER_MAX = 2.0  # Maximum permissive mode multiplier (200% of base)
BATTERY_SOC_DECIMAL_THRESHOLD = (
    1.0  # If SOC <= this, assume it's decimal (0-1) not percentage
)
PRICE_TIMELINE_MAX_AGE_HOURS = 1  # Maximum age of cached price timeline in hours

# Forward-looking battery charge deferral (bounded, conservative).
# Grid charging is deferred only when a materially cheaper window is known to
# start soon and lasts long enough to be useful; otherwise nothing changes.
FORECAST_DEFERRAL_MIN_RELATIVE_DROP = 0.15  # later slot must be >=15% cheaper
FORECAST_DEFERRAL_MIN_ABSOLUTE_DROP = 0.01  # ...and at least 0.01 EUR/kWh cheaper
FORECAST_DEFERRAL_MAX_WAIT_HOURS = 6  # cheaper window must start within 6h
FORECAST_DEFERRAL_MIN_CHEAP_HOURS = 1.0  # contiguous cheaper run of >=1h
BATTERY_SOC_HOLD_SECONDS = 180  # Reuse a battery's last valid SOC for this long while
# its sensor is unavailable. Prevents a transient sensor dropout from silently
# re-weighting the fleet average onto the remaining batteries, which can cross a
# SOC threshold and flip charging decisions without any physical charge change.

# Tolerance Constants
POWER_ALLOCATION_TOLERANCE = 1.1  # 10% tolerance for power allocation validation
POWER_ALLOCATION_PRECISION = 1  # Watt precision for allocation mismatch detection
PEAK_THRESHOLD_MULTIPLIER = 1.05  # 5% over effective peak for peak detection


# Battery Capacity Fallback
BATTERY_CAPACITY_FALLBACK_WEIGHT = 1.0  # Fallback weight when capacity not configured

# Average Threshold Calculation Constants
AVERAGE_THRESHOLD_HYSTERESIS_COUNT = 3  # Require N consecutive valid calculations
AVERAGE_THRESHOLD_DEFAULT_INTERVAL_SECONDS = 900  # 15 minutes default interval

# Update Throttling Constants
MIN_UPDATE_INTERVAL_SECONDS = 10  # Minimum seconds between entity-triggered updates

# LRU Cache Sizes
PRICE_POSITION_CACHE_SIZE = 32  # Reduced from 128 - typical daily usage is <10

SERVICE_SET_MANUAL_OVERRIDE = "set_manual_override"
SERVICE_CLEAR_MANUAL_OVERRIDE = "clear_manual_override"
SERVICE_START_FORCE_CHARGE = "start_force_charge"
SERVICE_STOP_FORCE_CHARGE = "stop_force_charge"
ATTR_TARGET_SOC = "target_soc"

# Highest import (W) a forced charge or typed watts may ask for. Fits a
# main breaker of 25 A (5,750 W), minus a margin.
CONF_MAIN_BREAKER_LIMIT = "main_breaker_limit"
DEFAULT_MAIN_BREAKER_LIMIT = 5200

ATTR_ENTRY_ID = "entry_id"
ATTR_TARGET = "target"
ATTR_ACTION = "action"
ATTR_DURATION = "duration"
ATTR_REASON = "reason"
ATTR_CHARGER_LIMIT_OVERRIDE = "charger_limit"
ATTR_GRID_SETPOINT_OVERRIDE = "grid_setpoint"

MANUAL_OVERRIDE_ACTION_FORCE_CHARGE = "force_charge"
MANUAL_OVERRIDE_ACTION_FORCE_WAIT = "force_wait"
MANUAL_OVERRIDE_TARGET_BATTERY = "battery"
MANUAL_OVERRIDE_TARGET_CAR = "car"
MANUAL_OVERRIDE_TARGET_BOTH = "both"
MANUAL_OVERRIDE_TARGET_CHARGER_LIMIT = "charger_limit"
MANUAL_OVERRIDE_TARGET_GRID_SETPOINT = "grid_setpoint"
MANUAL_OVERRIDE_TARGET_ALL = "all"

# Power Validation Constants (Watts)
MAX_POWER_VALIDATION_W = (
    50000  # Maximum reasonable power for solar/consumption/grid validation
)
MAX_CAR_POWER_VALIDATION_W = 22000  # Maximum reasonable car charging power

# More grid connections on the same battery; the first one is in the settings above.
CONF_EXTRA_CONNECTIONS = "extra_connections"
# In such a connection: it is only a meter.
CONF_ONLY_METER = "only_meter"

# The battery that they share; only used with an inverter on an extra connection.
CONF_SHARED_BATTERY = "shared_battery"

# Batteries behind the meter of one connection, not on the shared one.
CONF_PRIVATE_BATTERIES = "private_batteries"

# An input that has not reported for too long counts as missing. Off: only named.
CONF_OLD_INPUTS_ARE_MISSING = "old_inputs_are_missing"

# Locked: a connection with an inverter, a battery, sun or a car cannot be set up, and one
# that is stored is kept but not used. A connection that is only a meter stays possible: it
# is watched beside the planner (meter_connection.py). Read in connections.py and the pages.
MORE_CONNECTIONS_LOCKED = False

INTEGRATION_VERSION = "7.2.0"

# The price limit at which the running car charge started, in the update data.
CAR_CHARGING_LOCKED_THRESHOLD_KEY = "car_charging_locked_threshold"
