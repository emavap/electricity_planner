"""Settings pages for the two houses on one shared battery.

Opened from the first page of the settings. Each page stores only its own fields of the
``shared_targets`` block, in the entry as it is at the moment of saving. It refuses
when the position or one of those fields changed after the page was opened, and it
refuses what ``shared_settings.check()`` finds wrong in those fields.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any

import voluptuous as vol
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from . import shared_settings as form
from .connection_flow import _choice, contract_errors
from .connections import CONF_SHARED_TARGETS, MONTHLY, stored_connections, targets_of
from .const import DOMAIN
from .meter_flow import _PRICE_FIELDS, _TYPES, _field

_NONE, _NEW = "none", "new"
_TEXT = selector.TextSelector()
_DATE = selector.DateSelector()
_SWITCH = selector.BooleanSelector()
# No limits here: check() says which field is wrong.
_NUMBER = selector.NumberSelector(selector.NumberSelectorConfig(step="any", mode="box"))
_SENSOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["sensor", "input_number", "number"])
)
_ON_OFF = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["binary_sensor", "input_boolean"])
)
# The unit that a sensor in a field must have.
_KINDS = {
    "level_entity": "level",
    "meter_entity": "power",
    "inverter_entity": "power",
    "month_peak_entity": "power",
    "solar_entity": "power",
    "car_entity": "power",
    "power_entity": "power",
    "charge_limit_entity": "power",
    "discharge_limit_entity": "power",
    "price_entity": "price",
    "solar_today_entity": "energy",
    "solar_tomorrow_entity": "energy",
}
# Anything that reports regularly.
_ALIVE = tuple(form.alive_of(key) for key in form.LIMIT_SENSORS)
_ENTITY_FIELDS = (*_KINDS, *_ALIVE, "inverter_online_entity", "working_entity")

_BANK = (
    "level_entity",
    *form.BATTERY_NUMBERS,
    "charge_limit_entity",
    "charge_limit_alive_entity",
    "discharge_limit_entity",
    "discharge_limit_alive_entity",
    "lending",
)
_HOUSE = (
    "name",
    "meter_entity",
    "import_is_negative",
    "inverter_entity",
    "charging_is_negative",
    "inverter_online_entity",
    "price_entity",
    "lowest_price",
    "highest_price",
    "import_limit",
    "breaker_limit",
    "allowed_peak",
    "month_peak_entity",
    "peak_price",
    "max_charge",
    "max_discharge",
    "sell_from_battery",
    "export_limit",
    "solar_entity",
    "solar_today_entity",
    "solar_tomorrow_entity",
    "car_entity",
)
_PHASE = ("meter_entity", "inverter_entity", "car_entity", *form.PHASE_NUMBERS)
_PRIVATE = (
    "name",
    *form.PRIVATE_NUMBERS,
    "level_entity",
    "power_entity",
    "charging_is_negative",
    "working_entity",
    "can_rest",
)
_SWITCHES = (
    "import_is_negative",
    "charging_is_negative",
    "sell_from_battery",
    "can_rest",
    "lending",
)
_NUMBERS = {**form.BATTERY_NUMBERS, **form.HOUSE_NUMBERS}
_POSITIONS = {
    form.OFF: "Off",
    form.TRIAL: "Trial: calculate only",
    form.ON: "On: publish the targets",
}
_PAGES = {
    _NONE: "No page: save the position",
    "bank": "The shared battery",
    "house_first": "The first house",
    "house_second": "The second house",
    "phase_first": "Phases of the first house",
    "phase_second": "Phases of the second house",
    "private_first": "Private batteries of the first house",
    "private_second": "Private batteries of the second house",
}


def _map(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[dict[str, Any]]:
    rows = value if isinstance(value, (list, tuple)) else ()
    return [_map(row) for row in rows]


def _fields(
    keys: Iterable[str],
    values: Mapping[str, Any],
    numbers: Mapping[str, Any],
) -> dict[Any, Any]:
    """Return the fields of a page, filled with what is stored."""
    result: dict[Any, Any] = {}
    for key in keys:
        value = values.get(key)
        if key in _SWITCHES:
            result[vol.Optional(key, default=value is True)] = _SWITCH
            continue
        if key in numbers and value is None and numbers[key][3] is not ...:
            value = numbers[key][3]
        kind = _TEXT if key == "name" else _NUMBER
        if key in _ENTITY_FIELDS:
            on_off = ("inverter_online_entity", "working_entity")
            kind = _ON_OFF if key in on_off else _SENSOR
            if key in _ALIVE:
                kind = selector.EntitySelector()
        result[vol.Optional(key, description={"suggested_value": value})] = kind
    return result


def _filled(keys: Iterable[str], user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Return the input of these fields; a cleared field is absent."""
    result = {key: user_input.get(key) for key in keys}
    if "name" in result:
        result["name"] = str(result["name"] or "").strip()
    return {k: v for k, v in result.items() if v is not None and v != ""}


