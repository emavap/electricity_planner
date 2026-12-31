"""A simulated car and charger for the closed-loop replay.

The car takes what the planner allows, reports its battery level like a cloud
service (possibly late) and stops by itself at its own charge limit.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

CONNECTED = "binary_sensor.replay_car_connected"
METER = "sensor.replay_charger_energy"
SOC = "sensor.replay_car_soc"
LIMIT = "sensor.replay_car_limit"
REPORT = "sensor.replay_car_report"
CHARGER = "input_boolean.replay_charger"
LOCATION = "device_tracker.replay_car"
SCHEDULE = "switch.replay_car_schedule"
SCHEDULE_START = "sensor.replay_schedule_start"
SCHEDULE_END = "sensor.replay_schedule_end"

CAR_CONFIG = {
    "car_ready_connected_entity": CONNECTED,
    "car_ready_energy_entity": METER,
    "car_ready_soc_entity": SOC,
    "car_ready_limit_entity": LIMIT,
    "car_ready_report_entity": REPORT,
    "car_ready_charger_entity": CHARGER,
    "car_ready_location_entity": LOCATION,
    "car_ready_schedule_entity": SCHEDULE,
    "car_ready_schedule_start_entity": SCHEDULE_START,
    "car_ready_schedule_end_entity": SCHEDULE_END,
}


@dataclass
class CarWorld:
    """State of the car; times are UTC timestamps."""

    soc: float
    plugged: list[tuple[int, int]]
    limit: float = 90.0
    kwh_per_percent: float = 0.80
    max_w: float = 6600.0
    achieved: float = 0.92
    meter: float = 1000.0
    # (from, to): the car does not report during this time
    silent: list[tuple[int, int]] = field(default_factory=list)
    # (time, action): action(world, coordinator) may be a coroutine function
    events: list[tuple[int, Callable[..., Any]]] = field(default_factory=list)
    # entity id -> state that replaces the simulated one
    override: dict[str, Any] = field(default_factory=dict)
    # soc used while driving: (time, percent)
    drives: list[tuple[int, float]] = field(default_factory=list)
    watts: float = 0.0
    reported: tuple[float, int] | None = None
    log: list[dict[str, Any]] = field(default_factory=list)

    def is_plugged(self, t: int) -> bool:
        return any(a <= t < b for a, b in self.plugged)

    async def before(self, hass: Any, coordinator: Any, t: int) -> None:
        """Do what is due and show the states of this moment."""
        while self.drives and self.drives[0][0] <= t:
            self.soc -= self.drives.pop(0)[1]
        if self.reported is None or not any(a <= t < b for a, b in self.silent):
            self.reported = (round(self.soc, 1), t)
        states = {
            CONNECTED: "on" if self.is_plugged(t) else "off",
            METER: round(self.meter, 1),
            SOC: self.reported[0],
            LIMIT: self.limit,
            REPORT: datetime.fromtimestamp(self.reported[1], timezone.utc).isoformat(),
            CHARGER: "on",
            LOCATION: "home",
            SCHEDULE: "off",
            **self.override,
        }
        for entity_id, value in states.items():
            hass.states.set(entity_id, value)
        # A silent car leaves the last level in HA; it does not re-send it.
        received = datetime.fromtimestamp(self.reported[1], timezone.utc)
        level = hass.states.get(SOC)
        level.last_reported = level.last_updated = received
        # HA reports the plug's transition time, not the later update-cycle
        # time. The level published at the instant of plugging in is valid.
        if states[CONNECTED] == "on":
            plugged_at = next((a for a, b in self.plugged if a <= t < b), t)
            hass.states.get(CONNECTED).last_changed = datetime.fromtimestamp(
                plugged_at, timezone.utc
            )
        while self.events and self.events[0][0] <= t:
            result = self.events.pop(0)[1](self, coordinator)
            if hasattr(result, "__await__"):
                await result

    def step(self, t: int, data: dict[str, Any], hours: float) -> float:
        """Return the power (W) the car takes during this step."""
        allowed = float(data.get("charger_limit") or 0)
        on = bool(data.get("car_grid_charging")) and allowed > 0
        watts = 0.0
        if on and self.is_plugged(t) and self.override.get(CHARGER) != "off":
            room = max(0.0, self.limit - self.soc) * self.kwh_per_percent
            watts = min(self.max_w, max(1380.0, allowed * self.achieved))
            watts = min(watts, room / hours * 1000)
        self.watts = watts if watts > 1 else 0.0
        energy = self.watts / 1000 * hours
        self.meter += energy
        self.soc += energy / self.kwh_per_percent
        plan = data.get("car_ready_plan") or {}
        self.log.append(
            {
                "t": t,
                "soc": self.soc,
                "car_kw": self.watts / 1000,
                "allowed": on,
                "limit": allowed,
                "help_w": plan.get("battery_help_w"),
                "battery_charge": bool(data.get("battery_grid_charging")),
                **{k: plan.get(k) for k in PLAN_KEYS},
            }
        )
        return self.watts


PLAN_KEYS = (
    "state",
    "reason",
    "battery_warning",
    "expected_soc_at_ready",
    "needed_kwh",
    "planned_windows",
    "estimated_cost_eur",
    "estimated_cost_now_eur",
    "battery_kwh_planned",
    "battery_soc",
    "target_soc",
)
