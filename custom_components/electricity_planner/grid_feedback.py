"""Feedback from the grid meter to the charger limit, between two updates.

The rule itself is in ``charger_limit.py``. This class keeps the limit it set and the
meter readings of the running car charge. It only acts with the option switched on.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

_WINDOW = timedelta(minutes=3)


def _time_weighted_average(
    history: deque[tuple[datetime, float]],
    window_start: datetime,
    window_end: datetime,
) -> float | None:
    """Average piecewise-constant meter readings over an exact time window."""
    if window_end <= window_start or not history:
        return None

    weighted_sum = 0.0
    covered_seconds = 0.0
    for index, (sample_time, power) in enumerate(history):
        segment_start = max(sample_time, window_start)
        next_time = history[index + 1][0] if index + 1 < len(history) else window_end
        segment_end = min(next_time, window_end)
        duration = (segment_end - segment_start).total_seconds()
        if duration > 0:
            weighted_sum += power * duration
            covered_seconds += duration

    return weighted_sum / covered_seconds if covered_seconds > 0 else None


class GridFeedback:
    """The charger limit set by the meter, and the readings behind it."""

    def __init__(self) -> None:
        self.charger_limit: int | None = None
        self.last_adjustment: datetime | None = None
        self.waiting_for_application = False
        # A cap restored from disk describes the state before the restart.  It
        # is kept for diagnostics only and must never throttle the charger
        # until this cycle has produced its own P1 average, because the
        # in-memory averaging window does not survive a restart.
        self.restored_unvalidated = False
        # EV grid tracking has its own window.  It must not inherit P1
        # samples gathered while the car decision was Off, otherwise a new
        # charging window could react to stale import data immediately.
        self.history: deque[tuple[datetime, float]] = deque()
        self.window_started_at: datetime | None = None

    def restore(self, stored: dict[str, Any]) -> None:
        """Take over the stored limit."""
        limit = stored.get("grid_tracking_charger_limit")
        if isinstance(limit, (int, float)) and limit >= 0:
            self.charger_limit = int(limit)

        adjusted_at = stored.get("grid_tracking_last_adjustment")
        if isinstance(adjusted_at, str):
            parsed = dt_util.parse_datetime(adjusted_at)
            if parsed is not None:
                self.last_adjustment = dt_util.as_utc(parsed)
        # The physical-acknowledgement check compares measured EV power with
        # the cap that this process actually commanded.  After a restart no
        # command has been issued yet and the three-minute averaging window
        # starts empty, so a restored cap must not be treated as pending
        # application: doing so would hold the reduced cap through the whole
        # blind window and then consume the first fresh average as an "ack".
        self.waiting_for_application = False
        self.restored_unvalidated = self.charger_limit is not None

    def to_store(self) -> dict[str, Any]:
        """Return the values for the storage file."""
        return {
            "grid_tracking_charger_limit": self.charger_limit,
            "grid_tracking_last_adjustment": (
                self.last_adjustment.isoformat()
                if self.last_adjustment is not None
                else None
            ),
        }

    def snapshot(self) -> tuple[Any, ...]:
        """Return what must be written to disk when it changes."""
        return self.charger_limit, self.last_adjustment, self.waiting_for_application

    def collect(
        self, enabled: bool, grid_power: float | None, now: datetime
    ) -> float | None:
        """Add a reading; return the average once a complete window has passed.

        Samples are only collected while a car-charging decision remains On.
        """
        if enabled and self.window_started_at is not None:
            if grid_power is None:
                # Without a P1 reading the last sample would be stretched over the
                # outage.  Start a fresh window; the current cap is held meanwhile.
                self.history.clear()
                self.window_started_at = now
            else:
                self.history.append((now, float(grid_power)))
        cutoff = now - _WINDOW
        # Keep the final sample just before the window so its value can be
        # weighted from the exact window boundary to the next P1 update.
        while len(self.history) > 1 and self.history[1][0] <= cutoff:
            self.history.popleft()

        if (
            not enabled
            or self.window_started_at is None
            or now - self.window_started_at < _WINDOW
            or not self.history
        ):
            return None
        return _time_weighted_average(
            self.history, max(self.window_started_at, cutoff), now
        )

    def before_decision(self, data: dict[str, Any]) -> None:
        """Give the present limit to the decision engine."""
        # Hide a restart-restored cap from the decision engine until this
        # process has measured a complete P1 window of its own.  Exposing
        # it earlier would clamp the charger for up to three minutes on
        # evidence that predates the restart.
        hidden = (
            self.restored_unvalidated
            and data.get("grid_tracking_average_power") is None
        )
        limit, adjusted_at, waiting = (None, None, False) if hidden else self.snapshot()
        data["grid_tracking_charger_limit"] = limit
        data["grid_tracking_last_adjustment"] = adjusted_at
        data["grid_tracking_waiting_for_application"] = waiting

    def after_decision(
        self,
        data: dict[str, Any],
        decision: dict[str, Any],
        enabled: bool,
        charging: bool,
        was_charging: bool,
    ) -> None:
        """Take over the limit of this decision; start or end the window."""
        self.charger_limit = decision.get("grid_tracking_charger_limit")
        self.last_adjustment = decision.get("grid_tracking_last_adjustment")
        self.waiting_for_application = bool(
            decision.get("grid_tracking_waiting_for_application", False)
        )
        if data.get("grid_tracking_average_power") is not None:
            # A complete window measured by this process supersedes any
            # value restored from disk.
            self.restored_unvalidated = False
        if not enabled or not charging:
            # An explicit Off ends the feedback session immediately.
            # The next On starts a completely fresh P1 averaging window.
            self.charger_limit = None
            self.last_adjustment = None
            self.waiting_for_application = False
            self.restored_unvalidated = False
            self.history.clear()
            self.window_started_at = None
        elif not was_charging or decision.get("grid_tracking_limit_acknowledged"):
            self.history.clear()
            self.window_started_at = dt_util.utcnow()
            # Use the P1 reading gathered for this same evaluation as the
            # first sample of the new session.  Waiting for the next
            # refresh would make a nominal three-minute window shorter
            # whenever Home Assistant updates are delayed.
            if data.get("grid_power") is not None:
                self.history.append((self.window_started_at, float(data["grid_power"])))
