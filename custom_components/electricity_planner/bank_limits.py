"""What the battery may take and give now, and what to expect of it later.

Pure calculation. A battery of several packs changes its limits while it runs: a pack
gets full, or drops out. A lower limit counts at once. A higher one is followed in
steps, after it has stayed for a while, so that the power does not go up and down.
"""

from __future__ import annotations

from datetime import datetime, timedelta

# A higher limit must have lasted this long.
_SETTLE = timedelta(minutes=2)
# Then the power rises by this part of the highest limit per minute.
_RISE_PER_MINUTE = 0.1
# The plan expects the mean of about this period.
_MEAN_OVER = timedelta(hours=6)
_LONGEST_STEP = timedelta(minutes=5)


class LimitFollower:
    """One limit, charging or discharging (W)."""

    def __init__(self) -> None:
        self.applied: float | None = None
        self.mean: float | None = None
        self._seen_at: datetime | None = None
        self._higher_since: datetime | None = None

    def update(self, live: float | None, highest: float, now: datetime) -> float:
        """Return the limit that counts now.

        ``live`` is what the battery says; None when it should say something and does
        not: then nothing is allowed. Without a sensor the caller gives ``highest``.
        """
        limit = 0.0 if live is None else min(highest, max(0.0, live))
        before, self._seen_at = self._seen_at, now
        passed = min(_LONGEST_STEP, now - before) if before else timedelta()
        passed = max(timedelta(), passed)
        if self.applied is None or self.mean is None:
            self.applied = self.mean = limit
            return limit
        self.mean += (limit - self.mean) * min(1.0, passed / _MEAN_OVER)
        if limit <= self.applied:
            self.applied, self._higher_since = limit, None
            return limit
        self._higher_since = self._higher_since or now
        if now - self._higher_since >= _SETTLE:
            step = highest * _RISE_PER_MINUTE * (passed / timedelta(minutes=1))
            self.applied = min(limit, self.applied + step)
        return self.applied

    def expected(self) -> float:
        """Return what to plan with for later: the mean, not the highest."""
        return self.mean or 0.0
