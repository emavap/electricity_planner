"""The price of a month that is not over yet."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner.joint_plan import (
    CHARGE,
    SERVE,
    possible_modes,
)
from custom_components.electricity_planner.month_index import month_index
from tests.test_joint_plan import BANK, _side, _slot

FIRST = datetime(2026, 11, 30, 23, tzinfo=timezone.utc)  # 1 December in Brussels


@pytest.fixture(autouse=True)
def _brussels():
    before = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/Brussels"))
    yield
    dt_util.set_default_time_zone(before)


def _hours(days, price, start=FIRST):
    return {start + timedelta(hours=n): price for n in range(int(days * 24))}


def test_it_moves_from_last_month_to_this_month():
    start = month_index({}, 0.24, FIRST)
    assert start.expected == pytest.approx(0.24)
    seen = [
        month_index(_hours(31, 0.18), 0.24, FIRST + timedelta(days=d)).expected
        for d in (1, 5, 15, 30)
    ]
    assert seen == sorted(seen, reverse=True) and seen[-1] < 0.19
    assert seen[1] == pytest.approx(0.21, abs=0.001)


def test_the_range_gets_smaller_and_holds_last_month():
    widths = []
    for day in (0, 5, 15, 30):
        found = month_index(_hours(31, 0.18), 0.24, FIRST + timedelta(days=day))
        assert found.low < found.expected < found.high
        widths.append(found.high - found.low)
    assert widths[1] > widths[2] > widths[3] and widths[3] < 0.005


def test_without_a_published_index_last_month_is_calculated():
    past = _hours(30, 0.20, FIRST - timedelta(days=30))
    assert month_index(past, None, FIRST).expected == pytest.approx(0.20)
    assert month_index({}, None, FIRST) is None
    later = month_index(_hours(3, 0.30), None, FIRST + timedelta(days=2))
    assert later.expected == pytest.approx(0.30)
    # Prices of tomorrow are known, but say nothing about the days so far.
    assert month_index(_hours(3, 0.30), 0.10, FIRST).expected < 0.15


def test_a_transfer_must_pay_at_the_worst_price():
    cheap = _side(0.30)
    for low, high, possible in ((0.40, 0.44, True), (0.36, 0.48, False)):
        dear = _side(0.42, buy_low=low, buy_high=high)
        modes = possible_modes(_slot(cheap, dear), BANK)
        assert ((CHARGE, SERVE) in modes) is possible
    for low, high, possible in ((0.28, 0.31, True), (0.28, 0.36, False)):
        source = _side(0.30, buy_low=low, buy_high=high)
        modes = possible_modes(_slot(source, _side(0.42)), BANK)
        assert ((CHARGE, SERVE) in modes) is possible
