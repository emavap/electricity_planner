"""Managed Lovelace dashboard support for Electricity Planner.

Each config entry gets its own Lovelace dashboard stored in Home Assistant's
storage-backed collection. The dashboard mirrors the bundled YAML template but
is rewritten with the entity ids that the user actually configured, so every
installation gets a working view without manual edits.

The first page is drawn with the HACS card button-card and the page with the price
charts with apexcharts-card. Where one of them is not installed, cards of Home
Assistant itself take its place.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import voluptuous as vol
import yaml
from homeassistant.components import frontend
from homeassistant.components.lovelace import const as ll_const
from homeassistant.components.lovelace import dashboard as ll_dashboard
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from . import both_houses, shared_page
from .const import (
    CONF_ARBITRAGE_DEGRADATION_COST,
    CONF_ARBITRAGE_MINIMUM_PROFIT,
    CONF_ARBITRAGE_ROUND_TRIP_EFFICIENCY,
    CONF_BATTERY_CAPACITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_CAR_CHARGING_POWER_ENTITY,
    CONF_CAR_READY_SOC_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_NORDPOOL_CONFIG_ENTRY,
    CONF_PHASE_CAR_ENTITY,
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_PHASE_GRID_POWER_ENTITY,
    CONF_PHASE_MODE,
    CONF_PHASE_SOLAR_ENTITY,
    CONF_PHASES,
    CONF_SOLAR_PRODUCTION_ENTITY,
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
MANAGED_VERSION = 43  # Since when it counts, waiting for prices, prices as steps
TEMPLATE_FILENAME = "dashboard_template.yaml"
THREE_PHASE_APPENDIX_FILENAME = "dashboard_template_3phase_appendix.yaml"
FORCE_FILENAME = "dashboard_template_force.yaml"
FORCE_CARD = "electricity_planner:force"
VISUAL_FILENAME = "dashboard_template_visual.yaml"
STANDARD_FILENAME = "dashboard_template_standard.yaml"
FIRST_PAGE_CARD = "electricity_planner:first_page"
PRICES_CARD = "electricity_planner:prices"
# Stands in the templates for the address of this dashboard.
URL_PLACEHOLDER = "electricity_planner_url"
# Stands there for the id of the config entry, in the actions of this integration.
ENTRY_PLACEHOLDER = "electricity_planner_entry"
BUTTON_CARD = "button-card"
APEXCHARTS_CARD = "apexcharts-card"
# Integrations whose battery power is known to be above zero while charging.
CHARGING_IS_POSITIVE = ("huawei_solar", "victron_gx")
CREATED_KEY = "dashboard_created"
# Longer names of batteries do not fit beside the picture on a phone.
NAME_LENGTH = 10

ENTITY_WAIT_TIMEOUT = 30
ENTITY_WAIT_INTERVAL = 1.0
ENTITY_MAP_RETRY_DELAY_SECONDS = 10
ENTITY_MAP_MAX_RETRIES = 6

PENDING_SET_KEY = "dashboard_pending"
LOCK_KEY = "dashboard_lock"
URLS_KEY = "dashboard_urls"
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
    EntityReference("switch.electricity_planner_battery_rest", "battery_rest"),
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
        "sensor.electricity_planner_diagnostics_monitoring_buy_vat_multiplier",
        "buy_vat_multiplier",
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
    """Create or update the managed dashboard for the given config entry.

    One at a time: each run reads the list of all dashboards and writes it back.
    """
    async with hass.data.setdefault(DOMAIN, {}).setdefault(LOCK_KEY, asyncio.Lock()):
        await _async_write_dashboard(hass, entry)


async def _async_write_dashboard(hass: HomeAssistant, entry) -> None:
    """Build the dashboard and store it."""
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

    installed = await _installed_cards(hass)
    template_text = await _async_load_template_text(hass, TEMPLATE_FILENAME)
    if not template_text:
        _LOGGER.error(
            "Dashboard template %s missing; skipping creation", TEMPLATE_FILENAME
        )
        return

    _LOGGER.debug(
        "Dashboard template loaded successfully (%d chars)", len(template_text)
    )

    url_path = _dashboard_url_path(entry, hass, handles.dashboards)
    hass.data.setdefault(DOMAIN, {}).setdefault(URLS_KEY, {})[entry.entry_id] = url_path
    replacements = _build_replacements(entry, entity_map)
    replacements[URL_PLACEHOLDER] = url_path
    replacements[ENTRY_PLACEHOLDER] = entry.entry_id
    _LOGGER.debug("Built %d entity replacements", len(replacements))
    unresolved_placeholders = _find_unresolved_placeholders(template_text, replacements)
    rendered_template = _apply_replacements(template_text, replacements)
    if len(_entry_config(entry).get(CONF_BATTERY_SOC_ENTITIES) or []) == 2:
        rendered_template = rendered_template.replace(
            "all batteries together", "both batteries together"
        )
    if _entry_config(entry).get(CONF_NORDPOOL_CONFIG_ENTRY):
        rendered_template = rendered_template.replace(
            "Not known. Is Nord Pool chosen in the settings of this integration?",
            "Waiting for prices.",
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

    standard, missing = await _async_load_page(hass, STANDARD_FILENAME, replacements)
    first_page = standard.get("cards") or []
    if BUTTON_CARD in installed:
        visual, missing_visual = await _async_load_page(
            hass, VISUAL_FILENAME, replacements
        )
        if _is_drawn_page(visual):
            missing = missing_visual
            _add_devices(hass, entry, visual["button_card_templates"])
            dashboard_config["button_card_templates"] = visual["button_card_templates"]
            first_page = visual["cards"]
        else:
            _LOGGER.error("The drawn first page is not usable; using standard cards")
    _replace_cards(dashboard_config, FIRST_PAGE_CARD, first_page)
    if APEXCHARTS_CARD not in installed:
        _replace_charts(dashboard_config)
    _replace_cards(dashboard_config, PRICES_CARD, standard.get("prices") or [])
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

    force, missing_force = await _async_load_page(hass, FORCE_FILENAME, replacements)
    _replace_cards(dashboard_config, FORCE_CARD, force.get("cards") or [])
    missing = sorted({*missing, *missing_force})

    if problem := _page_problem(dashboard_config):
        _LOGGER.error("Dashboard not saved, the present one stays: %s", problem)
        return

    dashboard_config[MANAGED_KEY] = {
        "entry_id": entry.entry_id,
        "version": MANAGED_VERSION,
    }
    shown = await both_houses.async_show(
        hass,
        entry,
        dashboard_config,
        _async_load_template_text,
        lambda text: _apply_replacements(text, replacements),
        _page_problem,
    )
    await shared_page.async_add_view(
        hass, entry, dashboard_config, _async_load_template_text, MANAGED_KEY, shown
    )
    if missing:
        # Saved without these buttons; complete as soon as they are registered.
        _schedule_entity_map_retry(
            hass, entry, f"cards left out, no own entity: {', '.join(missing)}"
        )
    else:
        _clear_entity_map_retry_state(hass, entry.entry_id)

    _LOGGER.debug("Dashboard URL path: %s", url_path)

    try:
        storage = await _ensure_dashboard_record(hass, handles, entry, url_path)
    except Exception as err:
        _LOGGER.error("Exception in _ensure_dashboard_record: %s", err, exc_info=True)
        return

    if storage is None:
        _LOGGER.error("No dashboard of this entry to write to; nothing is changed")
        return

    _LOGGER.info("Dashboard record created successfully, storage: %s", type(storage))
    await _write_dashboard_list(handles.collection)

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

    urls = (hass.data.get(DOMAIN) or {}).get(URLS_KEY, {})
    url_path = urls.pop(entry.entry_id, None) or _dashboard_url_path(entry, hass)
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


async def _write_dashboard_list(collection: Any) -> None:
    """Write the list of dashboards now, not in some seconds.

    The next run reads it from storage; a late write of this one would also undo
    what that run added.
    """
    store = getattr(collection, "store", None)
    data = getattr(collection, "_data_to_save", None)
    if store is not None and data is not None:
        await store.async_save(data())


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
        _LOGGER.error("Failed to access collection.data: %s", err, exc_info=True)
        return None

    for item in collection_data.values():
        if item.get(ll_const.CONF_URL_PATH) == url_path:
            dashboard_item = item
            existing_item_id = item.get("id")
            _LOGGER.debug("Found existing dashboard item with id=%s", existing_item_id)
            break

    present = handles.dashboards.get(url_path)
    if (dashboard_item or present) and not await _is_own_dashboard(
        hass, entry, url_path, dashboard_item, present
    ):
        _LOGGER.error(
            "The dashboard %s was not made by this entry, or cannot be read. It is not "
            "changed. Remove or rename it to get the dashboard of the planner",
            url_path,
        )
        return None

    if dashboard_item is None:
        try:
            _LOGGER.debug(
                "Creating new dashboard with url_path=%s, title=%s", url_path, title
            )
            _LOGGER.debug("Create data: %s", create_data)
            dashboard_item = await handles.collection.async_create_item(create_data)
            existing_item_id = dashboard_item.get("id")
            hass.data.setdefault(DOMAIN, {}).setdefault(CREATED_KEY, set()).add(
                url_path
            )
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


async def _is_own_dashboard(
    hass: HomeAssistant, entry, url_path: str, item: dict[str, Any] | None, present: Any
) -> bool:
    """Return whether the stored dashboard carries the mark of this entry.

    An empty one is only ours when it was created since Home Assistant started.
    """
    if present is None and item is not None:
        present = ll_dashboard.LovelaceStorage(hass, item)
    try:
        config = await present.async_load(False)
    except ll_dashboard.ConfigNotFound:
        return url_path in (hass.data.get(DOMAIN) or {}).get(CREATED_KEY, ())
    except (HomeAssistantError, OSError, ValueError) as error:
        _LOGGER.warning("Unable to read the dashboard %s: %s", url_path, error)
        return False
    mark = config.get(MANAGED_KEY) if isinstance(config, dict) else None
    return isinstance(mark, dict) and mark.get("entry_id") == entry.entry_id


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
        return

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
        _LOGGER.error("Failed to register dashboard panel for %s: %s", url_path, err)


def _unregister_dashboard_panel(hass: HomeAssistant, url_path: str) -> None:
    """Remove the dashboard frontend panel when the entry unloads."""
    try:
        frontend.async_remove_panel(hass, url_path)
        _LOGGER.debug("Removed frontend panel for %s", url_path)
    except ValueError:
        _LOGGER.debug("Panel removal skipped for %s (not registered)", url_path)
    except Exception as err:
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


def _dashboard_url_path(entry, hass: HomeAssistant | None = None, present=()) -> str:
    """Return a deterministic dashboard URL path for the entry.

    The start of an entry id is the time it was made, so two planners with the
    same title, added within minutes, would share a path. The later one then takes
    the end of its id, and keeps it when the first is removed.
    """
    slug = slugify(entry.title or "") or "planner"
    path = f"electricity-planner-{slug}-{entry.entry_id[:6]}"
    if getattr(hass, "config_entries", None) is None:
        return path
    other = f"electricity-planner-{slug}-{entry.entry_id[-6:].lower()}"
    if other in present:
        return other
    for item in hass.config_entries.async_entries(DOMAIN):
        if item.entry_id == entry.entry_id:
            break
        if _dashboard_url_path(item) == path:
            return other
    return path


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


def _level_words(tiles: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a table of names and levels, in whole percents as on the first page."""
    rows = []
    for tile in tiles:
        name = re.sub(r"[<>&{}|]", "", tile["name"])
        level = f"states('{tile['entity']}')"
        rows.append(
            f"| {name} | {{{{ ({level} | float | round | int) ~ '%' "
            f"if is_number({level}) else '--' }}}} |"
        )
    return {
        "type": "markdown",
        "content": "\n".join([*rows[:1], "|:--|--:|", *rows[1:]]),
    }


