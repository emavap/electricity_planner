"""Extra grid connections: watched, and without any effect on the main one."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner.config_flow import OptionsFlowHandler
from custom_components.electricity_planner.connections import (
    connection_from_settings,
    contract_from_settings,
)
from custom_components.electricity_planner.inputs import Reading, read
from tests.test_coordinator import _base_config
from tests.test_smart_charging_setup import ready  # noqa: F401

pytestmark = pytest.mark.usefixtures("unlocked")

NOON = datetime(2026, 12, 16, 11, tzinfo=timezone.utc)
FIXED = {"name": "Old", "type": "fixed", "day": 0.2, "grid_day": 0.1, "vat": 1.06}
SECOND = {
    "key": "annex",
    "name": "Annex",
    "grid_power_entity": "sensor.annex_meter",
    "month_peak_entity": "sensor.annex_peak",
    "max_grid_power": 5000,
    "base_grid_setpoint": 2500,
    "contracts": [FIXED],
}


@pytest.fixture(autouse=True)
def _brussels():
    before = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/Brussels"))
    yield
    dt_util.set_default_time_zone(before)


def _reader(value=None, problem=None):
    return lambda entity, _kind, _age: Reading(entity, value, NOON, problem)


def _price(item, value=None, raw=0.5, start=NOON):
    contract, problem = contract_from_settings(item, _reader(value), NOON)
    return contract.buy_price(raw, 9.9, start), problem


# -- contracts from settings ------------------------------------------------
def test_every_type_of_contract():
    costs = {"grid_day": 0.1, "vat": 1.06}
    assert _price({"type": "dynamic", "multiplier": 1.02, "offset": 0.01, **costs}) == (
        (0.5 * 1.02 + 0.01 + 0.1) * 1.06,
        None,
    )
    assert _price({"type": "fixed", "day": 0.2, **costs})[0] == (0.2 + 0.1) * 1.06
    night = NOON + timedelta(hours=12)
    both = {"type": "day_night", "day": 0.3, "night": 0.2, "grid_night": 0.05, **costs}
    assert _price(both)[0] == (0.3 + 0.1) * 1.06
    assert _price(both, start=night)[0] == (0.2 + 0.05) * 1.06
    monthly = {"type": "monthly", "price_entity": "sensor.index", "multiplier": 1.02}
    assert _price({**monthly, "offset": 0.03, **costs}, 0.24)[0] == (
        (0.24 * 1.02 + 0.03 + 0.1) * 1.06
    )
    # The whole price: nothing is added.
    whole = {"type": "sensor", "price_entity": "input_number.price", **costs}
    assert _price(whole, 0.38)[0] == 0.38


def test_a_price_sensor_without_a_value_gives_no_price():
    item = {"type": "sensor", "price_entity": "sensor.price"}
    contract, problem = contract_from_settings(
        item, _reader(None, "has no value"), NOON
    )
    assert contract.buy_price(0.5, 0.1, NOON) is None
    assert problem == "sensor.price has no value"


@pytest.mark.parametrize(
    "item",
    [
        {"type": "fixed"},
        {"type": "day_night", "day": 0.2},
        {"type": "guess"},
        {"type": "fixed", "day": "nan"},
        {"type": "fixed", "day": 0.2, "last_day": "soon"},
    ],
)
def test_incomplete_contracts_are_refused(item):
    with pytest.raises(ValueError):
        contract_from_settings(item, _reader(), NOON)


def test_a_coming_gap_is_found():
    ends = {**SECOND, "contracts": [{**FIXED, "last_day": "2026-12-31"}]}
    connection, _ = connection_from_settings(ends, _reader(), NOON)
    assert connection.contracts.first_gap(date(2026, 12, 16), 30) == date(2027, 1, 1)
    follows = {**FIXED, "first_day": "2027-01-01"}
    ends["contracts"].append(follows)
    connection, _ = connection_from_settings(ends, _reader(), NOON)
    assert connection.contracts.first_gap(date(2026, 12, 16), 30) is None


# -- readings ---------------------------------------------------------------
async def test_a_reading_has_a_value_a_unit_and_an_age(hass):
    now = dt_util.utcnow()
    age = timedelta(seconds=60)
    hass.states.async_set("sensor.p", "1.5", {"unit_of_measurement": "kW"})
    assert read(hass, "sensor.p", "power", age, now).value == 1500
    late = read(hass, "sensor.p", "power", age, now + timedelta(minutes=5))
    assert (late.value, late.problem) == (None, "is too old")
    assert late.measured_at is not None
    for state, unit, problem in (
        ("unavailable", "W", "has no value"),
        ("nan", "W", "has no value"),
        ("5", "kWh", "has the wrong unit (kWh)"),
        ("5", None, "has the wrong unit (none)"),
    ):
        attributes = {"unit_of_measurement": unit} if unit else {}
        hass.states.async_set("sensor.p", state, attributes)
        got = read(hass, "sensor.p", "power", age, dt_util.utcnow())
        assert (got.value, got.problem) == (None, problem)
    assert read(hass, "sensor.none", "power", age, now).problem == "does not exist"
    assert read(hass, None, "power", age, now) == Reading(None)


# -- a whole planner --------------------------------------------------------
async def _setup(hass, extra=None):
    data = {**_base_config(), c.CONF_NORDPOOL_CONFIG_ENTRY: "nordpool"}
    if extra is not None:
        data[c.CONF_EXTRA_CONNECTIONS] = extra
    entry = MockConfigEntry(
        domain=c.DOMAIN, title="Electricity Planner", data=data, version=24
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry, hass.data[c.DOMAIN][entry.entry_id]


def _meter(hass, watts=800, peak=3000):
    unit = {"unit_of_measurement": "W"}
    hass.states.async_set("sensor.annex_meter", str(watts), unit)
    hass.states.async_set("sensor.annex_peak", str(peak), unit)


async def test_no_extra_connection_no_trace(ready):  # noqa: F811
    entry, coordinator = await _setup(ready)
    assert "connections" not in coordinator.data
    ids = er.async_entries_for_config_entry(er.async_get(ready), entry.entry_id)
    assert not [e for e in ids if "connection_" in e.unique_id]


async def test_the_second_connection_is_shown(ready):  # noqa: F811
    _meter(ready)
    _, coordinator = await _setup(ready, [SECOND])
    seen = coordinator.data["connections"]["annex"]
    assert (seen["import_w"], seen["load_w"], seen["month_peak_w"]) == (800, 800, 3000)
    assert seen["price"] == (0.2 + 0.1) * 1.06
    assert seen["problems"] == []
    prefix = "sensor.electricity_planner_annex"
    assert float(ready.states.get(f"{prefix}_price").state) == pytest.approx(0.318)
    assert ready.states.get(f"{prefix}_import_w").state == "800.0"
    assert ready.states.get(f"{prefix}_status").state == "ok"


async def test_import_below_zero_is_turned(ready):  # noqa: F811
    _meter(ready, watts=-700)
    _, coordinator = await _setup(ready, [{**SECOND, "import_is_negative": True}])
    assert coordinator.data["connections"]["annex"]["import_w"] == 700


@pytest.mark.parametrize(
    "extra",
    [
        [SECOND],
        [{**SECOND, "contracts": []}],
        [{**SECOND, "contracts": [{"type": "nonsense"}]}],
        [{**SECOND, "max_grid_power": "lots"}],
        [{"key": "annex"}],
        [None, 5, {}],
        "nonsense",
    ],
)
async def test_the_main_connection_never_notices(ready, freezer, extra):  # noqa: F811
    """Whatever the settings of the second one: every other value is equal."""
    _meter(ready)
    entry, alone = await _setup(ready)
    await alone.async_refresh()
    before = {k: repr(v) for k, v in alone.data.items()}
    ready.config_entries.async_update_entry(
        entry, data={**entry.data, c.CONF_EXTRA_CONNECTIONS: extra}
    )
    await ready.async_block_till_done(wait_background_tasks=True)
    together = ready.data[c.DOMAIN][entry.entry_id]
    await together.async_refresh()
    assert together.last_update_success
    after = {k: repr(v) for k, v in together.data.items() if k != "connections"}
    assert after == before


async def test_a_silent_meter_is_named(ready):  # noqa: F811
    _meter(ready)
    ready.states.async_set("sensor.annex_meter", "unavailable")
    _, coordinator = await _setup(ready, [SECOND])
    seen = coordinator.data["connections"]["annex"]
    assert seen["import_w"] is None
    assert seen["problems"] == ["sensor.annex_meter has no value"]
    state = ready.states.get("sensor.electricity_planner_annex_status")
    assert state.state == "attention"


async def test_a_removed_connection_leaves_no_sensors(ready):  # noqa: F811
    _meter(ready)
    third = {**SECOND, "key": "annex_two", "name": "Two"}
    entry, _ = await _setup(ready, [SECOND, third])
    registry = er.async_get(ready)

    def left():
        found = er.async_entries_for_config_entry(registry, entry.entry_id)
        return sorted(e.entity_id for e in found if "_connection_" in e.unique_id)

    assert len(left()) == 6
    ready.config_entries.async_update_entry(
        entry, data={**entry.data, c.CONF_EXTRA_CONNECTIONS: [third]}
    )
    await ready.async_block_till_done(wait_background_tasks=True)
    assert len(left()) == 3
    assert all("annex_two" in entity_id for entity_id in left())


# -- settings pages ---------------------------------------------------------
def _pages(**data):
    flow = OptionsFlowHandler()
    flow.data = {c.CONF_GRID_POWER_ENTITY: "sensor.grid", **data}
    return flow


def _form(**changes):
    return {
        "name": "Annex",
        "grid_power_entity": "sensor.annex_meter",
        "import_is_negative": False,
        "max_grid_power": 5000,
        "base_grid_setpoint": 2500,
        **changes,
    }


async def test_the_pages_add_change_and_remove_a_connection():
    flow = _pages()
    form = await flow.async_step_connections({"connection": "new"})
    assert form["step_id"] == "connection"
    form = await flow.async_step_connection(_form())
    assert form["step_id"] == "contract"
    first = {**FIXED, "last_day": "2027-08-03", "another": True}
    assert (await flow.async_step_contract(first))["step_id"] == "contract"
    same_day = {**FIXED, "first_day": "2027-08-03"}
    form = await flow.async_step_contract(same_day)
    assert form["errors"] == {"base": "contract_overlap"}
    form = await flow.async_step_contract({**FIXED, "first_day": "2027-08-04"})
    assert form["step_id"] == "connections"
    saved = await flow.async_step_connections({"connection": "done"})
    assert saved["type"] == FlowResultType.CREATE_ENTRY
    (item,) = saved["data"][c.CONF_EXTRA_CONNECTIONS]
    assert item["key"] == "annex" and len(item["contracts"]) == 2
    connection, problems = connection_from_settings(item, _reader(), NOON)
    assert connection.contracts.at(NOON).name == "Old" and problems == []

    # A new name keeps the key, so the sensors stay the same.
    await flow.async_step_connections({"connection": "annex"})
    await flow.async_step_connection(_form(name="Garden house"))
    await flow.async_step_contract(FIXED)
    (item,) = flow.data[c.CONF_EXTRA_CONNECTIONS]
    assert (item["key"], item["name"], len(item["contracts"])) == (
        "annex",
        "Garden house",
        1,
    )
    await flow.async_step_connections({"connection": "annex"})
    await flow.async_step_connection({"remove": True})
    assert flow.data[c.CONF_EXTRA_CONNECTIONS] == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"name": " "}, {"name": "name_missing"}),
        ({"name": "Main"}, {"name": "name_used"}),
        ({"grid_power_entity": None}, {"grid_power_entity": "meter_missing"}),
        ({"grid_power_entity": "sensor.grid"}, {"grid_power_entity": "sensor_used"}),
        ({"load_entity": "sensor.house"}, {"load_entity": "sensor_used"}),
        ({"car_entity": "sensor.car"}, {"load_entity": "load_missing"}),
        ({"solar_entity": "sensor.sun"}, {"load_entity": "load_missing"}),
    ],
)
async def test_wrong_connections_are_refused(change, error):
    flow = _pages(house_consumption_entity="sensor.house")
    await flow.async_step_connections({"connection": "new"})
    assert (await flow.async_step_connection(_form(**change)))["errors"] == error


async def test_leaving_the_page_halfway_changes_nothing():
    flow = _pages(**{c.CONF_EXTRA_CONNECTIONS: [SECOND]})
    await flow.async_step_connections({"connection": "annex"})
    await flow.async_step_connection(_form(name="Other"))
    assert flow.data[c.CONF_EXTRA_CONNECTIONS] == [SECOND]


async def test_the_pages_appear_only_when_asked_for():
    for asked, step in ((False, None), (True, "connections")):
        flow = _pages(phase_mode="single_phase")
        flow._more_connections = asked
        assert (await flow.async_step_car_ready({})).get("step_id") == step


async def test_an_inverter_asks_for_the_battery_page():
    flow = _pages()
    await flow.async_step_connections({"connection": "new"})
    form = await flow.async_step_connection(_form(has_inverter=True))
    assert form["errors"] == {"base": "inverter_power"}
    power = {"max_charge_power": 3500, "max_battery_power": 4400}
    await flow.async_step_connection(_form(has_inverter=True, **power))
    await flow.async_step_contract(FIXED)
    form = await flow.async_step_connections({"connection": "done"})
    assert form["step_id"] == "shared_battery"
    limit = {"discharge_limit_entity": "sensor.give"}
    saved = await flow.async_step_shared_battery({"sharing": False, **limit})
    shared = saved["data"][c.CONF_SHARED_BATTERY]
    assert shared["sharing"] is False and shared["margin"] == 0.02
    assert shared["discharge_limit_entity"] == "sensor.give"


async def test_the_page_of_a_private_battery():
    flow = _pages(
        battery_soc_entities=["sensor.shared"],
        **{c.CONF_EXTRA_CONNECTIONS: [SECOND]},
    )
    new = {"connection": "battery:"}
    assert (await flow.async_step_connections(new))["step_id"] == "private_battery"
    battery = {"name": "Luna", "connection": "annex", "control": "hold"}
    form = await flow.async_step_private_battery(battery)
    assert form["errors"] == {"base": "battery_incomplete"}
    battery |= {"capacity": 10, "max_charge_power": 3300, "max_discharge_power": 4400}
    battery |= {"level_entity": "sensor.shared", "power_entity": "sensor.luna_power"}
    form = await flow.async_step_private_battery(battery)
    assert form["errors"] == {"level_entity": "battery_is_shared"}
    battery["level_entity"] = "sensor.luna_level"
    form = await flow.async_step_private_battery(battery)
    assert form["step_id"] == "connections"
    (item,) = flow.data[c.CONF_PRIVATE_BATTERIES]
    assert (item["key"], item["connection"], item["control"]) == (
        "luna",
        "annex",
        "hold",
    )
    await flow.async_step_connections({"connection": "battery:luna"})
    await flow.async_step_private_battery({"remove": True})
    assert flow.data[c.CONF_PRIVATE_BATTERIES] == []
