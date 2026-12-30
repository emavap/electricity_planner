"""Whether the battery charges by the planner's own choice, and since when."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util


class BatterySession:
    """Remember the last switch, so that charging does not start and stop quickly."""

    def __init__(self) -> None:
        self.charging = False
        self.changed_at: datetime | None = None
        self.locked_threshold: float | None = None

    def restore(self, stored: dict[str, Any]) -> None:
        """Take over the stored values; unusable ones keep the present ones."""
        charging = stored.get("previous_battery_grid_charging")
        if isinstance(charging, bool):
            self.charging = charging

        changed_at = stored.get("battery_grid_charging_changed_at")
        if isinstance(changed_at, str):
            parsed = dt_util.parse_datetime(changed_at)
            if parsed is not None:
                self.changed_at = dt_util.as_utc(parsed)

        locked = stored.get("battery_grid_charging_locked_threshold")
        if isinstance(locked, (int, float)):
            self.locked_threshold = float(locked)

    def to_store(self) -> dict[str, Any]:
        """Return the values for the storage file."""
        return {
            "previous_battery_grid_charging": bool(self.charging),
            "battery_grid_charging_changed_at": (
                self.changed_at.isoformat() if self.changed_at is not None else None
            ),
            "battery_grid_charging_locked_threshold": self.locked_threshold,
        }

    def before_decision(self, data: dict[str, Any]) -> None:
        """Give the last switch to the decision engine."""
        data["previous_battery_grid_charging"] = self.charging
        if self.changed_at is not None:
            data["battery_grid_charging_state_age_seconds"] = (
                dt_util.utcnow() - self.changed_at
            ).total_seconds()
        if self.locked_threshold is not None:
            data["battery_grid_charging_locked_threshold"] = self.locked_threshold

    def after_decision(
        self, charging: bool, by_hand: bool, threshold: float | None
    ) -> None:
        """Track the planner's own decision; a choice by hand resets it.

        Locks the price threshold at OFF->ON transitions so the anti-flap hold
        compares against the threshold that was acceptable when charging
        started, not the current SOC-relaxed threshold (which can drift down
        as SOC rises and prematurely terminate the hold).
        """
        if by_hand:
            self.charging, self.changed_at, self.locked_threshold = False, None, None
            return
        if charging != self.charging:
            self.changed_at = dt_util.utcnow()
            self.locked_threshold = (
                float(threshold) if charging and threshold is not None else None
            )
        self.charging = charging
