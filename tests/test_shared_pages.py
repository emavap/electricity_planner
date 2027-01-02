"""The settings pages of the two houses on one shared battery."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner.shared_settings import check
from tests.test_connection_lock import _filled, _start
from tests.test_shared_targets import _block, _report
from tests.test_smart_charging_setup import ready  # noqa: F401

# flake8: noqa: F811
KEY = "shared_targets"
FORM, SAVED = FlowResultType.FORM, FlowResultType.CREATE_ENTRY
PHASE = {
    "meter_entity": "sensor.phase_meter",
    "import_limit": 1300,
    "breaker_limit": 1600,
    "allowed_peak": 1600,
    "max_charge": 0,
    "max_discharge": 0,
}
PRIVATE = {
    "name": "Small",
    "capacity": 2,
    "max_charge": 500,
    "max_discharge": 500,
    "level_entity": "sensor.small_level",
    "power_entity": "sensor.small_power",
    "can_rest": True,
}


class Pages:
    def __init__(self, hass, entry):
        self.hass, self.entry = hass, entry
        self.manager = hass.config_entries.options

    async def send(self, form, values):
        return await self.manager.async_configure(form["flow_id"], values)

    async def position(self):
        first = await self.manager.async_init(self.entry.entry_id)
        values = {**_filled(first["data_schema"]), KEY: True}
        return await self.send(first, values)

    async def open(self, page):
        form = await self.position()
        mode = _filled(form["data_schema"])["mode"]
        return await self.send(form, {"mode": mode, "page": page})

    @property
    def block(self):
        return deepcopy(self.entry.options.get(KEY))


def _values(form):
    """What a user sends who changes nothing."""
    result = _filled(form["data_schema"])
    for key in form["data_schema"].schema:
        suggested = (key.description or {}).get("suggested_value")
        if suggested is not None:
            result[str(key)] = suggested
    return result


def _own(role):
    return {k: v for k, v in _block()[role].items()}


async def _pages(hass, block=None):
    _report(hass)
    entry = await _start(hass, {KEY: block} if block else {}, "options")
    return Pages(hass, entry)


async def test_everything_can_be_filled_in_on_the_pages(ready):
    pages = await _pages(ready)
    form = await pages.position()
    assert _filled(form["data_schema"]) == {"mode": "off", "page": "none"}
    done = await pages.send(form, {"mode": "trial", "page": "none"})
    assert done["type"] == SAVED and pages.block == {"mode": "trial"}

    bank = _block()["battery"]
    done = await pages.send(await pages.open("bank"), bank)
    assert done["type"] == SAVED
    for role in ("first", "second"):
        values = _own(role)
        if role == "second":
            del values["inverter_entity"]  # a trial needs none
        done = await pages.send(await pages.open(f"house_{role}"), values)
        assert done["type"] == SAVED, done.get("errors")
    assert check(pages.block)[1] == []

    form = await pages.open("phase_first")
    for number in range(3):
        assert form["description_placeholders"]["phase"] == str(number + 1)
        values = {**PHASE, "meter_entity": f"sensor.phase_{number}"}
        form = await pages.send(form, values)
    assert form["type"] == SAVED
    done = await pages.send(await pages.open("private_second"), PRIVATE)
    assert done["type"] == SAVED
    assert check(pages.block)[1] == []

    block = pages.block
    assert [p["meter_entity"] for p in block["first"]["phases"]] == [
        f"sensor.phase_{n}" for n in range(3)
    ]
    assert block["first"]["phase_control"] is False
    assert block["second"]["private"][0]["name"] == "Small"
    assert "phases" not in block["second"] and "private" not in block["first"]
    # Opened again, each page shows what was saved, and saving it changes nothing
    # but the defaults that were not stored yet.
    form = await pages.open("bank")
    assert _values(form)["capacity"] == 10 and _values(form)["first_part"] == 0.5
    form = await pages.open("private_second")
    form = await pages.send(form, {"battery": "0"})
    assert _values(form)["level_entity"] == "sensor.small_level"
    assert (await pages.send(form, {**_values(form), "remove": True}))["type"] == SAVED
    assert pages.block["second"]["private"] == []
    form = await pages.open("phase_first")
    assert (await pages.send(form, {"remove": True}))["type"] == SAVED
    assert "phases" not in pages.block["first"]


async def test_contracts_with_what_is_paid_for_selling(ready):
    pages = await _pages(ready, _block("off"))
    values = _own("second")
    form = await pages.open("house_second")
    refused = await pages.send(form, {**values, "edit_contracts": True})
    assert refused["errors"] == {"price_entity": "two_prices"}
    del values["price_entity"]
    form = await pages.send(refused, {**values, "edit_contracts": True})
    assert form["step_id"] == "shared_contract"
    form = await pages.send(form, {"name": "one", "type": "fixed"})
    assert form["step_id"] == "shared_price"
    done = await pages.send(
        form, {"day": 0.3, "vat": 1.06, "sell_multiplier": 0.9, "sell_offset": -0.01}
    )
    assert done["type"] == SAVED, done.get("errors")
    stored = pages.block["second"]
    assert "price_entity" not in stored
    assert stored["contracts"][0]["sell_multiplier"] == 0.9
    assert stored["contracts"][0]["sell_offset"] == -0.01
    # Kept when the page is saved again; taken out only when asked.
    assert (await pages.send(await pages.open("house_second"), values))["type"] == SAVED
    assert pages.block["second"]["contracts"] == stored["contracts"]
    form = await pages.open("house_second")
    await pages.send(form, {**values, "remove_contracts": True})
    assert "contracts" not in pages.block["second"]


def _with_rows():
    block = _block("off")
    block["first"]["phases"] = [
        {**PHASE, "meter_entity": f"sensor.phase_{n}"} for n in range(3)
    ]
    block["second"]["private"] = [dict(PRIVATE)]
    return block


async def _last_form(pages, page):
    """Open a page and go on to the form whose submission saves."""
    form = await pages.open(page)
    if page.startswith("phase"):
        for _ in range(2):
            form = await pages.send(form, _values(form))
    if page.startswith("private"):
        form = await pages.send(form, {"battery": "0"})
    if page == "contracts":
        raise AssertionError
    return form


# page: where its own field is, and where a field of another page is
PAGES = {
    "bank": (("battery", "capacity"), ("first", "import_limit")),
    "house_first": (("first", "import_limit"), ("battery", "capacity")),
    "house_second": (("second", "import_limit"), ("first", "import_limit")),
    "phase_first": (("first", "phase_control"), ("first", "import_limit")),
    "private_second": (("second", "private"), ("second", "import_limit")),
}


def _change(pages, place):
    block = deepcopy(pages.block)
    if place == ("mode",):
        block["mode"] = "on"
    elif place[1] == "phase_control":
        block["first"]["phase_control"] = True
    elif place[1] == "private":
        block["second"]["private"][0]["capacity"] = 3
    else:
        block[place[0]][place[1]] += 1
    pages.hass.config_entries.async_update_entry(pages.entry, options={KEY: block})
    return block


@pytest.mark.parametrize("page", PAGES)
@pytest.mark.parametrize("what", ["position", "own field"])
async def test_a_page_refuses_after_a_change_since_it_was_opened(ready, page, what):
    pages = await _pages(ready, _with_rows())
    form = await _last_form(pages, page)
    latest = _change(pages, ("mode",) if what == "position" else PAGES[page][0])
    done = await pages.send(form, _values(form))
    assert done["type"] == FlowResultType.ABORT
    assert done["reason"] == "changed_meanwhile"
    assert pages.block == latest


@pytest.mark.parametrize("page", PAGES)
async def test_a_page_keeps_what_another_page_saved_meanwhile(ready, page):
    pages = await _pages(ready, _with_rows())
    form = await _last_form(pages, page)
    where, field = PAGES[page][1]
    latest = _change(pages, (where, field))
    done = await pages.send(form, _values(form))
    assert done["type"] == SAVED, done.get("errors")
    assert pages.block[where][field] == latest[where][field]


async def test_the_position_page_and_the_contract_pages_refuse_too(ready):
    pages = await _pages(ready, _block("on"))
    form = await pages.position()
    latest = _change(pages, ("mode",)) | {"mode": "off"}
    ready.config_entries.async_update_entry(pages.entry, options={KEY: latest})
    done = await pages.send(form, _values(form))
    assert done["reason"] == "changed_meanwhile" and pages.block == latest

    values = _own("second")
    del values["price_entity"]
    form = await pages.open("house_second")
    form = await pages.send(form, {**values, "edit_contracts": True})
    form = await pages.send(form, {"name": "one", "type": "fixed"})
    latest = _change(pages, ("second", "import_limit"))
    done = await pages.send(form, {"day": 0.3, "vat": 1.06})
    assert done["reason"] == "changed_meanwhile" and pages.block == latest


@pytest.mark.parametrize(
    ("page", "field", "unit", "error"),
    [
        ("bank", "level_entity", "kWh", "level_unit"),
        ("house_first", "meter_entity", "kWh", "power_unit"),
        ("house_first", "inverter_entity", "%", "power_unit"),
        ("house_first", "price_entity", "W", "price_unit"),
        ("house_first", "solar_today_entity", "W", "energy_unit"),
    ],
)
async def test_a_wrong_unit_is_refused(ready, page, field, unit, error):
    pages = await _pages(ready, _block("off"))
    ready.states.async_set("sensor.wrong", "1", {"unit_of_measurement": unit})
    form = await pages.open(page)
    done = await pages.send(form, {**_values(form), field: "sensor.wrong"})
    assert done["type"] == FORM and done["errors"] == {field: error}
    assert pages.block == _block("off")


@pytest.mark.parametrize("page", ["bank", "private_second"])
async def test_a_level_sensor_of_this_integration_is_refused(ready, page):
    pages = await _pages(ready, _with_rows())
    own = er.async_get(ready).async_get_or_create("sensor", c.DOMAIN, "average")
    ready.states.async_set(own.entity_id, "60", {"unit_of_measurement": "%"})
    form = await _last_form(pages, page)
    done = await pages.send(form, {**_values(form), "level_entity": own.entity_id})
    assert done["errors"] == {"level_entity": "level_own"}
    assert pages.block == _with_rows()


@pytest.mark.parametrize(
    ("page", "changes", "errors"),
    [
        ("bank", {"capacity": -1}, {"capacity": "number_wrong"}),
        ("bank", {"charge_limit": float("nan")}, {"charge_limit": "number_wrong"}),
        ("bank", {"capacity": None}, {"capacity": "number_missing"}),
        ("bank", {"reserve_level": 95}, {"reserve_level": "levels_order"}),
        ("house_first", {"meter_entity": None}, {"meter_entity": "sensor_missing"}),
        (
            "house_second",
            {"meter_entity": "sensor.first_meter"},
            {"meter_entity": "sensor_used"},
        ),
        (
            "house_first",
            {"meter_entity": "sensor.second_meter"},
            {"meter_entity": "sensor_used"},
        ),
        (
            "house_first",
            {"sell_from_battery": True},
            {"export_limit": "export_missing"},
        ),
    ],
)
async def test_what_cannot_be_is_refused_at_its_field(ready, page, changes, errors):
    pages = await _pages(ready, _block("off"))
    form = await pages.open(page)
    values = {k: v for k, v in {**_values(form), **changes}.items() if v is not None}
    done = await pages.send(form, values)
    assert done["type"] == FORM and done["errors"] == errors
    assert pages.block == _block("off")


async def test_the_age_of_each_input_is_shown(ready, freezer):
    pages = await _pages(ready, _block("off"))
    freezer.tick(42)
    ready.states.async_set("sensor.first_meter", "5", {"unit_of_measurement": "W"})
    ready.states.async_remove("sensor.second_price")
    ages = (await pages.position())["description_placeholders"]["ages"]
    assert "- sensor.bank: 42 s" in ages
    assert "- sensor.first_meter: 0 s" in ages
    assert "- sensor.second_price: -" in ages
    ages = (await pages.open("bank"))["description_placeholders"]["ages"]
    assert ages == "- sensor.bank: 42 s"


async def test_the_position_is_not_saved_together_with_opening_a_page(ready):
    pages = await _pages(ready, _block("off"))
    form = await pages.position()
    done = await pages.send(form, {"mode": "on", "page": "bank"})
    assert done["errors"] == {"base": "one_at_a_time"}
    assert pages.block == _block("off")


async def test_a_page_asked_for_directly_writes_nothing(ready):
    pages = await _pages(ready, _block("off"))
    first = await pages.manager.async_init(pages.entry.entry_id)
    flow = pages.manager._progress[first["flow_id"]]
    for step in ("targets", "bank", "house", "phase", "private", "private_battery"):
        form = await getattr(flow, f"async_step_shared_{step}")({"mode": "on"})
        assert form["type"] == FORM
    assert pages.block == _block("off")


@pytest.mark.parametrize(
    "block",
    [
        "junk",
        {"mode": 7, "battery": [1], "first": "x", "second": None},
        {"first": {"contracts": 3, "phases": "x", "private": [None]}},
        {"battery": {"capacity": "much"}, "second": {"private": {"a": 1}}},
    ],
)
async def test_odd_stored_settings_do_not_break_a_page(ready, block):
    pages = await _pages(ready, block)
    for page in ("bank", "house_second", "phase_first", "private_second"):
        assert (await pages.open(page))["type"] == FORM


async def test_every_field_and_error_has_a_text(ready):
    pages = await _pages(ready, _with_rows())
    seen = {}

    def note(form):
        assert form["type"] == FORM, form
        seen.setdefault(form["step_id"], set()).update(
            str(k) for k in form["data_schema"].schema
        )
        return form

    note(await pages.position())
    for page in PAGES:
        note(await pages.open(page))
    note(await pages.open("private_second"))
    note(await pages.send(await pages.open("private_second"), {"battery": "0"}))
    values = _own("second")
    del values["price_entity"]
    for kind in ("sensor", "monthly", "fixed", "day_night", "dynamic"):
        form = await pages.open("house_second")
        form = note(await pages.send(form, {**values, "edit_contracts": True}))
        note(await pages.send(form, {"name": "one", "type": kind}))
    # These two only show when there is something to remove or to choose.
    optional = {"shared_house": {"connection", "remove_contracts"}}
    folder = Path(c.__file__).parent
    for name in ("strings.json", "translations/en.json"):
        texts = json.loads((folder / name).read_text(encoding="utf-8"))["options"]
        for step, fields in seen.items():
            labels = set(texts["step"][step]["data"])
            assert fields <= labels <= fields | optional.get(step, set()), step
        for why in ("number_missing", "level_own", "energy_unit", "sensor_used"):
            assert texts["error"][why]
