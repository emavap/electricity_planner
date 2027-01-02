"""The lock on more grid connections: nothing of them is used, and nothing is lost."""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from pathlib import Path

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner.connection_flow import ConnectionPages
from custom_components.electricity_planner.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.test_connection_car import CAR, cars  # noqa: F401
from tests.test_coordinator import _base_config
from tests.test_shared_plan import WITH, _own, site  # noqa: F401
from tests.test_smart_charging_setup import LOAD, ready  # noqa: F401

KEYS = (c.CONF_EXTRA_CONNECTIONS, c.CONF_SHARED_BATTERY, c.CONF_PRIVATE_BATTERIES)
PRICE = "sensor.electricity_planner_annex_price"


def _second(hass):
    """Everything a test of two houses can have stored."""
    return {
        c.CONF_EXTRA_CONNECTIONS: [{**WITH, **CAR}],
        c.CONF_SHARED_BATTERY: {"standby_power": 7},
        c.CONF_PRIVATE_BATTERIES: [
            _own(hass, "luna", "main"),
            _own(hass, "one", "annex"),
        ],
    }


async def _start(hass, stored=None, where="data", **more):
    settings = {**_base_config(), c.CONF_NORDPOOL_CONFIG_ENTRY: "nordpool", **more}
    parts = {"data": settings, "options": {}}
    parts[where] = {**parts[where], **deepcopy(stored or {})}
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        title="Electricity Planner",
        version=24,
        entry_id="0123456789abcdef",
        **parts,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def _planner(hass, entry):
    return hass.data[c.DOMAIN][entry.entry_id]


def _stored(entry):
    settings = {**entry.data, **entry.options}
    return {key: settings[key] for key in KEYS if key in settings}


def _entities(hass, entry):
    found = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    return {e.unique_id: e.entity_id for e in found}


def _of_connections(hass, entry):
    return [i for i in _entities(hass, entry) if "_connection_" in i]


def _nothing_runs(hass, entry):
    planner = _planner(hass, entry)
    assert not set(KEYS) & set(planner.config)
    assert not {"connections", "connection_cars", "shared_plan"} & set(planner.data)
    assert not planner.connection_watcher.connections
    assert not planner.connection_cars.planners
    assert not planner.shared_plan.wanted and not planner.shared_plan.log
    assert not _of_connections(hass, entry)


async def _again(hass, entry):
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def _filled(schema):
    """Return what the form shows, as a user who changes nothing sends it."""
    result = {}
    for key, field in schema.schema.items():
        inner = getattr(field, "schema", None)
        suggested = (key.description or {}).get("suggested_value")
        if hasattr(inner, "schema"):
            result[str(key)] = _filled(inner)
        elif suggested is not None:
            result[str(key)] = suggested
        elif callable(key.default):
            result[str(key)] = key.default()
    return result


