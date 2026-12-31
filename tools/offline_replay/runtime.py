"""Run the real coordinator without Home Assistant, in simulated time.

Every clock the planner reads returns simulated time and the network is blocked.
Only the Nord Pool price service answers; any other service call fails the run.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as _dt_module
import socket
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.helpers import frame
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner import coordinator as coordinator_module
from custom_components.electricity_planner import strategies as strategies_module
from custom_components.electricity_planner.const import (
    CONF_BATTERY_SOC_ENTITIES,
    CONF_CAR_CHARGING_POWER_ENTITY,
    CONF_CURRENT_PRICE_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HIGHEST_PRICE_ENTITY,
    CONF_HOUSE_CONSUMPTION_ENTITY,
    CONF_LOWEST_PRICE_ENTITY,
    CONF_MONTHLY_GRID_PEAK_ENTITY,
    CONF_NEXT_PRICE_ENTITY,
    CONF_NORDPOOL_CONFIG_ENTRY,
    CONF_SOLAR_FORECAST_ENTITY_TOMORROW,
    CONF_SOLAR_FORECAST_TODAY_ENTITY,
    CONF_SOLAR_PRODUCTION_ENTITY,
    DOMAIN,
)

LOCAL_TZ = ZoneInfo("Europe/Brussels")
NORDPOOL_ENTRY_ID = "offline_nordpool"
NORDPOOL_AREA = "BE"

# Entity ids are local to the harness; they only have to match the config.
ENT = SimpleNamespace(
    current_price="sensor.replay_current_price",
    highest_price="sensor.replay_highest_price",
    lowest_price="sensor.replay_lowest_price",
    next_price="sensor.replay_next_price",
    soc_victron="sensor.victron_system_battery_soc",
    soc_huawei="sensor.batteries_state_of_capacity",
    solar="sensor.replay_solar_power",
    house="sensor.replay_house_power",
    car="sensor.replay_car_power",
    grid="sensor.replay_grid_power",
    monthly_peak="sensor.replay_monthly_peak",
    forecast_today="sensor.replay_forecast_today",
    forecast_tomorrow="sensor.replay_forecast_tomorrow",
)


class ForbiddenServiceCall(AssertionError):
    """Raised when the planner tries to call a service other than Nord Pool."""


class _State:
    def __init__(self, state: str, attributes: dict[str, Any] | None = None):
        self.state = state
        # The power sensors of the simulated house give watts.
        self.attributes = attributes or {"unit_of_measurement": "W"}


class _States:
    def __init__(self) -> None:
        self._states: dict[str, _State] = {}

    def set(self, entity_id: str, value: Any, attributes: dict | None = None) -> None:
        self._states[entity_id] = _State(str(value), attributes)

    def get(self, entity_id: str) -> _State | None:
        return self._states.get(entity_id)

    def clear(self) -> None:
        self._states.clear()


class _Services:
    def __init__(self, price_book: Any, clock: SimClock) -> None:
        self._price_book = price_book
        self._clock = clock
        self.nordpool_calls = 0
        self.forbidden_calls: list[tuple[str, str, dict]] = []
        self.notifications: list[tuple[datetime, dict]] = []

    async def async_call(
        self, domain, service, data, blocking=False, context=None, return_response=False
    ):
        if domain == "nordpool" and service == "get_prices_for_date":
            self.nordpool_calls += 1
            return self._price_book.response_for(
                date.fromisoformat(data["date"]), self._clock.now
            )
        if domain == "persistent_notification" and service == "create":
            # UI-only, but never silent: the coordinator swallows errors from
            # this call, so the notice is recorded and reported per run.
            self.notifications.append((self._clock.now, dict(data or {})))
            return None
        # Recorded before raising: callers such as ``_send_notification``
        # swallow exceptions, so the run re-checks this list at the end.
        self.forbidden_calls.append((domain, service, dict(data or {})))
        raise ForbiddenServiceCall(f"{domain}.{service} called during offline replay")

    def async_register(self, *args, **kwargs) -> None:
        return None


class FakeHass:
    def __init__(self, price_book: Any, clock: SimClock) -> None:
        self.states = _States()
        self.services = _Services(price_book, clock)
        self.data: dict = {}
        self.config_entries = SimpleNamespace(_entries={})

    def async_create_task(self, coro):
        return asyncio.get_running_loop().create_task(coro)

    async def async_add_executor_job(self, func, *args, **kwargs):
        return func(*args, **kwargs)


@dataclass
class SimClock:
    now: datetime = field(
        default_factory=lambda: datetime(2026, 8, 1, tzinfo=timezone.utc)
    )

    def set(self, value: datetime) -> None:
        if value.tzinfo is None:
            raise ValueError("SimClock requires aware datetimes")
        self.now = value.astimezone(timezone.utc)


@contextlib.contextmanager
def isolated_runtime(clock: SimClock) -> Iterator[None]:
    """Patch every clock the planner reads and block real network access."""
    saved_now, saved_utcnow = dt_util.now, dt_util.utcnow
    saved_tz = dt_util.get_default_time_zone()
    saved_strategies_dt = strategies_module.datetime
    saved_report = frame.report_usage
    saved_connect = socket.socket.connect
    saved_create = socket.create_connection
    saved_getaddrinfo = socket.getaddrinfo

    def _now(time_zone=None):
        return clock.now.astimezone(time_zone or dt_util.get_default_time_zone())

    def _utcnow():
        return clock.now

    class _AnyDatetime(type):
        # Ordinary datetimes stay instances, or the planner rejects its forecast.
        def __instancecheck__(cls, value):
            return isinstance(value, _dt_module.datetime)

    class _SimDatetime(_dt_module.datetime, metaclass=_AnyDatetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            value = clock.now
            return (
                value.astimezone(tz)
                if tz
                else value.astimezone(LOCAL_TZ).replace(tzinfo=None)
            )

        @classmethod
        def utcnow(cls):  # type: ignore[override]
            return clock.now.replace(tzinfo=None)

    def _blocked(*_a, **_kw):
        raise OSError("network access is disabled during offline replay")

    dt_util.set_default_time_zone(LOCAL_TZ)
    dt_util.now = _now
    dt_util.utcnow = _utcnow
    strategies_module.datetime = _SimDatetime
    frame.report_usage = lambda *a, **kw: None
    socket.socket.connect = _blocked  # type: ignore[method-assign]
    socket.create_connection = _blocked  # type: ignore[assignment]
    socket.getaddrinfo = _blocked  # type: ignore[assignment]
    try:
        yield
    finally:
        dt_util.now, dt_util.utcnow = saved_now, saved_utcnow
        dt_util.set_default_time_zone(saved_tz)
        strategies_module.datetime = saved_strategies_dt
        frame.report_usage = saved_report
        socket.socket.connect = saved_connect  # type: ignore[method-assign]
        socket.create_connection = saved_create  # type: ignore[assignment]
        socket.getaddrinfo = saved_getaddrinfo  # type: ignore[assignment]


def base_entity_config() -> dict[str, Any]:
    return {
        CONF_NORDPOOL_CONFIG_ENTRY: NORDPOOL_ENTRY_ID,
        CONF_CURRENT_PRICE_ENTITY: ENT.current_price,
        CONF_HIGHEST_PRICE_ENTITY: ENT.highest_price,
        CONF_LOWEST_PRICE_ENTITY: ENT.lowest_price,
        CONF_NEXT_PRICE_ENTITY: ENT.next_price,
        CONF_BATTERY_SOC_ENTITIES: [ENT.soc_victron, ENT.soc_huawei],
        CONF_SOLAR_PRODUCTION_ENTITY: ENT.solar,
        CONF_HOUSE_CONSUMPTION_ENTITY: ENT.house,
        CONF_CAR_CHARGING_POWER_ENTITY: ENT.car,
        CONF_GRID_POWER_ENTITY: ENT.grid,
        CONF_MONTHLY_GRID_PEAK_ENTITY: ENT.monthly_peak,
        CONF_SOLAR_FORECAST_TODAY_ENTITY: ENT.forecast_today,
        CONF_SOLAR_FORECAST_ENTITY_TOMORROW: ENT.forecast_tomorrow,
    }


async def build_coordinator(hass: FakeHass, config: dict[str, Any]):
    """Return a coordinator with negative-price buying and permissive car mode on."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN, data=config, options={}, entry_id="offline_replay"
    )
    cls = coordinator_module.ElectricityPlannerCoordinator
    listeners = cls._setup_entity_listeners
    cls._setup_entity_listeners = lambda self: None
    try:
        coordinator = cls(hass, entry)
    finally:
        cls._setup_entity_listeners = listeners
    # Stores stay None (async_setup is never called), so nothing is saved.
    await coordinator.async_set_negative_buy_mode(reason="offline replay")
    await coordinator.async_set_car_permissive_mode(reason="offline replay")
    return coordinator
