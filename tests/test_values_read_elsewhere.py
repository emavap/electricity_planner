"""Values of the coordinator that a page or a report reads, on the real coordinator.

A stand-in would hide it when such a value moves.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from custom_components.electricity_planner import number
from custom_components.electricity_planner.const import DOMAIN
from custom_components.electricity_planner.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.test_coordinator import (  # noqa: F401 (fixture)
    _base_config,
    _create_coordinator,
    fake_hass,
)


@pytest.mark.asyncio
async def test_diagnostics_show_the_live_ledger(fake_hass, monkeypatch):  # noqa: F811
    coordinator = _create_coordinator(fake_hass, _base_config(), monkeypatch)
    coordinator.data = {"energy_ledger": {"status": "stale"}}
    fake_hass.data = {DOMAIN: {coordinator.entry.entry_id: coordinator}}
    report = await async_get_config_entry_diagnostics(fake_hass, coordinator.entry)
    assert report["diagnostics"]["energy_ledger"]["status"] == "uninitialized"


def test_the_kept_sun_forecast_is_shown_at_night(fake_hass, monkeypatch):  # noqa: F811
    night = datetime(2026, 6, 14, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(number.dt_util, "now", lambda: night)
    coordinator = _create_coordinator(fake_hass, _base_config(), monkeypatch)
    coordinator.data = None
    assert number._resolve_display_solar_forecast(coordinator) is None
    coordinator._solar_forecast_service.kept = 17.5
    assert number._resolve_display_solar_forecast(coordinator) == 17.5
