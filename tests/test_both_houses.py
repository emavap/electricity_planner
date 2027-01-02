"""Two houses on the dashboard: the picture, and the name of its house at every card.

The drawing itself runs in node, as button-card runs it, so a wrong sign or a 0 in the
place of a missing value is seen here.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electricity_planner import (
    both_houses,
    dashboard,
    shared_page,
    shared_targets,
)
from custom_components.electricity_planner import const as c
from custom_components.electricity_planner.meter_flow import MeterPages
from tests.test_connection_lock import _start
from tests.test_meter_connection import HOUSE
from tests.test_shared_page import _change, _dashboard
from tests.test_shared_targets import _block, _go, clock  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

# flake8: noqa: F811
METER = {c.CONF_EXTRA_CONNECTIONS: [{**HOUSE, "first_name": "Barn"}]}
PRICE = "sensor.electricity_planner_current_electricity_price"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


@pytest.fixture
def drawn(monkeypatch):
    """Both HACS cards are there."""

    async def installed(_hass):
        return {dashboard.BUTTON_CARD, dashboard.APEXCHARTS_CARD}

    monkeypatch.setattr(dashboard, "_installed_cards", installed)


def _picture(saved):
    return saved["views"][0]["sections"][0]["cards"][0]


def _pages(saved):
    return {page["path"]: page for page in saved["views"]}


def _headings(page):
    return [
        card["heading"]
        for section in page["sections"]
        for card in section["cards"]
        if card["type"] == "heading"
    ]


# -- the pages ----------------------------------------------------------------------------
@pytest.mark.parametrize("options", [{}, {"shared_targets": {}}])
async def test_one_house_runs_nothing_of_this(
    ready, clock, drawn, monkeypatch, options
):
    entry = await _start(ready, options, "options")
    saved = await _dashboard(ready, entry)
    monkeypatch.setattr(both_houses, "async_show", _not_there)
    assert await _dashboard(ready, entry) == saved
    assert saved[dashboard.MANAGED_KEY] == {"entry_id": entry.entry_id, "version": 43}
    assert "First house" not in json.dumps(saved)


async def _not_there(*_args):
    return False


async def test_a_meter_gives_the_picture_and_no_page_of_its_own(ready, clock, drawn):
    entry = await _start(ready, METER, "options")
    saved = await _dashboard(ready, entry)
    assert "two-houses" not in _pages(saved)
    both = _picture(saved)["variables"]["both"]
    assert (both["first"], both["second"]["name"]) == ("Barn", "Annex")
    assert both["second"]["live"] is False
    meter = "sensor.electricity_planner_annex_"
    # Straight from the meter; the sensor of the planner only says whether it is silent.
    assert both["second"]["grid"] == [
        {"id": "sensor.annex_meter", "turned": False, "alive": f"{meter}import_w"}
    ]
    assert both["second"]["price"] == f"{meter}price"
    used = _picture(saved)["triggers_update"]
    for value in ("import_w", "price", "use_today", "cost_today"):
        assert meter + value in used
    cards = [card for part in saved["views"][0]["sections"] for card in part["cards"]]
    assert sum("variables.sources" in both_houses._body(card) for card in cards) == 1
    # Its own values stand under its own name, and nowhere else.
    pages = _pages(saved)
    prices, technical = (pages[p]["sections"][-1] for p in ("prices", "technical"))
    assert prices["cards"][0]["heading"] == "Annex · Now, per kWh"
    assert f"{meter}price" in prices["cards"][1]["content"]
    assert technical["cards"][0]["heading"] == "Annex"
    content = technical["cards"][1]["content"]
    for value in ("import_w", "use_today", "cost_today", "status"):
        assert meter + value in content
    assert "SECOND_" not in json.dumps(saved)


@pytest.mark.parametrize("cards", [set(), {dashboard.BUTTON_CARD}])
@pytest.mark.parametrize("options", [METER, {"shared_targets": _block()}])
async def test_every_card_says_its_house(
    ready, clock, drawn, monkeypatch, cards, options
):
    async def installed(_hass):
        return cards

    monkeypatch.setattr(dashboard, "_installed_cards", installed)
    entry = await _start(ready, options, "options")
    saved = await _dashboard(ready, entry)
    names = ("Barn", "Annex") if options is METER else ("First", "Second")
    for page in saved["views"]:
        if page["path"] == "two-houses":
            continue
        for number, section in enumerate(page["sections"]):
            cards_ = section["cards"]
            if page["path"] == "electricity-planner" and number == 0 and cards:
                assert len(cards_) == 1  # the picture, with both names in it
                continue
            last = None
            for card in cards_:
                if card["type"] == "heading":
                    last = card["heading"]
                    assert last.split(" · ")[0] in names
                elif card.get("title") == "Sensors":
                    last = None  # of the whole planner
                elif card.get("title") or card.get("header"):
                    assert last in names, card
                    last = None
            assert any(card["type"] == "heading" for card in cards_)


@pytest.mark.parametrize("mode,live", [("off", False), ("trial", False), ("on", True)])
async def test_only_with_the_targets_on_the_second_house_is_connected(
    ready, clock, drawn, mode, live
):
    entry = await _start(ready, {"shared_targets": _block(mode)}, "options")
    both = _picture(await _dashboard(ready, entry))["variables"]["both"]
    assert both["second"]["live"] is live
    assert both["middle"]["shared"] is live and both["middle"]["soc"] == "sensor.bank"


async def test_without_button_card_the_second_house_has_its_values(ready, clock):
    entry = await _start(ready, METER, "options")
    saved = await _dashboard(ready, entry)
    assert "custom:button-card" not in json.dumps(saved)
    cards = saved["views"][0]["sections"][0]["cards"]
    assert [card.get("heading") for card in cards].count("Annex") == 1
    meter = "sensor.electricity_planner_annex_"
    for power, price, use, words in (
        ("500", "0.38", "1.25", ("500 W from the grid", "38.0 ct/kWh", "1.2 kWh")),
        ("-500", "0.38", "1.25", ("500 W to the grid", "38.0 ct/kWh", "1.2 kWh")),
        ("unavailable", "unknown", "0", ("Grid power | -- |", "Price now | -- |")),
    ):
        ready.states.async_set(
            "sensor.annex_meter", power, {"unit_of_measurement": "W"}
        )
        ready.states.async_set(f"{meter}import_w", power)
        ready.states.async_set(f"{meter}price", price)
        ready.states.async_set(f"{meter}use_today", use)
        said = Template(cards[-1]["content"], ready).async_render(parse_result=False)
        assert all(word in said for word in words)
        assert ("to the grid" in said) is (power == "-500")
    assert "two-houses" not in _pages(saved)


@pytest.mark.parametrize("fault", ["missing", "broken", "half", "chart", "problem"])
async def test_a_fault_leaves_the_pages_of_before(
    ready, clock, drawn, monkeypatch, caplog, fault
):
    entry = await _start(ready, METER, "options")
    with monkeypatch.context() as patch:
        patch.setattr(both_houses, "async_show", _not_there)
        before = await _dashboard(ready, entry)
    load = dashboard._async_load_template_text

    async def broken(hass, name):
        text = await load(hass, name)
        if fault == "chart" and name == dashboard.VISUAL_FILENAME:
            return text.replace("variables.sources", "variables.other")
        if name != both_houses.TEMPLATE:
            return text
        return {
            "missing": None,
            "broken": "picture: [",
            "half": "picture: {type: custom:button-card}\nprice: {content: x}",
        }.get(fault, text)

    monkeypatch.setattr(dashboard, "_async_load_template_text", broken)
    if fault == "problem":
        monkeypatch.setattr(both_houses, "_name_pages", lambda new, *_: new.clear())
    saved = await _dashboard(ready, entry)
    assert "The pages for two houses are left out" in caplog.text
    assert "two-houses" in _pages(saved) and "both.second" not in json.dumps(saved)
    if fault != "chart":
        assert saved == before


# -- the names -------------------------------------------------------------------------------
async def test_the_name_comes_only_from_the_settings(ready, clock, drawn):
    nameless = {c.CONF_EXTRA_CONNECTIONS: [HOUSE]}
    entry = await _start(ready, nameless, "options")
    assert _picture(await _dashboard(ready, entry))["variables"]["both"]["first"] == (
        "First house"
    )
    # The name of the shared targets counts first: never two different ones.
    await _change(ready, entry, {**METER, "shared_targets": _block("off")})
    both = _picture(await _dashboard(ready, entry))["variables"]["both"]
    assert (both["first"], both["second"]["name"]) == ("First", "Second")


async def test_a_changed_name_writes_the_dashboard_and_loads_nothing(
    ready, clock, monkeypatch
):
    written = []

    async def write(_hass, entry):
        written.append(entry.entry_id)

    monkeypatch.setattr(shared_targets, "async_setup_or_update_dashboard", write)
    entry = await _start(ready, METER, "options")
    planner = ready.data[c.DOMAIN][entry.entry_id]
    ids = {state.entity_id for state in ready.states.async_all()}
    new = {c.CONF_EXTRA_CONNECTIONS: [{**HOUSE, "first_name": "Mill"}]}
    await _change(ready, entry, new)
    assert written == [entry.entry_id]
    assert ready.data[c.DOMAIN][entry.entry_id] is planner
    assert {state.entity_id for state in ready.states.async_all()} == ids
    await _change(ready, entry, {**new})
    assert len(written) == 1


@pytest.mark.parametrize("shared", [False, True])
async def test_the_field_is_only_there_without_a_name_in_the_targets(
    ready, clock, shared
):
    options = {**METER, **({"shared_targets": _block("off")} if shared else {})}
    entry = await _start(ready, options, "options")
    pages = MeterPages()
    pages.hass, pages._entry, pages.data = ready, entry, {}
    pages._meter = dict(METER[c.CONF_EXTRA_CONNECTIONS][0])
    shown = {}
    pages.async_show_form = lambda **form: shown.update(form)
    await pages.async_step_meter()
    assert ("first_name" in shown["data_schema"].schema) is not shared
    pages.async_create_entry = lambda title, data: data
    saved = pages._save({**HOUSE, "key": "new", "first_name": "Mill"})
    found = [i.get("first_name") for i in saved[c.CONF_EXTRA_CONNECTIONS]]
    assert found == (["Barn", "Mill"] if shared else [None, "Mill"])


def test_long_and_strange_names():
    assert both_houses.short("Annex") == "Annex"
    for name in ("The farmhouse of the grandparents", "x" * 60):
        cut = both_houses.short(name)
        assert len(cut) <= both_houses.NAME_LENGTH and cut.endswith("…")
    assert "[[[" not in both_houses.plain("[[[[[ return 1 ]]]")


# -- the drawing -----------------------------------------------------------------------------
RUN = """
const {body, variables, states} = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const code = body.trim().replace(/^\\[\\[\\[/, '').replace(/\\]\\]\\]$/, '');
Date.now = () => Date.UTC(2027, 0, 4, 12, 20);
const entity = states['sensor.chart'];
console.log(new Function('states', 'variables', 'entity', 'hass', code)(states, variables, entity, {config: {time_zone: 'UTC'}}));
"""
SOURCES = {"sun": ["sensor.sun"], "house": ["sensor.h"], "grid": ["sensor.g"]}


def _run(body, variables, states):
    data = json.dumps({"body": body, "variables": variables, "states": states})
    done = subprocess.run(
        [NODE, "-e", RUN], input=data, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _draw(
    grid2="230", live=False, sign=1, power="-1200", names=("Barn", "Annex"), **more
):
    """Return the two drawings; ``more`` replaces states."""
    replacements = {
        ref.placeholder: ref.placeholder for ref in dashboard.ENTITY_REFERENCES
    }
    text = dashboard._apply_replacements(
        dashboard._load_template_text(both_houses.TEMPLATE), replacements
    )
    picture = dashboard.yaml.safe_load(text)["picture"]
    main = {"soc": "sensor.soc", "power": "sensor.p", "sign": sign, "name": "Large"}
    second = {
        "name": names[1],
        "live": live,
        "grid": [{"id": "sensor.g2", "turned": False, "alive": "sensor.alive"}],
        "inverter": [{"id": "sensor.i2", "turned": False}],
        "sun": [],
        "price": "sensor.price2",
        "use": "sensor.use",
        "cost": "sensor.cost",
    }
    variables = {
        "batteries": [main],
        "sources": {**SOURCES, "car": []},
        "both": {
            "first": names[0],
            "second": second,
            "middle": {**main, "shared": live},
            "others": [],
            "inverter": [{"id": "sensor.i1", "turned": False}],
        },
    }
    since = more.pop("since", None)
    alive = more.pop("alive", grid2)
    values = {
        "sun": ("0", "W"),
        "h": ("4300", "W"),
        "g": ("-3.1", "kW"),
        "p": (power, "W"),
        "soc": ("54", "%"),
        "g2": (grid2, "W"),
        "i1": ("-1300", "W"),
        "i2": ("-2500", "W"),
        "price2": ("0.38", "EUR/kWh"),
        "use": ("6.42", "kWh"),
        "cost": ("2.44", "EUR"),
    }
    values.update({key: (value, values[key][1]) for key, value in more.items()})
    states = {
        f"sensor.{key}": {"state": v, "attributes": {"unit_of_measurement": unit}}
        for key, (v, unit) in values.items()
    }
    states["sensor.alive"] = {"state": alive, "attributes": {}}
    states["sensor.use"]["attributes"]["since"] = since
    states[PRICE] = {"state": "0.2071", "attributes": {}}
    html = _run(picture["custom_fields"]["body"], variables, states)
    assert "NaN" not in html and "undefined" not in html and "null" not in html
    row, pile = html.split('class="ep-pile"')
    return row, pile


def _words(html):
    return re.findall(r"ellipsis;color[^>]*>(.*?)</div>", html)


def _arrows(html):
    """Return (x of the tail, x of the point) of every arrow on the line of the houses."""
    found = re.findall(r'<path class="head" d="M([\d.]+) ([\d.]+) L([\d.]+) ', html)
    return {
        (round(float(tail)), round(float(tip)))
        for tip, y, tail in found
        if float(y) == 165
    }


@needs_node
def test_the_normal_evening():
    for html in _draw():
        words = _words(html)
        for word in ("21 ct/kWh", "3.1 kW", "4.3 kW", "38 ct/kWh", "Barn", "Annex"):
            assert word in words
        assert words.count("230 W") == 2
        assert any("Large" in w and "1.2 kW" in w for w in words)
        assert any("6.4 kWh" in w and "€ 2.44" in w for w in words)
        assert 'class="apart"' in html and "Shared battery" not in html
    # Grid to house, battery to the first house, and the second grid to its house.
    assert _arrows(_draw()[0]) == {(185, 203), (355, 337), (815, 797)}


@needs_node
def test_the_second_house_gives_to_the_grid():
    row, _pile = _draw(grid2="-1850")
    assert "1.9 kW" in _words(row)
    assert (863, 881) in _arrows(row)
    # What it uses itself cannot be known then.
    assert "--" in _words(row)


@needs_node
@pytest.mark.parametrize("gone", ["unavailable", "unknown", ""])
def test_a_missing_value_is_never_zero(gone):
    for html in _draw(
        sun="5", grid2=gone, price2=gone, use=gone, cost=gone, soc=gone, power=gone
    ):
        words = [word for word in _words(html) if word != "5 W"]
        assert words.count("--") >= 3 and "-- ct/kWh" in words
        assert any("-- kWh" in w and "€ --" in w for w in words)
        assert not any(re.search(r"(^|[^\d.])0(\.0+)? (W|kW|kWh|%)", w) for w in words)


@needs_node
def test_the_second_inverter_is_live():
    for html in _draw(grid2="150", live=True, power="-3900"):
        words = _words(html)
        assert 'class="apart"' not in html and "Not" not in " ".join(words)
        assert any(w.startswith("Shared battery") and "3.9 kW" in w for w in words)
        assert {"1.3 kW", "2.5 kW", "2.6 kW"} <= set(words)  # 150 W and 2500 W
    assert (645, 663) in _arrows(_draw(live=True)[0])


@needs_node
def test_names_are_text_and_never_html():
    bad = "<img src=x onerror=alert(1)>&\"'"
    for html in _draw(names=(bad, bad)):
        assert "<img" not in html and "&#60;img" in html


@needs_node
async def test_the_chart_says_the_same_price_as_the_picture(ready, clock, drawn):
    """The chart takes the average of its hour: beside the picture, the price of now."""
    entry = await _start(ready, METER, "options")
    two = await _dashboard(ready, entry)
    await _change(ready, entry, {})
    one = await _dashboard(ready, entry)
    hour = datetime(2027, 1, 4, 12, tzinfo=timezone.utc)
    data = [
        {"start": (hour + timedelta(minutes=15 * i)).isoformat(), "price": 0.2 + i / 50}
        for i in range(12)
    ]
    states = {"sensor.chart": {"state": "x", "attributes": {"data": data}}}

    price_id = er.async_get(ready).async_get_entity_id(
        "sensor", c.DOMAIN, f"{entry.entry_id}_price_analysis"
    )

    def now(saved, price):
        cards = [
            card
            for section in saved["views"][0]["sections"]
            for card in section["cards"]
            if "Average per hour, ct/kWh" in both_houses._body(card)
        ]
        (card,) = cards
        found = {**states, price_id: {"state": price, "attributes": {}}}
        html = _run(card["custom_fields"]["body"], {}, found)
        assert html.count('class="now"') == 1
        return re.search(r'class="now"[^>]*>([^<]*)<', html)[1]

    for saved in (one, two):
        base = saved["button_card_templates"]["electricity_planner"]
        assert price_id in base["triggers_update"]
        assert now(saved, "0.2071") == "Now 21 ct/kWh"  # the hour is 23 on average
        assert now(saved, "unavailable") == "Now -- ct/kWh"


@needs_node
def test_a_small_flow_has_its_arrow_and_nothing_is_grey():
    row, _pile = _draw(grid2="3", power="0")
    assert (815, 797) in _arrows(row) and "3 W" in _words(row)
    assert not {(355, 337), (415, 433)} & _arrows(row)
    assert re.search(r"color:var\(--secondary-text-color\);font-weight:500\">0 W<", row)


# -- the words -------------------------------------------------------------------------------
def _card(saved, path, title):
    for section in _pages(saved)[path]["sections"]:
        for card in section["cards"]:
            if card.get("title") == title:
                return card["content"]
    raise AssertionError(title)


async def test_technical_says_cents_times_and_units(ready, clock, drawn):
    entry = await _start(ready, {}, "options")
    saved = await _dashboard(ready, entry)
    content = _card(saved, "technical", "Why (texts of the planner)")
    ids = re.findall(r"state_attr\('([^']+)', '([^']+)'\)", content)
    told = (
        "No eligible buy slots are currently available at or below -0.010€/kWh "
        "before 2027-01-05T10:00:00+00:00",
        "Arbitrage mode disabled",
        "Peak is 4729W, 3.68kW, 12.5kWh and 300Wh",
        "Net feed-in price 0.068€/kWh ≥ 0.010€/kWh - enable solar export (surplus: 0W)",
        None,
    )
    for (entity_id, key), text in zip(ids, told):
        old = ready.states.get(entity_id)
        ready.states.async_set(
            entity_id, "on", {**(old.attributes if old else {}), key: text}
        )
    said = Template(content, ready).async_render(parse_result=False)
    at = dt_util.as_local(datetime(2027, 1, 5, 10, tzinfo=timezone.utc))
    for words in (
        f"No hours at or below -1.0 ct/kWh before {at:%a %H:%M}",
        "Selling from the battery is off",
        "Peak is 4729 W, 3.68 kW, 12.5kWh and 300Wh",
        "Sell price 6.8 ct/kWh ≥ 1.0 ct/kWh, so the sun may be sold (left over: 0 W)",
        "Not known",
    ):
        assert words in said
    assert "€/kWh" not in said and "+00:00" not in said


async def test_technical_answers_its_questions(ready, clock, drawn):
    entry = await _start(ready, {}, "options")
    content = _card(
        await _dashboard(ready, entry),
        "technical",
        "What the planner allows and sends",
    )
    planner = "electricity_planner_"
    for entity_id, state in (
        (f"sensor.{planner}battery_soc_average", "68.875"),
        (f"sensor.{planner}data_unavailable_duration", "0.0"),
        (f"binary_sensor.{planner}solar_derating_alarm", "off"),
    ):
        unique = {r.placeholder: r.unique_suffix for r in dashboard.ENTITY_REFERENCES}
        real = er.async_get(ready).async_get_entity_id(
            entity_id.split(".")[0],
            c.DOMAIN,
            f"{entry.entry_id}_{unique[entity_id]}",
        )
        ready.states.async_set(real, state)
    said = Template(content, ready).async_render(parse_result=False)
    assert "| All batteries together | 69% |" in said
    assert "| Inverter above its limit | No |" in said
    assert "Without prices for" not in said
    rows = [line for line in said.splitlines() if line.startswith("|")]
    assert said.strip().splitlines() == rows  # an empty line would end the table


async def test_the_second_house_in_words(ready, clock, drawn):
    entry = await _start(ready, METER, "options")
    saved = await _dashboard(ready, entry)
    content = _pages(saved)["technical"]["sections"][-1]["cards"][1]["content"]
    meter = "sensor.electricity_planner_annex_"
    for power, words in (
        ("1234", "1,234 W from the grid"),
        ("-50", "50 W to the grid"),
        ("unavailable", "| Grid power | -- |"),
    ):
        ready.states.async_set(
            "sensor.annex_meter", power, {"unit_of_measurement": "W"}
        )
        ready.states.async_set(f"{meter}import_w", power)
        ready.states.async_set(f"{meter}use_today", "unknown")
        said = Template(content, ready).async_render(parse_result=False)
        assert words in said and "| Use today | -- |" in said


@pytest.mark.parametrize(
    "key,text,words",
    [
        (
            "next",
            "No grid charging until 24:00 today",
            "No grid charging before midnight",
        ),
        (
            "next",
            "No grid charging until 24:00 tomorrow",
            "No grid charging before midnight tomorrow",
        ),
        (
            "next_detail",
            "“Never charge from the grid” is on.",
            "“No grid charging” is on.",
        ),
        # The clock stands at 13:00 on a Monday.
        ("car_why", "Plug it in before 08:00.", "Plug it in before Tuesday at 08:00."),
        ("car_why", "Plug it in before 18:00.", "Plug it in before Monday at 18:00."),
        ("car_why", "Power costs 27 cent now.", "Power costs 27 cent now."),
    ],
)
async def test_the_page_why_says_it_clearly(hass, freezer, key, text, words):
    """Only the page: the sentence of the sensor stays as it is."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(datetime(2027, 1, 4, 12, tzinfo=timezone.utc))
    plan = "sensor.electricity_planner_plan"
    hass.states.async_set(plan, "x", {key: text})
    page = dashboard.yaml.safe_load(dashboard._load_template_text())["views"][4]
    cards = [card for section in page["sections"] for card in section["cards"]]
    (card,) = [c_ for c_ in cards if f"'{key}')" in c_.get("content", "")]
    said = Template(card["content"], hass).async_render(parse_result=False)
    assert words in said.replace("### ", "").splitlines()


