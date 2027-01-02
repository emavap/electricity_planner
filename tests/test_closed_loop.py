"""Always-true rules and difficult days, with the real planner and a simulated battery.

All data here are invented. ``REPLAY_SEEDS=500 pytest tests/test_closed_loop.py``
runs many more random households than the default.
"""

from __future__ import annotations

import os
import random
import re
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median

import pytest

from custom_components.electricity_planner import coordinator
from custom_components.electricity_planner.smart_charge_optimizer import (
    SmartChargeParams,
    SmartChargeSlot,
    optimize,
    simulate_slot,
)
from tools.offline_replay.closed_loop import (
    LOCAL_TZ,
    Plant,
    buy_price,
    run_sync,
    score,
    synthetic_site,
)
from tools.offline_replay.yardstick import best_possible

FIRST = int(os.environ.get("REPLAY_FIRST_SEED", "0"))
SEEDS = range(FIRST, FIRST + int(os.environ.get("REPLAY_SEEDS", "5")))
STARTS = (
    datetime(2026, 1, 12, tzinfo=LOCAL_TZ),
    datetime(2026, 3, 28, tzinfo=LOCAL_TZ),  # clocks go forward on the 29th
    datetime(2026, 6, 9, tzinfo=LOCAL_TZ),
    datetime(2026, 10, 24, tzinfo=LOCAL_TZ),  # clocks go back on the 25th
    datetime(2026, 12, 30, tzinfo=LOCAL_TZ),  # new month, year and peak
)


def _days(rows, field):
    out = {}
    for r in rows:
        day = datetime.fromtimestamp(r["t"], LOCAL_TZ).date()
        out.setdefault(day, []).append(r[field])
    return out


def _charge_runs(rows):
    """Return (first index, length) of every charging period."""
    runs, begin = [], None
    for i, r in enumerate([*rows, {"charge": False}]):
        if r["charge"] and begin is None:
            begin = i
        elif not r["charge"] and begin is not None:
            runs.append((begin, i - begin))
            begin = None
    return runs


@pytest.mark.parametrize("seed", SEEDS)
def test_rules_that_always_hold(seed):
    start = STARTS[seed % len(STARTS)]
    site = synthetic_site(start, 3, seed).finer(300)
    soc = random.Random(seed).uniform(10, 95)
    end = start + timedelta(days=3)
    result = run_sync(site, start, end, start_soc=soc)
    rows = result.rows

    assert result.errors == []
    assert len(rows) == (end.timestamp() - start.timestamp()) / 300
    peak, month, previous = 0.0, None, soc
    for r in rows:
        when = datetime.fromtimestamp(r["t"], LOCAL_TZ)
        if when.month != month:
            peak, month = 0.0, when.month
        # The planner sees the price a separate calculation gives: catches wrong
        # units, taxes, day/night tariffs and clock changes.
        raw = site.prices[r["t"] - r["t"] % 900]
        assert r["seen_buy"] == pytest.approx(buy_price(site.config, raw, r["t"]))
        # Never asks for more than 90% of this month's peak (or the base limit).
        assert r["setpoint"] <= max(4000, peak) * 0.9 + 1
        assert r["setpoint"] >= 0
        peak = max(peak, r["peak"])
        load_w = site.at(site.house, r["t"]) + r["car_kw"] * 1000
        # Charging never empties the battery, unless the house and car already
        # need more than the limit.
        if r["charge"]:
            assert r["battery_kwh"] >= -1e-9 or load_w > r["setpoint"]
        # The reserve is only used for what exceeds the import limit. One slot
        # of ordinary use may cross the line before the planner sees it.
        used = previous - r["soc"]
        if used > 0.01 and previous < 19.4 and r["smart"]:
            assert load_w > r["setpoint"] - 50
        previous = r["soc"]
        assert r["reason"]

    for begin, length in _charge_runs(rows):
        if length >= 6 or begin == 0 or begin + length == len(rows):
            continue
        # Shorter than the 30-minute minimum: only when full, when the sun takes
        # over or when the price rose above the usual level.
        after = rows[begin + length]
        assert (
            after["soc"] > 95
            or "solar" in after["reason"]
            or after["buy"] > after["usual"] - 1e-4
        )
    for day, values in _days(rows, "charge").items():
        starts = sum(b and not a for a, b in zip(values, values[1:]))
        assert starts <= 8, f"flip-flopping on {day}"

    best = best_possible(
        site,
        result,
        start_soc=soc,
        limit_kw=max(4.0, max(r["peak"] for r in rows) / 1000) * 0.9,
        end_price=median(r["buy"] for r in rows),
        # The planner may dip below its reserve for a slot; give the yardstick
        # the same freedom so that it is a true lower bound.
        reserve_soc=5.0,
    )
    assert best.cost <= score(result, site, start_soc=soc)["eur"] + 0.02