async def _save_all_pages(hass, entry, **changes):
    """Walk through the real settings pages; return the pages and their fields."""
    form = await hass.config_entries.options.async_init(entry.entry_id)
    seen = {}
    while form["type"] == FlowResultType.FORM:
        assert form["step_id"] not in seen and not form["errors"], form
        values = _filled(form["data_schema"])
        seen[form["step_id"]] = {str(key) for key in form["data_schema"].schema}
        values.update({k: v for k, v in changes.items() if k in seen[form["step_id"]]})
        form = await hass.config_entries.options.async_configure(
            form["flow_id"], values
        )
    assert form["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    return seen


@pytest.fixture(autouse=True)
def _closed(monkeypatch):
    """These tests are about the closed lock; it is open in this version."""
    assert c.MORE_CONNECTIONS_LOCKED is False
    monkeypatch.setattr(c, "MORE_CONNECTIONS_LOCKED", True)


def test_the_version():
    assert c.INTEGRATION_VERSION == "7.1.2"


async def test_a_fresh_setup_offers_and_stores_nothing(ready):  # noqa: F811
    entry = await _start(ready)
    pages = await _save_all_pages(ready, entry)
    assert "more_connections" not in pages["init"]
    assert c.CONF_OLD_INPUTS_ARE_MISSING in pages["init"]
    assert c.CONF_CAR_GUARD_ENTITY in pages["car_ready"]
    assert not {"connections", "connection", "shared_battery"} & set(pages)
    assert _stored(entry) == {}
    _nothing_runs(ready, entry)


@pytest.mark.parametrize("where", ["data", "options"])
async def test_a_stored_second_connection_is_not_used(
    cars,  # noqa: F811
    where,
    caplog,
    hass_storage,
):
    """The same entities, data, files, listeners and orders as without it."""
    caplog.set_level(logging.DEBUG, "custom_components.electricity_planner")
    calls = []
    cars.bus.async_listen(EVENT_CALL_SERVICE, lambda event: calls.append(event.data))

    async def look(stored):
        for key in [key for key in hass_storage if key.startswith(c.DOMAIN)]:
            hass_storage.pop(key)
        caplog.clear()
        calls.clear()
        entry = await _start(cars, stored, where)
        await _planner(cars, entry).async_refresh()
        await cars.async_block_till_done(wait_background_tasks=True)
        planner = _planner(cars, entry)
        report = await async_get_config_entry_diagnostics(cars, entry)
        report = report["diagnostics"]
        seen = {
            "entities": _entities(cars, entry),
            "config": dict(planner.config),
            "data": set(planner.data),
            "decisions": {
                key: repr(planner.data[key])
                for key in (
                    "battery_grid_charging",
                    "car_grid_charging",
                    "grid_setpoint",
                    "charger_limit",
                    "battery_grid_charging_reason",
                    "car_grid_charging_reason",
                )
            },
            "inputs": [item["use"] for item in report["inputs"]],
            "report": set(report),
            "calls": [(call["domain"], call["service"]) for call in calls],
            "lines": sorted(
                (r.levelname, r.msg)
                for r in caplog.records
                if r.name.startswith("custom_components.electricity_planner")
            ),
        }
        # Other parts of Home Assistant may name the test's sensors, as the recorder does.
        text = "\n".join(
            r.getMessage().lower()
            for r in caplog.records
            if r.name.startswith("custom_components.electricity_planner")
            or r.levelno >= logging.WARNING
        )
        _nothing_runs(cars, entry)
        assert _stored(entry) == (stored or {})
        # What a stop writes counts too.
        assert await cars.config_entries.async_unload(entry.entry_id)
        await cars.async_block_till_done(wait_background_tasks=True)
        seen["files"] = {key for key in hass_storage if key.startswith(c.DOMAIN)}
        return entry, seen, text

    entry, without, _ = await look(None)
    await cars.config_entries.async_remove(entry.entry_id)
    await cars.async_block_till_done(wait_background_tasks=True)
    stored = _second(cars)
    entry, seen, text = await look(stored)
    assert seen == without and seen["files"] and seen["inputs"] and seen["lines"]
    for word in ("annex", "luna", "shared plan", "other car"):
        assert word not in text, word


@pytest.mark.parametrize("where", ["data", "options"])
@pytest.mark.parametrize("phases", [c.PHASE_MODE_SINGLE, c.PHASE_MODE_THREE])
async def test_saving_the_pages_keeps_it(cars, where, phases):  # noqa: F811
    stored = _second(cars)
    entry = await _start(cars, stored, where)
    three = {
        phase: {"solar_entity": "sensor.solar_production", "consumption_entity": LOAD}
        for phase in c.PHASE_IDS
    }
    changes = {c.CONF_PHASE_MODE: phases}
    if phases == c.PHASE_MODE_THREE:
        changes.update(three)
    pages = await _save_all_pages(cars, entry, **changes)
    assert {"init", "entities", "settings", "safety_limits", "car_ready"} <= set(pages)
    assert entry.options[c.CONF_PHASE_MODE] == phases  # the save came through
    assert _stored(entry) == stored
    _nothing_runs(cars, entry)
    await _again(cars, entry)
    assert _stored(entry) == stored


async def test_asking_for_the_pages_anyway_does_not_open_them(cars):  # noqa: F811
    """A form that was open before the update still sends the old field."""
    from tests.test_extra_connections import _pages

    entry = await _start(cars, _second(cars), "options")
    flow = _pages(**_second(cars))
    flow.hass, flow.handler = cars, entry.entry_id
    await flow.async_step_init({"more_connections": True})
    done = await flow.async_step_car_ready({})
    assert done["type"] == FlowResultType.CREATE_ENTRY
    assert {key: done["data"][key] for key in KEYS} == _second(cars)


STEPS = [name for name in dir(ConnectionPages) if name.startswith("async_step_")]


async def _open(hass, entry):
    """Open the settings; return the manager, the form and the flow behind it."""
    manager = hass.config_entries.options
    form = await manager.async_init(entry.entry_id)
    return manager, form, manager._progress[form["flow_id"]]


@pytest.mark.parametrize("send", [None, {"connection": "new"}, {"remove": True}])
@pytest.mark.parametrize("step", STEPS)
async def test_every_step_ends_at_once(cars, step, send):  # noqa: F811
    assert len(STEPS) == 6
    stored = _second(cars)
    entry = await _start(cars, stored, "options")
    _, _, flow = await _open(cars, entry)
    before = deepcopy(flow.data)
    result = await getattr(flow, step)(send)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "not_available_yet"
    assert flow.data == before and _stored(entry) == stored


async def test_hand_written_steps_add_no_connection(cars):  # noqa: F811
    """GATE7: the picker, a meter, a contract and Done, called directly."""
    entry = await _start(cars)
    _, _, flow = await _open(cars, entry)
    for step, send in (
        ("connections", {"connection": "new"}),
        (
            "connection",
            {"name": "Trial", "grid_power_entity": "sensor.gate_other_meter"},
        ),
        ("contract", {"name": "Hourly", "type": "dynamic"}),
        ("connections", {"connection": "done"}),
    ):
        result = await getattr(flow, f"async_step_{step}")(send)
        assert result["type"] == FlowResultType.ABORT
    # Put into the open form by hand: the ordinary save does not take it either.
    flow.data.update(_second(cars))
    done = await flow.async_step_car_ready({})
    assert done["type"] == FlowResultType.CREATE_ENTRY
    assert not set(KEYS) & set(done["data"]) and _stored(entry) == {}


@pytest.mark.parametrize("step", ["shared_battery", "connections"])
async def test_a_page_that_was_already_open_saves_nothing(
    cars, monkeypatch, step  # noqa: F811
):
    """GATE7: shown while it was open, sent through Home Assistant after the lock."""
    stored = _second(cars)
    entry = await _start(cars, stored, "options")
    options = deepcopy(dict(entry.options))
    manager, form, flow = await _open(cars, entry)
    with monkeypatch.context() as patch:
        patch.setattr(c, "MORE_CONNECTIONS_LOCKED", False)
        shown = await getattr(flow, f"async_step_{step}")()
    flow.cur_step = shown
    assert manager.async_get(form["flow_id"])["step_id"] == step
    values = _filled(shown["data_schema"])
    if step == "shared_battery":
        values["sharing"] = False
    result = await manager.async_configure(form["flow_id"], values)
    await cars.async_block_till_done(wait_background_tasks=True)
    assert result["type"] == FlowResultType.ABORT
    assert dict(entry.options) == options and _stored(entry) == stored
    _nothing_runs(cars, entry)


@pytest.mark.parametrize("change", ["changed", "added", "removed"])
async def test_an_old_form_keeps_what_is_stored_now(cars, change):  # noqa: F811
    """GATE7: the entry changes while the ordinary settings are open."""
    full = _second(cars)
    newer = deepcopy(full)
    newer[c.CONF_SHARED_BATTERY]["standby_power"] = 197
    before, after = {
        "changed": (full, newer),
        "added": ({}, full),
        "removed": (full, {}),
    }[change]
    entry = await _start(cars, before, "options")
    manager, form, _ = await _open(cars, entry)
    # Halfway: the first page is already sent.
    form = await manager.async_configure(form["flow_id"], _filled(form["data_schema"]))
    others = {k: v for k, v in entry.options.items() if k not in KEYS}
    cars.config_entries.async_update_entry(entry, options={**others, **after})
    await cars.async_block_till_done(wait_background_tasks=True)
    while form["type"] == FlowResultType.FORM:
        form = await manager.async_configure(
            form["flow_id"], _filled(form["data_schema"])
        )
    assert form["type"] == FlowResultType.CREATE_ENTRY
    await cars.async_block_till_done(wait_background_tasks=True)
    assert c.CONF_CURRENT_PRICE_ENTITY in entry.options  # the save came through
    assert _stored(entry) == after
    _nothing_runs(cars, entry)


def test_the_answer_of_a_locked_page_has_a_text():
    folder = Path(c.__file__).parent
    for name in ("strings.json", "translations/en.json"):
        texts = json.loads((folder / name).read_text(encoding="utf-8"))["options"]
        assert "not available yet" in texts["abort"]["not_available_yet"]


async def test_a_number_changed_live_keeps_it_and_reloads_nothing(cars):  # noqa: F811
    stored = _second(cars)
    entry = await _start(cars, stored)
    planner = _planner(cars, entry)
    for number in ("main_breaker_limit", "max_soc_threshold"):
        ids = _entities(cars, entry)
        entity_id = next(
            e for u, e in ids.items() if e.startswith("number.") and u.endswith(number)
        )
        lower = float(cars.states.get(entity_id).state) - 5
        await cars.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": lower},
            blocking=True,
        )
        await cars.async_block_till_done(wait_background_tasks=True)
        option = entity_id.removeprefix("number.electricity_planner_")
        assert planner.config[option] == entry.options[option] == lower
    # Changed in the settings only, as another program does.
    cars.config_entries.async_update_entry(
        entry, options={**entry.options, c.CONF_MAX_SOC_THRESHOLD: 71}
    )
    await cars.async_block_till_done(wait_background_tasks=True)
    assert planner.config[c.CONF_MAX_SOC_THRESHOLD] == 71
    assert _planner(cars, entry) is planner
    assert _stored(entry) == stored
    _nothing_runs(cars, entry)