async def test_without_button_card_a_turned_sensor_in_kw_says_the_way(ready, clock):
    block = _block("off")
    block["second"]["import_is_negative"] = True
    entry = await _start(ready, {"shared_targets": block}, "options")
    saved = await _dashboard(ready, entry)
    content = saved["views"][0]["sections"][0]["cards"][-1]["content"]
    for power, unit, words in (
        ("-0.5", "kW", "500 W from the grid"),
        ("500", "W", "500 W to the grid"),
        ("500", None, "Grid power | -- |"),
    ):
        ready.states.async_set(
            "sensor.second_meter", power, {"unit_of_measurement": unit} if unit else {}
        )
        assert words in Template(content, ready).async_render(parse_result=False)
    assert "Use today" not in content and "SECOND_" not in content


async def test_the_name_of_the_first_house_is_in_no_entity(ready, clock, drawn):
    """The gate: shared targets that are off, without a name for the first house."""
    block = _block("off")
    del block["first"]["name"]
    entry = await _start(ready, {"shared_targets": block, **METER}, "options")
    await _go(ready, clock, 30)
    page = ready.states.get("sensor.electricity_planner_two_houses")
    assert page.attributes["first"].startswith("**First house**")
    assert not [s for s in ready.states.async_all() if "Barn" in str(s.as_dict())]
    saved = await _dashboard(ready, entry)
    assert _picture(saved)["variables"]["both"]["first"] == "Barn"
    # The page itself still calls the house by the same name as the other pages.
    said = Template(
        _pages(saved)["two-houses"]["cards"][0]["content"], ready
    ).async_render(parse_result=False)
    assert said.startswith("**Barn**") and "First house" not in said


