"""Release 6.9.0: a short dropout of the price sensor stops nothing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.electricity_planner import nordpool_service
from tools.offline_replay.closed_loop import LOCAL_TZ, run_sync, synthetic_site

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