async def test_lock_reload_restart_and_unlock(cars, monkeypatch, caplog):  # noqa: F811
    """Left from a test, then locked, then open again: the same sensors return."""
    monkeypatch.setattr(c, "MORE_CONNECTIONS_LOCKED", False)
    stored = _second(cars)
    entry = await _start(cars, stored)
    registry = er.async_get(cars)
    registry.async_update_entity(PRICE, new_entity_id="sensor.my_price")
    await cars.async_block_till_done(wait_background_tasks=True)
    before = {i: _entities(cars, entry)[i] for i in _of_connections(cars, entry)}
    assert len(before) > 10 and "sensor.my_price" in before.values()
    main = {i: e for i, e in _entities(cars, entry).items() if i not in before}

    monkeypatch.setattr(c, "MORE_CONNECTIONS_LOCKED", True)
    caplog.clear()
    for _ in range(2):  # the update, and one more reload
        await _again(cars, entry)
        _nothing_runs(cars, entry)
        assert _entities(cars, entry) == main
        assert not [e for e in before.values() if cars.states.get(e)]
        assert _stored(entry) == stored
    # A stop and a start: nothing of the run before is in memory.
    assert await cars.config_entries.async_unload(entry.entry_id)
    cars.data.pop(c.DOMAIN)
    assert await cars.config_entries.async_setup(entry.entry_id)
    await cars.async_block_till_done(wait_background_tasks=True)
    _nothing_runs(cars, entry)
    assert _entities(cars, entry) == main and _stored(entry) == stored
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    monkeypatch.setattr(c, "MORE_CONNECTIONS_LOCKED", False)
    await _again(cars, entry)
    after = {i: _entities(cars, entry)[i] for i in _of_connections(cars, entry)}
    assert after == before
    planner = _planner(cars, entry)
    assert planner.data["connections"]["annex"]["import_w"] == 800
    assert planner.shared_plan.wanted and "annex" in planner.connection_cars.planners


async def test_the_settings_an_older_version_gets_are_complete(cars):  # noqa: F811
    """6.11.2 reads the same format and finds everything as it was stored."""
    stored = _second(cars)
    entry = await _start(cars, stored)
    before = deepcopy(dict(entry.data))
    await _again(cars, entry)
    assert entry.version == 24
    assert dict(entry.data) == before and not entry.options
    assert _stored(entry) == stored