@needs_node
def test_a_silent_meter_used_nothing_known():
    """Its total of today begins at 0, also when no reading came."""
    for html in _draw(grid2="unavailable", use="0.0", cost="0.0"):
        assert any("-- kWh" in w and "€ --" in w for w in _words(html))
    for html in _draw(use="0.0", cost="0.0"):
        assert any("0.0 kWh" in w and "€ 0.00" in w for w in _words(html))


@pytest.mark.parametrize(
    "told,names",
    [
        (("", ""), ("Second house", "First house")),  # swapped
        (
            ("", ""),
            ("Second house", "Annex"),
        ),  # the gate: equal to the other's told name
        (("", ""), ("Barn", "First house")),
        (("House 1", ""), ("House 1", "House 12")),
        (("", "House 12"), ("House 1", "House 12")),
        (
            ("", "First house 2"),
            ("Barn", "First house 2"),
        ),  # one told name in the other
        (("", ""), ("Same", "Same")),
        (("", "First house"), ("Barn", "First house")),  # told the same, shown apart
        (("", ""), ("Ba\ue000rn\ue001", "{{ 1 }} <b>")),
    ],
)
def test_the_page_exchanges_both_names_at_once(hass, told, names):
    meter = {**HOUSE, "name": names[1], "first_name": names[0]}
    roles = ("first", "second")
    block = {role: {"name": name} for role, name in zip(roles, told)}
    block["second"]["connection"] = HOUSE["key"]
    block["second"]["inverter_entity"] = "sensor.inverter"
    entry = MockConfigEntry(
        options={"shared_targets": block, c.CONF_EXTRA_CONNECTIONS: [meter]}
    )
    assert tuple(shared_page.name_of(entry, role) for role in roles) == names
    said = [name or f"{role.title()} house" for role, name in zip(roles, told)]
    clean = [re.sub("[<>*{}\ue000\ue001]", "", name) for name in names]
    for role, old, new in zip(roles, said, clean):
        text = f"**{old}**"
        if said[0] != said[1]:
            text += f" {said[1]} owes {said[0]}"
            new += f"** {clean[1]} owes {clean[0]}"
        else:
            new += "**"
        hass.states.async_set("sensor.page", "off", {role: text})
        content = f"{{{{ state_attr('sensor.page', '{role}') or 'Not available.' }}}}"
        cooked = shared_page._same_names(entry, content)
        assert Template(cooked, hass).async_render(parse_result=False) == f"**{new}"
        hass.states.async_set("sensor.page", "off", {})
        assert Template(cooked, hass).async_render(parse_result=False) == (
            "Not available."
        )


