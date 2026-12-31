"""Read the battery levels and the power of sun, house and car."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import (
    BATTERY_CAPACITY_FALLBACK_WEIGHT,
    BATTERY_SOC_DECIMAL_THRESHOLD,
    CONF_BATTERY_CAPACITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_CAR_CHARGING_POWER_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_PHASE_BATTERY_POWER_ENTITY,
    CONF_PHASE_CAR_ENTITY,
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_PHASE_GRID_POWER_ENTITY,
    CONF_PHASE_NAME,
    CONF_PHASE_SOLAR_ENTITY,
    CONF_SOLAR_PRODUCTION_ENTITY,
    DEFAULT_PHASE_NAMES,
    PHASE_IDS,
    PHASE_MODE_THREE,
)

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)


class Readings:
    """Turn the configured sensors into the values that the rules use."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        self._unavailable_batteries_logged: set[str] = set()

    async def _value(self, entity_id: str | None) -> float | None:
        return await self._coordinator._get_state_value(entity_id)

    async def _power(self, entity_id: str | None, signed: bool = False) -> float | None:
        return await self._coordinator._get_power(entity_id, signed)

    async def power(self, data: dict[str, Any]) -> None:
        """Read sun, house and car, per phase with three phases."""
        if self._coordinator.phase_mode == PHASE_MODE_THREE and (
            self._coordinator.phase_configs
        ):
            await self._three_phase_power(data)
        else:
            await self._single_phase_power(data)

    async def battery_levels(self) -> list[dict[str, Any]]:
        """Return the level of every battery; None when it cannot be read.

        A battery without a level stays in the list: the last valid level then
        counts for a short while, so that a dropout does not move the average
        level to the other batteries.
        """
        battery_soc_entities = self._coordinator.config.get(
            CONF_BATTERY_SOC_ENTITIES, []
        )
        battery_soc_values = []

        _LOGGER.debug("Battery SOC entities configured: %s", battery_soc_entities)

        for entity_id in battery_soc_entities:
            soc = await self._value(entity_id)
            state = self._coordinator.hass.states.get(entity_id)
            _LOGGER.debug(
                "Battery entity %s: state=%s, parsed_value=%s",
                entity_id,
                state.state if state else "missing",
                soc,
            )
            if soc is not None:
                self._unavailable_batteries_logged.discard(entity_id)
                # Validate and normalize battery SOC
                unit = getattr(state, "attributes", {}).get("unit_of_measurement")
                if unit != "%" and 0 <= soc <= BATTERY_SOC_DECIMAL_THRESHOLD:
                    # SOC appears to be in decimal format (0-1), convert to percentage
                    _LOGGER.info(
                        "Battery SOC for %s appears to be decimal (%.3f), converting to percentage (%.1f%%)",
                        entity_id,
                        soc,
                        soc * 100,
                    )
                    soc = soc * 100
                elif not 0 <= soc <= 100:
                    # SOC is outside valid range
                    _LOGGER.error(
                        "Invalid battery SOC value for %s: %.2f (expected 0-100%%), excluding from calculations",
                        entity_id,
                        soc,
                    )
                    battery_soc_values.append({"entity_id": entity_id, "soc": None})
                    continue

                battery_soc_values.append({"entity_id": entity_id, "soc": soc})
            else:
                # Emit a placeholder rather than dropping the battery outright.
                # BatteryAnalysisCalculator can then substitute this battery's
                # last valid reading for a short while, so a transient sensor
                # dropout does not silently re-weight the fleet average onto the
                # remaining batteries and flip charging decisions.
                _LOGGER.log(
                    (
                        logging.DEBUG
                        if entity_id in self._unavailable_batteries_logged
                        else logging.WARNING
                    ),
                    "Battery entity %s is unavailable - holding last known SOC if recent",
                    entity_id,
                )
                self._unavailable_batteries_logged.add(entity_id)
                battery_soc_values.append({"entity_id": entity_id, "soc": None})
        return battery_soc_values

    def battery_details(
        self, data: dict[str, Any], battery_soc_values: list[dict[str, Any]]
    ) -> None:
        """Add capacity and phases to every battery (also without three phases)."""
        battery_capacities_cfg = self._coordinator.config.get(
            CONF_BATTERY_CAPACITIES, {}
        )
        phase_capacity_map: dict[str, float] = {phase_id: 0.0 for phase_id in PHASE_IDS}
        phase_batteries: dict[str, list[dict[str, Any]]] = {
            phase_id: [] for phase_id in PHASE_IDS
        }
        battery_details: list[dict[str, Any]] = []

        default_phase = PHASE_IDS[0]
        for battery in battery_soc_values:
            entity_id = battery["entity_id"]
            assigned_phases = self._coordinator.battery_phase_assignments.get(entity_id)
            if assigned_phases:
                valid_phases = [
                    phase for phase in assigned_phases if phase in PHASE_IDS
                ]
                assigned_phases = valid_phases or [default_phase]
            else:
                assigned_phases = [default_phase]

            capacity = battery_capacities_cfg.get(entity_id)
            if capacity is None or capacity <= 0:
                _LOGGER.warning(
                    "Battery capacity not configured or invalid for %s - using fallback weight %.1f kWh. "
                    "Configure capacity in integration options for accurate weighted SOC calculations.",
                    entity_id,
                    BATTERY_CAPACITY_FALLBACK_WEIGHT,
                )
                capacity = BATTERY_CAPACITY_FALLBACK_WEIGHT  # fallback weight when capacity not provided

            battery_entry = {
                "entity_id": entity_id,
                "soc": battery["soc"],
                "capacity": capacity,
                "phases": assigned_phases,
            }
            battery_details.append(battery_entry)

            phase_share = (
                (capacity or 0) / len(assigned_phases) if assigned_phases else 0
            )
            for phase_id in assigned_phases:
                phase_capacity_map.setdefault(phase_id, 0.0)
                phase_capacity_map[phase_id] += phase_share
                phase_batteries.setdefault(phase_id, []).append(dict(battery_entry))

        data["battery_details"] = battery_details
        data["phase_capacity_map"] = phase_capacity_map
        data["phase_batteries"] = phase_batteries

    async def _three_phase_power(self, data: dict[str, Any]) -> None:
        """Read sun, house and car per phase, and add them up."""
        phase_details: dict[str, Any] = {}
        total_solar_value = 0.0
        total_consumption_value = 0.0
        total_car_value = 0.0
        solar_present = False
        consumption_present = False
        consumption_missing = False
        car_present = False

        for phase_id in PHASE_IDS:
            phase_config = self._coordinator.phase_configs.get(phase_id)
            if not phase_config:
                continue

            phase_name = phase_config.get(
                CONF_PHASE_NAME, DEFAULT_PHASE_NAMES.get(phase_id, phase_id)
            )

            # Solar: Read actual per-phase production from sensor
            solar_entity = phase_config.get(CONF_PHASE_SOLAR_ENTITY)
            solar_val = await self._power(solar_entity)

            if solar_val is not None and solar_val > 0:
                solar_present = True
                total_solar_value += solar_val

            # Consumption: from per-phase sensor (required)
            consumption_entity = phase_config.get(CONF_PHASE_CONSUMPTION_ENTITY)
            consumption_val = await self._power(consumption_entity)
            if consumption_val is not None:
                consumption_present = True
                total_consumption_value += consumption_val
            elif consumption_entity:
                consumption_missing = True

            # Car: from per-phase sensor (optional)
            car_entity = phase_config.get(CONF_PHASE_CAR_ENTITY)
            car_val = await self._power(car_entity)
            if car_val is not None:
                car_present = True
                total_car_value += car_val

            # Grid power: from per-phase sensor (optional, positive = import)
            grid_power_entity = phase_config.get(CONF_PHASE_GRID_POWER_ENTITY)
            grid_power_val = await self._power(grid_power_entity, signed=True)

            # Battery power: from per-phase sensor (optional, negative = charging)
            battery_power_entity = phase_config.get(CONF_PHASE_BATTERY_POWER_ENTITY)
            battery_power_val = await self._power(battery_power_entity, signed=True)

            # Calculate phase surplus - consistent with single-phase mode
            # Allow solar_val to be 0 (not just > 0)
            phase_surplus = None
            if solar_val is not None and consumption_val is not None:
                phase_surplus = max(0, solar_val - consumption_val)

            phase_details[phase_id] = {
                "name": phase_name,
                "solar_production": solar_val,
                "house_consumption": consumption_val,
                "car_charging_power": car_val,
                "grid_power": grid_power_val,
                "battery_power": battery_power_val,  # Actual battery power (W, negative = charging)
                "solar_surplus": phase_surplus,
                "has_car_sensor": car_entity is not None,
                "has_grid_power_sensor": grid_power_entity is not None,
                "has_battery_power_sensor": battery_power_entity is not None,
            }

        if consumption_missing:
            data["house_consumption_incomplete"] = True
        if phase_details:
            data["phase_details"] = phase_details
            _LOGGER.debug("Per-phase power snapshot: %s", phase_details)

        data["solar_production"] = total_solar_value if solar_present else None
        data["house_consumption"] = (
            total_consumption_value if consumption_present else None
        )

        if car_present:
            data["car_charging_power"] = total_car_value
        else:
            data["car_charging_power"] = await self._power(
                self._coordinator.config.get(CONF_CAR_CHARGING_POWER_ENTITY)
            )

        solar_total = data["solar_production"] or 0
        consumption_total = data["house_consumption"] or 0
        # With a configured load sensor missing, the total is too low and the
        # difference would be claimed as surplus that may not exist.
        data["solar_surplus"] = (
            0 if consumption_missing else max(0, solar_total - consumption_total)
        )
        _LOGGER.debug(
            "Aggregated power totals: solar=%sW, consumption=%sW, surplus=%sW",
            data["solar_production"],
            data["house_consumption"],
            data["solar_surplus"],
        )

    async def _single_phase_power(self, data: dict[str, Any]) -> None:
        """Read sun, house and car."""
        solar_production = await self._power(
            self._coordinator.config.get(CONF_SOLAR_PRODUCTION_ENTITY)
        )
        house_consumption = await self._power(
            self._coordinator.config.get(CONF_HOUSE_CONSUMPTION_ENTITY)
        )
        if solar_production and self._is_night():
            # A reading that stands still after sunset is no sun.
            solar_production = 0.0

        data["solar_production"] = solar_production
        data["house_consumption"] = house_consumption

        if solar_production is not None and house_consumption is not None:
            data["solar_surplus"] = max(0, solar_production - house_consumption)
        elif solar_production is not None and not self._coordinator.config.get(
            CONF_HOUSE_CONSUMPTION_ENTITY
        ):
            # No load sensor configured at all.  A configured sensor without
            # a reading means the surplus is unknown and counts as zero.
            data["solar_surplus"] = solar_production
        else:
            data["solar_surplus"] = 0

        _LOGGER.debug(
            "Solar production: %sW, house consumption: %sW, available surplus: %sW",
            solar_production,
            house_consumption,
            data["solar_surplus"],
        )

        data["car_charging_power"] = self._coordinator.car_session.bridge_power(
            await self._power(
                self._coordinator.config.get(CONF_CAR_CHARGING_POWER_ENTITY)
            )
        )

    def _is_night(self) -> bool:
        """Return whether the sun is down for certain: an hour of margin."""
        now = dt_util.utcnow()
        try:
            day = dt_util.as_local(now).date()
            rise = get_astral_event_date(self._coordinator.hass, "sunrise", day)
            down = get_astral_event_date(self._coordinator.hass, "sunset", day)
        except Exception as err:
            _LOGGER.debug("Sunrise and sunset unavailable: %s", err)
            return False
        if rise is None or down is None or rise >= down:
            return False
        margin = timedelta(hours=1)
        return now < rise - margin or now > down + margin