@pytest.mark.parametrize("seed", range(200))
def test_cheaper_now_never_stops_a_charge(seed):
    rnd = random.Random(seed)
    slots = [
        SmartChargeSlot(
            0.25,
            rnd.uniform(-0.05, 0.6),
            rnd.uniform(0, 0.2),
            rnd.uniform(0.2, 3),
            max(0.0, rnd.uniform(-3, 4)),
        )
        for _ in range(60)
    ]
    params = SmartChargeParams(30, 20, 100, 0.8, 0.02, 4.5, 3.6, rnd.uniform(0.1, 0.4))
    energy = rnd.uniform(2, 29)
    gains = []
    for cut in (0.0, 0.05, 0.1, 0.2):
        first = SmartChargeSlot(
            0.25,
            slots[0].buy_price - cut,
            slots[0].feedin_price,
            slots[0].load_kw,
            slots[0].solar_kw,
        )
        gains.append(optimize(energy, [first, *slots[1:]], params).gain_per_kwh)
    assert gains == sorted(gains)


def _flat_site(start, days, price_of, **config):
    """Constant 600 W house without sun or car; ``price_of(local time)`` in €/kWh."""
    site = synthetic_site(start, days, 3, **config)
    site.house = [600.0] * len(site.house)
    site.solar = [0.0] * len(site.solar)
    site.car = [0.0] * len(site.car)
    site.prices = {
        t: price_of(datetime.fromtimestamp(t, LOCAL_TZ)) for t in site.prices
    }
    return site


def _hours(rows, test):
    return {
        (when.day, when.hour)
        for r in rows
        if test(r) and (when := datetime.fromtimestamp(r["t"], LOCAL_TZ))
    }


DAY = datetime(2026, 1, 13, tzinfo=LOCAL_TZ)


def test_price_spike_is_covered_by_the_cheap_night():
    """A 0.80 € evening after a cheap night: charge at night, buy nothing at 18 h."""
    site = _flat_site(
        DAY, 1, lambda d: 0.8 if 17 <= d.hour < 21 else 0.02 if d.hour < 5 else 0.15
    )
    rows = run_sync(site, DAY, DAY + timedelta(days=1), start_soc=25).rows
    assert _hours(rows, lambda r: r["charge"]) <= {(13, h) for h in range(5)}
    assert sum(r["grid_kw"] for r in rows if r["buy"] > 0.8) == pytest.approx(0)


def test_flat_prices_never_charge():
    """No price difference: losses make every charge a waste."""
    site = _flat_site(DAY, 2, lambda d: 0.12)
    rows = run_sync(site, DAY, DAY + timedelta(days=2), start_soc=60).rows
    assert not any(r["charge"] for r in rows)
    # The usual price is the real all-in price, tax included.
    assert {round(r["usual"], 4) for r in rows} <= {round(r["buy"], 4) for r in rows}