# -- 7.1.2 -----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "turned,raw,unit,alive,words",
    [
        (False, "0.4", "kW", "900", "400 W from the grid"),
        (True, "0.4", "kW", "900", "400 W to the grid"),
        (True, "-400", "W", "900", "400 W from the grid"),
        (False, "400", "W", "unavailable", "Grid power | -- |"),  # silent: still 400
        (False, "unavailable", "W", "400", "Grid power | -- |"),
    ],
)
async def test_the_power_comes_straight_from_the_meter(
    ready, clock, turned, raw, unit, alive, words
):
    item = {**HOUSE, "import_is_negative": turned}
    entry = await _start(ready, {c.CONF_EXTRA_CONNECTIONS: [item]}, "options")
    saved = await _dashboard(ready, entry)
    content = _pages(saved)["technical"]["sections"][-1]["cards"][1]["content"]
    ready.states.async_set("sensor.annex_meter", raw, {"unit_of_measurement": unit})
    ready.states.async_set("sensor.electricity_planner_annex_import_w", alive)
    assert words in Template(content, ready).async_render(parse_result=False)


@needs_node
def test_a_silent_meter_is_not_drawn_with_its_old_power():
    for alive, shown in (("230", 2), ("unavailable", 0)):
        for html in _draw(alive=alive):
            assert _words(html).count("230 W") == shown


