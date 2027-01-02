"""Release 6.11.0: the drawn first page, and whose dashboard is written."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml
from homeassistant.exceptions import HomeAssistantError

from custom_components.electricity_planner import dashboard
from tests.test_dashboard_coverage import (
    _Collection,
    _entity_map,
    _entry,
    _Hass,
    _Storage,
)

PLAN = "sensor.electricity_planner_plan"
PRICES = "sensor.electricity_planner_diagnostics_monitoring_nord_pool_prices"
FLOWS = "sensor.electricity_planner_solar_surplus_power"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


# --- the pictures: the real templates, run by node ----------------------------


def _draw(index, states, variables=None, now="2026-12-31T12:20:00Z", zone="UTC"):
    """Return the HTML that one card of the first page draws."""
    page = yaml.safe_load(dashboard._load_template_text(dashboard.VISUAL_FILENAME))
    card = page["cards"][index]
    script = card["custom_fields"]["body"].strip()
    assert script.startswith("[[[") and script.endswith("]]]")
    values = {**page["button_card_templates"]["electricity_planner"]["variables"]}
    values.pop("look")
    values.update(variables or {})
    given = {
        "states": states,
        "entity": states.get(card.get("entity")),
        "variables": values,
        "hass": {"config": {"time_zone": zone}},
    }
    program = f"""
      const given = {json.dumps(given)}, at = Date.parse({json.dumps(now)});
      Date.now = () => at;
      const draw = new Function(...Object.keys(given), {json.dumps(script[3:-3])});
      console.log(draw(...Object.values(given)));
    """
    done = subprocess.run(
        ["node", "-e", program],
        capture_output=True,
        text=True,
        check=False,
        env={"TZ": "Asia/Tokyo", "PATH": "/usr/local/bin:/usr/bin:/bin"},
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _quarters(start, *prices):
    first = datetime.fromisoformat(start)
    return [
        {"start": (first + timedelta(minutes=15 * i)).isoformat(), "price": price}
        for i, price in enumerate(prices)
        if price != "gap"
    ]


def _price_states(data, windows=None):
    return {
        PRICES: {"state": "x", "attributes": {"data": data}},
        PLAN: {"state": "resting", "attributes": {"windows": windows}},
        # The tariff of this quarter, which is not the average of the hour.
        "sensor.electricity_planner_current_electricity_price": {
            "state": "0.9",
            "attributes": {},
        },
    }


def _bars(html):
    pattern = r'<rect x="([\d.]+)" y="[\d.-]+" width="[\d.]+" height="([\d.]+)" rx="2" '
    return [(float(x), float(h)) for x, h in re.findall(pattern, html)]


@needs_node
def test_label_height_and_colour_of_a_bar_are_the_average_of_its_hour():
    data = _quarters("2026-12-31T12:00:00+00:00", 0.10, 0.90, 0.10, 0.90)
    data += _quarters("2026-12-31T13:00:00+00:00", *[0.50] * 4)
    html = _draw(2, _price_states(data))
    assert re.findall(r'class="price"[^>]*>(\d+)<', html) == ["50", "50"]
    assert ">90" not in html and "Average per hour" in html
    bars = _bars(html)
    assert bars[0][1] == pytest.approx(bars[1][1])
    assert len(set(re.findall(r'rx="2" fill="(#\w+)"', html))) == 1


@needs_node
def test_a_missing_hour_keeps_its_place():
    data = _quarters("2026-12-31T12:00:00+00:00", *[0.2] * 4, *["gap"] * 4, *[0.3] * 4)
    data += _quarters("2026-12-31T15:00:00+00:00", *[0.2] * 4)
    x = [bar[0] for bar in _bars(_draw(2, _price_states(data)))]
    assert len(x) == 3
    assert x[1] - x[0] == pytest.approx(2 * (x[2] - x[1]))


@needs_node
def test_a_price_that_is_missing_is_not_zero():
    data = _quarters("2026-12-31T12:00:00+00:00", None, 0.3, 0.3, 0.3)
    html = _draw(2, _price_states(data))
    assert re.findall(r'class="price"[^>]*>(\d+)<', html) == ["30"]
    assert ">Now 90 ct/kWh<" in html  # of this moment, not the average of the hour
    assert "No prices" in _draw(2, _price_states([]))


@needs_node
def test_hours_are_those_of_home_assistant_also_with_half_an_hour_offset():
    """The phone of this test stands in Tokyo, the house in India (+05:30)."""
    data = _quarters("2026-12-31T12:30:00+00:00", *[0.2] * 24)  # 18:00 there
    html = _draw(
        2, _price_states(data), now="2026-12-31T13:20:00Z", zone="Asia/Kolkata"
    )
    assert len(_bars(html)) == 6
    clock = r'y="172" font-size="13"[^>]*>(\w+)<'
    assert re.findall(clock, html) == ["18", "21"]


@needs_node
def test_the_frame_moves_on_by_itself():
    data = _quarters("2026-12-31T12:00:00+00:00", *[0.2] * 4, *[0.3] * 4)
    places = [
        re.search(r'<rect x="([\d.]+)"[^>]*rx="3" fill="none"', html)[1]
        for html in (
            _draw(2, _price_states(data), now=f"2026-12-31T{at}:00Z")
            for at in ("12:59", "13:01")
        )
    ]
    assert float(places[1]) - float(places[0]) == pytest.approx((374 - 42 - 4) / 2)
    page = yaml.safe_load(dashboard._load_template_text(dashboard.VISUAL_FILENAME))
    assert page["cards"][2]["update_timer"] == "30s"


@needs_node
def test_the_planned_charging_stands_at_its_real_time():
    data = _quarters("2026-12-31T12:00:00+00:00", *[0.2] * 16)
    window = {"start": "2026-12-31T13:30:00Z", "end": "2026-12-31T14:00:00Z"}
    html = _draw(2, _price_states(data, [window]))
    x, width = re.search(
        r'<rect x="([\d.]+)" y="150" width="([\d.]+)" height="7"', html
    ).groups()
    step = (374 - 42 - 4) / 4
    assert float(x) == pytest.approx(42 + 1.5 * step)
    assert float(width) == pytest.approx(0.5 * step)


SOURCES = {
    "sun": ["sensor.sun"],
    "house": ["sensor.house"],
    "grid": ["sensor.grid"],
    "car": [],
}


def _power(value, unit="W"):
    return {"state": str(value), "attributes": {"unit_of_measurement": unit}}


def _flow(sun=0, house=0, grid=0, car=0, batteries=(), sources=None, **readings):
    """Draw the flows; the planner itself counts a missing reading as zero."""
    states = {
        "sensor.sun": _power(sun),
        "sensor.house": _power(house),
        # Below zero while the house buys.
        "sensor.grid": _power(-grid),
        "sensor.car": _power(car),
        FLOWS: {
            "state": "0",
            "attributes": {
                "solar_production": sun,
                "house_consumption": house,
                # As the planner makes it, whatever the house sensor contains.
                "house_consumption_without_car": max(0, house - car),
                "grid_import": max(grid, 0),
                "grid_export": max(-grid, 0),
                "car_charging_power": car,
            },
        },
        **{f"sensor.{name}": state for name, state in readings.items()},
    }
    batteries = [
        {"soc": f"sensor.level{i}", "power": power, "sign": sign, "name": f"B{i}"}
        for i, (power, sign) in enumerate(batteries)
    ]
    return _draw(1, states, {"batteries": batteries, "sources": sources or SOURCES})


def _watts(html):
    return re.findall(r">(≈ )?([\d.]+ k?W)(?: ([↓↑]))?</b>", html)


# Where the lines start: in the house; a single battery stands below it.
HOUSE = "187 110"


def _moves(html, color="var(--teal-color, #009688)"):
    """Return where the moving dots of one colour start."""
    return re.findall(
        rf'<circle r="5" fill="{re.escape(color)}"><animateMotion[^>]*path="M(\d+ \d+)',
        html,
    )


@needs_node
def test_a_known_direction_is_never_turned_round():
    html = _flow(house=100, grid=0, batteries=[("sensor.b", 1)], b=_power(100))
    assert ("", "100 W", "") in _watts(html)
    # From the house to the battery: charging, as the sensor says.
    assert set(_moves(html)) == {HOUSE}


@needs_node
def test_an_unknown_direction_has_no_moving_dots():
    html = _flow(
        house=500, batteries=[("sensor.b", None), ("sensor.c", 1)],
        b=_power(300), c=_power(-800),
    )  # fmt: skip
    assert {"300 W", "800 W"} <= {watts for _, watts, _ in _watts(html)}
    assert set(_moves(html)) == {"270 197"}


@needs_node
def test_one_battery_gets_its_direction_from_the_balance_only_when_that_fits():
    one = [("sensor.b", None)]
    fits = _flow(house=1000, batteries=one, b=_power(980))
    assert _moves(fits) and "980 W" in fits
    assert not _moves(_flow(house=1000, batteries=one, b=_power(300)))


@needs_node
def test_nothing_is_a_small_grey_zero_and_every_printed_flow_has_its_arrow():
    html = _flow(grid=3)
    assert ("", "3 W", "") in _watts(html) and len(_moves(html, "#1e88e5")) == 2
    assert html.count(">0 W</span>") == 1  # the sun; there is no car sensor
    assert set(_moves(_flow(grid=-3), "#1e88e5")) == {HOUSE}


@needs_node
def test_a_measured_battery_stays_when_the_other_one_is_missing():
    html = _flow(
        house=0, grid=1000, batteries=[("sensor.b", 1), ("sensor.c", 1)],
        b=_power(300), c=_power("unavailable"),
    )  # fmt: skip
    watts = [value for _, value, _ in _watts(html)]
    assert watts.count("300 W") == 1
    assert watts.count("1.0 kW") == 1  # the grid
    assert ">--<" in html


@needs_node
def test_an_estimate_for_all_batteries_is_called_so():
    two = [(None, None), (None, None)]
    assert ("≈ ", "1.0 kW", "↓") in _watts(_flow(grid=1000, batteries=two))
    assert ("≈ ", "1.0 kW", "") in _watts(_flow(grid=1000, batteries=two[:1]))


@needs_node
@pytest.mark.parametrize("unit,watts", [("kW", "1.5 kW"), ("MW", "1500.0 kW")])
def test_units_of_the_battery_power(unit, watts):
    html = _flow(batteries=[("sensor.b", 1)], b=_power(1.5, unit))
    assert watts in html


@needs_node
def test_a_unit_that_is_not_known_is_not_read_as_watts():
    html = _flow(batteries=[("sensor.b", 1)], b=_power(1500, "VA"))
    assert "1.5 kW" not in html


@needs_node
@pytest.mark.parametrize("name", ["sun", "house", "grid"])
def test_a_missing_reading_is_not_zero_and_makes_no_battery_power(name):
    given = {"grid": 1200, "batteries": [(None, None)]}
    if name == "grid":
        given = {"house": 1200, "batteries": [(None, None)]}
    assert "≈" in _flow(**given)
    html = _flow_without(name, given)
    assert "≈" not in html
    assert ">--<" in html


def _flow_without(name, given):
    sources = {**SOURCES, name: ["sensor.lost"]}
    return _flow(**given, sources=sources, lost=_power("unavailable"))


@needs_node
def test_a_missing_car_also_hides_the_estimate():
    html = _flow_without("car", {"grid": 1200, "batteries": [(None, None)]})
    assert "≈" not in html
    assert html.count(">--<") == 1


WITH_CAR = {**SOURCES, "car": ["sensor.car"]}
# House 500 W and car 2,100 W: the house sensor says 500 or, with the car, 2,600.
HOUSES = pytest.mark.parametrize("house", [500, 2600])
# Idle, charging and discharging.
BATTERY = pytest.mark.parametrize("power", [0, 900, -900])


@needs_node
@HOUSES
@BATTERY
def test_a_charging_car_does_not_change_a_measured_battery(house, power):
    html = _flow(
        house=house, car=2100, grid=2600 + power, sources=WITH_CAR,
        batteries=[("sensor.b", 1)], b=_power(power),
    )  # fmt: skip
    watts = [value for _, value, _ in _watts(html)]
    assert ("900 W" in watts) is bool(power)
    assert "≈" not in html
    assert len(_moves(html)) == (2 if power else 0)
    assert not power or set(_moves(html)) == {HOUSE if power > 0 else "187 199"}


@needs_node
@HOUSES
@BATTERY
@pytest.mark.parametrize("sensor", [None, "sensor.lost"])
def test_no_battery_power_is_guessed_while_the_car_charges(house, power, sensor):
    """No setting says whether the house sensor contains the car."""
    for count in (1, 2):
        html = _flow(
            house=house, car=2100, grid=2600 + power, sources=WITH_CAR,
            batteries=[(sensor, None)] * count, lost=_power("unavailable"),
        )  # fmt: skip
        assert "≈" not in html
        assert not _moves(html)
        assert (">--<" in html) is bool(sensor)


@needs_node
@pytest.mark.parametrize("sensor", [None, "sensor.lost"])
@pytest.mark.parametrize("power,shown", [(0, None), (900, "900 W"), (-900, "900 W")])
def test_without_a_charging_car_a_missing_battery_is_estimated(sensor, power, shown):
    html = _flow(
        house=1500, grid=1500 + power, sources=WITH_CAR,
        batteries=[(sensor, 1)], lost=_power("unavailable"),
    )  # fmt: skip
    assert [v for about, v, _ in _watts(html) if about] == ([shown] if shown else [])


@needs_node
def test_the_direction_is_not_taken_from_the_balance_while_the_car_charges():
    html = _flow(
        house=500, car=2100, grid=3500, sources=WITH_CAR,
        batteries=[("sensor.b", None)], b=_power(900),
    )  # fmt: skip
    assert "900 W" in html and not _moves(html)


@needs_node
def test_the_house_is_shown_as_its_sensor_says_while_the_car_charges():
    html = _flow(house=500, car=2100, grid=2600, sources=WITH_CAR)
    assert {"500 W", "2.1 kW", "2.6 kW"} <= {value for _, value, _ in _watts(html)}


@needs_node
@pytest.mark.parametrize("day", ["2027-04-03", "2026-10-03"])
def test_no_hour_is_lost_where_the_clock_changes_by_half_an_hour(day):
    """Lord Howe Island, at 15:00 and 15:30 UTC."""
    data = _quarters(f"{day}T12:00:00+00:00", *[0.2] * 32)
    html = _draw(
        2, _price_states(data), now=f"{day}T12:10:00Z", zone="Australia/Lord_Howe"
    )
    bars = _bars(html)
    steps = [b[0] - a[0] for a, b in zip(bars, bars[1:])]
    assert len(bars) == 9
    # Every bar starts at its own time: one step is half as wide as the others.
    assert min(steps) == pytest.approx(max(steps) / 2, rel=0.01)
    assert steps.count(min(steps)) == 1


def test_prices_show_a_missing_value_as_missing():
    text = dashboard._load_template_text()
    prices = text[text.index("- title: Prices") : text.index("- title: Settings")]
    assert "float(0) * 100" not in prices
    assert "price ?? 0" not in prices and "transport_cost ?? 0" not in prices


@pytest.mark.parametrize("value,shown", [(0.2256, "22.6 ct"), ("unavailable", None)])
def test_the_price_table_says_not_known(hass, value, shown):
    from homeassistant.helpers.template import Template

    hass.states.async_set("sensor.electricity_planner_current_electricity_price", value)
    page = yaml.safe_load(dashboard._load_template_text())["views"][1]
    table = page["sections"][0]["cards"][1]["content"]
    row = Template(table, hass).async_render(parse_result=False).split("\n")
    first = next(line for line in row if "Buy price" in line)
    assert first == f"| Buy price | {shown or 'not known'} |"


def test_the_standard_chart_keeps_the_place_of_a_missing_quarter(hass, freezer):
    from homeassistant.helpers.template import Template

    freezer.move_to(datetime(2026, 12, 31, 12, 20, tzinfo=timezone.utc))
    data = _quarters("2026-12-31T12:00:00+00:00", 0.2, 0.2, "gap", 0.2)
    hass.states.async_set(PRICES, "x", {"data": data})
    page = yaml.safe_load(dashboard._load_template_text(dashboard.STANDARD_FILENAME))
    html = Template(page["prices"][0]["content"], hass).async_render(parse_result=False)
    x = [float(v) for v in re.findall(r"rect%20x%3D%22([\d.]+)%22", html)]
    assert x == pytest.approx([34, 116, 280])


# --- only entities of this entry ----------------------------------------------


def _setup(monkeypatch, *, entity_map=None, texts=None, storage=None, cards=True):
    """Return (hass, entry, storage); the page is built from the real files."""
    hass, entry = _Hass(), _entry(data={"battery_soc_entities": ["sensor.level"]})
    hass.config = SimpleNamespace(path=lambda: "/nowhere")
    urls = ["/x/button-card.js", "/x/apexcharts-card.js"] if cards else []
    hass.data[dashboard.ll_const.LOVELACE_DATA] = SimpleNamespace(
        resources=SimpleNamespace(
            async_get_info=lambda: asyncio.sleep(0, {}),
            async_items=lambda: [{"url": url} for url in urls],
        )
    )
    storage = storage or _Storage()
    load = dashboard._load_template_text
    known = entity_map or _entity_map(entry)
    for name, value in {
        "_get_lovelace_handles": lambda hass: dashboard.DashboardHandles(
            _Collection(), {}
        ),
        "_async_wait_for_entity_map": lambda hass, entry: asyncio.sleep(0, known),
        "_ensure_dashboard_record": lambda *args: asyncio.sleep(0, storage),
        "_register_dashboard_panel": lambda *args: None,
        "_battery_power_entity": lambda hass, entity: None,
        "device_name": lambda hass, entity, name: name,
        "_load_template_text": lambda name=dashboard.TEMPLATE_FILENAME: (
            texts[name] if name in (texts or {}) else load(name)
        ),
    }.items():
        monkeypatch.setattr(dashboard, name, value)
    monkeypatch.setattr(
        dashboard.er, "async_get", lambda h: SimpleNamespace(async_get=lambda e: None)
    )
    monkeypatch.setattr(dashboard, "_battery_names", lambda h, e: ["B"] * len(e))
    return hass, entry, storage


@pytest.mark.parametrize("cards", [True, False])
@pytest.mark.parametrize("name", ["force_battery_start", "force_stop"])
async def test_a_button_of_another_entry_is_never_shown(monkeypatch, name, cards):
    entry = _entry()
    known = _entity_map(entry)
    del known[f"{entry.entry_id}_{name}"]
    hass, entry, storage = _setup(monkeypatch, entity_map=known, cards=cards)
    await dashboard.async_setup_or_update_dashboard(hass, entry)
    text = json.dumps(storage.saved)
    assert f"button.electricity_planner_{name}" not in text
    other = {"force_stop": "force_battery_start"}.get(name, "force_stop")
    assert f"sensor.real_{other}" in text
    # It tries again, so a button that is only late still comes.
    assert len(hass.loop.handles) == 1


async def test_two_entries_each_get_their_own_buttons_and_actions(monkeypatch):
    for number in ("one", "two"):
        entry = _entry()
        known = {key: f"{v}_{number}" for key, v in _entity_map(entry).items()}
        hass, entry, storage = _setup(monkeypatch, entity_map=known)
        await dashboard.async_setup_or_update_dashboard(hass, entry)
        text = json.dumps(storage.saved)
        assert f"sensor.real_force_battery_start_{number}" in text
        assert text.count(f'"entry_id": "{entry.entry_id}"') == 4  # 3 and the mark
        assert dashboard.ENTRY_PLACEHOLDER not in text


def test_every_action_that_writes_asks_first():
    def actions(node):
        if isinstance(node, dict):
            if isinstance(node.get("tap_action"), dict):
                yield node
            for value in node.values():
                yield from actions(value)
        elif isinstance(node, list):
            for value in node:
                yield from actions(value)

    # A setting that is changed back with the same tap needs no question.
    plain = {"Smart charging", "Charge when I get paid", "Car ready by"}
    plain |= {"House battery may help the car", "Accept a higher price"}
    plain |= {"Let the battery rest"}
    for name in ("TEMPLATE", "FORCE", "STANDARD", "VISUAL"):
        page = yaml.safe_load(
            dashboard._load_template_text(getattr(dashboard, f"{name}_FILENAME"))
        )
        for card in actions(page):
            tap = card["tap_action"]
            if tap["action"] != "navigate" and card["name"] not in plain:
                assert tap["confirmation"]["text"], card["name"]


# --- never an empty or broken page --------------------------------------------


@pytest.mark.parametrize(
    "text", ["", "cards: []", "cards: [", "button_card_templates: {}", "[]"]
)
async def test_a_broken_drawn_page_becomes_the_standard_page(monkeypatch, text):
    texts = {dashboard.VISUAL_FILENAME: text}
    hass, entry, storage = _setup(monkeypatch, texts=texts)
    await dashboard.async_setup_or_update_dashboard(hass, entry)
    first = json.dumps(storage.saved["views"][0])
    assert "custom:button-card" not in first
    assert "Charge battery now" in first


@pytest.mark.parametrize("text", ["", "cards: []", "cards: ["])
async def test_an_empty_first_page_is_never_saved(monkeypatch, text):
    texts = {name: text for name in (
        dashboard.VISUAL_FILENAME, dashboard.STANDARD_FILENAME
    )}  # fmt: skip
    hass, entry, storage = _setup(monkeypatch, texts=texts)
    await dashboard.async_setup_or_update_dashboard(hass, entry)
    assert storage.saved is None


def test_a_card_whose_file_is_gone_is_not_installed(tmp_path):
    folder = tmp_path / "www/community/button-card"
    folder.mkdir(parents=True)
    here = "/local/community/button-card/button-card.js"
    there = "/hacsfiles/button-card/button-card.js"
    elsewhere = "https://example.com/button-card.js"
    paths = [here, there, elsewhere]
    assert dashboard._missing_files(str(tmp_path), paths) == {here, there}
    (folder / "button-card.js").write_text("x")
    assert dashboard._missing_files(str(tmp_path), paths) == set()


# --- whose dashboard is written -----------------------------------------------


def _record(entry, stored, *, listed=True, error=None):
    """Return the handles of a Home Assistant with one stored dashboard."""
    url = dashboard._dashboard_url_path(entry)
    item = {
        "id": "it",
        dashboard.ll_const.CONF_URL_PATH: url,
        dashboard.ll_const.CONF_TITLE: "Mine",
        dashboard.ll_const.CONF_REQUIRE_ADMIN: True,
    }
    collection = _Collection(data={"it": item} if listed else {})
    storage = _Storage(config=item, existing=stored, load_error=error)
    return collection, dashboard.DashboardHandles(collection, {url: storage}), url


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize(
    "stored,error",
    [
        ({"views": ["mine"]}, None),
        ({"views": [], dashboard.MANAGED_KEY: {"entry_id": "other"}}, None),
        ({"views": [], dashboard.MANAGED_KEY: "x"}, None),
        (None, None),
        (None, HomeAssistantError("unreadable")),
    ],
)
async def test_a_dashboard_of_somebody_else_is_not_touched(stored, error, listed):
    hass, entry = _Hass(), _entry()
    collection, handles, url = _record(entry, stored, listed=listed, error=error)
    got = await dashboard._ensure_dashboard_record(hass, handles, entry, url)
    assert got is None
    assert collection.updated == collection.created == []


@pytest.mark.parametrize("version", [39, 40])
async def test_the_dashboard_of_an_older_version_is_still_ours(monkeypatch, version):
    hass, entry = _Hass(), _entry()
    mark = {"entry_id": entry.entry_id, "version": version}
    stored = {"views": [], dashboard.MANAGED_KEY: mark}
    collection, handles, url = _record(entry, stored)
    monkeypatch.setattr(dashboard.ll_dashboard, "LovelaceStorage", _Storage)
    got = await dashboard._ensure_dashboard_record(hass, handles, entry, url)
    assert got is handles.dashboards[url]
    assert collection.updated


async def test_an_empty_dashboard_made_in_this_run_is_ours(monkeypatch):
    hass, entry = _Hass(), _entry()
    collection = _Collection()
    handles = dashboard.DashboardHandles(collection, {})

    class Stored(_Storage):
        def __init__(self, hass, item):
            super().__init__(item)

    monkeypatch.setattr(dashboard.ll_dashboard, "LovelaceStorage", Stored)
    url = dashboard._dashboard_url_path(entry)
    assert await dashboard._ensure_dashboard_record(hass, handles, entry, url)
    collection.data = {"created": collection.created[0]}
    # The save failed; the next try of the same run goes on with it.
    assert await dashboard._ensure_dashboard_record(hass, handles, entry, url)


async def test_a_dashboard_that_cannot_be_read_is_not_overwritten():
    storage = _Storage(load_error=HomeAssistantError("boom"))
    await dashboard._save_dashboard(storage, {"views": [1]})
    assert storage.saved is None


# --- which sensors --------------------------------------------------------------


def test_the_direction_is_only_known_for_known_integrations(monkeypatch):
    found = {"sensor.a": SimpleNamespace(platform="victron_gx")}
    found["sensor.b"] = SimpleNamespace(platform="template")
    monkeypatch.setattr(
        dashboard.er, "async_get", lambda h: SimpleNamespace(async_get=found.get)
    )
    signs = [dashboard._power_sign(None, e) for e in ("sensor.a", "sensor.b", None)]
    assert signs == [1, None, None]


def test_the_power_sensors_of_a_house_and_of_three_phases():
    single = dashboard._power_sources(
        {"solar_production_entity": "sensor.s", "grid_power_entity": "sensor.g"}
    )
    assert single == {"sun": ["sensor.s"], "house": [], "grid": ["sensor.g"], "car": []}
    phases = {
        "phase_1": {"solar_entity": "sensor.s1", "consumption_entity": "sensor.h1"},
        "phase_2": {"consumption_entity": "sensor.h2", "car_entity": None},
    }
    three = dashboard._power_sources(
        {"phase_mode": dashboard.PHASE_MODE_THREE, "phases": phases}
    )
    assert three["house"] == ["sensor.h1", "sensor.h2"]
    assert (three["sun"], three["car"]) == (["sensor.s1"], [])
