"""Solar forecast cache must refer to the charging day's forecast."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.electricity_planner.solar_forecast import SolarForecastService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cache_age,expected", [(0, None), (1, 14.0), (2, None), (3, None)]
)
async def test_overnight_forecast_cache_age(cache_age, expected, monkeypatch):
    now = datetime(2026, 10, 24, 3, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "custom_components.electricity_planner.solar_forecast.dt_util.now", lambda: now
    )
    coordinator = SimpleNamespace(
        config={"solar_forecast_start_hour": 20},
        _get_state_value=AsyncMock(return_value=None),
    )
    service = SolarForecastService(coordinator)
    service.kept = 14.0
    service._cache_date = now.date() - timedelta(days=cache_age)
    service._cache_hour = 21
    assert await service.resolve() == expected
    assert service.source == (
        "overnight_cache" if cache_age == 1 else "none_before_start"
    )
    assert service.kept == expected


@pytest.mark.asyncio
async def test_tomorrows_forecast_must_have_been_written_today(monkeypatch):
    now = datetime(2026, 10, 24, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "custom_components.electricity_planner.solar_forecast.dt_util.now", lambda: now
    )
    entity_id = "sensor.tomorrows_sun"
    state = SimpleNamespace(last_reported=now - timedelta(days=1))
    coordinator = SimpleNamespace(
        config={"solar_forecast_start_hour": 20},
        _get_state_value=AsyncMock(return_value=14.0),
        hass=SimpleNamespace(states={entity_id: state}),
    )
    service = SolarForecastService(coordinator)
    assert await service.resolve(entity_id) is None
    assert service.source == "missing_live_after_start"
    state.last_reported = now
    assert await service.resolve(entity_id) == 14.0
    assert service.source == "tomorrow_live"