@needs_node
@pytest.mark.parametrize(
    "since,label",
    [
        ("2027-01-04T05:24:10+00:00", "Since 05:24"),
        ("2027-01-04T00:00:00+00:00", "Today"),
        (None, "Today"),
    ],
)
def test_a_part_of_the_day_is_not_called_today(since, label):
    for html in _draw(since=since):
        (words,) = [word for word in _words(html) if "6.4 kWh" in word]
        assert words.startswith(label)


async def test_technical_says_since_when_it_counts(ready, clock):
    entry = await _start(ready, METER, "options")
    saved = await _dashboard(ready, entry)
    content = _pages(saved)["technical"]["sections"][-1]["cards"][1]["content"]
    midnight = dt_util.start_of_local_day()
    for since, label in (
        (midnight + timedelta(hours=5, minutes=24), "since 05:24"),
        (midnight, "today"),
    ):
        ready.states.async_set(
            "sensor.electricity_planner_annex_use_today",
            "1.5",
            {"since": dt_util.as_utc(since).isoformat()},
        )
        said = Template(content, ready).async_render(parse_result=False)
        assert f"| Use {label} | 1.5 kWh |" in said and f"| Cost {label} |" in said


@needs_node
def test_the_tile_says_that_the_battery_rests():
    page = dashboard.yaml.safe_load(
        dashboard._load_template_text(dashboard.VISUAL_FILENAME)
    )
    code = page["cards"][0]["custom_fields"]["body"]
    variables = {"batteries": [], "look": {"icon": "x", "warning": None}}
    states = {"sensor.chart": {"state": "resting", "attributes": {"short": "Waiting"}}}
    html = _run(code, variables, states)
    assert ">Battery rests<" in html and "Waiting" not in html


