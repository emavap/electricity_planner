"""Release 6.11.1: prices and units in the graphs, names and arrows of the batteries."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
import yaml

from custom_components.electricity_planner import dashboard
from tests.test_release_6_11_0 import (
    PLAN,
    SOURCES,
    _bars,
    _draw,
    _flow,
    _power,
    _price_states,
    _quarters,
    needs_node,
)

START = "2026-12-31T08:00:00+00:00"
NOW = "2026-12-31T10:10:00Z"


def _hourly(*prices):
    """Draw hourly prices in cents; the present hour is the third one."""
    data = _quarters(START, *[price / 100 for price in prices for _ in range(4)])
    return _draw(2, _price_states(data), now=NOW)


def _prices(html):
    """Return (x, y, cents) of the numbers above the bars."""
    found = re.findall(
        r'<text class="price" x="([\d.]+)" y="([\d.]+)"[^>]*>(-?\d+)<', html
    )
    return sorted((float(x), float(y), int(cents)) for x, y, cents in found)


def _axis(html):
    return [int(v) for v in re.findall(r'<text class="axis"[^>]*>(-?\d+) ct<', html)]


DAY = [24, 24, 23, 22, 22, 21, 21, 22, 23, 23, 24, 24, 22, 21, 21, 19]


@needs_node
def test_every_bar_of_a_day_has_its_price():
    html = _hourly(*DAY)
    assert "Price, ct/kWh" in html
    assert ">23 ct/kWh<" in html
    assert [cents for _, _, cents in _prices(html)] == DAY[:2] + DAY[3:]


@needs_node
@pytest.mark.parametrize("digits", [1, 10])
def test_many_bars_have_every_second_price_and_never_one_over_another(digits):
    many = [(20 + (i * 7) % 15) * digits for i in range(36)]
    many[9], many[20] = 12 * digits, 41 * digits
    html = _hourly(*many)
    shown = _prices(html)
    assert {12 * digits, 41 * digits} <= {cents for _, _, cents in shown}
    assert len(shown) >= (15 if digits == 1 else 8)
    for (x1, _, a), (x2, _, b) in zip(shown, shown[1:]):
        assert x2 - x1 >= (len(str(a)) + len(str(b))) * 12 * 0.57 / 2
    # The large number stands higher than all the others can.
    assert min(y for _, y, _ in shown) - 13 > 38


@needs_node
def test_a_small_difference_is_visible_and_the_axis_is_honest():
    html = _hourly(*DAY)
    heights = [height for _, height in _bars(html)]
    assert min(heights) < 0.5 * max(heights)
    axis = _axis(html)
    assert 2 <= len(axis) <= 3
    assert 0 < min(axis) < 19 and max(axis) == 24
    assert 'class="broken"' in html


@needs_node
def test_a_flat_day_is_not_blown_up():
    heights = [height for _, height in _bars(_hourly(*[22, 22.4] * 8))]
    assert max(heights) - min(heights) < 10


@needs_node
def test_prices_below_zero():
    html = _hourly(5, 3, -2, -6, 0, 8)
    assert ">-2 ct/kWh<" in html
    assert {-6, 0, 8} <= {cents for _, _, cents in _prices(html)}
    assert 0 in _axis(html) and min(_axis(html)) == -6
    assert 'class="broken"' not in html
    heights = [height for _, height in _bars(html)]
    # As far from zero as the price: -6 is twice -3, 8 is more.
    assert heights[3] == pytest.approx(3 * heights[2], rel=0.01)
    assert heights[5] == pytest.approx(heights[3] * 8 / 6, rel=0.01)
    assert "NaN" not in html


@needs_node
@pytest.mark.parametrize(
    "prices",
    [[-10], [-20, -15, -10, -12], [-3, -3, -3], [12, 3, -4, -9, 0, 7], [0, 0, 0]],
)
def test_everything_stays_in_the_picture_with_negative_prices(prices):
    """Zero is in the scale as soon as one price is below it."""
    start = "2026-12-31T10:00:00+00:00"
    data = _quarters(start, *[price / 100 for price in prices for _ in range(4)])
    html = _draw(2, _price_states(data), now=NOW)
    found = re.findall(r'y="([\d.-]+)" width="[\d.]+" height="([\d.]+)" rx="2"', html)
    assert len(found) == len(prices)
    for y, height in found:
        assert 64 <= float(y) and float(y) + float(height) <= 146 + 2
    assert 0 in _axis(html)
    lines = re.findall(r'<text class="axis" x="[\d.]+" y="([\d.-]+)"', html)
    assert all(64 <= float(y) <= 152 for y in lines)
    # Every bar has its number, also with a minus sign.
    assert len(_prices(html)) + 1 == len(prices)
    if len(prices) == 1:
        assert ">-10 ct/kWh<" in html
        assert float(found[0][1]) == pytest.approx(146 - 64)


@needs_node
@pytest.mark.parametrize(
    "day,zone,hours",
    [
        ("2027-03-28", "Europe/Brussels", 23),
        ("2026-10-25", "Europe/Brussels", 25),
        ("2026-12-30", "UTC", 48),
    ],
)
def test_days_of_23_and_25_hours_and_48_bars(day, zone, hours):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    first = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(zone))
    start = first.astimezone(ZoneInfo("UTC")).isoformat()
    data = _quarters(start, *[0.2 + i / 1000 for i in range(4 * hours)])
    html = _draw(2, _price_states(data), now=start.replace("+00:00", "Z"), zone=zone)
    x = [bar[0] for bar in _bars(html)]
    assert len(x) == hours
    steps = [b - a for a, b in zip(x, x[1:])]
    assert max(steps) == pytest.approx(min(steps))
    assert x[-1] + steps[0] <= 374
    # Never more than two bars in a row without a number, three with 48 bars.
    label = [round((at - x[0]) / steps[0]) for at, _, _ in _prices(html)]
    assert max(b - a for a, b in zip(label, label[1:])) <= (4 if hours == 48 else 3)


def test_every_chart_and_its_legend_have_a_unit():
    page = yaml.safe_load(dashboard._load_template_text())
    charts = [
        card
        for view in page["views"]
        for section in view["sections"]
        for card in section["cards"]
        if card["type"].startswith("custom:")
    ]
    assert len(charts) == 3
    for chart in charts:
        assert "ct/kWh" in chart["header"]["title"]
        for series in chart["series"]:
            assert re.search(r"(, ct/kWh|, on/off| hours)$", series["name"])
        axes = chart["apex_config"]["yaxis"]
        for axis in axes if isinstance(axes, list) else [axes]:
            assert re.search(r"' ct'|'On'", axis["labels"]["formatter"])
    # No other page has a graph.
    texts = [
        dashboard._load_template_text(name)
        for name in (
            dashboard.FORCE_FILENAME,
            dashboard.THREE_PHASE_APPENDIX_FILENAME,
        )
    ]
    assert not re.search(r"-graph|apexcharts|type: gauge", "".join(texts))


# --- which battery, and which way -------------------------------------------------


def _tile(powers, state="charging_sun", short="Charging from sun", names=None):
    names = names or ["Alpha", "Beta", "Gamma"]
    states = {
        PLAN: {"state": state, "attributes": {"short": short, "next_short": "Next"}},
        **{f"sensor.p{i}": _power(value) for i, value in enumerate(powers)},
        **{f"sensor.s{i}": _power(40 + i, "%") for i, _ in enumerate(powers)},
    }
    batteries = [
        {"soc": f"sensor.s{i}", "power": f"sensor.p{i}", "sign": 1, "name": names[i]}
        for i, _ in enumerate(powers)
    ]
    look = {"color": "#000", "icon": "mdi:x", "warning": None}
    return _draw(0, states, {"batteries": batteries, "look": look})


@needs_node
@pytest.mark.parametrize(
    "powers,title",
    [
        ([1200], "Charging from sun"),
        ([-111, 1200], "Beta charges from sun"),
        ([900, 1200], "Charging from sun"),
        ([0, 100, 1500], "Gamma charges from sun"),
        ([0, 1500, "unavailable"], "Beta charges from sun"),
        (["unavailable", 1200], "Charging from sun"),
    ],
)
def test_the_title_names_the_battery_that_charges(powers, title):
    html = _tile(powers)
    assert f">{title}</div>" in html
    # The ring stays the largest battery and says so when there are more.
    assert ">40<span" in html
    assert ('class="which"' in html) is (len(powers) > 1)
    assert (">Alpha</div>" in html) is (len(powers) > 1)


@needs_node
def test_the_title_keeps_its_words_when_nothing_charges():
    html = _tile([-800, 300], "powering_house", "Battery powers house")
    assert ">Battery powers house</div>" in html
    html = _tile([0, 900], "charging", "Charging from grid")
    assert ">Beta charges from grid</div>" in html


def _heads(html):
    return re.findall(r'class="head" d="M([\d.]+) ([\d.]+) ', html)


@needs_node
@pytest.mark.parametrize("count", [1, 2, 3])
def test_names_and_arrows_of_one_two_and_three_batteries(count):
    powers = [-111, 1200, 300][:count]
    readings = {f"p{i}": _power(value) for i, value in enumerate(powers)}
    readings |= {f"level{i}": _power(40 + i, "%") for i in range(count)}
    batteries = [(f"sensor.p{i}", 1) for i in range(count)]
    html = _flow(sun=1900, house=757, batteries=batteries, **readings)
    names = re.findall(r'class="which"[^>]*>(\w+)<', html)
    assert names == ([] if count == 1 else ["B0", "B1", "B2"][:count])
    # The sun and every battery.
    heads = [(float(x), float(y)) for x, y in _heads(html)]
    assert len(heads) == count + 1
    # The first battery gives: its arrow ends near the house (187, 110), 40 away.
    x, y = heads[1]
    assert (x - 187) ** 2 + (y - 110) ** 2 == pytest.approx(1600, rel=0.01)
    for x, y in heads[2:]:
        assert (x - 187) ** 2 + (y - 110) ** 2 > 1700


@needs_node
def test_no_arrow_when_the_direction_is_not_known():
    html = _flow(house=100, batteries=[("sensor.b", None)] * 2, b=_power(300))
    assert _heads(html) == []
    assert SOURCES["house"]


def _registries(monkeypatch, *devices):
    """Each device is (own name, brand)."""
    found = {
        str(i): SimpleNamespace(name_by_user=own, manufacturer=brand)
        for i, (own, brand) in enumerate(devices)
    }
    entities = {
        f"sensor.{i}": SimpleNamespace(device_id=i, platform="x") for i in found
    }
    monkeypatch.setattr(
        dashboard.er, "async_get", lambda h: SimpleNamespace(async_get=entities.get)
    )
    monkeypatch.setattr(
        dashboard.dr, "async_get", lambda h: SimpleNamespace(async_get=found.get)
    )
    return dashboard._battery_names(None, list(entities))


def test_names_come_from_home_assistant_and_are_short(monkeypatch):
    names = _registries(
        monkeypatch,
        ("Garage", "Some Brand"),
        (None, "Acme Energy Systems"),
        ("House battery in the cellar", "Acme"),
        ("Zwischenspeicher", None),
        ("<b>Tom & Co", None),
    )
    assert names == ["Garage", "Acme", "House", "Zwischens…", "bTom Co"]
    assert all(len(name) <= dashboard.NAME_LENGTH for name in names)


def test_two_batteries_of_one_brand_get_a_number(monkeypatch):
    names = _registries(monkeypatch, *[(None, "Acmebatteries")] * 2, (None, None))
    assert names[:2] == ["Acmebatt 1", "Acmebatt 2"]
    assert names[2] == "X"
    monkeypatch.setattr(
        dashboard.er, "async_get", lambda h: SimpleNamespace(async_get=lambda e: None)
    )
    assert dashboard._battery_names(None, ["a", "b"]) == ["Battery 1", "Battery 2"]


@pytest.mark.parametrize(
    "own",
    [
        ["A", "A", "A 1"],
        ["A 1", "A", "A"],
        ["Cellar left side", "Cellar left wall", "Cellar"],
        ["Zwischenspeicher eins", "Zwischenspeicher zwei"],
        ["Zwischens…", "Zwischenspeicher", "Zwischenst"],
        ["A"] * 12,
        ["Longername"] * 11 + ["Longerna 1", "Longername"],
    ],
)
def test_no_two_batteries_have_the_same_name(monkeypatch, own):
    names = _registries(monkeypatch, *[(name, "Acme") for name in own])
    assert len(set(names)) == len(own)
    assert all(0 < len(name) <= dashboard.NAME_LENGTH for name in names)


def test_a_name_of_only_strange_characters_becomes_the_brand(monkeypatch):
    assert _registries(monkeypatch, ("<>", "Acme"), ("& &", "<>")) == ["Acme", "X"]


@needs_node
def test_all_batteries_have_the_same_icon_and_colour():
    html = _flow(batteries=[("sensor.b", 1)] * 3, b=_power(500))
    assert html.count('icon="mdi:battery-medium"') == 3
    assert "home-battery" not in html
    assert "#43a047" not in html
    tile = dashboard._level_tile("sensor.x", "X", "mdi:battery-medium", "teal", 6)
    assert (tile["icon"], tile["color"]) == ("mdi:battery-medium", "teal")
