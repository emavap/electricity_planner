"""Settings pages for a second connection that is only a meter.

Opened from the first page of the settings. They store nothing but that connection, in
the entry as it is at the moment of saving.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import voluptuous as vol
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.util import slugify

from .connection_flow import _any_number, _choice, _watt, contract_errors
from .connections import (
    DAY_NIGHT,
    DYNAMIC,
    FIXED,
    FROM_SENSOR,
    MONTHLY,
    meters_of,
    stored_connections,
    targets_of,
)
from .const import CONF_EXTRA_CONNECTIONS, CONF_ONLY_METER, DEFAULT_MAX_GRID_POWER
from .inputs import _FACTORS
from .site import MAIN_CONNECTION, site_from_config

_NEW = "new"
_TEXT = selector.TextSelector()
_DATE = selector.DateSelector()
_SWITCH = selector.BooleanSelector()
_DOMAINS = ["sensor", "input_number", "number"]
_SENSOR = selector.EntitySelector(selector.EntitySelectorConfig(domain=_DOMAINS))
_SENSORS = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=_DOMAINS, multiple=True)
)
_TYPES = {
    FROM_SENSOR: "Whole price from a sensor or helper, everything included",
    MONTHLY: "Monthly price: index of a sensor x multiplier + offset",
    FIXED: "Fixed price",
    DAY_NIGHT: "Day and night price",
    DYNAMIC: "Hourly price: exchange price x multiplier + offset",
}
# Per type: the fields that count, with their default. None: optional; ...: needed.
_COSTS = {"grid_day": 0.0, "grid_night": None, "vat": ...}
_PRICE_FIELDS: dict[str, dict[str, Any]] = {
    FROM_SENSOR: {"price_entity": ...},
    MONTHLY: {"price_entity": ..., "multiplier": 1.0, "offset": 0.0, **_COSTS},
    FIXED: {"day": ..., **_COSTS},
    DAY_NIGHT: {"day": ..., "night": ..., **_COSTS},
    DYNAMIC: {"multiplier": 1.0, "offset": 0.0, **_COSTS},
}


def _field(key: str, default: Any, values: Mapping[str, Any]) -> Any:
    value = values.get(key)
    if default is ... or default is None:
        kind = vol.Optional if default is None else vol.Required
        return kind(key, description={"suggested_value": value})
    return vol.Required(key, default=default if value is None else value)


class MeterPages:
    """The pages; mixed into the options flow."""

    hass: Any
    data: dict[str, Any]
    _entry: Any
    _meter: dict[str, Any]
    _contract: dict[str, Any]
    _meter_contracts_left: list[dict[str, Any]]

    async def async_step_meters(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose a meter to change, or a new one. Without one: a new one at once."""
        known = {str(item["key"]): dict(item) for item in meters_of(self._entry)}
        if user_input is not None or not known:
            self._meter = known.get((user_input or {}).get("connection"), {})
            return await self.async_step_meter()
        options = [
            *({"value": k, "label": i.get("name") or k} for k, i in known.items()),
            {"value": _NEW, "label": "Add a connection"},
        ]
        first = options[0]["value"]
        schema = {vol.Required("connection", default=first): _choice(options)}
        return self.async_show_form(step_id="meters", data_schema=vol.Schema(schema))

    async def async_step_meter(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set the name, the sensors and the limit."""
        errors: dict[str, str] = {}
        values = self._meter
        if user_input is not None:
            if user_input.get("remove") and values.get("key"):
                return self._save(None)
            values = {
                "key": values.get("key"),
                CONF_ONLY_METER: True,
                "contracts": values.get("contracts") or [],
                "name": str(user_input.get("name") or "").strip(),
                "grid_power_entity": user_input.get("grid_power_entity"),
                "import_is_negative": user_input.get("import_is_negative") is True,
                "energy_entities": list(user_input.get("energy_entities") or []),
                "max_grid_power": user_input.get(
                    "max_grid_power", DEFAULT_MAX_GRID_POWER
                ),
            }
            if self._asks_first_name():
                name = str(user_input.get("first_name") or "").strip()
            else:
                name = self._meter.get("first_name")
            if name:
                values["first_name"] = name
            errors = self._check_meter(values)
            if not errors:
                self._meter_contracts_left = [dict(c) for c in values["contracts"]]
                self._meter = {**values, "contracts": []}
                return await self.async_step_meter_contract()
        fields: dict[Any, Any] = {
            vol.Required("name", default=values.get("name", "")): _TEXT,
            _field("grid_power_entity", ..., values): _SENSOR,
            _field("import_is_negative", False, values): _SWITCH,
            _field("energy_entities", None, values): _SENSORS,
            _field("max_grid_power", DEFAULT_MAX_GRID_POWER, values): _watt(
                1000, 50000
            ),
        }
        if self._asks_first_name():
            name = values.get("first_name")
            if user_input is None and not name:
                stored = (meter.get("first_name") for meter in meters_of(self._entry))
                name = next(filter(None, stored), None)
            described = {"suggested_value": name}
            fields[vol.Optional("first_name", description=described)] = _TEXT
        if values.get("key"):
            fields[vol.Optional("remove", default=False)] = _SWITCH
        return self.async_show_form(
            step_id="meter", data_schema=vol.Schema(fields), errors=errors
        )

    def _asks_first_name(self) -> bool:
        """Return whether the first house has no name in the shared targets yet."""
        house = targets_of(self._entry).get("first")
        name = house.get("name") if isinstance(house, Mapping) else None
        return not str(name or "").strip()

    def _wrong_unit(self, names: Iterable[str | None], kind: str) -> bool:
        """Return whether a sensor has a value in another unit than can be used."""
        for name in names:
            state = self.hass.states.get(name) if name else None
            if state is None or state.state in ("unavailable", "unknown"):
                continue  # it can come later; the status sensor tells
            if state.attributes.get("unit_of_measurement") not in _FACTORS[kind]:
                return True
        return False

    def _check_meter(self, values: dict[str, Any]) -> dict[str, str]:
        name, power = values["name"], values["grid_power_entity"]
        if not slugify(name):
            return {"name": "name_missing"}
        others = [
            item
            for item in stored_connections(self._entry)
            if isinstance(item, Mapping) and item.get("key") != values["key"]
        ]
        key = values["key"] or slugify(name)
        if key in (MAIN_CONNECTION, _NEW) or key in {i.get("key") for i in others}:
            return {"name": "name_used"}
        if not power:
            return {"grid_power_entity": "meter_missing"}
        used = {site_from_config(self.data).main.grid_power_entity}
        for item in others:
            used.add(item.get("grid_power_entity"))
            used.update(item.get("energy_entities") or ())
        if power in used:
            return {"grid_power_entity": "sensor_used"}
        if used & set(values["energy_entities"]):
            return {"energy_entities": "sensor_used"}
        if self._wrong_unit([power], "power"):
            return {"grid_power_entity": "power_unit"}
        if self._wrong_unit(values["energy_entities"], "energy"):
            return {"energy_entities": "energy_unit"}
        values["key"] = key
        return {}

    async def async_step_meter_contract(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose the kind of contract, and when it is valid."""
        values = self._meter_contracts_left[0] if self._meter_contracts_left else {}
        if user_input is not None:
            kind = user_input.get("type")
            if kind not in _TYPES:
                kind = FROM_SENSOR
            self._contract = {
                **(values if values.get("type") == kind else {}),
                "name": str(user_input.get("name") or "").strip(),
                "type": kind,
                "first_day": user_input.get("first_day"),
                "last_day": user_input.get("last_day"),
            }
            return await self.async_step_meter_price()
        types = [{"value": key, "label": label} for key, label in _TYPES.items()]
        fields = {
            vol.Required("name", default=values.get("name", "")): _TEXT,
            vol.Required("type", default=values.get("type", FROM_SENSOR)): _choice(
                types
            ),
            _field("first_day", None, values): _DATE,
            _field("last_day", None, values): _DATE,
        }
        return self.async_show_form(
            step_id="meter_contract", data_schema=vol.Schema(fields)
        )

    async def async_step_meter_price(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set the prices of that contract; a next one follows when asked for."""
        errors: dict[str, str] = {}
        values = self._contract
        wanted = _PRICE_FIELDS[values["type"]]
        if user_input is not None:
            general = ("name", "type", "first_day", "last_day")
            values = {
                **{key: values.get(key) for key in general},
                **{
                    key: user_input.get(key, None if default is ... else default)
                    for key, default in wanted.items()
                },
                # Nobody pays here for what goes back.
                "sell_multiplier": 0.0,
                "sell_offset": 0.0,
            }
            contracts = [*self._meter["contracts"], values]
            errors = contract_errors(values, {**self._meter, "contracts": contracts})
            if values["type"] == MONTHLY and not values["price_entity"]:
                errors = {"price_entity": "price_sensor_missing"}
            elif not errors and self._wrong_unit([values.get("price_entity")], "price"):
                errors = {"price_entity": "price_unit"}
            if not errors:
                self._meter = {**self._meter, "contracts": contracts}
                self._meter_contracts_left = self._meter_contracts_left[1:]
                if user_input.get("another") is True:
                    return await self.async_step_meter_contract()
                return self._save(self._meter)
        number = _any_number()
        fields = {
            _field(key, default, values): _SENSOR if key == "price_entity" else number
            for key, default in wanted.items()
        }
        more = len(self._meter_contracts_left) > 1
        fields[vol.Optional("another", default=more)] = _SWITCH
        return self.async_show_form(
            step_id="meter_price", data_schema=vol.Schema(fields), errors=errors
        )

    def _save(self, meter: dict[str, Any] | None) -> FlowResult:
        """Store this connection, or take it out. Everything else is as it is now."""
        key = (meter or self._meter)["key"]
        items = stored_connections(self._entry)
        place = next(
            (
                number
                for number, item in enumerate(items)
                if isinstance(item, Mapping) and item.get("key") == key
            ),
            len(items),
        )
        items[place : place + 1] = [] if meter is None else [meter]
        if meter is not None and self._asks_first_name():
            # One name for the first house, also with more meters.
            for number, item in enumerate(items):
                if item is not meter and isinstance(item, Mapping):
                    items[number] = {k: v for k, v in item.items() if k != "first_name"}
        return self.async_create_entry(
            title="", data={**self._entry.options, CONF_EXTRA_CONNECTIONS: items}
        )
