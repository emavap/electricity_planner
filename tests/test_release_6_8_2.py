"""Regression tests for the faults fixed in 6.8.2."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import MATCH_ALL
from homeassistant.exceptions import ServiceValidationError

from custom_components.electricity_planner import smart_charging
from custom_components.electricity_planner.const import (
    CONF_BASE_GRID_SETPOINT,
    CONF_FEEDIN_ADJUSTMENT_MULTIPLIER,
    CONF_FEEDIN_ADJUSTMENT_OFFSET,
    CONF_FEEDIN_PRICE_THRESHOLD,
    CONF_MONTHLY_GRID_PEAK_ENTITY,
    CONF_PRICE_ADJUSTMENT_MULTIPLIER,
)
from custom_components.electricity_planner.grid_setpoint import reserve_hold_load_w
from custom_components.electricity_planner.nordpool_service import NordpoolService
from custom_components.electricity_planner.sensor import (
    DecisionDiagnosticsSensor,
    EntityStatusSensor,
)
from tests.test_release_6_7_16 import NOW, _refresh, site  # noqa: F401
from tests.test_smart_charging import smart  # noqa: F401


@pytest.fixture
def planned_slots(monkeypatch):
    """Capture the slots handed to the optimizer."""
    seen = []
    real = smart_charging.optimize

    def spy(energy, slots, params):
        seen.append((slots, params))
        return real(energy, slots, params)

    monkeypatch.setattr(smart_charging, "optimize", spy)
    return seen


async def _limits(smart, planned_slots, now, monkeypatch):  # noqa: F811
    smart.site.clock["value"] = now
    monkeypatch.setattr("tests.test_smart_charging.NOW", now)
    smart.site.set("sensor.month_peak", 7000)
    data = await _refresh(
        smart.build(
            **{
                CONF_MONTHLY_GRID_PEAK_ENTITY: "sensor.month_peak",
                CONF_BASE_GRID_SETPOINT: 4000,
            }
        )
    )
    assert data["smart_charge_plan"]["available"], data["smart_charge_plan"]
    slots, params = planned_slots[-1]
    return [
        params.grid_limit_kw if slot.grid_limit_kw is None else slot.grid_limit_kw
        for slot in slots
    ]


async def test_plan_does_not_expect_the_old_peak_after_new_year(
    smart, planned_slots, monkeypatch  # noqa: F811
):
    """The plan of 31 December waited for January with December's import limit."""
    limits = await _limits(
        smart,
        planned_slots,
        datetime(2026, 12, 31, 20, tzinfo=timezone.utc),
        monkeypatch,
    )
    # 20:00 to 23:30, then the lower limit of the new month.
    assert limits[:14] == [6.3] * 14
    assert set(limits[14:]) == {3.6}


async def test_plan_keeps_this_months_limit_on_an_ordinary_day(
    smart, planned_slots, monkeypatch  # noqa: F811
):
    limits = await _limits(smart, planned_slots, NOW, monkeypatch)
    assert set(limits) == {6.3}


async def test_blocked_export_costs_nothing_in_the_plan(
    smart, planned_slots  # noqa: F811
):
    """Below the feed-in limit the export is stopped; it was planned as a cost."""
    smart.prices = lambda start: -50.0 if start < NOW + timedelta(hours=2) else 200.0
    await _refresh(
        smart.build(
            **{
                CONF_PRICE_ADJUSTMENT_MULTIPLIER: 1.0,
                CONF_FEEDIN_ADJUSTMENT_MULTIPLIER: 1.0,
                CONF_FEEDIN_ADJUSTMENT_OFFSET: 0.0,
                CONF_FEEDIN_PRICE_THRESHOLD: 0.01,
            }
        )
    )
    slots = planned_slots[-1][0]
    assert [slot.feedin_price for slot in slots[:8]] == [0.0] * 8
    assert slots[8].feedin_price == pytest.approx(0.2)


@pytest.fixture
def prices(monkeypatch):
    """A price service whose clock and answers can be changed."""
    from custom_components.electricity_planner import nordpool_service

    world = SimpleNamespace(now=datetime(2026, 12, 28, 12, tzinfo=timezone.utc))
    monkeypatch.setattr(nordpool_service.dt_util, "utcnow", lambda: world.now)
    monkeypatch.setattr(nordpool_service.dt_util, "now", lambda: world.now)
    world.call = AsyncMock(return_value={"BE": [{"price": 1.0}] * 96})
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(services=SimpleNamespace(async_call=world.call)),
        _nordpool_cache={},
        _nordpool_cache_max_size=10,
    )
    world.service = NordpoolService(coordinator)

    async def fetch(day="today", minutes=0):
        world.now += timedelta(minutes=minutes)
        world.service.clean_expired_cache()
        return await world.service.fetch_prices("entry", day)

    world.fetch = fetch
    return world


@pytest.mark.parametrize(
    "failure",
    [
        {"side_effect": ServiceValidationError("not ready")},
        {"return_value": None},
        {"return_value": {"BE": []}},
        {"return_value": {"BE": [{"price": 1.0}] * 40}},
    ],
    ids=["unavailable", "nothing", "empty", "partly filled"],
)
async def test_failed_refresh_keeps_the_published_prices(prices, failure):
    """One failed call removed today's prices, so smart charging stopped."""
    known = await prices.fetch()
    prices.call.configure_mock(**{"side_effect": None, **failure})
    assert await prices.fetch(minutes=6) == known
    calls = prices.call.await_count
    # The next attempt comes after the cache time, not every ten seconds.
    assert await prices.fetch(minutes=1) == known
    assert prices.call.await_count == calls or failure.get("return_value")
    prices.call.configure_mock(
        side_effect=None, return_value={"BE": [{"price": 2.0}] * 96}
    )
    assert (await prices.fetch(minutes=6))["BE"][0]["price"] == 2.0


async def test_known_prices_are_never_used_for_another_day(prices):
    await prices.fetch()
    prices.call.configure_mock(return_value=None)
    assert await prices.fetch("tomorrow") is None
    assert await prices.fetch(minutes=24 * 60) is None
    # Old days are dropped when new prices arrive.
    prices.call.configure_mock(return_value={"BE": [{"price": 1.0}] * 96})
    await prices.fetch(minutes=6)
    assert len(prices.service._published) == 1


async def test_tomorrows_prices_become_todays_after_midnight(prices):
    known = await prices.fetch("tomorrow")
    prices.call.configure_mock(side_effect=ServiceValidationError("not ready"))
    assert await prices.fetch(minutes=13 * 60) == known


def test_sun_is_not_imported_while_the_reserve_rests():
    ctx = SimpleNamespace(
        battery_reserve_hold=True,
        smart_charge_plan={"hold_load_w": 1500},
        solar_production=600,
    )
    assert reserve_hold_load_w(ctx) == 900


def test_live_readings_are_not_recorded_twice():
    """Every update stored a new 5 kB attribute set in the recorder database."""
    combined = DecisionDiagnosticsSensor._unrecorded_attributes
    assert {"last_evaluation", "power_analysis", "battery_analysis"} <= combined
    # The reasons stay in the history: they explain past decisions.
    assert not {"decisions", "power_outputs"} & combined
    assert MATCH_ALL in EntityStatusSensor._unrecorded_attributes
