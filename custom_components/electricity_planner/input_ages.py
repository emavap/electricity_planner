"""Every input in one list: where it comes from, how old it is, how old it may be.

The age counts from the last report, not from the last change. A sensor that never
reports the same value again looks old while it is right. So an old input is only named,
and still counts, until the owner says that old inputs count as missing.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .connections import LOAD_MAX_AGE, METER_MAX_AGE, PEAK_MAX_AGE, settings_of
from .const import (
    CAR_READY_ENTITIES,
    CONF_BATTERY_LEVEL_CHECK_ENTITY,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_CAR_CHARGING_POWER_ENTITY,
    CONF_CURRENT_PRICE_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HIGHEST_PRICE_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_LOWEST_PRICE_ENTITY,
    CONF_MONTHLY_GRID_PEAK_ENTITY,
    CONF_NEXT_PRICE_ENTITY,
    CONF_P1_TARIFF_ENTITY,
    CONF_PHASE_BATTERY_POWER_ENTITY,
    CONF_PHASE_CAR_ENTITY,
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_PHASE_GRID_POWER_ENTITY,
    CONF_PHASE_MODE,
    CONF_PHASE_SOLAR_ENTITY,
    CONF_PHASES,
    CONF_SHARED_BATTERY,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
    CONF_SOLAR_FORECAST_TODAY_ENTITY,
    CONF_SOLAR_PRODUCTION_ENTITY,
    CONF_TRANSPORT_COST_ENTITY,
    PHASE_MODE_THREE,
)
from .private_batteries import LEVEL_MAX_AGE, POWER_MAX_AGE, private_settings

_POWER = timedelta(minutes=5)
_HOUR_PRICE = timedelta(minutes=75)
_DAY_VALUE = timedelta(hours=26)

# None: this input has no age, or its own rules (the car, see car_ready.py).
_MAIN: dict[str, timedelta | None] = {
    CONF_CURRENT_PRICE_ENTITY: _HOUR_PRICE,
    CONF_NEXT_PRICE_ENTITY: _HOUR_PRICE,
    CONF_HIGHEST_PRICE_ENTITY: _DAY_VALUE,
    CONF_LOWEST_PRICE_ENTITY: _DAY_VALUE,
    CONF_GRID_POWER_ENTITY: _POWER,
    CONF_HOUSE_CONSUMPTION_ENTITY: _POWER,
    CONF_SOLAR_PRODUCTION_ENTITY: _POWER,
    CONF_CAR_CHARGING_POWER_ENTITY: _POWER,
    CONF_MONTHLY_GRID_PEAK_ENTITY: PEAK_MAX_AGE,
    CONF_BATTERY_LEVEL_CHECK_ENTITY: LEVEL_MAX_AGE,
    CONF_SOLAR_FORECAST_TODAY_ENTITY: _DAY_VALUE,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW: _DAY_VALUE,
    CONF_P1_TARIFF_ENTITY: None,
    CONF_TRANSPORT_COST_ENTITY: None,
    **dict.fromkeys(CAR_READY_ENTITIES),
}
_BATTERY_LEVEL = timedelta(minutes=15)
_PHASE = (
    CONF_PHASE_SOLAR_ENTITY,
    CONF_PHASE_CONSUMPTION_ENTITY,
    CONF_PHASE_CAR_ENTITY,
    CONF_PHASE_GRID_POWER_ENTITY,
    CONF_PHASE_BATTERY_POWER_ENTITY,
)
_EXTRA: dict[str, timedelta | None] = {
    "grid_power_entity": METER_MAX_AGE,
    "month_peak_entity": PEAK_MAX_AGE,
    "load_entity": LOAD_MAX_AGE,
    "solar_entity": LOAD_MAX_AGE,
    "car_entity": LOAD_MAX_AGE,
    "solar_today_entity": _DAY_VALUE,
    "solar_tomorrow_entity": _DAY_VALUE,
    "inverter_online_entity": None,
    **dict.fromkeys(CAR_READY_ENTITIES),
}
_PRIVATE: dict[str, timedelta | None] = {
    "level_entity": LEVEL_MAX_AGE,
    "power_entity": POWER_MAX_AGE,
    "working_entity": None,
}
_SHARED: dict[str, timedelta | None] = {
    "charge_limit_entity": timedelta(minutes=3),
    "discharge_limit_entity": timedelta(minutes=3),
    "fault_entity": None,
    "main_inverter_online_entity": None,
}


@dataclass(frozen=True)
class Input:
    """One configured input."""

    # What it is for: the setting, with the connection or battery before it.
    use: str
    entity_id: str
    max_age: timedelta | None


def inputs_of(config: Mapping[str, Any]) -> Iterator[Input]:
    """Return every configured input: main, phases, connections and batteries."""
    for key, age in _MAIN.items():
        if entity_id := config.get(key):
            yield Input(key, entity_id, age)
    for entity_id in config.get(CONF_BATTERY_SOC_ENTITIES) or ():
        yield Input(CONF_BATTERY_SOC_ENTITIES, entity_id, _BATTERY_LEVEL)
    if config.get(CONF_PHASE_MODE) == PHASE_MODE_THREE:
        for phase, settings in (config.get(CONF_PHASES) or {}).items():
            for key in _PHASE:
                if entity_id := (settings or {}).get(key):
                    yield Input(f"{phase}: {key}", entity_id, _POWER)
    groups: list[tuple[str, Mapping[str, Any], dict[str, timedelta | None]]] = [
        (str(item["key"]), item, _EXTRA) for item in settings_of(config)
    ]
    groups += [(str(item["key"]), item, _PRIVATE) for item in private_settings(config)]
    shared = config.get(CONF_SHARED_BATTERY)
    if isinstance(shared, Mapping):
        groups.append((CONF_SHARED_BATTERY, shared, _SHARED))
    for name, settings, ages in groups:
        for key, age in ages.items():
            if isinstance(entity_id := settings.get(key), str) and entity_id:
                yield Input(f"{name}: {key}", entity_id, age)


def age_of(hass: Any, entity_id: str, now: datetime) -> timedelta | None:
    """Return the time since the last report; None when that is not known."""
    state = hass.states.get(entity_id)
    reported = getattr(state, "last_reported", None) or getattr(
        state, "last_updated", None
    )
    if not isinstance(reported, datetime):
        return None
    return max(timedelta(), now - dt_util.as_utc(reported))


class InputAges:
    """The ages of all inputs of one planner."""

    def __init__(self, hass: Any, config: Mapping[str, Any]) -> None:
        self._hass = hass
        self._config = config

    def too_old(self, entity_id: str, now: datetime) -> bool:
        """Return whether an input of the main connection is older than it may be.

        An entity with two uses follows the longest age: it is one sensor.
        """
        ages = [i.max_age for i in inputs_of(self._config) if i.entity_id == entity_id]
        if not ages or None in ages:
            return False
        age = age_of(self._hass, entity_id, now)
        return age is not None and age > max(a for a in ages if a is not None)

    def report(self, now: datetime) -> list[dict[str, Any]]:
        """Return every input with its source, value, age and highest age."""
        rows = []
        for item in inputs_of(self._config):
            state = self._hass.states.get(item.entity_id)
            age = age_of(self._hass, item.entity_id, now)
            old = item.max_age is not None and age is not None and age > item.max_age
            rows.append(
                {
                    "use": item.use,
                    "entity_id": item.entity_id,
                    "value": getattr(state, "state", None),
                    "age_s": None if age is None else round(age.total_seconds()),
                    "max_age_s": (
                        None
                        if item.max_age is None
                        else round(item.max_age.total_seconds())
                    ),
                    "old": old,
                }
            )
        return rows

    def old(self, now: datetime) -> list[str]:
        """Return the inputs that are too old, in words."""
        return [
            f"{row['entity_id']} ({row['use']}): {row['age_s'] // 60} min old"
            for row in self.report(now)
            if row["old"]
        ]
