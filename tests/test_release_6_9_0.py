"""Release 6.9.0: a short dropout of the price sensor stops nothing."""

from __future__ import annotations

from datetime import datetime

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