class SharedPages:
    """The pages; mixed into the options flow, beside the meter pages."""

    hass: Any
    _entry: Any
    _wrong_unit: Any  # of the meter pages
    # The open page, and what it showed: the position and its own fields.
    _shared_page: str = ""
    _shared_seen: Any = None
    _shared_role: str = "first"
    _shared_rows: list[dict[str, Any]]
    _shared_control: bool
    _shared_place: int | None = None
    _shared_house: dict[str, Any]
    _shared_contract_rows: list[dict[str, Any]]
    _shared_contract: dict[str, Any]

    # -- what all pages do ---------------------------------------------------
    def _shared_block(self) -> dict[str, Any]:
        return deepcopy(dict(targets_of(self._entry)))

    def _shared_part(self, where: str) -> dict[str, Any]:
        return _map(self._shared_block().get(where))

    def _shared_look(self, where: str | None, keys: Iterable[str]) -> tuple[Any, ...]:
        """Return what must still be the same at the save."""
        part = self._shared_part(where) if where else {}
        return (
            where,
            form.mode_of(self._shared_block()),
            {key: part.get(key) for key in keys},
        )

    def _shared_open(self, page: str, where: str | None, keys: Iterable[str]) -> None:
        self._shared_page = page
        self._shared_seen = self._shared_look(where, keys)

    def _shared_submitted(self, page: str, user_input: Any) -> bool:
        """Return whether this is the answer to a page that was opened."""
        return user_input is not None and self._shared_page == page

    def _shared_changed(self) -> bool:
        where, _mode, values = self._shared_seen
        return self._shared_look(where, values) != self._shared_seen

    def _shared_stale(self) -> FlowResult:
        return self.async_abort(reason="changed_meanwhile")

    def _shared_candidate(
        self, where: str, keys: Iterable[str], values: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Return the block as it is now, with these fields of one part replaced."""
        block = self._shared_block()
        part = _map(block.get(where))
        for key in keys:
            part.pop(key, None)
        block[where] = {**part, **values}
        return block

    def _shared_write(self, block: dict[str, Any]) -> FlowResult:
        data = {**self._entry.options, CONF_SHARED_TARGETS: block}
        return self.async_create_entry(title="", data=data)

    def _shared_errors(
        self,
        block: dict[str, Any],
        prefix: tuple[Any, ...],
        values: Mapping[str, Any],
        keys: Iterable[str],
    ) -> dict[str, str]:
        """Return what is wrong in the fields of this page."""
        keys = set(keys)
        errors: dict[str, str] = {}
        for path, _words, why in form.check(block)[1]:
            if path[:-1] == prefix and path[-1] in keys and why != "sensor_used":
                errors[path[-1]] = why
        # A sensor that has two places, whichever of the two is on this page.
        places = list(form._places(block))
        used = Counter(name for _path, name in places if isinstance(name, str))
        for path, name in places:
            if path[:-1] == prefix and path[-1] in keys and used.get(name, 0) > 1:
                errors[path[-1]] = "sensor_used"
        registry = er.async_get(self.hass)
        for key in keys & set(_KINDS):
            name, kind = values.get(key), _KINDS[key]
            entry = registry.async_get(name) if name else None
            if kind == "level" and entry is not None and entry.platform == DOMAIN:
                errors[key] = "level_own"
            elif self._wrong_unit([name], kind):
                errors[key] = f"{kind}_unit"
        return errors

    def _shared_ages(self, *parts: Any) -> str:
        """Return each chosen sensor with the time since its last report."""
        names: list[str] = []

        def find(value: Any, key: str = "") -> None:
            if isinstance(value, Mapping):
                for inner, item in value.items():
                    find(item, str(inner))
            elif isinstance(value, (list, tuple)):
                for item in value:
                    find(item)
            elif key in _ENTITY_FIELDS and isinstance(value, str) and value:
                names.append(value)

        for part in parts:
            find(part)
        now, lines = dt_util.utcnow(), []
        for name in dict.fromkeys(names):
            state = self.hass.states.get(name)
            if state is None or state.state in ("unavailable", "unknown"):
                lines.append(f"- {name}: -")
            else:
                age = (now - state.last_reported).total_seconds()
                lines.append(f"- {name}: {max(0, round(age))} s")
        return "\n".join(lines) or "-"

    def _shared_show(
        self,
        step: str,
        fields: dict[Any, Any],
        errors: dict[str, str],
        *parts: Any,
        **words: str,
    ) -> FlowResult:
        words = {"ages": self._shared_ages(*parts), **words}
        return self.async_show_form(
            step_id=step,
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders=words,
        )

    def _house_name(self) -> str:
        return form.name_of(self._shared_block(), self._shared_role)

    # -- position and which page ----------------------------------------------
    async def async_step_shared_targets(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set the position, or choose the page to change."""
        errors: dict[str, str] = {}
        block = self._shared_block()
        mode = form.mode_of(block)
        if self._shared_submitted("targets", user_input):
            if self._shared_changed():
                return self._shared_stale()
            wanted = user_input.get("mode", mode)
            page = user_input.get("page", _NONE)
            if page != _NONE and wanted != mode:
                errors = {"base": "one_at_a_time"}
            elif page != _NONE:
                kind, _, role = page.partition("_")
                self._shared_role = role or "first"
                return await getattr(self, f"async_step_shared_{kind}")()
            elif wanted != mode:
                return self._shared_write({**block, "mode": wanted})
            else:
                return self.async_create_entry(title="", data={**self._entry.options})
        else:
            self._shared_open("targets", None, ())
        choices = [{"value": k, "label": v} for k, v in _POSITIONS.items()]
        pages = [{"value": k, "label": v} for k, v in _PAGES.items()]
        fields = {
            vol.Required("mode", default=mode): _choice(choices),
            vol.Required("page", default=_NONE): _choice(pages),
        }
        lacking = ", ".join(form.settings_from(block)[1]) or "-"
        return self._shared_show(
            "shared_targets", fields, errors, block, lacking=lacking
        )

    # -- the shared battery ------------------------------------------------------
    async def async_step_shared_bank(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set the shared battery."""
        errors: dict[str, str] = {}
        values = self._shared_part("battery")
        if self._shared_submitted("bank", user_input):
            if self._shared_changed():
                return self._shared_stale()
            values = _filled(_BANK, user_input)
            block = self._shared_candidate("battery", _BANK, values)
            errors = self._shared_errors(block, ("battery",), values, _BANK)
            if not errors:
                return self._shared_write(block)
        else:
            self._shared_open("bank", "battery", _BANK)
        fields = _fields(_BANK, values, form.BATTERY_NUMBERS)
        return self._shared_show("shared_bank", fields, errors, values)

    # -- one house ----------------------------------------------------------------
    def _house_keys(self) -> tuple[str, ...]:
        part = self._shared_part(self._shared_role)
        if self._shared_role == "second" and (self._cars() or part.get("connection")):
            return (*_HOUSE, "connection")
        return _HOUSE

    def _cars(self) -> list[dict[str, str]]:
        """Return the old connections that have a car."""
        return [
            {"value": str(i["key"]), "label": str(i.get("name") or i["key"])}
            for i in stored_connections(self._entry)
            if isinstance(i, Mapping) and i.get("key") and i.get("car_entity")
        ]

    async def async_step_shared_house(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set one house."""
        errors: dict[str, str] = {}
        role = self._shared_role
        stored = values = self._shared_part(role)
        if self._shared_submitted("house", user_input):
            if self._shared_changed():
                return self._shared_stale()
            keys = tuple(k for k in self._shared_seen[2] if k != "contracts")
            values = _filled(keys, user_input)
            if user_input.get("remove_contracts") is not True:
                if "contracts" in stored:
                    values["contracts"] = stored["contracts"]
            keys = (*keys, "contracts")
            block = self._shared_candidate(role, keys, values)
            errors = self._shared_errors(block, (role,), values, keys)
            edit = user_input.get("edit_contracts") is True
            if edit and values.get("price_entity"):
                errors["price_entity"] = "two_prices"
            if not errors and edit:
                self._shared_house = values
                self._shared_contract_rows = _list(values.pop("contracts", None))
                values["contracts"] = []
                return await self.async_step_shared_contract()
            if not errors:
                return self._shared_write(block)
        else:
            self._shared_open("house", role, (*self._house_keys(), "contracts"))
        keys = self._house_keys()
        fields = _fields([k for k in keys if k != "connection"], values, _NUMBERS)
        if "connection" in keys:
            suggested = {"suggested_value": values.get("connection")}
            cars = self._cars()
            if not any(c["value"] == values.get("connection") for c in cars):
                if values.get("connection"):
                    old = str(values["connection"])
                    cars.append({"value": old, "label": old})
            fields[vol.Optional("connection", description=suggested)] = _choice(cars)
        fields[vol.Optional("edit_contracts", default=False)] = _SWITCH
        if stored.get("contracts"):
            fields[vol.Optional("remove_contracts", default=False)] = _SWITCH
        return self._shared_show(
            "shared_house", fields, errors, values, house=self._house_name()
        )

    async def async_step_shared_contract(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose the kind of contract, and when it is valid."""
        rows = self._shared_contract_rows
        values = rows[0] if rows else {}
        if user_input is not None:
            if self._shared_changed():
                return self._shared_stale()
            kind = user_input.get("type")
            self._shared_contract = {
                **(values if values.get("type") == kind else {}),
                "name": str(user_input.get("name") or "").strip(),
                "type": kind,
                "first_day": user_input.get("first_day"),
                "last_day": user_input.get("last_day"),
            }
            return await self.async_step_shared_price()
        types = [{"value": key, "label": label} for key, label in _TYPES.items()]
        kind = values.get("type")
        fields = {
            vol.Required("name", default=str(values.get("name") or "")): _TEXT,
            vol.Required("type", default=kind if kind in _TYPES else "sensor"): _choice(
                types
            ),
            _field("first_day", None, values): _DATE,
            _field("last_day", None, values): _DATE,
        }
        return self._shared_show(
            "shared_contract", fields, {}, house=self._house_name()
        )

    async def async_step_shared_price(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set the prices of that contract, also for what is sold."""
        errors: dict[str, str] = {}
        role, values = self._shared_role, self._shared_contract
        wanted = {
            **_PRICE_FIELDS[values["type"]],
            "sell_multiplier": 0.0,
            "sell_offset": 0.0,
        }
        if user_input is not None:
            if self._shared_changed():
                return self._shared_stale()
            values = {
                **{k: values.get(k) for k in ("name", "type", "first_day", "last_day")},
                **{
                    key: user_input.get(key, None if default is ... else default)
                    for key, default in wanted.items()
                },
            }
            contracts = [*self._shared_house["contracts"], values]
            errors = contract_errors(values, {"key": role, "contracts": contracts})
            if values["type"] == MONTHLY and not values["price_entity"]:
                errors = {"price_entity": "price_sensor_missing"}
            elif not errors and self._wrong_unit([values.get("price_entity")], "price"):
                errors = {"price_entity": "price_unit"}
            if not errors:
                self._shared_house["contracts"] = contracts
                self._shared_contract_rows = self._shared_contract_rows[1:]
                if user_input.get("another") is True:
                    return await self.async_step_shared_contract()
                keys = tuple(self._shared_seen[2])
                block = self._shared_candidate(role, keys, self._shared_house)
                # Something on another page can have changed in the meantime.
                if self._shared_errors(block, (role,), self._shared_house, keys):
                    return self._shared_stale()
                return self._shared_write(block)
        fields = {
            _field(key, default, values): _SENSOR if key == "price_entity" else _NUMBER
            for key, default in wanted.items()
        }
        more = len(self._shared_contract_rows) > 1
        fields[vol.Optional("another", default=more)] = _SWITCH
        return self._shared_show(
            "shared_price", fields, errors, values, house=self._house_name()
        )

    # -- the three phases of a house ------------------------------------------------
    async def async_step_shared_phase(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set one phase; three forms, saved together after the third."""
        errors: dict[str, str] = {}
        role = self._shared_role
        keys = ("phases", "phase_control")
        opened = not self._shared_submitted("phase", user_input)
        if opened:
            self._shared_open("phase", role, keys)
            self._shared_rows = []
            self._shared_control = self._shared_part(role).get("phase_control") is True
        elif self._shared_changed():
            return self._shared_stale()
        stored = _list(self._shared_part(role).get("phases"))
        number = len(self._shared_rows)
        values = stored[number] if number < len(stored) else {}
        if not opened:
            if number == 0:
                if user_input.get("remove") is True:
                    block = self._shared_candidate(role, keys, {})
                    return self._shared_write(block)
                self._shared_control = user_input.get("phase_control") is True
            values = _filled(_PHASE, user_input)
            rows = [*self._shared_rows, values]
            new = {
                "phases": [*rows, *({} for _ in range(3 - len(rows)))],
                "phase_control": self._shared_control,
            }
            block = self._shared_candidate(role, keys, new)
            prefix = (role, "phases", number)
            errors = self._shared_errors(block, prefix, values, _PHASE)
            if not errors:
                self._shared_rows = rows
                if len(rows) == 3:
                    return self._shared_write(block)
                number += 1
                values = stored[number] if number < len(stored) else {}
        fields = _fields(_PHASE, values, form.PHASE_NUMBERS)
        if number == 0:
            control = vol.Optional("phase_control", default=self._shared_control)
            fields[control] = _SWITCH
            if stored:
                fields[vol.Optional("remove", default=False)] = _SWITCH
        return self._shared_show(
            "shared_phase",
            fields,
            errors,
            values,
            house=self._house_name(),
            phase=str(number + 1),
        )

    # -- private batteries ------------------------------------------------------------
    async def async_step_shared_private(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose a private battery of one house, or a new one."""
        role = self._shared_role
        if self._shared_submitted("private", user_input):
            if self._shared_changed():
                return self._shared_stale()
            choice = user_input.get("battery", _NEW)
            self._shared_place = None if choice == _NEW else int(choice)
            return await self.async_step_shared_private_battery()
        self._shared_open("private", role, ("private",))
        rows = _list(self._shared_part(role).get("private"))
        if not rows:
            self._shared_place = None
            return await self.async_step_shared_private_battery()
        options = [
            {"value": str(n), "label": str(row.get("name") or n + 1)}
            for n, row in enumerate(rows)
        ]
        options.append({"value": _NEW, "label": "Add a private battery"})
        fields = {vol.Required("battery", default="0"): _choice(options)}
        return self._shared_show(
            "shared_private", fields, {}, rows, house=self._house_name()
        )

    async def async_step_shared_private_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set a battery that serves only one house."""
        errors: dict[str, str] = {}
        role, place = self._shared_role, self._shared_place
        if self._shared_page != "private":
            return await self.async_step_shared_private()
        if self._shared_changed():
            return self._shared_stale()
        rows = _list(self._shared_part(role).get("private"))
        values = {} if place is None else rows[place]
        if user_input is not None:
            if place is not None and user_input.get("remove") is True:
                del rows[place]
                block = self._shared_candidate(role, ("private",), {"private": rows})
                return self._shared_write(block)
            values = _filled(_PRIVATE, user_input)
            number = len(rows) if place is None else place
            rows[number : number + 1] = [values]
            block = self._shared_candidate(role, ("private",), {"private": rows})
            prefix = (role, "private", number)
            errors = self._shared_errors(block, prefix, values, _PRIVATE)
            if not errors:
                return self._shared_write(block)
        fields = _fields(_PRIVATE, values, form.PRIVATE_NUMBERS)
        if place is not None:
            fields[vol.Optional("remove", default=False)] = _SWITCH
        return self._shared_show(
            "shared_private_battery",
            fields,
            errors,
            values,
            house=self._house_name(),
        )
