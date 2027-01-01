# flake8: noqa: F811
"""A price counts from the update that saw it, never for what was used before.

What is measured between two updates keeps the price, or the gap, of the first one.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner.bank_account import UNKNOWN
from tests.test_gate_repairs import MIDNIGHTS, _by_utc
from tests.test_price_gap import FIXED, WHOLE, here, ready, site  # noqa: F401

GONE = "unavailable"
KNOWN = "measured_eur"
MISSED = UNKNOWN[KNOWN]
METER = 1.3


def _meter_two(here, kw=METER):
    watt = {"unit_of_measurement": "W"}
    here.hass.states.async_set("sensor.annex_meter", str(kw * 1000), watt)


async def _go(here, price, seconds=30):
    """Show a price, then one update; return what that update booked for house 2."""
    before = here.row("annex")
    here.price_two(price)
    await here.next(seconds)
    after = here.row("annex")
    return {field: after[field] - before[field] for field in after}


def _booked(price, seconds):
    """Return the (euro, unknown kWh) of the real meter in that time."""
    kwh = METER * seconds / 3600
    return pytest.approx((0, kwh) if price == GONE else (kwh * float(price), 0))


@pytest.mark.parametrize(
    ("old", "new"), [("0.60", GONE), (GONE, "0.60"), ("0.60", "0.20"), (GONE, GONE)]
)
async def test_a_change_within_a_quarter_counts_from_then_on(here, old, new):
    await here.begin(WHOLE)
    _meter_two(here)
    await _go(here, old)
    step = await _go(here, new)
    assert (step[KNOWN], step[MISSED]) == _booked(old, 30)
    # The plan on paper follows the same rule for what it buys.
    assert (step["bought_unknown_kwh"] > 0) == (old == GONE)
    assert step["bought_unknown_kwh"] in (0, pytest.approx(step["bought_kwh"]))
    step = await _go(here, new)
    assert (step[KNOWN], step[MISSED]) == _booked(new, 30)


@pytest.mark.parametrize("returns", [False, True])
async def test_the_exchange_list_follows_the_same_rule(here, returns):
    """The first house: 0.7 kW, and its list comes or goes."""
    await here.begin(FIXED)
    here.listed = None if returns else (0, 48)
    await here.next()
    before = here.row("main")
    price = here.plan._last[0][0][2]["main"].buy
    here.listed = (0, 48) if returns else None
    await here.next()
    after = here.row("main")
    kwh = 0.7 * 30 / 3600
    assert after[MISSED] - before[MISSED] == pytest.approx(kwh if returns else 0)
    known = 0 if returns else kwh * price
    assert after[KNOWN] - before[KNOWN] == pytest.approx(known)


@pytest.mark.parametrize("seed", range(4))
async def test_a_price_that_flickers(here, seed):
    """Comes, goes and changes at random, with steps of 5 to 70 seconds, over quarters."""
    rng = random.Random(seed)
    await here.begin(WHOLE)
    _meter_two(here)
    shown = rng.choice([GONE, "0.60", "0.25"])
    await _go(here, shown)
    euro = unknown = 0.0
    start = here.row("annex")
    for _ in range(30):
        price, seconds = rng.choice([GONE, GONE, "0.60", "0.25"]), rng.randint(5, 50)
        await _go(here, price, seconds)
        kwh = METER * seconds / 3600
        euro += 0 if shown == GONE else kwh * float(shown)
        unknown += kwh if shown == GONE else 0
        shown = price
    end = here.row("annex")
    assert end[KNOWN] - start[KNOWN] == pytest.approx(euro)
    assert end[MISSED] - start[MISSED] == pytest.approx(unknown)


@pytest.mark.parametrize(("old", "new"), [("0.60", GONE), (GONE, "0.60")])
async def test_a_restart_in_between(here, old, new):
    """It begins at zero, and what happened in between is at no price."""
    await here.begin(WHOLE)
    _meter_two(here)
    for _ in range(2):
        await _go(here, old)
    here.price_two(new)
    here.freezer.tick(40)
    here.meter_one()
    _meter_two(here)
    assert await here.hass.config_entries.async_reload(here.entry.entry_id)
    await here.hass.async_block_till_done(wait_background_tasks=True)
    here.coordinator = here.hass.data[c.DOMAIN][here.entry.entry_id]
    assert here.coordinator.shared_plan is not here.plan
    here.plan = here.coordinator.shared_plan
    assert not any(here.row("annex").values())
    step = await _go(here, old)
    assert (step[KNOWN], step[MISSED]) == _booked(new, 30)


BOUNDARIES = {
    "quarter": datetime(2026, 12, 15, 14, 15, tzinfo=timezone.utc),
    "spring change": datetime(2026, 3, 29, 1, tzinfo=timezone.utc),
    "autumn change": datetime(2026, 10, 25, 1, tzinfo=timezone.utc),
    **MIDNIGHTS,
}


@pytest.mark.parametrize("name", BOUNDARIES)
@pytest.mark.parametrize(("old", "new"), [("0.60", GONE), (GONE, "0.60")])
async def test_a_change_seen_after_a_boundary(here, name, old, new):
    """25 s before it and 5 s after it: both were used before the change was seen."""
    edge = BOUNDARIES[name]
    here.freezer.move_to(edge - timedelta(seconds=85))
    _by_utc(here, lambda _start: 200.0)
    here.price_two(old)
    _meter_two(here)
    await here.begin(WHOLE)
    await _go(here, old)
    assert dt_util.utcnow() == edge - timedelta(seconds=25)
    days = [
        dt_util.as_local(edge + timedelta(seconds=s)).date().isoformat()
        for s in (-1, 0)
    ]
    rows = here.plan.account.days

    def booked():
        return {
            day: tuple(
                rows.get(day, {}).get("annex", {}).get(f, 0) for f in (KNOWN, MISSED)
            )
            for day in days
        }

    before = booked()
    step = await _go(here, new)
    assert (step[KNOWN], step[MISSED]) == _booked(old, 30)
    after = booked()
    if days[0] != days[1]:
        for day, seconds in zip(days, (25, 5)):
            part = tuple(a - b for a, b in zip(after[day], before[day]))
            assert part == _booked(old, seconds)
    step = await _go(here, new)
    assert (step[KNOWN], step[MISSED]) == _booked(new, 30)


@pytest.mark.parametrize("returns", [False, True])
async def test_a_list_that_changes_over_a_quarter_keeps_what_was_known(here, returns):
    """The old list also told the price of the next quarter; a missing one did not."""
    edge = BOUNDARIES["quarter"]
    here.freezer.move_to(edge - timedelta(seconds=55))
    _by_utc(here, lambda start: 100.0 if start < edge else 300.0)
    full, listed = here.prices, [not returns]

    async def prices(*args):
        return await full(*args) if listed[0] else None

    here.prices = prices
    await here.begin(FIXED)
    paid = [row[2]["main"].buy for row in here.plan._last[0][:2]]
    before = here.row("main")
    listed[0] = returns
    await here.next()
    after = here.row("main")
    if returns:
        assert paid == [None, None] and after[KNOWN] == before[KNOWN]
        assert after[MISSED] - before[MISSED] == pytest.approx(0.7 * 30 / 3600)
    else:
        expected = 0.7 / 3600 * (25 * paid[0] + 5 * paid[1])
        assert paid[1] > paid[0] and after[MISSED] == before[MISSED]
        assert after[KNOWN] - before[KNOWN] == pytest.approx(expected)
