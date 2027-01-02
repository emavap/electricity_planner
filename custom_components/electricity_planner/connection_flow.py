"""Settings pages for more grid connections. Reached only when asked for."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from functools import wraps
from typing import Any

import voluptuous as vol
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from . import const
from .batteries import main_battery
from .connection_car import CAR_FIELDS
from .connections import (
    CONTRACT_TYPES,
    DYNAMIC,
    connection_from_settings,
    contract_from_settings,
    meters_of,
    settings_of,
    settings_to_save,
)
from .const import (
    CAR_READY_ENTITIES,
    CONF_CAR_READY_KWH_PER_PERCENT,
    CONF_EXTRA_CONNECTIONS,
    CONF_MAX_CAR_POWER,
    CONF_PRIVATE_BATTERIES,
    CONF_SHARED_BATTERY,
    DEFAULT_BASE_GRID_SETPOINT,
    DEFAULT_MAX_GRID_POWER,
)
from .inputs import Reading
from .private_batteries import private_settings
from .shared_plan import DEFAULT_MARGIN, inverter_from_settings
from .site import MAIN_CONNECTION, site_from_config
from .site_plan import CONTROLS, WATCH

_DONE, _NEW, _BATTERY = "done", "new", "battery:"
_OWN_SENSORS = (
    "grid_power_entity",
    "month_peak_entity",
    "load_entity",
    "solar_entity",
    "car_entity",
    "inverter_online_entity",
)
_TEXT = selector.TextSelector()
_DATE = selector.DateSelector()
_SWITCH = selector.BooleanSelector()
_SENSOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["sensor", "input_number", "number"])
)


_ON_OFF = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["binary_sensor", "input_boolean"])
)


def _watt(low: int, high: int, step: int = 50) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=low, max=high, step=step, mode="box", unit_of_measurement="W"
        )
    )


def _any_number(most: float = 10) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=-10 if most == 10 else 0, max=most, step="any", mode="box"
        )
    )


def _choice(options: list[dict[str, str]]) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options, mode=selector.SelectSelectorMode.DROPDOWN
        )
    )


# key, default (None: optional and empty), selector
_CONNECTION_FIELDS: tuple[tuple[str, Any, Any], ...] = (
    ("grid_power_entity", None, _SENSOR),
    ("import_is_negative", False, _SWITCH),
    ("month_peak_entity", None, _SENSOR),
    ("load_entity", None, _SENSOR),
    ("solar_entity", None, _SENSOR),
    ("solar_today_entity", None, _SENSOR),
    ("solar_tomorrow_entity", None, _SENSOR),
    ("car_entity", None, _SENSOR),
    ("max_grid_power", DEFAULT_MAX_GRID_POWER, _watt(1000, 50000)),
    ("base_grid_setpoint", DEFAULT_BASE_GRID_SETPOINT, _watt(500, 15000)),
    ("peak_cost", 0.0, _any_number()),
    ("has_inverter", False, _SWITCH),
    ("max_charge_power", 0, _watt(0, 50000)),
    ("max_battery_power", 0, _watt(0, 50000)),
    ("standby_power", 0, _watt(0, 500, 1)),
    ("inverter_online_entity", None, _ON_OFF),
)
_BATTERY_FIELDS: tuple[tuple[str, Any, Any], ...] = (
    ("sharing", True, _SWITCH),
    ("margin", DEFAULT_MARGIN, _any_number()),
    ("charge_limit_entity", None, _SENSOR),
    ("discharge_limit_entity", None, _SENSOR),
    ("fault_entity", None, _ON_OFF),
    ("max_charge_power", None, _watt(0, 100000)),
    ("max_discharge_power", None, _watt(0, 100000)),
    ("main_max_charge_power", None, _watt(0, 50000)),
    ("main_standby_power", 0, _watt(0, 500, 1)),
    ("main_peak_cost", 0.0, _any_number()),
    ("main_inverter_online_entity", None, _ON_OFF),
)
_CONTRACT_FIELDS: tuple[tuple[str, Any, Any], ...] = (
    ("first_day", None, _DATE),
    ("last_day", None, _DATE),
    ("multiplier", 1.0, _any_number()),
    ("offset", 0.0, _any_number()),
    ("day", None, _any_number()),
    ("night", None, _any_number()),
    ("price_entity", None, _SENSOR),
    ("grid_day", 0.0, _any_number()),
    ("grid_night", None, _any_number()),
    ("vat", 1.0, _any_number()),
    ("sell_multiplier", 1.0, _any_number()),
    ("sell_offset", 0.0, _any_number()),
)


_PRIVATE_FIELDS: tuple[tuple[str, Any, Any], ...] = (
    ("capacity", None, _any_number(500)),
    ("max_charge_power", None, _watt(0, 50000)),
    ("max_discharge_power", None, _watt(0, 50000)),
    ("level_entity", None, _SENSOR),
    ("power_entity", None, _SENSOR),
    ("working_entity", None, _ON_OFF),
    ("min_level", 5, _any_number(100)),
    ("efficiency", 80, _any_number(100)),
    ("accepted", False, _SWITCH),
)


def _schema(fields: Any, values: dict[str, Any]) -> dict[Any, Any]:
    result: dict[Any, Any] = {}
    for key, default, field in fields:
        value = values.get(key, default)
        if default is None:
            description = {"suggested_value": value}
            result[vol.Optional(key, description=description)] = field
        else:
            result[vol.Required(key, default=value)] = field
    return result


def _no_sensor(source: str | None, _kind: Any, _age: Any) -> Reading:
    return Reading(source)


def contract_errors(
    values: dict[str, Any], connection: dict[str, Any]
) -> dict[str, str]:
    """Refuse a contract that is incomplete, or not the only one on a day."""
    now: datetime = dt_util.utcnow()
    if values["type"] == "sensor" and not values["price_entity"]:
        return {"price_entity": "price_sensor_missing"}
    try:
        contract, _problem = contract_from_settings(values, _no_sensor, now)
    except ValueError:
        return {"base": "contract_incomplete"}
    if (
        contract.first_day
        and contract.last_day
        and contract.first_day > contract.last_day
    ):
        return {"last_day": "contract_dates"}
    try:
        connection_from_settings(connection, _no_sensor, now)
    except ValueError:
        return {"base": "contract_overlap"}
    return {}


def _only_unlocked(step: Callable) -> Callable:
    """Let a step end at once while the lock is closed, however it was reached."""

    @wraps(step)
    async def checked(
        self: Any, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if const.MORE_CONNECTIONS_LOCKED:
            return self.async_abort(reason="not_available_yet")
        return await step(self, user_input)

    return checked


def _lock_every_step(pages: type) -> type:
    """Put the check before all steps of the class, so that none can be forgotten."""
    for name, step in list(vars(pages).items()):
        if name.startswith("async_step_"):
            setattr(pages, name, _only_unlocked(step))
    return pages


@_lock_every_step
class ConnectionPages:
    """The pages; mixed into the options flow."""

    data: dict[str, Any]
    _entry: Any = None
    _connection: dict[str, Any]
    _private: dict[str, Any]
    _contracts_left: list[dict[str, Any]]

    async def async_step_connections(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose a connection to change, a new one, or finish."""
        items = settings_of(self.data)
        if user_input is not None:
            choice = user_input.get("connection", _DONE)
            if choice == _DONE:
                if any(inverter_from_settings(item) for item in items):
                    return await self.async_step_shared_battery()
                return self.async_create_entry(
                    title="", data=settings_to_save(self.data, self._entry, pages=True)
                )
            if choice.startswith(_BATTERY):
                key = choice.removeprefix(_BATTERY)
                own = private_settings(self.data)
                self._private = next((dict(i) for i in own if i["key"] == key), {})
                return await self.async_step_private_battery()
            found = next((dict(i) for i in items if i["key"] == choice), {})
            self._connection = found
            return await self.async_step_connection()
        options = [
            {"value": _DONE, "label": "Save, nothing more to change"},
            *({"value": i["key"], "label": i.get("name") or i["key"]} for i in items),
            {"value": _NEW, "label": "Add a grid connection"},
            *(
                {
                    "value": _BATTERY + i["key"],
                    "label": f"Private battery {i.get('name') or i['key']}",
                }
                for i in private_settings(self.data)
            ),
        ]
        if items:
            label = "Add a private battery to one of the houses"
            options.append({"value": _BATTERY, "label": label})
        schema = {vol.Required("connection", default=_DONE): _choice(options)}
        return self.async_show_form(
            step_id="connections", data_schema=vol.Schema(schema)
        )

    async def async_step_shared_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set what the battery may do, and whether the connections share it."""
        if user_input is not None:
            self.data[CONF_SHARED_BATTERY] = {
                key: user_input.get(key, default)
                for key, default, _field in _BATTERY_FIELDS
            }
            return self.async_create_entry(
                title="", data=settings_to_save(self.data, self._entry, pages=True)
            )
        fields = _schema(_BATTERY_FIELDS, self.data.get(CONF_SHARED_BATTERY) or {})
        return self.async_show_form(
            step_id="shared_battery", data_schema=vol.Schema(fields)
        )

    async def async_step_private_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set a battery that serves only the house behind one meter."""
        errors: dict[str, str] = {}
        values, items = self._private, [dict(i) for i in private_settings(self.data)]
        others = [i for i in items if i["key"] != values.get("key")]
        if user_input is not None:
            if user_input.get("remove"):
                self.data[CONF_PRIVATE_BATTERIES] = others
                return await self.async_step_connections()
            name = str(user_input.get("name") or "").strip()
            key = values.get("key") or slugify(name)
            values = {
                "key": key,
                "name": name,
                "connection": user_input.get("connection"),
                "control": user_input.get("control"),
                **{
                    field: user_input.get(field, default)
                    for field, default, _selector in _PRIVATE_FIELDS
                },
            }
            if not key:
                errors = {"name": "name_missing"}
            elif key in {i["key"] for i in others}:
                errors = {"name": "name_used"}
            elif not all(values[f] for f in _PRIVATE_NEEDED):
                errors = {"base": "battery_incomplete"}
            elif values["level_entity"] == main_battery(self.data):
                errors = {"level_entity": "battery_is_shared"}
            else:
                self.data[CONF_PRIVATE_BATTERIES] = [*others, values]
                return await self.async_step_connections()
        houses = [
            {"value": MAIN_CONNECTION, "label": "The first connection"},
            *(
                {"value": i["key"], "label": i.get("name") or i["key"]}
                for i in settings_of(self.data)
            ),
        ]
        controls = [{"value": c, "label": _CONTROL_LABELS[c]} for c in CONTROLS]
        fields = {
            vol.Required("name", default=values.get("name", "")): _TEXT,
            vol.Required(
                "connection", default=values.get("connection", MAIN_CONNECTION)
            ): _choice(houses),
            vol.Required("control", default=values.get("control", WATCH)): _choice(
                controls
            ),
            **_schema(_PRIVATE_FIELDS, values),
        }
        if self._private.get("key"):
            fields[vol.Optional("remove", default=False)] = _SWITCH
        return self.async_show_form(
            step_id="private_battery", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set the meter and the limits of one connection."""
        errors: dict[str, str] = {}
        values = self._connection
        if user_input is not None:
            if user_input.get("remove"):
                self._store(None)
                return await self.async_step_connections()
            values = {
                **{
                    k: v
                    for k, v in values.items()
                    if k in ("key", "contracts", *CAR_FIELDS)
                },
                "name": str(user_input.get("name") or "").strip(),
                **{
                    key: user_input.get(key, default)
                    for key, default, _field in _CONNECTION_FIELDS
                },
            }
            errors = self._check(values)
            if not errors:
                self._connection = values
                self._contracts_left = list(values.get("contracts") or [])
                values["contracts"] = []
                if values["car_entity"]:
                    return await self.async_step_connection_car()
                return await self.async_step_contract()
        fields: dict[Any, Any] = {
            vol.Required("name", default=values.get("name", "")): _TEXT,
            **_schema(_CONNECTION_FIELDS, values),
        }
        if values.get("key"):
            fields[vol.Optional("remove", default=False)] = _SWITCH
        return self.async_show_form(
            step_id="connection", data_schema=vol.Schema(fields), errors=errors
        )

    def _check(self, values: dict[str, Any]) -> dict[str, str]:
        """Refuse a connection without a name or meter, or with a shared meter."""
        others = [i for i in settings_of(self.data) if i["key"] != values.get("key")]
        name, meter = values["name"], values["grid_power_entity"]
        if not slugify(name):
            return {"name": "name_missing"}
        key = values.get("key") or slugify(name)
        bare = [] if self._entry is None else meters_of(self._entry)
        taken = {i["key"] for i in (*others, *bare)}
        if key in (MAIN_CONNECTION, _DONE, _NEW) or key in taken:
            return {"name": "name_used"}
        if not meter:
            return {"grid_power_entity": "meter_missing"}
        # Every sensor belongs to one connection; the sun forecast may be the same.
        main = site_from_config(self.data).main
        for field in _OWN_SENSORS:
            used = {i.get(field) for i in (*others, *bare)} | {getattr(main, field)}
            if values[field] and values[field] in used:
                return {field: "sensor_used"}
        if (values["solar_entity"] or values["car_entity"]) and not values[
            "load_entity"
        ]:
            return {"load_entity": "load_missing"}
        if values["has_inverter"] and inverter_from_settings(values) is None:
            return {"base": "inverter_power"}
        values["key"] = key
        return {}

    async def async_step_connection_car(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose the sensors of a car that must be ready by a time. Optional."""
        values = self._connection
        if user_input is not None:
            for key in CAR_FIELDS:
                values[key] = user_input.get(key) or None
            return await self.async_step_contract()
        fields: dict[Any, Any] = {
            vol.Optional(
                key, description={"suggested_value": values.get(key)}
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain=domains))
            for key, domains in CAR_READY_ENTITIES.items()
        }
        for key, field in (
            (CONF_CAR_READY_KWH_PER_PERCENT, _any_number()),
            (CONF_MAX_CAR_POWER, _watt(0, 22000)),
        ):
            suggested = {"suggested_value": values.get(key)}
            fields[vol.Optional(key, description=suggested)] = field
        return self.async_show_form(
            step_id="connection_car", data_schema=vol.Schema(fields)
        )

    async def async_step_contract(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set one contract; a next one follows when asked for."""
        errors: dict[str, str] = {}
        values = self._contracts_left[0] if self._contracts_left else {}
        if user_input is not None:
            values = {
                "name": str(user_input.get("name") or "").strip(),
                "type": user_input.get("type"),
                **{
                    key: user_input.get(key, default)
                    for key, default, _field in _CONTRACT_FIELDS
                },
            }
            another = user_input.get("another") is True
            contracts = [*self._connection["contracts"], values]
            errors = contract_errors(
                values, {**self._connection, "contracts": contracts}
            )
            if not errors:
                self._connection["contracts"] = contracts
                self._contracts_left = self._contracts_left[1:]
                if another:
                    return await self.async_step_contract()
                self._store(self._connection)
                return await self.async_step_connections()
        types = [{"value": t, "label": _TYPE_LABELS[t]} for t in CONTRACT_TYPES]
        fields = {
            vol.Required("name", default=values.get("name", "")): _TEXT,
            vol.Required("type", default=values.get("type", DYNAMIC)): _choice(types),
            **_schema(_CONTRACT_FIELDS, values),
            vol.Optional("another", default=len(self._contracts_left) > 1): _SWITCH,
        }
        return self.async_show_form(
            step_id="contract", data_schema=vol.Schema(fields), errors=errors
        )

    def _store(self, connection: dict[str, Any] | None) -> None:
        """Put the connection in the settings, or take it out."""
        key = (connection or self._connection).get("key")
        items = [dict(i) for i in settings_of(self.data)]
        place = next((n for n, i in enumerate(items) if i["key"] == key), len(items))
        items[place : place + 1] = [] if connection is None else [connection]
        self.data[CONF_EXTRA_CONNECTIONS] = items


_PRIVATE_NEEDED = (
    "capacity",
    "max_charge_power",
    "max_discharge_power",
    "level_entity",
    "power_entity",
)
_CONTROL_LABELS = {
    "watch": "Nothing, only watch it",
    "hold": "It can be told to rest",
    "charge": "It can be told to rest or to charge",
    "setpoint": "Its power can be set",
}
_TYPE_LABELS = {
    "dynamic": "Hourly price: exchange price x multiplier + offset",
    "fixed": "Fixed price",
    "day_night": "Day and night price",
    "monthly": "Monthly price: index of a sensor x multiplier + offset",
    "sensor": "Whole price from a sensor",
}