@pytest.mark.parametrize(
    "state,short", [("resting", "Waiting"), ("x", "Battery is full")]
)
def test_the_standard_page_says_it_too(hass, state, short):
    hass.states.async_set("sensor.electricity_planner_plan", state, {"short": short})
    page = dashboard.yaml.safe_load(
        dashboard._load_template_text(dashboard.STANDARD_FILENAME)
    )
    said = Template(page["cards"][0]["content"], hass).async_render(parse_result=False)
    assert ("Battery rests" if short == "Waiting" else short) in said


@pytest.mark.parametrize("nord_pool", [None, "abc"])
async def test_before_the_first_prices_there_are_no_empty_charts(
    ready, clock, drawn, nord_pool
):
    options = {**METER, c.CONF_NORDPOOL_CONFIG_ENTRY: nord_pool}
    entry = await _start(ready, options, "options")
    page = _pages(await _dashboard(ready, entry))["prices"]
    cards = [card for section in page["sections"] for card in section["cards"]]
    charts = {both_houses._title(x): x for x in cards if "apexcharts" in x["type"]}
    for title, card in charts.items():
        if "last 24 hours" in title:
            assert "visibility" not in card  # the history stays
            continue
        (rule,) = card["visibility"]
        assert rule["state_not"] == ["unavailable", "unknown"]
        above = cards[cards.index(card) - 1]
        assert above["type"] == "heading" and above["visibility"] == card["visibility"]
    assert len(charts) == 3
    text = json.dumps(page)
    assert ("Is Nord Pool chosen" in text) is (nord_pool is None)
    assert text.count("Waiting for prices.") == (1 if nord_pool else 0)


async def test_without_the_chart_card_nothing_waits_twice(ready, clock):
    entry = await _start(ready, {}, "options")
    saved = await _dashboard(ready, entry)
    assert "visibility" not in json.dumps(_pages(saved)["prices"])


def test_the_price_history_has_steps_and_gaps():
    page = dashboard.yaml.safe_load(dashboard._load_template_text())["views"][1]
    cards = [card for section in page["sections"] for card in section["cards"]]
    (card,) = [x for x in cards if "last 24 hours" in (both_houses._title(x) or "")]
    for series in card["series"]:
        assert (series["curve"], series["fill_raw"]) == ("stepline", "null")
