"""Release 6.9.0: a short dropout of the price sensor stops nothing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.electricity_planner import nordpool_service
from tools.offline_replay.closed_loop import LOCAL_TZ, Plant, run_sync, synthetic_site

START = datetime(2026, 1, 14, 20, tzinfo=LOCAL_TZ)
END = datetime(2026, 1, 15, 2, tzinfo=LOCAL_TZ)


def _site():
    site = synthetic_site(datetime(2026, 1, 14, tzinfo=LOCAL_TZ), 2, 1)
    site.prices = {t: 0.01 for t in site.prices}
    site.car = [2000.0] * len(site.car)
    return site.finer(300)


def _replay(**options):
    result = run_sync(_site(), START, END, start_soc=30.0, **options)
    assert not result.errors
    return result.rows


def _outage(name="current_price"):
    begin = int(datetime(2026, 1, 14, 22, tzinfo=LOCAL_TZ).timestamp())
    return begin, begin + 600, name


def test_published_price_replaces_a_missing_sensor():
    calm = _replay()
    gap = _replay(outages=[_outage()])
    assert any(row["car_kw"] > 0 for row in calm)
    fields = ("car_kw", "setpoint", "charge", "seen_buy")
    assert [[r[f] for f in fields] for r in gap] == [
        [r[f] for f in fields] for r in calm
    ]


def test_without_published_prices_everything_still_stops(monkeypatch):
    from custom_components.electricity_planner.coordinator import (
        ElectricityPlannerCoordinator,
    )

    async def nothing(_self, _entry, _day):
        return None

    monkeypatch.setattr(
        ElectricityPlannerCoordinator, "_fetch_nordpool_prices", nothing
    )
    begin, end, _ = outage = _outage()
    rows = _replay(outages=[outage])
    during = [r for r in rows if begin <= r["t"] < end]
    assert during and all(r["setpoint"] == 0 and not r["charge"] for r in during)


def _list(minutes, hours=24, price=1.0, copies=1):
    start = datetime(2026, 12, 28, tzinfo=LOCAL_TZ)
    count = hours * 60 // minutes
    rows = [
        {
            "start": (start + timedelta(minutes=minutes * i)).isoformat(),
            "end": (start + timedelta(minutes=minutes * (i + 1))).isoformat(),
            "price": price,
        }
        for i in range(count)
    ]
    return {"BE": rows * copies}


@pytest.mark.parametrize(
    ("first", "second", "accepted"),
    [
        (_list(15), _list(60, price=2.0), True),  # hours instead of quarters
        (_list(15, copies=2), _list(15, price=2.0), True),  # doubles removed
        (_list(15), _list(15, hours=10, price=2.0), False),  # partly filled
        (_list(15), _list(60, hours=23, price=2.0), False),
    ],
)
async def test_a_corrected_shorter_list_is_used(monkeypatch, first, second, accepted):
    now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(nordpool_service.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(nordpool_service.dt_util, "now", lambda: now)
    service = nordpool_service.NordpoolService(SimpleNamespace(_nordpool_cache={}))
    service._request_prices = AsyncMock(side_effect=[first, second])
    assert await service.fetch_prices("entry", "today") == first
    expected = second if accepted else first
    assert await service.fetch_prices("entry", "today") == expected


@pytest.mark.parametrize("ready_by", [False, True])
def test_without_the_main_battery_house_and_car_share_the_limit(ready_by):
    from tools.offline_replay import car_world as cw

    site = _site()
    site.house = [1200.0] * len(site.house)
    site.solar = [0.0] * len(site.solar)
    begin = int(START.timestamp())

    async def switch_on(_world, coordinator):
        if ready_by:
            await coordinator.car_ready.async_set_enabled(True)

    world = cw.CarWorld(
        soc=20, plugged=[(begin, begin + 86400)], events=[(begin, switch_on)]
    )
    lost = begin + 7200
    empty = Plant(minimum_soc=100.0)  # gives nothing, takes nothing
    result = run_sync(
        site,
        START,
        END,
        start_soc=100.0,
        plant=empty,
        world=world,
        outages=[(begin, lost + 86400, "soc_victron")],
    )
    assert not result.errors
    later = [(e, r) for e, r in zip(world.log, result.rows) if e["t"] > begin + 900]
    limits = {e["limit"] for e, _ in later}
    # The ordinary rules may also share with a low second battery.
    assert limits == {2400} if ready_by else max(limits) <= 2400
    assert all(e["car_kw"] > 1 for e, _ in later)
    assert max(r["grid_kw"] for _, r in later) <= 3.61


@pytest.mark.parametrize(
    ("house", "solar", "missing", "expected"),
    [
        (1200, 0, True, 2400),
        (1200, 1000, True, 3400),
        (5000, 0, True, 0),  # see test_release_6_10_3.py for what the car gets
        (0, 3000, True, 3600),  # never more than before
        (1200, 0, False, 3600),
    ],
)
def test_car_allowance_without_the_main_battery(house, solar, missing, expected):
    from custom_components.electricity_planner.charger_limit import (
        ChargerLimitCalculator,
    )

    setpoint = SimpleNamespace(
        get_safe_setpoint=lambda _peak: 3600, get_max_grid_power=lambda: 7400
    )
    ctx = SimpleNamespace(
        monthly_grid_peak=0,
        main_battery_missing=missing,
        house_consumption=house,
        solar_production=solar,
        house_known=True,
    )
    assert ChargerLimitCalculator(None, setpoint)._car_allowance(ctx) == expected
