"""Managed Lovelace dashboard support for Electricity Planner.

Each config entry gets its own Lovelace dashboard stored in Home Assistant's
storage-backed collection. The dashboard mirrors the bundled YAML template but
is rewritten with the entity ids that the user actually configured, so every
installation gets a working view without manual edits.

The page with the price charts needs the HACS card apexcharts-card; the other
pages use only cards of Home Assistant itself.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from dataclasses import dataclass
from importlib import resources
from typing import Any

import voluptuous as vol
import yaml
from homeassistant.components import frontend
from homeassistant.components.lovelace import const as ll_const
from homeassistant.components.lovelace import dashboard as ll_dashboard
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from .const import (
    CONF_ARBITRAGE_DEGRADATION_COST,
    CONF_ARBITRAGE_MINIMUM_PROFIT,
    CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
    CONF_BATTERY_CAPACITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_CAR_READY_SOC_ENTITY,
    CONF_PHASE_MODE,
    DOMAIN,
    PHASE_MODE_SINGLE,
    PHASE_MODE_THREE,
    SMART_CHARGE_DEFAULTS,
)
from .helpers import device_name

_LOGGER = logging.getLogger(__name__)

MANAGED_KEY = "electricity_planner_managed"
# MUST be bumped whenever dashboard_template.yaml or the 3-phase appendix
# changes so existing installs re-save on next reload. The deep-diff in
# _save_dashboard is a defence-in-depth; this stamp is the primary signal.
MANAGED_VERSION = 39  # New pages, with force charge to a percentage
TEMPLATE_FILENAME = "dashboard_template.yaml"
THREE_PHASE_APPENDIX_FILENAME = "dashboard_template_3phase_appendix.yaml"
FORCE_FILENAME = "dashboard_template_force.yaml"
FORCE_CARD = "electricity_planner:force"

ENTITY_WAIT_TIMEOUT = 30
ENTITY_WAIT_INTERVAL = 1.0
ENTITY_MAP_RETRY_DELAY_SECONDS = 10
ENTITY_MAP_MAX_RETRIES = 6

PENDING_SET_KEY = "dashboard_pending"
ENTITY_MAP_RETRY_COUNTS_KEY = "dashboard_entity_map_retry_counts"
ENTITY_MAP_RETRY_HANDLES_KEY = "dashboard_entity_map_retry_handles"


@dataclass(slots=True)
class EntityReference:
    """Mapping between template placeholders and unique ID suffixes."""

    placeholder: str
    unique_suffix: str


ENTITY_REFERENCES: tuple[EntityReference, ...] = (
    *(
        EntityReference(f"number.electricity_planner_{key}", key)
        for key in (
            *SMART_CHARGE_DEFAULTS,
            CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
            CONF_ARBITRAGE_DEGRADATION_COST,
            CONF_ARBITRAGE_MINIMUM_PROFIT,
        )
    ),
    EntityReference("switch.electricity_planner_smart_grid_charging", "smart_charging"),
    EntityReference("sensor.electricity_planner_plan", "plan"),
    EntityReference("switch.electricity_planner_car_ready_by", "car_ready_by"),
    EntityReference(
        "switch.electricity_planner_car_ready_use_battery", "car_ready_use_battery"
    ),
    EntityReference("time.electricity_planner_car_ready_time", "car_ready_time"),
    EntityReference(
        "number.electricity_planner_arbitrage_mode_reserve_soc_sunny",
        "arbitrage_mode_reserve_soc_sunny",
    ),
    EntityReference("sensor.electricity_planner_force_charge", "force_charge"),
    EntityReference(
        "number.electricity_planner_force_charge_target", "force_charge_target"
    ),
    EntityReference(
        "button.electricity_planner_force_battery_start", "force_battery_start"
    ),
    EntityReference("button.electricity_planner_force_car_start", "force_car_start"),
    EntityReference("button.electricity_planner_force_stop", "force_stop"),
    EntityReference(
        "number.electricity_planner_main_breaker_limit", "main_breaker_limit"
    ),
    EntityReference(
        "binary_sensor.electricity_planner_battery_charge_from_grid",
        "battery_grid_charging",
    ),
    EntityReference(
        "binary_sensor.electricity_planner_car_charge_from_grid", "car_grid_charging"
    ),
    EntityReference(
        "binary_sensor.electricity_planner_data_nord_pool_available",
        "data_availability",
    ),
    EntityReference(
        "binary_sensor.electricity_planner_price_below_threshold", "low_price"
    ),
    EntityReference(
        "binary_sensor.electricity_planner_solar_producing_power", "solar_production"
    ),
    EntityReference(
        "binary_sensor.electricity_planner_solar_feed_in_grid", "feedin_solar"
    ),
    EntityReference(
        "binary_sensor.electricity_planner_solar_derating_alarm",
        "inverter_derating_alarm",
    ),
    EntityReference("binary_sensor.solar_feed_in_grid", "feedin_solar"),
    EntityReference(
        "sensor.electricity_planner_current_electricity_price", "price_analysis"
    ),
    EntityReference(
        "sensor.electricity_planner_decision_diagnostics", "decision_diagnostics"
    ),
    EntityReference(
        "sensor.electricity_planner_decision_diagnostics_diagnostic",
        "decision_diagnostics",
    ),
    EntityReference(
        "sensor.electricity_planner_battery_soc_average", "battery_analysis"
    ),
    EntityReference("sensor.electricity_planner_car_charger_limit", "charger_limit"),
    EntityReference("sensor.electricity_planner_grid_setpoint", "grid_setpoint"),
    EntityReference(
        "sensor.electricity_planner_grid_setpoint_phase_1", "grid_setpoint_phase_1"
    ),
    EntityReference(
        "sensor.electricity_planner_grid_setpoint_phase_2", "grid_setpoint_phase_2"
    ),
    EntityReference(
        "sensor.electricity_planner_grid_setpoint_phase_3", "grid_setpoint_phase_3"
    ),
    EntityReference(
        "sensor.electricity_planner_inverter_derating_target",
        "inverter_derating_target",
    ),
    EntityReference("sensor.electricity_planner_solar_surplus_power", "power_analysis"),
    EntityReference(
        "sensor.electricity_planner_data_unavailable_duration",
        "data_unavailable_duration",
    ),
    EntityReference(
        "sensor.electricity_planner_diagnostics_monitoring_current_feed_in_price",
        "feedin_price",
    ),
    EntityReference(
        "sensor.electricity_planner_diagnostics_monitoring_feed_in_price_threshold",
        "feedin_price_threshold",
    ),
    EntityReference(
        "sensor.electricity_planner_diagnostics_monitoring_price_threshold",
        "price_threshold",
    ),
    EntityReference(
        "sensor.electricity_planner_diagnostics_monitoring_price_forecast_insights",
        "forecast_insights",
    ),
    EntityReference(
        "sensor.electricity_planner_diagnostics_monitoring_nord_pool_prices",
        "nordpool_prices",
    ),
    EntityReference(
        "sensor.electricity_planner_diagnostics_monitoring_significant_solar_threshold",
        "significant_solar_threshold",
    ),
    EntityReference(
        "sensor.electricity_planner_diagnostics_monitoring_very_low_price_threshold",
        "very_low_price_threshold",
    ),
    EntityReference(
        "sensor.electricity_planner_diagnostics_monitoring_emergency_soc_threshold",
        "emergency_soc_threshold",
    ),
    EntityReference(
        "sensor.electricity_planner_diagnostics_monitoring_entity_status",
        "entity_status",
    ),
    EntityReference(
        "switch.electricity_planner_car_permissive_mode", "car_permissive_mode"
    ),
    EntityReference("switch.electricity_planner_arbitrage_mode", "arbitrage_mode"),
    EntityReference(
        "switch.electricity_planner_negative_arbitrage_buy_mode", "negative_buy_mode"
    ),
    EntityReference(
        "switch.electricity_planner_disable_battery_charging",
        "disable_battery_charging",
    ),
    EntityReference(
        "number.electricity_planner_arbitrage_mode_reserve_soc",
        "battery_dump_target_soc",
    ),
    EntityReference(
        "number.electricity_planner_arbitrage_mode_deadline_hour",
        "arbitrage_mode_deadline_hour",
    ),
    EntityReference(
        "number.electricity_planner_negative_buy_threshold", "negative_buy_threshold"
    ),
    EntityReference(
        "number.electricity_planner_max_soc_threshold", "max_soc_threshold"
    ),
    EntityReference(
        "number.electricity_planner_max_soc_threshold_sunny", "max_soc_threshold_sunny"
    ),
    EntityReference(
        "number.electricity_planner_max_soc_threshold_solar", "max_soc_threshold_solar"
    ),
    EntityReference(
        "number.electricity_planner_sunny_forecast_threshold_kwh",
        "sunny_forecast_threshold_kwh",
    ),
)

CORE_ENTITY_SUFFIXES: tuple[str, ...] = (
    "battery_grid_charging",
    "car_grid_charging",
    "price_analysis",
    "max_soc_threshold",
    "max_soc_threshold_sunny",
    "max_soc_threshold_solar",
    "sunny_forecast_threshold_kwh",
)


@dataclass(slots=True)
class DashboardHandles:
    """Wires into Lovelace storage mode internals."""

    collection: ll_dashboard.DashboardsCollection
    dashboards: dict[str, ll_dashboard.LovelaceStorage]


async def async_setup_or_update_dashboard(hass: HomeAssistant, entry) -> None:
    """Create or update the managed dashboard for the given config entry."""
    _LOGGER.info(
        "Starting dashboard creation for entry: %s (title: %s)",
        entry.entry_id,
        entry.title,
    )

    handles = _get_lovelace_handles(hass)
    if handles is None:
        _LOGGER.warning("Lovelace handles not available, scheduling retry")
        _maybe_schedule_retry(hass, entry)
        return

    _LOGGER.debug("Lovelace handles retrieved successfully")

    # Load the dashboards collection if needed
    try:
        if hasattr(handles.collection, "async_load"):
            await handles.collection.async_load()
            _LOGGER.debug("DashboardsCollection loaded successfully")
    except Exception as err:
        if isinstance(err, (KeyboardInterrupt, SystemExit)):
            raise
        _LOGGER.error("Failed to load DashboardsCollection: %s", err, exc_info=True)
        return

    try:
        entity_map = await _async_wait_for_entity_map(hass, entry)
        _LOGGER.debug("Entity map built with %d entities", len(entity_map))
    except asyncio.TimeoutError:
        _LOGGER.warning(
            "Timed out waiting for entities before building dashboard for %s",
            entry.entry_id,
        )
        entity_map = _build_entity_map(hass, entry)
        _LOGGER.debug("Fallback entity map built with %d entities", len(entity_map))

    if not entity_map:
        _LOGGER.warning(
            "No registered entities for %s; skipping dashboard creation", entry.entry_id
        )
        _schedule_entity_map_retry(hass, entry, "no entities registered")
        return

    missing_core = [
        suffix
        for suffix in CORE_ENTITY_SUFFIXES
        if f"{entry.entry_id}_{suffix}" not in entity_map
    ]
    if missing_core:
        _LOGGER.warning(
            "Deferring dashboard creation for %s: missing core entities %s",
            entry.entry_id,
            ", ".join(missing_core),
        )
        _schedule_entity_map_retry(
            hass, entry, f"missing core entities: {', '.join(missing_core)}"
        )
        return

    template_text = await _async_load_template_text(hass, TEMPLATE_FILENAME)
    if not template_text:
        _LOGGER.error(
            "Dashboard template %s missing; skipping creation", TEMPLATE_FILENAME
        )
        return

    _LOGGER.debug(
        "Dashboard template loaded successfully (%d chars)", len(template_text)
    )

    replacements = _build_replacements(entry, entity_map)
    _LOGGER.debug("Built %d entity replacements", len(replacements))
    unresolved_placeholders = _find_unresolved_placeholders(template_text, replacements)
    rendered_template = _apply_replacements(template_text, replacements)
    if len(_entry_config(entry).get(CONF_BATTERY_SOC_ENTITIES) or []) == 2:
        rendered_template = rendered_template.replace(
            "all batteries together", "both batteries together"
        )
    if unresolved_placeholders:
        _LOGGER.warning(
            "Deferring dashboard creation for %s: unresolved entity placeholders %s",
            entry.entry_id,
            ", ".join(unresolved_placeholders),
        )
        _schedule_entity_map_retry(
            hass,
            entry,
            f"unresolved entity placeholders: {', '.join(unresolved_placeholders)}",
        )
        return

    try:
        dashboard_config = yaml.safe_load(rendered_template)
        _LOGGER.debug("Dashboard template parsed successfully")
    except yaml.YAMLError as error:
        _LOGGER.error("Failed to parse dashboard template: %s", error)
        return

    if not isinstance(dashboard_config, dict) or "views" not in dashboard_config:
        _LOGGER.error(
            "Rendered dashboard template invalid; skipping (type=%s, has_views=%s)",
            type(dashboard_config),
            (
                "views" in dashboard_config
                if isinstance(dashboard_config, dict)
                else False
            ),
        )
        return

    _add_device_cards(hass, entry, dashboard_config)

    if _entry_phase_mode(entry) == PHASE_MODE_THREE:
        appendix_text = await _async_load_template_text(
            hass, THREE_PHASE_APPENDIX_FILENAME
        )
        if not appendix_text:
            _LOGGER.error(
                "Dashboard appendix %s missing; skipping creation",
                THREE_PHASE_APPENDIX_FILENAME,
            )
            return

        unresolved_appendix_placeholders = _find_unresolved_placeholders(
            appendix_text, replacements
        )
        rendered_appendix = _apply_replacements(appendix_text, replacements)
        if unresolved_appendix_placeholders:
            _LOGGER.warning(
                "Deferring dashboard creation for %s: unresolved appendix placeholders %s",
                entry.entry_id,
                ", ".join(unresolved_appendix_placeholders),
            )
            _schedule_entity_map_retry(
                hass,
                entry,
                f"unresolved appendix placeholders: {', '.join(unresolved_appendix_placeholders)}",
            )
            return
        try:
            appendix_cards = yaml.safe_load(rendered_appendix)
        except yaml.YAMLError as error:
            _LOGGER.error("Failed to parse dashboard appendix: %s", error)
            return

        if not _append_cards_to_primary_stack(dashboard_config, appendix_cards):
            _LOGGER.error(
                "Unable to merge dashboard appendix into managed dashboard structure"
            )
            return

    force_text = await _async_load_template_text(hass, FORCE_FILENAME)
    _insert_force_cards(
        dashboard_config,
        yaml.safe_load(_apply_replacements(force_text, replacements)) or [],
    )

    dashboard_config[MANAGED_KEY] = {
        "entry_id": entry.entry_id,
        "version": MANAGED_VERSION,
    }
    _clear_entity_map_retry_state(hass, entry.entry_id)

    url_path = _dashboard_url_path(entry)
    _LOGGER.debug("Dashboard URL path: %s", url_path)

    try:
        storage = await _ensure_dashboard_record(hass, handles, entry, url_path)
    except Exception as err:
        if isinstance(err, (KeyboardInterrupt, SystemExit)):
            raise
        _LOGGER.error("Exception in _ensure_dashboard_record: %s", err, exc_info=True)
        return

    if storage is None:
        _LOGGER.error("Failed to ensure dashboard record - storage is None")
        return

    _LOGGER.info("Dashboard record created successfully, storage: %s", type(storage))

    _LOGGER.debug("Saving dashboard configuration...")
    await _save_dashboard(storage, dashboard_config)

    # Register the dashboard panel in the frontend (CRITICAL for sidebar visibility)
    title = entry.title or "Electricity Planner"
    _register_dashboard_panel(hass, url_path, title, storage.config)

    _LOGGER.info("Dashboard setup completed for entry: %s", entry.entry_id)


async def async_remove_dashboard(hass: HomeAssistant, entry) -> None:
    """Remove the managed dashboard when the config entry is unloaded."""
    # Ensure delayed dashboard retries don't resurrect dashboards after unload.
    _clear_entity_map_retry_state(hass, entry.entry_id)

    url_path = _dashboard_url_path(entry)
    _unregister_dashboard_panel(hass, url_path)

    handles = _get_lovelace_handles(hass)
    if handles is None:
        return

    storage = handles.dashboards.get(url_path)
    if storage is None or storage.config is None:
        return

    try:
        existing_config = await storage.async_load(False)
    except ll_dashboard.ConfigNotFound:
        existing_config = None
    except HomeAssistantError as error:
        _LOGGER.debug(
            "Unable to inspect dashboard %s during removal: %s", url_path, error
        )
        return

    is_managed = (
        existing_config is not None
        and existing_config.get(MANAGED_KEY, {}).get("entry_id") == entry.entry_id
    )
    if not is_managed:
        return

    item_id = storage.config.get("id")
    if not item_id:
        return

    try:
        await handles.collection.async_delete_item(item_id)
    except (vol.Invalid, HomeAssistantError) as error:
        _LOGGER.debug("Unable to delete dashboard %s: %s", url_path, error)


async def _ensure_dashboard_record(
    hass: HomeAssistant,
    handles: DashboardHandles,
    entry,
    url_path: str,
) -> ll_dashboard.LovelaceStorage | None:
    """Create or update the Lovelace storage entry metadata."""
    title = entry.title or "Electricity Planner"
    create_data = {
        ll_const.CONF_URL_PATH: url_path,
        ll_const.CONF_TITLE: title,
        ll_const.CONF_ICON: "mdi:lightning-bolt",
        ll_const.CONF_REQUIRE_ADMIN: False,
        ll_const.CONF_SHOW_IN_SIDEBAR: True,
    }

    # Add CONF_ALLOW_SINGLE_WORD only if it exists (added in newer HA versions)
    if hasattr(ll_const, "CONF_ALLOW_SINGLE_WORD"):
        create_data[ll_const.CONF_ALLOW_SINGLE_WORD] = True

    # Check if dashboard already exists in the collection
    dashboard_item: dict[str, Any] | None = None
    existing_item_id: str | None = None

    try:
        collection_data = handles.collection.data
        _LOGGER.debug("Collection has %d items", len(collection_data))
    except Exception as err:
        if isinstance(err, (KeyboardInterrupt, SystemExit)):
            raise
        _LOGGER.error("Failed to access collection.data: %s", err, exc_info=True)
        return None

    for item in collection_data.values():
        if item.get(ll_const.CONF_URL_PATH) == url_path:
            dashboard_item = item
            existing_item_id = item.get("id")
            _LOGGER.debug("Found existing dashboard item with id=%s", existing_item_id)
            break

    if dashboard_item is None:
        try:
            _LOGGER.debug(
                "Creating new dashboard with url_path=%s, title=%s", url_path, title
            )
            _LOGGER.debug("Create data: %s", create_data)
            dashboard_item = await handles.collection.async_create_item(create_data)
            existing_item_id = dashboard_item.get("id")
            _LOGGER.info(
                "Successfully created dashboard item: %s (id=%s)",
                title,
                existing_item_id,
            )
        except vol.Invalid as error:
            _LOGGER.error(
                "Validation error creating dashboard %s: %s",
                url_path,
                error,
                exc_info=True,
            )
            return None
        except HomeAssistantError as error:
            _LOGGER.error(
                "Home Assistant error creating dashboard %s: %s",
                url_path,
                error,
                exc_info=True,
            )
            return None
        except Exception as error:
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            _LOGGER.error(
                "Unexpected error creating dashboard %s: %s",
                url_path,
                error,
                exc_info=True,
            )
            return None
    else:
        # Dashboard item exists, check if we need to update metadata
        desired_fields = {
            ll_const.CONF_TITLE: title,
            ll_const.CONF_ICON: "mdi:lightning-bolt",
            ll_const.CONF_REQUIRE_ADMIN: False,
            ll_const.CONF_SHOW_IN_SIDEBAR: True,
        }
        updates: dict[str, Any] = {
            key: value
            for key, value in desired_fields.items()
            if dashboard_item.get(key) != value
        }
        if updates and existing_item_id:
            try:
                dashboard_item = await handles.collection.async_update_item(
                    existing_item_id, updates
                )
                _LOGGER.debug(
                    "Updated dashboard metadata for %s: %s", url_path, updates
                )
            except Exception as error:
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise
                _LOGGER.warning(
                    "Unable to update dashboard metadata for %s: %s", url_path, error
                )

    if dashboard_item is None:
        _LOGGER.error("dashboard_item is None after create/update")
        return None

    # Create or get the LovelaceStorage object
    existing_dashboard = handles.dashboards.get(url_path)
    if isinstance(existing_dashboard, ll_dashboard.LovelaceStorage):
        existing_dashboard.config = dashboard_item
        storage = existing_dashboard
        _LOGGER.debug("Updated existing LovelaceStorage for %s", url_path)
    else:
        storage = ll_dashboard.LovelaceStorage(hass, dashboard_item)
        handles.dashboards[url_path] = storage
        _LOGGER.debug("Created new LovelaceStorage for %s", url_path)

    return storage


async def _save_dashboard(
    storage: ll_dashboard.LovelaceStorage, config: dict[str, Any]
) -> None:
    """Persist the Lovelace dashboard if it changed."""
    try:
        existing = await storage.async_load(False)
        _LOGGER.debug("Loaded existing dashboard config for comparison")
    except ll_dashboard.ConfigNotFound:
        _LOGGER.debug("No existing dashboard config found, will create new")
        existing = None
    except HomeAssistantError as error:
        _LOGGER.warning("Unable to load existing dashboard state: %s", error)
        existing = None

    if existing is not None and _configs_equal(existing, config):
        _LOGGER.debug("Dashboard config unchanged, skipping save")
        return

    try:
        _LOGGER.debug(
            "Saving dashboard config with %d views", len(config.get("views", []))
        )
        await storage.async_save(config)
        _LOGGER.info("Dashboard config saved successfully")
    except HomeAssistantError as error:
        _LOGGER.error("Failed to write managed dashboard: %s", error)


def _register_dashboard_panel(
    hass: HomeAssistant,
    url_path: str,
    title: str,
    dashboard_config: dict[str, Any] | None,
) -> None:
    """Register the dashboard as a frontend panel (makes it visible in sidebar)."""
    if dashboard_config is None:
        _LOGGER.warning("Cannot register panel: dashboard_config is None")
        return

    panel_kwargs = {
        "frontend_url_path": url_path,
        "require_admin": dashboard_config.get(ll_const.CONF_REQUIRE_ADMIN, False),
        "config": {"mode": ll_const.MODE_STORAGE},
    }

    # Add sidebar info if dashboard should be visible
    if dashboard_config.get(ll_const.CONF_SHOW_IN_SIDEBAR, True):
        panel_kwargs["sidebar_title"] = dashboard_config.get(ll_const.CONF_TITLE, title)
        panel_kwargs["sidebar_icon"] = dashboard_config.get(
            ll_const.CONF_ICON, "mdi:lightning-bolt"
        )

    try:
        _LOGGER.debug("Registering frontend panel for %s", url_path)
        frontend.async_register_built_in_panel(
            hass,
            ll_const.DOMAIN,
            **panel_kwargs,
        )
        _LOGGER.info("Successfully registered dashboard panel in sidebar: %s", title)
    except ValueError as err:
        # Panel already registered (e.g., from previous setup)
        _LOGGER.debug(
            "Panel registration skipped for %s (already exists): %s", url_path, err
        )
    except Exception as err:
        if isinstance(err, (KeyboardInterrupt, SystemExit)):
            raise
        _LOGGER.error("Failed to register dashboard panel for %s: %s", url_path, err)


def _unregister_dashboard_panel(hass: HomeAssistant, url_path: str) -> None:
    """Remove the dashboard frontend panel when the entry unloads."""
    try:
        frontend.async_remove_panel(hass, url_path)
        _LOGGER.debug("Removed frontend panel for %s", url_path)
    except ValueError:
        _LOGGER.debug("Panel removal skipped for %s (not registered)", url_path)
    except Exception as err:
        if isinstance(err, (KeyboardInterrupt, SystemExit)):
            raise
        _LOGGER.warning("Failed to remove dashboard panel for %s: %s", url_path, err)


def _get_lovelace_handles(hass: HomeAssistant) -> DashboardHandles | None:
    """Return Lovelace storage handles when running in storage mode."""
    # Use LOVELACE_DATA constant (not DOMAIN) to get the lovelace data structure
    lovelace_data_key = getattr(ll_const, "LOVELACE_DATA", "lovelace")
    lovelace_data = hass.data.get(lovelace_data_key)

    if not lovelace_data:
        _LOGGER.debug(
            "Lovelace data not found at key '%s' (HA may not be fully started or Lovelace not in storage mode)",
            lovelace_data_key,
        )
        return None

    _LOGGER.debug(
        "Found lovelace_data with keys: %s",
        (
            list(lovelace_data.keys())
            if isinstance(lovelace_data, dict)
            else type(lovelace_data)
        ),
    )

    # Create a new DashboardsCollection instance (as HeatingControl does)
    try:
        collection = ll_dashboard.DashboardsCollection(hass)
        _LOGGER.debug("Created DashboardsCollection instance")
    except Exception as err:
        if isinstance(err, (KeyboardInterrupt, SystemExit)):
            raise
        _LOGGER.error("Failed to create DashboardsCollection: %s", err, exc_info=True)
        return None

    # Get the dashboards dict from lovelace_data (use property access, not dict .get())
    try:
        dashboards = lovelace_data.dashboards
        _LOGGER.debug("Found %d existing dashboards", len(dashboards))
    except AttributeError:
        # Fallback for older HA versions
        _LOGGER.debug("Using dict access fallback for dashboards")
        dashboards = lovelace_data.get("dashboards", {})

    return DashboardHandles(collection=collection, dashboards=dashboards)


def _maybe_schedule_retry(hass: HomeAssistant, entry) -> None:
    """Retry once Home Assistant finishes starting if Lovelace is not ready yet."""
    if hass.is_running:
        _LOGGER.debug(
            "Lovelace storage not available; dashboard creation skipped for %s",
            entry.entry_id,
        )
        return

    data = hass.data.setdefault(DOMAIN, {})
    pending: set[str] = data.setdefault(PENDING_SET_KEY, set())
    if entry.entry_id in pending:
        return
    pending.add(entry.entry_id)

    @callback
    def _retry_later(_event) -> None:
        pending.discard(entry.entry_id)
        hass.async_create_task(async_setup_or_update_dashboard(hass, entry))

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _retry_later)


def _clear_entity_map_retry_state(hass: HomeAssistant, entry_id: str) -> None:
    """Clear delayed retry tracking (and cancel any scheduled retry handle)."""
    data = hass.data.get(DOMAIN)
    if not isinstance(data, dict):
        return

    retry_counts = data.get(ENTITY_MAP_RETRY_COUNTS_KEY)
    if isinstance(retry_counts, dict):
        retry_counts.pop(entry_id, None)

    retry_handles = data.get(ENTITY_MAP_RETRY_HANDLES_KEY)
    if isinstance(retry_handles, dict):
        handle = retry_handles.pop(entry_id, None)
        if handle is not None and not handle.cancelled():
            handle.cancel()


def _schedule_entity_map_retry(hass: HomeAssistant, entry, reason: str) -> None:
    """Schedule a delayed dashboard setup retry when core entities are missing."""
    data = hass.data.setdefault(DOMAIN, {})
    retry_counts: dict[str, int] = data.setdefault(ENTITY_MAP_RETRY_COUNTS_KEY, {})
    retry_handles: dict[str, Any] = data.setdefault(ENTITY_MAP_RETRY_HANDLES_KEY, {})

    existing_handle = retry_handles.get(entry.entry_id)
    if existing_handle is not None and not existing_handle.cancelled():
        _LOGGER.debug(
            "Dashboard retry already scheduled for %s; skipping duplicate (%s)",
            entry.entry_id,
            reason,
        )
        return

    current = retry_counts.get(entry.entry_id, 0)

    if current >= ENTITY_MAP_MAX_RETRIES:
        _LOGGER.error(
            "Dashboard setup for %s still incomplete after %d retries (%s). "
            "Please reload the integration after entities are available.",
            entry.entry_id,
            ENTITY_MAP_MAX_RETRIES,
            reason,
        )
        return

    retry_counts[entry.entry_id] = current + 1
    attempt = retry_counts[entry.entry_id]

    _LOGGER.debug(
        "Scheduling dashboard retry %d/%d for %s in %ds (%s)",
        attempt,
        ENTITY_MAP_MAX_RETRIES,
        entry.entry_id,
        ENTITY_MAP_RETRY_DELAY_SECONDS,
        reason,
    )

    @callback
    def _retry_later() -> None:
        retry_handles.pop(entry.entry_id, None)
        domain_data = hass.data.get(DOMAIN, {})
        if entry.entry_id not in domain_data:
            _LOGGER.debug(
                "Skipping dashboard retry for %s: entry not loaded anymore",
                entry.entry_id,
            )
            _clear_entity_map_retry_state(hass, entry.entry_id)
            return
        hass.async_create_task(async_setup_or_update_dashboard(hass, entry))

    retry_handles[entry.entry_id] = hass.loop.call_later(
        ENTITY_MAP_RETRY_DELAY_SECONDS, _retry_later
    )


async def _async_wait_for_entity_map(hass: HomeAssistant, entry) -> dict[str, str]:
    """Poll the entity registry until key entities for this entry exist."""
    end = hass.loop.time() + ENTITY_WAIT_TIMEOUT
    while True:
        entity_map = _build_entity_map(hass, entry)
        if all(
            f"{entry.entry_id}_{suffix}" in entity_map
            for suffix in CORE_ENTITY_SUFFIXES
        ):
            return entity_map
        if hass.loop.time() >= end:
            raise asyncio.TimeoutError
        await asyncio.sleep(ENTITY_WAIT_INTERVAL)


def _build_entity_map(hass: HomeAssistant, entry) -> dict[str, str]:
    """Return a mapping of unique_id -> entity_id for the config entry."""
    registry = er.async_get(hass)
    mapped: dict[str, str] = {}
    for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity_entry.unique_id and entity_entry.entity_id:
            mapped[entity_entry.unique_id] = entity_entry.entity_id
    return mapped


def _build_replacements(entry, entity_map: dict[str, str]) -> dict[str, str]:
    """Create replacement map from template placeholders to real entity IDs."""
    replacements: dict[str, str] = {}
    for ref in ENTITY_REFERENCES:
        unique_id = f"{entry.entry_id}_{ref.unique_suffix}"
        entity_id = entity_map.get(unique_id)
        if entity_id:
            replacements[ref.placeholder] = entity_id
    return replacements


def _find_unresolved_placeholders(
    template_text: str, replacements: dict[str, str]
) -> list[str]:
    """Return placeholders referenced by the template that have no replacement.

    Some installs intentionally keep the canonical entity IDs used by the
    template, so checking the rendered YAML for placeholder strings produces
    false positives after reload. Resolve against the replacement map instead.
    """
    unresolved: list[str] = []
    for ref in ENTITY_REFERENCES:
        if ref.placeholder in template_text and ref.placeholder not in replacements:
            unresolved.append(ref.placeholder)
    return unresolved


def _dashboard_url_path(entry) -> str:
    """Return a deterministic dashboard URL path for the entry."""
    slug = slugify(entry.title or "")
    if not slug:
        slug = "planner"
    suffix = entry.entry_id[:6]
    return f"electricity-planner-{slug}-{suffix}"


def _entry_phase_mode(entry) -> str:
    """Return the effective phase mode for the config entry."""
    options = getattr(entry, "options", None) or {}
    data = getattr(entry, "data", None) or {}
    return (
        options.get(CONF_PHASE_MODE) or data.get(CONF_PHASE_MODE) or PHASE_MODE_SINGLE
    )


def _entry_config(entry) -> dict[str, Any]:
    """Return the settings of the entry, options before data."""
    return {
        **(getattr(entry, "data", None) or {}),
        **(getattr(entry, "options", None) or {}),
    }


def _level_tile(entity_id: str, name: str, icon: str, color: str, width: int) -> dict:
    return {
        "type": "tile",
        "entity": entity_id,
        "name": name,
        "icon": icon,
        "color": color,
        "features": [{"type": "bar-gauge", "min": 0, "max": 100}],
        "grid_options": {"columns": width, "rows": 2},
    }


def _add_device_cards(
    hass: HomeAssistant, entry, dashboard_config: dict[str, Any]
) -> None:
    """Put tiles of the configured batteries and car in place of the markers."""
    config = _entry_config(entry)
    capacities = config.get(CONF_BATTERY_CAPACITIES) or {}
    batteries = list(config.get(CONF_BATTERY_SOC_ENTITIES) or [])
    batteries.sort(key=lambda item: -float(capacities.get(item) or 0))
    battery_tiles = []
    for entity_id in batteries:
        name = device_name(hass, entity_id, "Battery")
        if capacities.get(entity_id):
            name += f", {float(capacities[entity_id]):g} kWh"
        width = 6 if len(batteries) > 1 else 12
        battery_tiles.append(
            _level_tile(entity_id, name, "mdi:home-battery", "green", width)
        )
    car = config.get(CONF_CAR_READY_SOC_ENTITY)
    tiles = {
        "electricity_planner:batteries": battery_tiles,
        "electricity_planner:car": (
            [
                _level_tile(
                    car, device_name(hass, car, "Car"), "mdi:car-electric", "cyan", 12
                )
            ]
            if car
            else []
        ),
    }
    for view in dashboard_config["views"]:
        for section in view.get("sections") or []:
            section["cards"] = [
                new
                for card in section.get("cards") or []
                for new in tiles.get(card.get("type"), [card])
            ]


def _insert_force_cards(node: Any, cards: list[dict[str, Any]]) -> None:
    """Replace every force charge card in a page by its real cards."""
    for value in node.values() if isinstance(node, dict) else node:
        if isinstance(value, (dict, list)):
            _insert_force_cards(value, cards)
    if isinstance(node, list):
        node[:] = [
            new
            for item in node
            for new in (
                copy.deepcopy(cards)
                if isinstance(item, dict) and item.get("type") == FORCE_CARD
                else [item]
            )
        ]


def _append_cards_to_primary_stack(
    dashboard_config: dict[str, Any], appendix_cards: Any
) -> bool:
    """Append extra three-phase cards as their own managed dashboard view."""
    if not isinstance(appendix_cards, list):
        return False

    views = dashboard_config.get("views")
    if not isinstance(views, list):
        return False

    views.append(
        {
            "title": "Three Phase",
            "path": "three-phase",
            "icon": "mdi:transmission-tower",
            "panel": True,
            "cards": [
                {
                    "type": "vertical-stack",
                    "cards": appendix_cards,
                }
            ],
        }
    )
    return True


def _configs_equal(config_a: dict[str, Any], config_b: dict[str, Any]) -> bool:
    """Return True when two dashboard configs are logically equivalent."""
    return json.dumps(config_a, sort_keys=True) == json.dumps(config_b, sort_keys=True)


def _load_template_text(template_filename: str = TEMPLATE_FILENAME) -> str:
    """Synchronously load the bundled dashboard template."""
    try:
        template_path = resources.files(__package__) / template_filename
    except FileNotFoundError:
        return ""

    try:
        return template_path.read_text("utf-8")
    except (FileNotFoundError, OSError):
        return ""


async def _async_load_template_text(
    hass: HomeAssistant, template_filename: str = TEMPLATE_FILENAME
) -> str:
    """Async wrapper for loading the dashboard template without blocking."""
    return await hass.async_add_executor_job(_load_template_text, template_filename)


def _apply_replacements(template: str, replacements: dict[str, str]) -> str:
    """Apply entity replacements to the raw template text."""
    rendered = template
    for placeholder, entity_id in replacements.items():
        rendered = rendered.replace(placeholder, entity_id)
    return rendered
