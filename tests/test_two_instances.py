"""Two planners in one Home Assistant, each with its own battery and meter."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner import dashboard
from tests import test_smart_charging_setup as smart
from tests.test_smart_charging_setup import _setup

FIRST, SECOND = "Electricity Planner", "House two"
ready = smart.ready


def _ids(hass, entry):
    registry = er.async_get(hass)
    return {
        item.entity_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


def _device_names(hass, entry):
    registry = dr.async_get(hass)
    return sorted(
        device.name
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
    )


async def test_every_entity_of_the_second_carries_its_own_name(ready):
    first, _ = await _setup(ready, FIRST)
    before, names = _ids(ready, first), _device_names(ready, first)
    second, _ = await _setup(ready, SECOND)

    assert _ids(ready, first) == before
    assert _device_names(ready, first) == names
    own = _ids(ready, second)
    assert len(own) == len(before)
    assert not [item for item in own if not item.split(".")[1].startswith("house_two_")]
    assert all(name.startswith(SECOND) for name in _device_names(ready, second))


async def test_a_renamed_only_planner_keeps_its_names(ready):
    entry, _ = await _setup(ready, "Home")
    assert "Electricity Planner - Automation Controls" in _device_names(ready, entry)
    ids = _ids(ready, entry)
    await ready.config_entries.async_reload(entry.entry_id)
    await ready.async_block_till_done(wait_background_tasks=True)
    assert _ids(ready, entry) == ids
    assert "Electricity Planner - Automation Controls" in _device_names(ready, entry)


async def test_the_second_keeps_its_names_when_the_first_is_removed(ready):
    first, _ = await _setup(ready, FIRST)
    second, _ = await _setup(ready, SECOND)
    ids, names = _ids(ready, second), _device_names(ready, second)
    await ready.config_entries.async_remove(first.entry_id)
    await ready.config_entries.async_reload(second.entry_id)
    await ready.async_block_till_done(wait_background_tasks=True)
    assert _ids(ready, second) == ids
    assert _device_names(ready, second) == names


async def test_warnings_of_one_do_not_hide_those_of_the_other(ready):
    _, one = await _setup(ready, FIRST)
    _, two = await _setup(ready, SECOND)
    sent = async_mock_service(ready, "persistent_notification", "create")
    for coordinator in (one, two):
        await coordinator._send_notification(
            "Electricity Planner Data Unavailable",
            "text",
            "electricity_planner_data_unavailable",
        )
    await ready.async_block_till_done()

    first, second = (call.data for call in sent)
    assert first["notification_id"] == "electricity_planner_data_unavailable"
    assert first["title"] == "Electricity Planner Data Unavailable"
    assert second["notification_id"] != first["notification_id"]
    assert second["title"] == "House two: Data Unavailable"


async def test_a_second_planner_is_offered_another_name(ready):
    async def add(name=None):
        flow = ready.config_entries.flow
        result = await flow.async_init(c.DOMAIN, context={"source": "user"})
        asked = [str(key) for key in result["data_schema"].schema]
        handler = flow._progress[result["flow_id"]]
        data = {c.CONF_PHASE_MODE: c.PHASE_MODE_SINGLE}
        if name:
            data["name"] = name
        step = await flow.async_configure(result["flow_id"], data)
        assert step["step_id"] == "entities"
        created = await handler._finish()
        return asked, created["title"], created["data"]

    asked, title, data = await add()
    assert asked == [c.CONF_PHASE_MODE]
    assert title == FIRST
    assert data[c.CONF_CAR_GUARD_ENTITY] is None

    await _setup(ready, FIRST)
    asked, title, _ = await add()
    assert "name" in asked
    assert title == "Electricity Planner 2"
    assert (await add(SECOND))[1] == SECOND


async def test_a_name_in_use_is_refused(ready):
    """It would give entity ids that end in _2 again."""
    await _setup(ready, FIRST)
    flow = ready.config_entries.flow
    result = await flow.async_init(c.DOMAIN, context={"source": "user"})
    result = await flow.async_configure(
        result["flow_id"],
        {c.CONF_PHASE_MODE: c.PHASE_MODE_SINGLE, "name": "electricity planner"},
    )
    assert result["step_id"] == "user"
    assert result["errors"] == {"name": "name_in_use"}


GUARD = "input_number.car_guard_limit_w"


@pytest.mark.parametrize("registered_only", [False, True], ids=["state", "registry"])
async def test_an_installation_with_the_guard_helper_keeps_it(ready, registered_only):
    if registered_only:
        # At start the helper may be registered and have no state yet.
        er.async_get(ready).async_get_or_create(
            "input_number",
            "input_number",
            "car_guard_limit_w",
            suggested_object_id="car_guard_limit_w",
        )
    else:
        ready.states.async_set(GUARD, "-1")
    entry, coordinator = await _setup(ready)
    assert entry.data[c.CONF_CAR_GUARD_ENTITY] == GUARD
    assert coordinator.config[c.CONF_CAR_GUARD_ENTITY] == GUARD
    assert entry.version == 24


async def test_a_removed_guard_stays_removed(ready):
    ready.states.async_set(GUARD, "-1")
    entry, _ = await _setup(ready)
    ready.config_entries.async_update_entry(
        entry, data={**entry.data, c.CONF_CAR_GUARD_ENTITY: None}
    )
    await ready.config_entries.async_reload(entry.entry_id)
    await ready.async_block_till_done(wait_background_tasks=True)
    assert entry.data[c.CONF_CAR_GUARD_ENTITY] is None


async def test_without_the_helper_nothing_is_written(ready):
    entry, _ = await _setup(ready)
    assert c.CONF_CAR_GUARD_ENTITY not in entry.data


async def test_the_guard_is_shown_and_can_be_cleared_in_the_settings(ready):
    ready.states.async_set(GUARD, "-1")
    entry, _ = await _setup(ready)
    flow = ready.config_entries.options
    result = await flow.async_init(entry.entry_id)
    handler = flow._progress[result["flow_id"]]
    form = await handler.async_step_car_ready()
    shown = {
        str(key): (key.description or {}).get("suggested_value")
        for key in form["data_schema"].schema
    }
    assert shown[c.CONF_CAR_GUARD_ENTITY] == GUARD
    saved = await handler.async_step_car_ready({})
    assert saved["data"][c.CONF_CAR_GUARD_ENTITY] is None


async def _stored_dashboards(hass, hass_storage):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1))
    await hass.async_block_till_done()
    return sorted(
        item["url_path"]
        for item in hass_storage["lovelace_dashboards"]["data"]["items"]
    )


@pytest.mark.parametrize("titles", [(FIRST, SECOND), (FIRST, FIRST)])
async def test_each_planner_keeps_its_own_dashboard(ready, hass_storage, titles):
    assert await async_setup_component(ready, "lovelace", {})
    first, _ = await _setup(ready, titles[0])
    url = dashboard._dashboard_url_path(first, ready)
    second, _ = await _setup(ready, titles[1])

    other = dashboard._dashboard_url_path(second, ready)
    assert dashboard._dashboard_url_path(first, ready) == url
    assert other != url
    assert await _stored_dashboards(ready, hass_storage) == sorted([url, other])


@pytest.mark.parametrize("title", [SECOND, "Electricity Planner 2"])
async def test_the_dashboard_of_the_second_touches_nothing_of_the_first(
    ready, hass_storage, title
):
    assert await async_setup_component(ready, "lovelace", {})
    first, _ = await _setup(ready, FIRST)
    second, _ = await _setup(ready, title)
    await _stored_dashboards(ready, hass_storage)
    key = dashboard._dashboard_url_path(second, ready)
    page = await ready.data["lovelace"].dashboards[key].async_load(False)
    text = json.dumps(page)
    assert second.entry_id in text and first.entry_id not in text
    assert not [item for item in _ids(ready, first) if re.search(rf"{item}\b", text)]


def test_every_service_lets_you_pick_the_planner():
    text = Path(dashboard.__file__).with_name("services.yaml").read_text()
    services = yaml.safe_load(text)
    assert len(services) == 4
    for service in services.values():
        picker = service["fields"]["entry_id"]["selector"]
        assert picker == {"config_entry": {"integration": c.DOMAIN}}