def test_costs_and_limits_of_one_slot():
    """One hour by hand: price, wear, the slot's own limit and paid export."""
    params = SmartChargeParams(30, 20, 100, 1.0, 0.02, 4.5, 4.0, 0.2)
    slot = SmartChargeSlot(1.0, 0.10, 0.05, 1.0, 0.0)
    assert simulate_slot(10, True, slot, params) == pytest.approx((13, 3, 0.46))
    lower = SmartChargeSlot(1.0, 0.10, 0.05, 1.0, 0.0, 0.0, 2.0)
    assert simulate_slot(10, True, lower, params) == pytest.approx((11, 1, 0.22))
    sunny = SmartChargeSlot(1.0, 0.10, 0.05, 1.0, 3.0)
    assert simulate_slot(30, False, sunny, params) == pytest.approx((30, 0, -0.10))


def test_no_new_clock_escapes_the_simulation():
    """A new wall clock in the integration must also be simulated in the bench."""
    pattern = re.compile(
        r"(?<!dt_util\.)\b(?:datetime|date)\.(?:now|utcnow|today)\("
        r"|\btime\.(?:time|monotonic|perf_counter)(?:_ns)?\(|\bloop\.time\("
    )
    package = Path(coordinator.__file__).parent
    found = {
        path.name
        for path in package.glob("*.py")
        for line in path.read_text().splitlines()
        if pattern.search(line.split("#", 1)[0])
    }
    # Both clocks of strategies.py are simulated; dashboard.py is setup only. The clock of
    # shared_plan.py only runs with a second connection, which the bench does not have.
    # That of shared_targets.py counts the safe time after a start, beside the planner.
    assert found <= {
        "dashboard.py",
        "shared_plan.py",
        "shared_targets.py",
        "strategies.py",
    }


def test_negative_price_hours_are_used():
    """Paid to consume at 13-15 h: import at the limit, not from the battery."""
    site = _flat_site(DAY, 1, lambda d: -0.3 if 13 <= d.hour < 15 else 0.1)
    rows = run_sync(site, DAY, DAY + timedelta(days=1), start_soc=50).rows
    paid = [r for r in rows if r["buy"] < 0]
    assert len(paid) == 8
    assert all(r["grid_kw"] > 3.5 for r in paid)


def test_new_year_uses_the_new_months_limit():
    """31 December with a 7 kW peak: January starts again at the base limit."""
    start = datetime(2026, 12, 31, 12, tzinfo=LOCAL_TZ)
    site = _flat_site(start, 1, lambda d: 0.02 if d.hour < 3 else 0.2)
    rows = run_sync(
        site, start, start + timedelta(hours=16), start_soc=30, monthly_peak_w=7000
    ).rows
    january = [r for r in rows if datetime.fromtimestamp(r["t"], LOCAL_TZ).month == 1]
    assert any(r["charge"] for r in january)
    assert max(r["setpoint"] for r in january) <= 3600


@pytest.mark.parametrize("sensor", ["soc_victron", "house", "current_price"])
def test_sensor_outage_is_quiet_and_recovers(sensor):
    """Two hours without a sensor: no error, no import above the limit, then normal."""
    site = _flat_site(DAY, 1, lambda d: 0.02 if d.hour < 5 else 0.2)
    begin = int(DAY.timestamp()) + 3600
    result = run_sync(
        site,
        DAY,
        DAY + timedelta(hours=12),
        start_soc=25,
        outages=[(begin, begin + 7200, sensor)],
    )
    assert result.errors == []
    assert max(r["setpoint"] for r in result.rows) <= 3600
    after = [r for r in result.rows if r["t"] >= begin + 7200]
    assert after[0]["charge"] and after[0]["smart"]


def test_plant_conserves_energy():
    plant = Plant(capacity_kwh=30, efficiency=0.8, max_kw=4.5)
    energy, grid = plant.step(15, 1.0, 4.0, 1.0)  # charge 3 kW for an hour
    assert grid == pytest.approx(4.0)
    assert energy == pytest.approx(15 + 3 * 0.8**0.5)
    energy, grid = plant.step(15, 2.0, 0.0, 1.0)  # house from the battery
    assert grid == pytest.approx(0.0)
    assert energy == pytest.approx(15 - 2 / 0.8**0.5)
    energy, grid = plant.step(1.5, 2.0, 0.0, 1.0)  # empty: the grid takes over
    assert (energy, grid) == (pytest.approx(1.5), pytest.approx(2.0))
