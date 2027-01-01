"""Data coordinator for Electricity Planner."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .arbitrage_mode import ArbitrageModePlanner
from .batteries import main_battery
from .battery_level_check import BatteryLevelCheck
from .battery_session import BatterySession
from .car_peak_limit import CarPeakLimit
from .car_ready import CarReadyPlanner
from .car_session import CarSession
from .charging_window import ChargingWindowValidator
from .connection_car import ConnectionCars
from .connections import ConnectionWatcher, settings_in_use
from .const import (
    CONF_BATTERY_LEVEL_CHECK_ENTITY,
    CONF_BATTERY_PHASE_ASSIGNMENTS,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_CAR_CHARGING_POWER_ENTITY,
    CONF_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    CONF_CURRENT_PRICE_ENTITY,
    CONF_GRID_IMPORT_NEGATIVE_FEEDBACK,
    CONF_GRID_POWER_ENTITY,
    CONF_HIGHEST_PRICE_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_LOWEST_PRICE_ENTITY,
    CONF_MAX_SOC_THRESHOLD,
    CONF_MIN_SOC_THRESHOLD,
    CONF_MONTHLY_GRID_PEAK_ENTITY,
    CONF_NEXT_PRICE_ENTITY,
    CONF_NORDPOOL_CONFIG_ENTRY,
    CONF_P1_TARIFF_ENTITY,
    CONF_PHASE_BATTERY_POWER_ENTITY,
    CONF_PHASE_CAR_ENTITY,
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_PHASE_MODE,
    CONF_PHASE_SOLAR_ENTITY,
    CONF_PHASES,
    CONF_PRICE_ADJUSTMENT_MULTIPLIER,
    CONF_PRICE_ADJUSTMENT_OFFSET,
    CONF_PRICE_THRESHOLD,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
    CONF_SOLAR_PRODUCTION_ENTITY,
    CONF_TRANSPORT_COST_ENTITY,
    CONF_USE_AVERAGE_THRESHOLD,
    DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    DEFAULT_MAX_SOC,
    DEFAULT_MIN_SOC,
    DEFAULT_PRICE_THRESHOLD,
    DEFAULT_USE_AVERAGE_THRESHOLD,
    DOMAIN,
    MIN_UPDATE_INTERVAL_SECONDS,
    PHASE_MODE_SINGLE,
    PHASE_MODE_THREE,
    PRICE_INTERVAL_MINUTES,
    PRICE_TIMELINE_MAX_AGE_HOURS,
)
from .decision_engine import ChargingDecisionEngine
from .entity_status import EntityStatusReporter
from .explanation import PlanExplainer
from .force_charge import ForceCharge
from .forecast_summary import ForecastSummaryCalculator
from .grid_feedback import GridFeedback
from .helpers import (
    PriceInterval,
    is_first_planner,
    written_before,
)
from .ledger_keeper import LedgerKeeper
from .manual_overrides import ManualOverrideManager
from .month_peak import MonthPeak
from .negative_buy import NegativeBuyPlanner
from .nordpool_service import NordpoolService
from .price_timeline import PriceTimelineBuilder
from .readings import Readings
from .runtime_modes import RuntimeModeManager
from .shared_plan import SharedPlan
from .site import site_from_config
from .smart_charging import SmartChargingPlanner
from .solar_forecast import SolarForecastService
from .stored_file import UNREAD, ChoiceFile, StoredFile
from .threshold_calculator import ThresholdCalculator
from .transport_cost import TransportCostResolver

_LOGGER = logging.getLogger(__name__)
_MANUAL_OVERRIDE_STORE_VERSION = 1
_CAR_PERMISSIVE_MODE_STORE_VERSION = 1
_RUNTIME_MODE_STORE_VERSION = 1
_BATTERY_CHARGING_STATE_STORE_VERSION = 1
_ENERGY_LEDGER_STORE_VERSION = 1
_CAR_READY_STORE_VERSION = 1
_INVERTER_DERATING_EXPORT_AVERAGE_WINDOW = timedelta(minutes=3)


class ElectricityPlannerCoordinator(DataUpdateCoordinator):
    """Coordinator for electricity planner data."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        self.hass = hass
        self.entry = entry
        self.config = settings_in_use(entry)

        self.phase_mode: str = self.config.get(CONF_PHASE_MODE, PHASE_MODE_SINGLE)
        self.phase_configs: dict[str, Any] = self.config.get(CONF_PHASES, {})
        self.battery_phase_assignments: dict[str, list[str]] = self.config.get(
            CONF_BATTERY_PHASE_ASSIGNMENTS, {}
        )

        self.decision_engine = ChargingDecisionEngine(hass, self.config)

        # Data availability tracking
        self._last_successful_update = dt_util.utcnow()
        self._data_unavailable_since = None
        self._notification_sent = False

        # Entity listener unsubscribe callback (set in _setup_entity_tracking)
        self._entity_unsub: callback | None = None
        self._tracked_entity_ids: set[str] = set()

        # Update throttling
        self._last_entity_update = None
        self._min_update_interval = timedelta(seconds=MIN_UPDATE_INTERVAL_SECONDS)
        self._update_lock = asyncio.Lock()  # Prevent race conditions in throttling

        # What a running charge and the limits remember between two updates; stored
        # together in one file.
        self.battery_session = BatterySession()
        self.car_session = CarSession(self)
        self.grid_feedback = GridFeedback()
        self.month_peak = MonthPeak()
        self._saved_month_peak: dict[str, Any] | None = None
        self._previous_car_charging = False
        self._session_store: StoredFile | None = None
        self.stored_files: list[StoredFile] = []
        self._choices_were_stored = False

        self._readings = Readings(self)
        self._battery_level_check = BatteryLevelCheck()
        self.car_peak_limit = CarPeakLimit(self)
        # Whose energy is in the battery, and what it cost
        self.ledger_keeper = LedgerKeeper(self)

        # Price interval tracking for threshold stability
        self._current_price_interval_start: datetime | None = None
        self._battery_threshold_snapshot: float | None = None
        self._battery_threshold_snapshot_source: str | None = None
        self._last_config_hash: int | None = (
            None  # Track config changes for threshold updates
        )

        # Keep a short, in-memory grid-power history for the PV derating
        # controller.  A rolling average avoids curtailing solar because of a
        # single P1-meter update near the export deadband.
        self._inverter_derating_grid_power_history: deque[tuple[datetime, float]] = (
            deque()
        )

        self._last_price_timeline: list[PriceInterval] | None = None
        self._last_price_timeline_generated_at: datetime | None = None
        self._last_price_timeline_data_hash: str | None = (
            None  # Hash of price data used to build timeline
        )
        self._price_timeline_max_age = timedelta(hours=PRICE_TIMELINE_MAX_AGE_HOURS)

        # The parts that do the work
        self._threshold_calculator = ThresholdCalculator(self)
        self._charging_window_validator = ChargingWindowValidator(self)
        self.price_lists = PriceTimelineBuilder(self)
        self._transport_cost_resolver = TransportCostResolver(self)
        self._nordpool_service = NordpoolService(self)
        self._arbitrage_mode_planner = ArbitrageModePlanner(self)
        self._negative_buy_planner = NegativeBuyPlanner(self)
        self._forecast_summary_calculator = ForecastSummaryCalculator(self)
        self._solar_forecast_service = SolarForecastService(self)
        self._entity_status_reporter = EntityStatusReporter(self)
        self._manual_override_manager = ManualOverrideManager(self)
        self._smart_charging_planner = SmartChargingPlanner(self)
        self._car_ready_planner = CarReadyPlanner(self)
        self._explainer = PlanExplainer(self)
        self.connection_watcher = ConnectionWatcher(self)
        self.shared_plan = SharedPlan(self)
        self.connection_cars = ConnectionCars(self)
        self._runtime_mode_manager = RuntimeModeManager(self)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=30
            ),  # Maximum 30s updates (minimum 10s via entity changes)
        )

    # -- Average threshold hysteresis state (proxied to ThresholdCalculator) --
    @property
    def _average_threshold_enabled(self) -> bool:
        return self._threshold_calculator.enabled

    @_average_threshold_enabled.setter
    def _average_threshold_enabled(self, value: bool) -> None:
        self._threshold_calculator.enabled = bool(value)

    def smart_charge_setting(self, key: str) -> float:
        """Return a smart charging setting as the planner uses it."""
        return self._smart_charging_planner.setting(key)

    async def async_initialize_persistent_state(self) -> None:
        """Initialize persisted state used by the coordinator."""
        modes, overrides = self._runtime_mode_manager, self._manual_override_manager
        ledger, car = self.ledger_keeper, self._car_ready_planner

        def stored(kind: type, name: str, version: int, key: str, **options: Any):
            key = f"{DOMAIN}.{self.entry.entry_id}.{key}"
            file = kind(self.hass, Store(self.hass, version, key, **options), name)
            self.stored_files.append(file)
            return file

        modes.car_permissive_store = stored(
            ChoiceFile,
            "the higher price for the car",
            _CAR_PERMISSIVE_MODE_STORE_VERSION,
            "car_permissive_mode",
        )
        overrides.store = stored(
            ChoiceFile,
            "your choices",
            _MANUAL_OVERRIDE_STORE_VERSION,
            "manual_overrides",
        )
        modes.store = stored(
            ChoiceFile,
            "selling and paid power",
            _RUNTIME_MODE_STORE_VERSION,
            "runtime_modes",
        )
        self._session_store = stored(
            StoredFile,
            "the running charges and the month peak",
            _BATTERY_CHARGING_STATE_STORE_VERSION,
            "battery_charging_state",
        )
        ledger._energy_ledger_store = stored(
            StoredFile,
            "the energy in the battery",
            _ENERGY_LEDGER_STORE_VERSION,
            "energy_ledger",
            atomic_writes=True,
        )
        car.store = stored(
            StoredFile, "the car plan", _CAR_READY_STORE_VERSION, "car_ready"
        )
        files = [
            (modes.load_car_permissive_mode, modes.car_permissive_store),
            (modes.load_runtime_modes, modes.store),
            (overrides.load, overrides.store),
            (self._async_load_sessions, self._session_store),
            (ledger._async_load_energy_ledger, ledger._energy_ledger_store),
            (car.async_load, car.store),
        ]
        for load, file in files:
            try:
                await load()
            except Exception as err:
                # One damaged file never stops the start or the other files.
                await file.async_keep_aside(repr(err))
        if ledger.energy_ledger_status == "invalid_storage":
            await ledger._energy_ledger_store.async_keep_aside("not consistent")
        await self._async_check_choices()

    async def _async_check_choices(self) -> None:
        """Buy nothing when a stored "never charge" or force may be lost."""
        overrides, sessions = self._manual_override_manager, self._session_store
        file = overrides.store
        lost = file.missing and (self._choices_were_stored or sessions.problem)
        if file.problem and not overrides.choices_read or lost:
            _LOGGER.error("No charging from the grid until the owner chooses again")
            overrides.block()
            if file.problem == UNREAD:
                return
            await overrides.persist()
        elif file.missing:
            # From now on a file that is missing is a lost one.
            await overrides.persist()
        if not self._choices_were_stored:
            await self._async_save_sessions()

    @property
    def car_ready(self) -> CarReadyPlanner:
        """Return the owner of the car-ready switches and plan."""
        return self._car_ready_planner

    async def _async_load_sessions(self) -> None:
        """Restore the running charges and limits after a restart."""
        if self._session_store is None:
            return

        try:
            stored = await self._session_store.async_load()
        except Exception as err:
            _LOGGER.warning(
                "Unable to load battery charging state for %s: %s",
                self.entry.entry_id,
                err,
            )
            return

        if not isinstance(stored, dict):
            return

        self._choices_were_stored = stored.get("choices_stored") is True
        damaged = []
        for part, value in (
            (self.battery_session, stored),
            (self.car_session, stored.get("car_charge")),
            (self.month_peak, stored.get("month_peak")),
            (self.grid_feedback, stored),
        ):
            try:
                part.restore(value)
            except Exception as err:
                # The other parts stay.
                damaged.append(repr(err))
        if damaged:
            raise ValueError(", ".join(damaged))

    def _sessions_snapshot(self) -> tuple[Any, ...]:
        """Return what must be written to disk when it changes."""
        return (
            self.battery_session.to_store(),
            self.car_session.stored,
            self.grid_feedback.snapshot(),
        )

    def _sessions_to_store(self) -> dict[str, Any]:
        return {
            **self.battery_session.to_store(),
            "car_charge": self.car_session.stored,
            "month_peak": self.month_peak.to_store(),
            # The file with the choices exists: if it is missing later, it was lost.
            "choices_stored": True,
            **self.grid_feedback.to_store(),
        }

    async def _async_save_sessions(self) -> None:
        """Write the running charges and limits, for after a restart."""
        if self._session_store is None:
            return
        try:
            await self._session_store.async_save(self._sessions_to_store())
        except Exception as err:
            _LOGGER.warning(
                "Unable to persist battery charging state for %s: %s",
                self.entry.entry_id,
                err,
            )

    def is_arbitrage_mode_enabled(self) -> bool:
        """Delegate to the runtime mode manager collaborator."""
        return self._runtime_mode_manager.is_arbitrage_mode_enabled()

    def get_arbitrage_mode_state(self) -> dict[str, Any] | None:
        """Delegate to the runtime mode manager collaborator."""
        return self._runtime_mode_manager.get_arbitrage_mode_state()

    def is_negative_buy_mode_enabled(self) -> bool:
        """Delegate to the runtime mode manager collaborator."""
        return self._runtime_mode_manager.is_negative_buy_mode_enabled()

    def get_negative_buy_mode_state(self) -> dict[str, Any] | None:
        """Delegate to the runtime mode manager collaborator."""
        return self._runtime_mode_manager.get_negative_buy_mode_state()

    async def async_set_negative_buy_mode(self, reason: str | None = None) -> None:
        """Delegate to the runtime mode manager collaborator."""
        await self._runtime_mode_manager.set_negative_buy_mode(reason=reason)

    async def async_clear_negative_buy_mode(self) -> None:
        """Delegate to the runtime mode manager collaborator."""
        await self._runtime_mode_manager.clear_negative_buy_mode()

    async def async_set_car_permissive_mode(self, reason: str | None = None) -> None:
        """Delegate to the runtime mode manager collaborator."""
        await self._runtime_mode_manager.set_car_permissive_mode(reason=reason)

    async def async_clear_car_permissive_mode(self, reason: str | None = None) -> None:
        """Delegate to the runtime mode manager collaborator."""
        await self._runtime_mode_manager.clear_car_permissive_mode(reason=reason)

    async def async_set_arbitrage_mode(self, reason: str | None = None) -> None:
        """Delegate to the runtime mode manager collaborator."""
        await self._runtime_mode_manager.set_arbitrage_mode(reason=reason)

    async def async_clear_arbitrage_mode(self) -> None:
        """Delegate to the runtime mode manager collaborator."""
        await self._runtime_mode_manager.clear_arbitrage_mode()

    @property
    def kept_solar_forecast(self) -> float | None:
        """Return the forecast that counts until the next start hour."""
        return self._solar_forecast_service.kept

    async def _resolve_solar_forecast(
        self, entity_id: str | None = None
    ) -> float | None:
        """Delegate to the solar forecast service collaborator."""
        return await self._solar_forecast_service.resolve(entity_id)

    def _is_data_available(self, data: dict[str, Any]) -> bool:
        """Check if critical price data is available for decisions."""
        price_available = data.get("current_price") is not None
        price_range_available = (
            data.get("highest_price") is not None
            and data.get("lowest_price") is not None
        )
        # Allow price analysis to mark availability once decision engine runs
        price_analysis_available = data.get("price_analysis", {}).get("data_available")
        return bool(
            price_available and (price_range_available or price_analysis_available)
        )

    def _setup_entity_listeners(self):
        """Update on every change of a sensor.

        Only after the stored files are read: an earlier update would decide without
        the owner's choices and write over the stored energy.
        """
        entities_to_track = self._collect_tracked_entity_ids()
        self._tracked_entity_ids = set(entities_to_track)
        if entities_to_track:
            self._entity_unsub = async_track_state_change_event(
                self.hass, entities_to_track, self._handle_entity_change
            )

    def _collect_tracked_entity_ids(self) -> list[str]:
        """Return all entities that should trigger coordinator refreshes."""
        entities_to_track: list[str] = []

        for entity_key in [
            CONF_CURRENT_PRICE_ENTITY,
            CONF_HIGHEST_PRICE_ENTITY,
            CONF_LOWEST_PRICE_ENTITY,
            CONF_NEXT_PRICE_ENTITY,
        ]:
            if self.config.get(entity_key):
                entities_to_track.append(self.config[entity_key])

        if self.config.get(CONF_BATTERY_SOC_ENTITIES):
            entities_to_track.extend(self.config[CONF_BATTERY_SOC_ENTITIES])

        for entity_key in [
            CONF_SOLAR_PRODUCTION_ENTITY,
            CONF_HOUSE_CONSUMPTION_ENTITY,
            CONF_CAR_CHARGING_POWER_ENTITY,
            CONF_MONTHLY_GRID_PEAK_ENTITY,
            CONF_GRID_POWER_ENTITY,
        ]:
            if self.config.get(entity_key):
                entities_to_track.append(self.config[entity_key])

        if self.config.get(CONF_P1_TARIFF_ENTITY):
            entities_to_track.append(self.config[CONF_P1_TARIFF_ENTITY])

        entities_to_track.extend(self._car_ready_planner.tracked_entities())

        if self.phase_mode == PHASE_MODE_THREE and self.phase_configs:
            for phase_config in self.phase_configs.values():
                for entity_key in (
                    CONF_PHASE_SOLAR_ENTITY,
                    CONF_PHASE_CONSUMPTION_ENTITY,
                    CONF_PHASE_CAR_ENTITY,
                    CONF_PHASE_BATTERY_POWER_ENTITY,
                ):
                    phase_entity = phase_config.get(entity_key)
                    if phase_entity:
                        entities_to_track.append(phase_entity)

        return [entity_id for entity_id in entities_to_track if entity_id]

    def _resolve_transport_cost(
        self,
        transport_lookup: list[dict[str, Any]] | None,
        start_time_utc: datetime,
        reference_now: datetime | None = None,
    ) -> float | None:
        """Delegate to the transport-cost resolver collaborator."""
        return self._transport_cost_resolver.resolve(
            transport_lookup, start_time_utc, reference_now
        )

    async def async_set_manual_override(
        self,
        target: str,
        value: bool | None,
        duration: timedelta | None,
        reason: str | None,
        charger_limit: int | None = None,
        grid_setpoint: int | None = None,
    ) -> None:
        """Delegate to the manual override manager collaborator."""
        await self._manual_override_manager.set_override(
            target, value, duration, reason, charger_limit, grid_setpoint
        )

    @property
    def force(self) -> ForceCharge:
        """Return the force charge collaborator."""
        return self._manual_override_manager.force

    async def async_start_force_charge(
        self,
        target: str,
        target_soc: float | None = None,
        duration: timedelta | None = None,
        reason: str | None = None,
    ) -> None:
        """Charge the battery to a percentage, or the car, from now on."""
        await self._manual_override_manager.start_force(
            target, target_soc, duration, reason
        )

    async def async_stop_force_charge(self, target: str | None = None) -> None:
        """Stop a force charge; "never charge" is not touched."""
        await self._manual_override_manager.stop_force(target)

    async def async_set_force_target(self, value: float) -> None:
        """Remember the percentage for the next force charge."""
        await self._manual_override_manager.set_force_target(value)

    def get_never_charge(self) -> dict[str, Any] | None:
        """Return the "never charge" choice, also while a force makes it wait."""
        return self._manual_override_manager.get_never_charge()

    async def async_end_never_charge(self) -> None:
        """Switch "never charge" off; a running force goes on."""
        await self._manual_override_manager.end_never_charge()

    async def async_clear_manual_override(self, target: str | None = None) -> None:
        """Delegate to the manual override manager collaborator."""
        await self._manual_override_manager.clear(target)

    def _apply_manual_overrides(
        self, decision: dict[str, Any]
    ) -> tuple[dict[str, Any], set[str]]:
        """Delegate to the manual override manager collaborator."""
        return self._manual_override_manager.apply(decision)

    def _calculate_arbitrage_mode_plan(self, data: dict[str, Any]) -> dict[str, Any]:
        """Delegate to the arbitrage mode planner collaborator."""
        return self._arbitrage_mode_planner.build_plan(data)

    def _calculate_negative_buy_plan(self, data: dict[str, Any]) -> dict[str, Any]:
        """Delegate to the negative buy planner collaborator."""
        return self._negative_buy_planner.build_plan(data)

    @callback
    def _handle_entity_change(self, event: Event) -> None:
        """Handle entity state changes with minimum update interval.

        Args:
            event: Home Assistant state change event
        """
        # Note: This is a callback, so we can't use async lock directly
        # The throttling is handled by checking _last_entity_update timestamp
        entity_id = event.data.get("entity_id")
        _LOGGER.debug("Entity changed: %s", entity_id)
        tracked_entity_ids = self._tracked_entity_ids or set(
            self._collect_tracked_entity_ids()
        )
        if entity_id in tracked_entity_ids:
            # Use async task to avoid blocking the callback
            # Note: Throttling is handled atomically in _async_handle_throttled_update
            # to prevent race conditions from multiple rapid events
            self.hass.async_create_task(self._async_handle_throttled_update(entity_id))

    async def _async_handle_throttled_update(self, entity_id: str) -> None:
        """Handle entity update with atomic throttling check."""
        should_refresh = False
        async with self._update_lock:
            now = dt_util.utcnow()

            # Apply minimum interval throttling (atomic check-and-set)
            if (
                self._last_entity_update is None
                or now - self._last_entity_update >= self._min_update_interval
            ):

                self._last_entity_update = now
                should_refresh = True
            else:
                time_remaining = (
                    self._last_entity_update + self._min_update_interval - now
                ).total_seconds()
                _LOGGER.debug(
                    "Entity update skipped for %s (throttled, %.1fs remaining)",
                    entity_id,
                    time_remaining,
                )

        if should_refresh:
            await self.async_request_refresh()
            _LOGGER.debug(
                "Entity update triggered for %s (throttled to %ds minimum)",
                entity_id,
                self._min_update_interval.total_seconds(),
            )

    def _get_current_price_interval_start(self) -> datetime:
        """Get the start time of the active price interval."""
        now = dt_util.utcnow()

        if self._last_price_timeline:
            for start, end, _price in self._last_price_timeline:
                if start <= now < end:
                    return start

        # Fall back to the legacy fixed-resolution boundary when no timeline is available.
        minutes = (now.minute // PRICE_INTERVAL_MINUTES) * PRICE_INTERVAL_MINUTES
        return now.replace(minute=minutes, second=0, microsecond=0)

    def _should_use_average_threshold(self, average_threshold: float | None) -> bool:
        """Return whether the rolling average threshold is active for decisions."""
        return bool(
            self.config.get(CONF_USE_AVERAGE_THRESHOLD, DEFAULT_USE_AVERAGE_THRESHOLD)
            and average_threshold is not None
            and self._average_threshold_enabled
        )

    def _update_battery_threshold_snapshot_if_needed(
        self, price_threshold: float | None, source: str = "configured"
    ) -> None:
        """Update battery threshold snapshot when entering a new price interval or config changes.

        The snapshot is also refreshed when the threshold *source* changes
        (configured fallback <-> rolling average).  Otherwise a fallback value
        captured while the average was briefly unavailable (e.g. the first
        cycle after a restart) stays pinned for the rest of the interval even
        though the decision-visible average threshold is already stricter.
        """
        if price_threshold is None:
            return

        current_interval = self._get_current_price_interval_start()

        # Calculate config hash to detect changes
        config_hash = hash(
            (
                self.config.get(CONF_PRICE_THRESHOLD),
                self.config.get(CONF_USE_AVERAGE_THRESHOLD),
                self.config.get(CONF_PRICE_ADJUSTMENT_MULTIPLIER),
                self.config.get(CONF_PRICE_ADJUSTMENT_OFFSET),
            )
        )

        # Update if:
        # 1. First interval
        # 2. New interval started
        # 3. Configuration changed (force update even mid-interval)
        config_changed = (
            self._last_config_hash is not None and config_hash != self._last_config_hash
        )

        source_changed = (
            self._battery_threshold_snapshot_source is not None
            and source != self._battery_threshold_snapshot_source
        )

        if (
            self._current_price_interval_start is None
            or current_interval != self._current_price_interval_start
            or config_changed
            or source_changed
        ):

            self._current_price_interval_start = current_interval
            self._battery_threshold_snapshot = price_threshold
            self._battery_threshold_snapshot_source = source
            self._last_config_hash = config_hash

            if config_changed:
                reason = "config changed"
            elif source_changed:
                reason = f"threshold source changed to {source}"
            else:
                reason = "new interval"
            _LOGGER.debug(
                "Battery threshold snapshot updated (%s) at %s: %.4f€/kWh",
                reason,
                current_interval.strftime("%H:%M"),
                price_threshold,
            )

    async def _async_update_data(self) -> dict[str, Any]:
        """Update data via library."""
        self.price_lists.start_update()
        try:
            # Clean expired cache entries periodically
            self._nordpool_service.clean_expired_cache()

            data = await self._fetch_all_data()

            # Determine the current price threshold (with dynamic/average logic)
            average_threshold = data.get("average_threshold")
            average_threshold_active = self._should_use_average_threshold(
                average_threshold
            )
            data["average_threshold_active"] = average_threshold_active
            data["average_threshold_candidate"] = average_threshold
            if not average_threshold_active:
                data["average_threshold"] = None

            if average_threshold_active:
                current_threshold = average_threshold
            else:
                current_threshold = self.config.get(
                    CONF_PRICE_THRESHOLD, DEFAULT_PRICE_THRESHOLD
                )

            # Update battery threshold snapshot if we've entered a new 15-min interval
            self._update_battery_threshold_snapshot_if_needed(
                current_threshold,
                "average" if average_threshold_active else "configured",
            )

            fallback_threshold = not average_threshold_active and bool(
                self.config.get(
                    CONF_USE_AVERAGE_THRESHOLD, DEFAULT_USE_AVERAGE_THRESHOLD
                )
            )
            self.car_session.before_decision(
                data, current_threshold, fallback_threshold
            )
            self.battery_session.before_decision(data)
            self.grid_feedback.before_decision(data)

            # Pass the stable threshold snapshot to decision engine
            if self._battery_threshold_snapshot is not None:
                data["battery_stable_threshold"] = self._battery_threshold_snapshot

            # Update peak import limit state based on current grid power
            self.car_peak_limit.update(data)

            self.ledger_keeper._reconcile_energy_ledger(data)
            data["energy_ledger"] = self.ledger_keeper.energy_ledger_diagnostics()

            arbitrage_mode_plan = self._calculate_arbitrage_mode_plan(data)
            data["arbitrage_mode_plan"] = arbitrage_mode_plan
            data["arbitrage_mode_enabled"] = arbitrage_mode_plan.get("enabled", False)
            data["arbitrage_mode_active"] = arbitrage_mode_plan.get("active", False)
            data["arbitrage_mode_reason"] = arbitrage_mode_plan.get("reason")
            data["arbitrage_mode_reserve_soc"] = arbitrage_mode_plan.get("reserve_soc")
            data["arbitrage_mode_export_power"] = arbitrage_mode_plan.get(
                "export_power", 0
            )

            negative_buy_plan = self._calculate_negative_buy_plan(data)
            data["negative_buy_plan"] = negative_buy_plan
            data["negative_buy_mode_enabled"] = negative_buy_plan.get("enabled", False)
            data["negative_buy_mode_active"] = negative_buy_plan.get("active", False)
            data["negative_buy_mode_reason"] = negative_buy_plan.get("reason")
            data["negative_buy_import_power"] = negative_buy_plan.get("import_power", 0)
            data["negative_buy_curtail_solar"] = negative_buy_plan.get(
                "solar_curtail_active", False
            )

            data["car_ready_plan"] = await self._car_ready_planner.async_build_plan(
                data
            )

            data["smart_charge_plan"] = (
                await self._smart_charging_planner.async_build_plan(data)
            )

            charging_decision = await self.decision_engine.evaluate_charging_decision(
                data
            )
            automatic_battery_grid_charging = bool(
                charging_decision.get("battery_grid_charging", False)
            )
            automatic_effective_threshold = charging_decision.get(
                "battery_effective_threshold"
            )
            self._manual_override_manager.force.update(data)
            charging_decision, override_targets = self._apply_manual_overrides(
                charging_decision
            )

            if override_targets:
                charging_decision = self.decision_engine.recalculate_after_override(
                    data, charging_decision, override_targets
                )
                if "charger_limit" in override_targets:
                    # A manual EV cap is authoritative.  Do not leave a
                    # stale automatic feedback cap behind it.
                    charging_decision["grid_tracking_charger_limit"] = None
                    charging_decision["grid_tracking_last_adjustment"] = None
                    charging_decision["grid_tracking_waiting_for_application"] = False

            data.update(charging_decision)
            data["force_charge"] = self._manual_override_manager.force.safe_status(data)
            # Snapshot what this cycle actually commanded.  It is consumed by
            # the next observed SOC delta and never persisted.
            self.ledger_keeper._record_ledger_charge_intent(
                data,
                charging_decision,
                automatic_battery_grid_charging,
                override_targets,
            )
            sessions_before = self._sessions_snapshot()
            car_grid_charging = bool(charging_decision.get("car_grid_charging", False))
            self.grid_feedback.after_decision(
                data,
                charging_decision,
                bool(self.config.get(CONF_GRID_IMPORT_NEGATIVE_FEEDBACK, False)),
                car_grid_charging,
                self._previous_car_charging,
            )
            self._previous_car_charging = car_grid_charging
            self.car_session.after_decision(
                data,
                car_grid_charging,
                bool(charging_decision.get("car_solar_only", False)),
                fallback_threshold,
            )
            self.battery_session.after_decision(
                automatic_battery_grid_charging,
                "battery_grid_charging" in override_targets,
                automatic_effective_threshold,
            )
            month_peak = self.month_peak.to_store()
            if (
                self._sessions_snapshot() != sessions_before
                or month_peak != self._saved_month_peak
            ):
                await self._async_save_sessions()
            self._saved_month_peak = month_peak

            # Check data availability and handle notifications
            await self._check_data_availability(data)
            # Last: it only reads what was decided above.
            data["explanation"] = self._explainer.build(data)
            if connections := self.connection_watcher.update(data):
                data["connections"] = connections
                if self.connection_cars.planners:
                    data["connection_cars"] = self.connection_cars.start(data)
                if self.shared_plan.wanted:
                    data["shared_plan"] = self.shared_plan.start(data)

            return data

        except Exception as err:
            raise UpdateFailed(f"Error communicating with entities: {err}") from err
        finally:
            self.price_lists.end_update()

    async def _fetch_all_data(self) -> dict[str, Any]:
        """Read every sensor and price, and what was kept from the last update."""
        data: dict[str, Any] = {}
        for name, key in (
            ("current_price", CONF_CURRENT_PRICE_ENTITY),
            ("highest_price", CONF_HIGHEST_PRICE_ENTITY),
            ("lowest_price", CONF_LOWEST_PRICE_ENTITY),
            ("next_price", CONF_NEXT_PRICE_ENTITY),
        ):
            data[name] = await self._get_state_value(self.config.get(key))

        levels = self.decision_engine.resolve_held_battery_soc(
            await self._readings.battery_levels()
        )
        data["battery_soc"] = levels
        data["main_battery_missing"] = self._main_battery_missing(levels)
        data["main_battery_wrong"] = await self._check_main_battery_level(levels)
        self._readings.battery_details(data, levels)

        data["phase_mode"] = self.phase_mode
        await self._readings.power(data)
        data["monthly_grid_peak"] = self.month_peak.settle(
            await self._get_power(site_from_config(self.config).main.month_peak_entity)
        )
        await self._read_grid_power(data)
        await self._read_solar_forecast(data)

        # Preserve car charging locked threshold across updates (for threshold continuity)
        data["car_charging_locked_threshold"] = (
            self.data.get("car_charging_locked_threshold")
            if self.data
            else (self.car_session.stored or {}).get("limit")
        )
        data["car_permissive_mode_active"] = (
            self._runtime_mode_manager.car_permissive_active
        )

        await self._read_prices(data)
        data["entity_status"] = self.get_all_entity_statuses()
        return data

    async def _read_grid_power(self, data: dict[str, Any]) -> None:
        """Read the meter; add its history and the last limit of the inverter."""
        now = dt_util.utcnow()
        before = self.data or {}
        grid_power = await self._get_power(
            site_from_config(self.config).main.grid_power_entity, signed=True
        )
        data["grid_power"] = grid_power
        data["previous_grid_power"] = before.get("grid_power")

        history = self._inverter_derating_grid_power_history
        if grid_power is not None:
            history.append((now, float(grid_power)))
        while (
            history and history[0][0] < now - _INVERTER_DERATING_EXPORT_AVERAGE_WINDOW
        ):
            history.popleft()
        data["inverter_derating_grid_power_history"] = [
            {"timestamp": timestamp, "grid_power": power}
            for timestamp, power in history
        ]
        # Deliberately independent from inverter derating.
        data["grid_tracking_average_power"] = self.grid_feedback.collect(
            bool(self.config.get(CONF_GRID_IMPORT_NEGATIVE_FEEDBACK, False)),
            grid_power,
            now,
        )

        # Preserve prior inverter target so the derating controller can hold or
        # release curtailment gradually instead of jumping back to max power.
        for key in ("inverter_derating_target", "inverter_derating_unreached_since"):
            data[f"previous_{key}"] = before.get(key)
        data["inverter_derating_evaluated_at"] = now

    async def _read_solar_forecast(self, data: dict[str, Any]) -> None:
        """Read the forecast that counts now, see solar_forecast.py."""
        entity_id = self.config.get(CONF_SOLAR_FORECAST_ENTITY_TOMORROW)
        if entity_id:
            forecast = await self._resolve_solar_forecast(entity_id)
        else:
            forecast = None
            self._solar_forecast_service.source = "missing_tomorrow_entity"
        data["solar_forecast_production"] = forecast
        data["solar_forecast_source"] = self._solar_forecast_service.source

    async def _read_transport_cost(self, data: dict[str, Any]) -> None:
        """Read the transport cost: from the settings, else from the old sensor."""
        if not self._transport_cost_resolver.has_builtin():
            data["transport_cost"] = await self._get_state_value(
                self.config.get(CONF_TRANSPORT_COST_ENTITY)
            )
            lookup, status = await self._get_transport_cost_lookup(
                data["transport_cost"]
            )
        else:
            data["transport_cost"] = self._transport_cost_resolver.resolve_builtin(
                dt_util.utcnow()
            )
            lookup, status = [], "builtin"
            # The tariff of the meter, for diagnostics
            entity_id = self.config.get(CONF_P1_TARIFF_ENTITY)
            state = self.hass.states.get(entity_id) if entity_id else None
            known = state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            data["p1_tariff_code"] = state.state if known else None
        data["transport_cost_lookup"] = lookup
        data["transport_cost_status"] = status

    async def _read_prices(self, data: dict[str, Any]) -> None:
        """Read the published prices, and what follows from them."""
        today = tomorrow = None
        if nordpool := self.config.get(CONF_NORDPOOL_CONFIG_ENTRY):
            today = await self._fetch_nordpool_prices(nordpool, "today")
            tomorrow = await self._fetch_nordpool_prices(nordpool, "tomorrow")
        data["nordpool_prices_today"] = today
        data["nordpool_prices_tomorrow"] = tomorrow
        current_slot = self.price_lists.published_slot(today, tomorrow)
        current_entity = self.config.get(CONF_CURRENT_PRICE_ENTITY)
        if current_slot is not None and (
            data["current_price"] is None
            or (
                current_entity
                and written_before(self.hass, current_entity, current_slot.start)
            )
        ):
            # Use a price for this exact interval, not a sensor value from an older one.
            data["current_price"] = current_slot.price

        await self._read_transport_cost(data)
        lookup, transport_cost = data["transport_cost_lookup"], data["transport_cost"]
        data["price_analysis_overrides"] = self.price_lists.summary(
            today, tomorrow, lookup, transport_cost
        )
        average = self._calculate_average_threshold(today, tomorrow, lookup)
        data["average_threshold"] = average
        data["has_min_charging_window"] = self._check_minimum_charging_window(
            today,
            tomorrow,
            lookup,
            transport_cost,
            average,
            data["car_permissive_mode_active"],
            self.config.get(
                CONF_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
                DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
            ),
        )
        data["forecast_summary"] = self._calculate_forecast_summary(
            today, tomorrow, lookup, transport_cost, average
        )
        data["battery_forecast_prices"] = self._battery_forecast_prices(
            data["forecast_summary"]
        )

    async def _check_main_battery_level(
        self, known: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Return both levels while the main battery's one is clearly wrong."""
        entity_id = self.config.get(CONF_BATTERY_LEVEL_CHECK_ENTITY)
        if not entity_id:
            return None
        main = main_battery(self.config)
        level = next(
            (
                item.get("soc")
                for item in known
                # A bridged level is an old one: that proves nothing.
                if item["entity_id"] == main and not item.get("soc_held")
            ),
            None,
        )
        state = self.hass.states.get(entity_id)
        second_at = getattr(state, "last_reported", None) or getattr(
            state, "last_updated", None
        )
        before = self._battery_level_check.wrong
        wrong = self._battery_level_check.update(
            level, await self._get_state_value(entity_id), second_at, dt_util.utcnow()
        )
        if wrong and not before:
            await self._send_notification(
                "Electricity Planner: battery level clearly wrong",
                f"The main battery says {wrong['level']:.0f}%, the second reading says "
                f"{wrong['second']:.0f}%. Nothing is bought for the battery until they "
                "agree again. Look at the battery system.",
                "electricity_planner_battery_level_wrong",
            )
        return wrong

    def _main_battery_missing(self, known: list[dict[str, Any]]) -> bool:
        """Return whether the largest battery, which feeds the house, is lost."""
        main = main_battery(self.config)
        return main is not None and all(item["entity_id"] != main for item in known)

    def _price_sensor_is_fresh(self) -> bool:
        """Return whether the price sensor was written during this price slot."""
        entity_id = self.config.get(CONF_CURRENT_PRICE_ENTITY)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        return not written_before(
            self.hass, entity_id, self._get_current_price_interval_start()
        )

    async def _get_state_value(self, entity_id: str | None) -> float | None:
        """Delegate to the entity status reporter collaborator."""
        return await self._entity_status_reporter.get_state_value(entity_id)

    async def _get_power(
        self, entity_id: str | None, signed: bool = False
    ) -> float | None:
        """Return a power in watts, whatever unit the sensor uses."""
        return self._entity_status_reporter.as_watts(
            entity_id, await self._get_state_value(entity_id), signed
        )

    def get_all_entity_statuses(self) -> dict[str, Any]:
        """Delegate to the entity status reporter collaborator."""
        return self._entity_status_reporter.get_all_entity_statuses()

    async def _fetch_nordpool_prices(
        self, config_entry_id: str, day: str
    ) -> dict[str, Any] | None:
        """Delegate to the Nord Pool service collaborator."""
        return await self._nordpool_service.fetch_prices(config_entry_id, day)

    def _calculate_average_threshold(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]] | None,
    ) -> float | None:
        """Delegate to the threshold calculator collaborator."""
        return self._threshold_calculator.calculate(
            prices_today, prices_tomorrow, transport_lookup
        )

    def _check_minimum_charging_window(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]] | None,
        current_transport_cost: float | None,
        average_threshold: float | None = None,
        permissive_mode_active: bool = False,
        permissive_multiplier: float = DEFAULT_CAR_PERMISSIVE_THRESHOLD_MULTIPLIER,
    ) -> bool:
        """Delegate to the charging-window validator collaborator."""
        return self._charging_window_validator.check(
            prices_today,
            prices_tomorrow,
            transport_lookup,
            current_transport_cost,
            average_threshold=average_threshold,
            permissive_mode_active=permissive_mode_active,
            permissive_multiplier=permissive_multiplier,
        )

    @staticmethod
    def _compute_price_data_hash(
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
    ) -> str:
        """Compute a hash of the price data for cache invalidation.

        This ensures the price timeline cache is invalidated when the underlying
        price data changes, not just when it expires by age.
        """
        # Create a deterministic representation of the price data
        data_repr = json.dumps(
            {"today": prices_today, "tomorrow": prices_tomorrow},
            sort_keys=True,
            default=str,  # Handle datetime objects
        )
        return hashlib.md5(data_repr.encode()).hexdigest()

    def _battery_forecast_prices(
        self, forecast_summary: dict[str, Any] | None
    ) -> list[tuple[datetime, datetime, float]]:
        """Return fresh, future purchase-price segments for battery deferral.

        Only exported when the forecast summary was built from current Nord
        Pool data this cycle: summary available and not stale, timeline
        generated within ``PRICE_TIMELINE_MAX_AGE_HOURS``, and the timeline
        contains the interval covering *now* (rejects day-old data that still
        hashes identically).  An empty list means "no usable forecast" and the
        battery deferral guard then never defers.
        """
        if not isinstance(forecast_summary, dict):
            return []
        if not forecast_summary.get("available") or forecast_summary.get("stale"):
            return []
        timeline = self._last_price_timeline
        generated_at = self._last_price_timeline_generated_at
        if not timeline or generated_at is None:
            return []
        now = dt_util.utcnow()
        age = now - generated_at
        if age < timedelta(0) or age > self._price_timeline_max_age:
            return []
        if not any(
            start is not None and end is not None and start <= now < end
            for start, end, _price in timeline
        ):
            return []
        return [
            (start, end, float(price))
            for start, end, price in timeline
            if end is not None and end > now and price is not None
        ]

    def _calculate_forecast_summary(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]] | None,
        current_transport_cost: float | None,
        minimum_average_threshold: float | None,
    ) -> dict[str, Any]:
        """Delegate to the forecast summary collaborator."""
        return self._forecast_summary_calculator.calculate(
            prices_today,
            prices_tomorrow,
            transport_lookup,
            current_transport_cost,
            minimum_average_threshold,
        )

    async def _get_transport_cost_lookup(
        self, current_transport_cost: float | None = None
    ) -> tuple[list[dict[str, Any]], str]:
        """Delegate to the transport-cost resolver collaborator."""
        return await self._transport_cost_resolver.get_lookup(current_transport_cost)

    async def _check_data_availability(self, data: dict[str, Any]) -> None:
        """Check data availability and send notifications if needed."""
        now = dt_util.utcnow()

        # Check if critical data is available
        data_is_available = self._is_data_available(data)

        if data_is_available:
            # Data is available - reset tracking
            self._last_successful_update = now
            if self._data_unavailable_since is not None and self._notification_sent:
                # Data was unavailable but is now available - send recovery notification
                unavailable_duration = now - self._data_unavailable_since
                await self._send_notification(
                    "Electricity Planner Data Restored",
                    f"Nord Pool data has been restored after {unavailable_duration.total_seconds():.0f} seconds. "
                    f"Charging decisions are now active.",
                    "electricity_planner_data_restored",
                )
                _LOGGER.info(
                    "Data availability restored after %.1f seconds",
                    unavailable_duration.total_seconds(),
                )
            if self._data_unavailable_since is not None:
                self._data_unavailable_since = None
            self._notification_sent = False
        else:
            # Data is not available
            if self._data_unavailable_since is None:
                # First time detecting unavailability
                self._data_unavailable_since = now
                _LOGGER.warning("Critical data unavailable - starting tracking")
            else:
                # Data has been unavailable for some time
                unavailable_duration = now - self._data_unavailable_since

                # Send notification if data unavailable for more than 1 minute and notification not sent yet
                if (
                    unavailable_duration > timedelta(minutes=1)
                    and not self._notification_sent
                ):
                    await self._send_notification(
                        "Electricity Planner Data Unavailable",
                        f"Critical data (Nord Pool prices) has been unavailable for {unavailable_duration.total_seconds():.0f} seconds. "
                        f"Nothing is bought without a price, except for a car that must be ready in time. Please check your Nord Pool integration.",
                        "electricity_planner_data_unavailable",
                    )
                    self._notification_sent = True
                    _LOGGER.error(
                        "Data unavailable notification sent after %.1f seconds",
                        unavailable_duration.total_seconds(),
                    )

    async def _send_notification(
        self, title: str, message: str, notification_id: str
    ) -> None:
        """Send a persistent notification, apart from those of another planner."""
        if not is_first_planner(self.hass, self.entry):
            notification_id = f"{notification_id}_{self.entry.entry_id}"
            title = title.removeprefix("Electricity Planner").lstrip(": ")
            title = f"{self.entry.title}: {title}"
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": notification_id,
                },
            )
            _LOGGER.info("Sent notification: %s", title)
        except Exception as err:
            _LOGGER.error("Failed to send notification: %s", err)

    def is_data_available(self) -> bool:
        """Public helper for consumers needing availability."""
        if not self.data:
            return False
        return self._is_data_available(self.data)

    @property
    def last_successful_update(self) -> datetime | None:
        """Expose last successful update timestamp."""
        return self._last_successful_update

    @property
    def data_unavailable_since(self) -> datetime | None:
        """Expose when data became unavailable."""
        return self._data_unavailable_since

    @property
    def notification_sent(self) -> bool:
        """Expose notification flag."""
        return self._notification_sent

    @property
    def min_soc_threshold(self) -> float:
        """Get minimum SOC threshold."""
        return self.config.get(CONF_MIN_SOC_THRESHOLD, DEFAULT_MIN_SOC)

    @property
    def max_soc_threshold(self) -> float:
        """Get maximum SOC threshold."""
        return self.config.get(CONF_MAX_SOC_THRESHOLD, DEFAULT_MAX_SOC)

    @property
    def price_threshold(self) -> float:
        """Get price threshold."""
        return self.config.get(CONF_PRICE_THRESHOLD, DEFAULT_PRICE_THRESHOLD)