def _add_device_cards(
    hass: HomeAssistant, entry, dashboard_config: dict[str, Any]
) -> None:
    """Put tiles of the configured batteries and car in place of the markers."""
    config = _entry_config(entry)
    capacities = config.get(CONF_BATTERY_CAPACITIES) or {}
    batteries = _sorted_batteries(config)
    battery_tiles = []
    for entity_id in batteries:
        name = device_name(hass, entity_id, "Battery")
        if capacities.get(entity_id):
            name += f", {float(capacities[entity_id]):g} kWh"
        width = 6 if len(batteries) > 1 else 12
        battery_tiles.append(
            _level_tile(entity_id, name, "mdi:battery-medium", "teal", width)
        )
    car = config.get(CONF_CAR_READY_SOC_ENTITY)
    flows = (
        (CONF_SOLAR_PRODUCTION_ENTITY, "Sun", "mdi:white-balance-sunny", "orange"),
        (CONF_GRID_POWER_ENTITY, "Grid", "mdi:transmission-tower", "blue"),
        (CONF_HOUSE_CONSUMPTION_ENTITY, "House", "mdi:home", "grey"),
        (CONF_CAR_CHARGING_POWER_ENTITY, "Car", "mdi:car-electric", "purple"),
    )
    tiles = {
        "electricity_planner:flows": [
            {
                "type": "tile",
                "entity": config[key],
                "name": name,
                "icon": icon,
                "color": color,
                "grid_options": {"columns": 6, "rows": 1},
            }
            for key, name, icon, color in flows
            if config.get(key)
        ],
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
    # A tile shows the decimals of its sensor; the words of the page Why do not.
    levels = {
        key: [_level_words(tiles[key])] if tiles[key] else []
        for key in ("electricity_planner:batteries", "electricity_planner:car")
    }
    for view in dashboard_config["views"]:
        cards = {**tiles, **levels} if view.get("path") == "why" else tiles
        for section in view.get("sections") or []:
            section["cards"] = [
                new
                for card in section.get("cards") or []
                for new in cards.get(card.get("type"), [card])
            ]


def _battery_power_entity(hass: HomeAssistant, soc_entity: str) -> str | None:
    """Return the power sensor on the same device as a battery level, when clear."""
    registry = er.async_get(hass)
    level = registry.async_get(soc_entity)
    if level is None or not level.device_id:
        return None
    found = [
        item.entity_id
        for item in er.async_entries_for_device(registry, level.device_id)
        if item.domain == "sensor"
        and (item.device_class or item.original_device_class) == "power"
        and re.search(r"(battery|charge_discharge)_power$", item.unique_id)
        and not re.search(r"max|limit|rated", item.unique_id)
    ]
    return found[0] if len(found) == 1 else None


def _battery_names(hass: HomeAssistant, entities: list[str]) -> list[str]:
    """Return short names, all different: your own name of the device, else its brand."""
    short = []
    for entity_id in entities:
        level = er.async_get(hass).async_get(entity_id)
        device = (
            dr.async_get(hass).async_get(level.device_id)
            if level and level.device_id
            else None
        )
        brand = str((device and device.manufacturer) or "").split()
        name = ""
        for found in (device and device.name_by_user, brand[0] if brand else ""):
            name = name or " ".join(re.sub(r"[<>&]", "", str(found or "")).split())
        name = name or device_name(hass, entity_id, "Battery")
        if len(name) > NAME_LENGTH:
            words = name[: NAME_LENGTH + 1].rsplit(" ", 1)[0].strip()
            name = words if len(words) <= NAME_LENGTH else f"{name[:NAME_LENGTH - 1]}…"
        short.append(name)
    # Names that are the same get the first number that makes them different.
    names: list[str] = []
    for name in short:
        number, label = 0, name
        while (
            label in names
            or (number == 0 and short.count(name) > 1)
            or (number and label in short)
        ):
            number += 1
            label = f"{name[:NAME_LENGTH - 1 - len(str(number))].strip()} {number}"
        names.append(label)
    return names


def _power_sign(hass: HomeAssistant, entity_id: str | None) -> int | None:
    """Return 1 when above zero is known to mean charging, else None."""
    found = er.async_get(hass).async_get(entity_id) if entity_id else None
    return 1 if found and found.platform in CHARGING_IS_POSITIVE else None


def _power_sources(config: dict[str, Any]) -> dict[str, list[str]]:
    """Return the configured power sensors, of the house or of its phases."""
    if (config.get(CONF_PHASE_MODE) or PHASE_MODE_SINGLE) == PHASE_MODE_THREE:
        parts = [part or {} for part in (config.get(CONF_PHASES) or {}).values()]
        keys = (
            ("sun", CONF_PHASE_SOLAR_ENTITY),
            ("house", CONF_PHASE_CONSUMPTION_ENTITY),
            ("grid", CONF_PHASE_GRID_POWER_ENTITY),
            ("car", CONF_PHASE_CAR_ENTITY),
        )
    else:
        parts = [config]
        keys = (
            ("sun", CONF_SOLAR_PRODUCTION_ENTITY),
            ("house", CONF_HOUSE_CONSUMPTION_ENTITY),
            ("grid", CONF_GRID_POWER_ENTITY),
            ("car", CONF_CAR_CHARGING_POWER_ENTITY),
        )
    return {
        name: [part[key] for part in parts if isinstance(part.get(key), str)]
        for name, key in keys
    }


def _sorted_batteries(config: dict[str, Any]) -> list[str]:
    """Return the battery level sensors, the largest battery first."""
    capacities = config.get(CONF_BATTERY_CAPACITIES) or {}
    return sorted(
        config.get(CONF_BATTERY_SOC_ENTITIES) or [],
        key=lambda item: -float(capacities.get(item) or 0),
    )


def _add_devices(hass: HomeAssistant, entry, templates: dict[str, Any]) -> None:
    """Tell the drawn cards which batteries and car there are."""
    config = _entry_config(entry)
    car = config.get(CONF_CAR_READY_SOC_ENTITY)
    batteries: list[dict[str, Any]] = []
    for entity_id in _sorted_batteries(config):
        power = _battery_power_entity(hass, entity_id)
        batteries.append(
            {
                "soc": entity_id,
                "power": power,
                "sign": _power_sign(hass, power),
            }
        )
    for battery, name in zip(
        batteries, _battery_names(hass, [item["soc"] for item in batteries])
    ):
        battery["name"] = name
    sources = _power_sources(config)
    base = templates["electricity_planner"]
    base["variables"].update(batteries=batteries, car=car, sources=sources)
    used = [battery[key] for battery in batteries for key in ("soc", "power")]
    used += [car, *(item for items in sources.values() for item in items)]
    base["triggers_update"] += [item for item in used if item]


async def _installed_cards(hass: HomeAssistant) -> set[str]:
    """Return which of the two HACS cards this Home Assistant loads."""
    data: Any = hass.data.get(getattr(ll_const, "LOVELACE_DATA", "lovelace"))
    try:
        resources = data.resources
        # Also loads the list when nobody asked for it yet.
        await resources.async_get_info()
        urls = [str(item.get("url")) for item in resources.async_items() or []]
    except (AttributeError, KeyError, HomeAssistantError) as err:
        _LOGGER.debug("Installed cards not known, standard cards used: %s", err)
        return set()
    paths = [url.split("?")[0] for url in urls]
    gone = await hass.async_add_executor_job(_missing_files, hass.config.path(), paths)
    return {
        card
        for card in (BUTTON_CARD, APEXCHARTS_CARD)
        if any(
            path.rsplit("/", 1)[-1].startswith(card) and path not in gone
            for path in paths
        )
    }


def _missing_files(config_dir: str, paths: list[str]) -> set[str]:
    """Return the resources in the folder www whose file does not exist."""
    gone = set()
    for path in paths:
        for prefix, folder in (("/local/", "www"), ("/hacsfiles/", "www/community")):
            if path.startswith(prefix):
                file = Path(config_dir, folder, path.removeprefix(prefix))
                if not file.is_file() and not Path(f"{file}.gz").is_file():
                    gone.add(path)
    return gone


def _is_card(card: Any) -> bool:
    return isinstance(card, dict) and isinstance(card.get("type"), str)


def _is_drawn_page(page: dict[str, Any]) -> bool:
    """Return whether the drawn first page is complete enough to be used."""
    cards, templates = page.get("cards"), page.get("button_card_templates")
    if not isinstance(cards, list) or not isinstance(templates, dict):
        return False
    base = templates.get("electricity_planner")
    return (
        isinstance(base, dict)
        and isinstance(base.get("variables"), dict)
        and isinstance(base.get("triggers_update"), list)
        and all(_is_card(card) for card in cards)
        # The decision and at least one more picture, not only buttons.
        and sum("body" in (card.get("custom_fields") or {}) for card in cards) >= 2
        and all(card.get("template") in templates for card in cards)
    )


def _page_problem(dashboard_config: dict[str, Any]) -> str | None:
    """Return why this dashboard must not be saved, or None."""
    views = dashboard_config.get("views")
    if not isinstance(views, list) or not views or not isinstance(views[0], dict):
        return "it has no pages"
    cards = list(views[0].get("cards") or [])
    for section in views[0].get("sections") or []:
        cards += section.get("cards") or []
    if not cards or not all(isinstance(card, dict) for card in cards):
        return "its first page is empty"
    if '"type": "electricity_planner:' in json.dumps(dashboard_config):
        return "a card is not filled in"
    return None


def _replace_charts(dashboard_config: dict[str, Any]) -> None:
    """Put one simple price chart in place of all charts of apexcharts-card."""
    placed = False
    for view in dashboard_config["views"]:
        for section in view.get("sections") or []:
            cards = []
            for card in section.get("cards") or []:
                if card.get("type") != f"custom:{APEXCHARTS_CARD}":
                    cards.append(card)
                elif not placed:
                    placed = True
                    cards.append({"type": PRICES_CARD})
            section["cards"] = cards
        if view.get("sections"):
            view["sections"] = [item for item in view["sections"] if item["cards"]]


def _replace_cards(node: Any, marker: str, cards: list[dict[str, Any]]) -> None:
    """Replace every card with this type in a page by its real cards."""
    for value in node.values() if isinstance(node, dict) else node:
        if isinstance(value, (dict, list)):
            _replace_cards(value, marker, cards)
    if isinstance(node, list):
        node[:] = [
            new
            for item in node
            for new in (
                copy.deepcopy(cards)
                if isinstance(item, dict) and item.get("type") == marker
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


async def _async_load_page(
    hass: HomeAssistant, template_filename: str, replacements: dict[str, str]
) -> tuple[dict[str, Any], list[str]]:
    """Return a bundled part of the dashboard, with only entities of this entry.

    A card that needs an entity which this entry does not have is left out: its
    placeholder could be the real entity of another entry. Those are named too.
    """
    text = await _async_load_template_text(hass, template_filename)
    missing = _find_unresolved_placeholders(text, replacements)
    try:
        page = yaml.safe_load(_apply_replacements(text, replacements))
    except yaml.YAMLError as error:
        _LOGGER.error("Failed to parse %s: %s", template_filename, error)
        return {}, missing
    if isinstance(page, list):
        page = {"cards": page}
    if not isinstance(page, dict):
        return {}, missing
    for key, value in page.items():
        if isinstance(value, list):
            page[key] = [
                card
                for card in value
                if not any(item in json.dumps(card) for item in missing)
            ]
    return page, missing


def _apply_replacements(template: str, replacements: dict[str, str]) -> str:
    """Apply entity replacements to the raw template text."""
    rendered = template
    for placeholder, entity_id in replacements.items():
        rendered = rendered.replace(placeholder, entity_id)
    return rendered
