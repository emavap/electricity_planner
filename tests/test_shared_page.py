"""The page "Two houses" (H9, H10, H16): its sensor, its words and its view."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner import (
    both_houses,
    dashboard,
    shared_page,
    shared_targets,
)
from tests.test_connection_lock import _planner, _start
from tests.test_meter_connection import HOUSE
from tests.test_shared_hand import decision  # noqa: F401
from tests.test_shared_targets import _block, _go, _report, clock  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

# flake8: noqa: F811
PAGE = "sensor.electricity_planner_two_houses"
BALANCE = "sensor.electricity_planner_shared_balance"


class Storage:
    def __init__(self):
        self.saved = None
        self.config = {"id": "storage"}

    async def async_load(self, _force):
        raise dashboard.ll_dashboard.ConfigNotFound

    async def async_save(self, config):
        self.saved = config


@pytest.fixture
def own_page(monkeypatch):
    """Without the pages for two houses (test_both_houses.py): only the page itself."""
    monkeypatch.setattr(both_houses, "async_show", AsyncMock(return_value=False))


async def _dashboard(hass, entry):
    """Write the managed dashboard with the real templates, and return it."""
    storage = Storage()
    handles = dashboard.DashboardHandles(collection=None, dashboards={})
    with (
        patch.object(dashboard, "_get_lovelace_handles", return_value=handles),
        patch.object(
            dashboard, "_ensure_dashboard_record", new=AsyncMock(return_value=storage)
        ),
        patch.object(dashboard, "_write_dashboard_list", new=AsyncMock()),
        patch.object(dashboard, "_register_dashboard_panel"),
    ):
        await dashboard.async_setup_or_update_dashboard(hass, entry)
    return storage.saved


def _second(saved):
    return [v for v in saved["views"] if v.get("path") == "two-houses"]


def _others(saved):
    views = [v for v in saved["views"] if v.get("path") != "two-houses"]
    return json.dumps(views, sort_keys=True)


def _words(hass):
    return hass.states.get(PAGE).attributes


async def _change(hass, entry, options):
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done(wait_background_tasks=True)


# -- H9 -----------------------------------------------------------------------------
async def test_h9_one_house_has_no_page_no_sensor_and_no_stamp(ready, clock):
    entry = await _start(ready, {}, "options")
    await _go(ready, clock, 30)
    saved = await _dashboard(ready, entry)
    assert not _second(saved)
    assert saved[dashboard.MANAGED_KEY] == {"entry_id": entry.entry_id, "version": 42}
    assert ready.states.get(PAGE) is None
    assert not er.async_get(ready).async_get(PAGE)


# -- H10 ------------------------------------------------------------------------------
async def test_h10_on_shows_both_houses_and_the_buttons(
    ready, clock, decision, own_page
):
    one = await _start(ready, {}, "options")
    alone = await _dashboard(ready, one)
    await _change(ready, one, {"shared_targets": _block()})
    await _go(ready, clock, 30)
    assert ready.states.get(PAGE).state == "starting"
    assert "starting, until " in _words(ready)["first"]
    assert "Mode:" not in _words(ready)["first"]
    await _go(ready, clock, 200)
    assert ready.states.get(PAGE).state == "on"
    first, second = _words(ready)["first"], _words(ready)["second"]
    assert "**First**" in first and "Mode: uses the battery" in first
    assert "**Second**" in second and "waits, asks nothing" in second
    assert "Cost today: EUR " in first and "Cost today: EUR " in second
    assert _words(ready)["battery"] == (
        "Shared battery: 65 %\n\n"
        "Round trip: setting 80%, measured: not enough measured yet"
    )
    assert "Now: nobody owes anything, EUR 0.00." in _words(ready)["balance"]
    saved = await _dashboard(ready, one)
    assert saved[dashboard.MANAGED_KEY]["two_houses"] == 1
    assert saved["views"][-1]["title"] == "Two houses"
    assert _others(saved) == _others(alone)
    text = json.dumps(saved["views"][-1])
    assert "button.electricity_planner_shared_second_charge_start" in text
    assert '"stat_type": "change"' in text
    assert "custom:" not in text
    assert "PAGE_SENSOR" not in text and "BALANCE_SENSOR" not in text


@pytest.mark.parametrize("mode", ["off", "trial"])
async def test_h10_off_and_trial_have_no_buttons(ready, clock, decision, mode):
    entry = await _start(ready, {"shared_targets": _block(mode)}, "options")
    await _go(ready, clock, 220)
    assert ready.states.get(PAGE).state == mode
    (page,) = _second(await _dashboard(ready, entry))
    assert "button." not in json.dumps(page)
    words = _words(ready)
    if mode == "trial":
        assert page["title"].startswith("TRIAL, controls nothing")
        for card in page["cards"]:
            name = card["content"].split("'")[3]
            assert words[name].startswith("TRIAL, controls nothing")
    else:
        assert "wait 3 minutes" in words["notice"]
        assert "Mode:" not in words["first"] and "Cost today" in words["first"]


async def test_h10_an_ended_set_is_not_shown_as_present(ready, clock, monkeypatch):
    entry = await _start(ready, {"shared_targets": _block()}, "options")
    await _go(ready, clock, 220)
    assert "Mode:" in _words(ready)["first"]
    shared = _planner(ready, entry).meters.shared
    monkeypatch.setattr(shared, "_look", lambda: None)
    await _go(ready, clock, 200)
    assert "no valid target" in _words(ready)["first"]
    assert "Mode:" not in _words(ready)["first"]


METER = {c.CONF_EXTRA_CONNECTIONS: [HOUSE]}


async def test_h10_meter_only_and_removed(ready, clock, own_page):
    entry = await _start(ready, {}, "options")
    alone = await _dashboard(ready, entry)
    await _change(ready, entry, METER)
    saved = await _dashboard(ready, entry)
    (page,) = _second(saved)
    (card,) = page["cards"]
    assert card["title"] == "Annex"
    for value in ("use_today", "price", "status", "cost_today"):
        assert f"sensor.electricity_planner_annex_{value}" in card["content"]
    assert "METER_" not in card["content"] and "not counted" in card["content"]
    assert "Mode" not in card["content"]
    assert ready.states.get(PAGE) is None
    assert _others(saved) == _others(alone)
    await _change(ready, entry, {c.CONF_EXTRA_CONNECTIONS: []})
    removed = await _dashboard(ready, entry)
    assert removed == alone


async def test_h10_removing_the_shared_house_removes_page_and_sensor(ready, clock):
    entry = await _start(ready, {"shared_targets": _block()}, "options")
    await _go(ready, clock, 30)
    assert ready.states.get(PAGE)
    await _change(ready, entry, {"shared_targets": {}})
    await _go(ready, clock, 30)
    assert ready.states.get(PAGE) is None
    assert not _second(await _dashboard(ready, entry))


@pytest.mark.parametrize("fault", ["loading", "template", "words", "view", "kind"])
@pytest.mark.parametrize("mode", ["on", "off", "trial", "meter"])
async def test_h10_any_fault_leaves_only_that_page_out(
    ready, clock, monkeypatch, caplog, mode, fault, own_page
):
    options = METER if mode == "meter" else {"shared_targets": _block(mode)}
    entry = await _start(ready, options, "options")
    good = await _dashboard(ready, entry)
    assert _second(good)
    load = dashboard._async_load_template_text

    async def broken(hass, name):
        if name != shared_page.TEMPLATE:
            return await load(hass, name)
        if fault == "loading":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte")
        return None if fault == "template" else "houses: ["

    def fail(*_args):
        raise RuntimeError("it fails")

    if fault == "kind":
        monkeypatch.setattr(shared_page, "kind_of", fail)
    elif fault == "view":
        monkeypatch.setattr(shared_page, "view", fail)
    else:
        monkeypatch.setattr(dashboard, "_async_load_template_text", broken)
    caplog.clear()
    saved = await _dashboard(ready, entry)
    assert not _second(saved) and _others(saved) == _others(good)
    assert "two_houses" not in saved[dashboard.MANAGED_KEY]
    told = [r for r in caplog.records if "page of the two houses" in r.getMessage()]
    assert len(told) == 1


async def test_h10_a_page_that_fails_is_left_out(ready, clock, monkeypatch, own_page):
    entry = await _start(ready, {"shared_targets": _block()}, "options")
    good = await _dashboard(ready, entry)
    monkeypatch.setattr(shared_page, "view", lambda *_: 1 / 0)
    saved = await _dashboard(ready, entry)
    assert not _second(saved) and _others(saved) == _others(good)
    assert "two_houses" not in saved[dashboard.MANAGED_KEY]


# -- the balance in words ---------------------------------------------------------------
@pytest.mark.parametrize(
    "balance,words",
    [
        (1.25, "Second owes First EUR 1.25"),
        (-1.25, "First owes Second EUR 1.25"),
        (0.0, "nobody owes anything"),
    ],
)
async def test_the_balance_in_words(ready, clock, balance, words):
    entry = await _start(ready, {"shared_targets": _block()}, "options")
    ready.states.async_set(
        BALANCE,
        str(balance),
        {
            "counting_since": "2027-01-04T11:00:00+00:00",
            "unknown_cost_kwh": 2.0,
            "first_in_battery": 0.5,
            "first_corrections": 0.1,
        },
    )
    ready.states.async_set("sensor.electricity_planner_shared_second_gap", "1.5")
    names = {"first": "First", "second": "Second"}
    told = shared_page.balance_words(ready, entry, names)
    assert words in told
    for part in (
        "money still in the battery EUR 0.50",
        "in corrections EUR 0.10",
        "1.5 h without measurement",
        "unknown cost in the battery: 2.00 kWh",
        "Counted since ",
        "estimate, not an invoice",
        "no longer settled",
    ):
        assert part in told


@pytest.mark.parametrize(
    "state,missing,words",
    [
        ("0.0", 0, "Cost today: EUR 0.00"),
        ("unknown", 0.5, "Cost today: not counted; 0.5 kWh without a price"),
        ("1.2", 0.25, "Cost today: EUR 1.20; 0.25 kWh without a price"),
    ],
)
async def test_the_cost_of_today(ready, clock, state, missing, words):
    block = _block()
    block["second"]["connection"] = "annex"
    entry = await _start(ready, {"shared_targets": block, **METER}, "options")
    ready.states.async_set(
        "sensor.electricity_planner_annex_cost_today",
        state,
        {"use_without_price_kwh": missing},
    )
    assert shared_page.cost_words(ready, entry, "second") == words
    assert shared_page.cost_words(ready, entry, "first").endswith("not counted")
    _report(ready)


# -- H16 ------------------------------------------------------------------------------
def test_h16_the_sentences_are_in_the_documentation():
    text = (Path(__file__).parent.parent / "docs" / "two-houses.md").read_text()
    for sentence in (
        "estimate, not an invoice",
        "after a start the money in the battery is no longer settled",
        "Old history of a removed second house stays until you delete it: Developer "
        "tools, Statistics, search the entity IDs of that house (listed in the "
        "documentation), and delete only those rows. The planner deletes nothing.",
    ):
        assert sentence.lower() in text.lower()


async def test_h10_a_change_writes_the_view_again_and_the_page_comes_back(
    ready, clock, monkeypatch
):
    written = AsyncMock()
    monkeypatch.setattr(shared_targets, "async_setup_or_update_dashboard", written)
    entry = await _start(ready, {"shared_targets": _block()}, "options")
    await _go(ready, clock, 30)
    assert not written.await_count
    for count, options in enumerate(
        ({"shared_targets": {}}, {"shared_targets": _block()}), 1
    ):
        await _change(ready, entry, options)
        await _go(ready, clock, 30)
        assert written.await_count == count
    assert ready.states.get(PAGE)
