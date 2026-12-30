"""The month peak that may set the import limit."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from math import isfinite
from typing import Any

from homeassistant.util import dt as dt_util

from .helpers import is_in_month_peak_transition_window

_LOGGER = logging.getLogger(__name__)

# A new month peak may raise the import limit after this time.
_SETTLE = timedelta(hours=12)


class MonthPeak:
    """Follow the measured month peak, but not a jump that has just happened."""

    def __init__(self) -> None:
        self.applied: float | None = None
        self._seen: float | None = None
        self._rose_at: datetime | None = None
        self._month: str | None = None

    def settle(self, measured: float | None) -> float | None:
        """Return the month peak that may set the import limit.

        A peak that has just risen may come from an overload that still goes on.
        The limit must not follow it: it may rise after ``_SETTLE``.
        Within a month a peak never falls, so a lower or zero reading is a sensor
        fault and is ignored. After the month has changed the first lower reading is
        the new month's peak and counts at once. While the reading is missing the base
        limit counts; the known peak is kept for when it comes back.
        """
        if measured is None:
            return None
        now = dt_util.utcnow()
        month = dt_util.as_local(now).strftime("%Y-%m")
        if self.applied is None or self._seen is None:
            if measured > 0:
                self.applied = self._seen = measured
                self._month = month
            return measured
        if measured < self.applied:
            if self._month == month:
                return self.applied
            self.applied = self._seen = measured
            self._rose_at, self._month = None, month
            return measured
        if measured != self._seen:
            # Also a fall back towards the applied peak: the higher one was false.
            self._seen = measured
            self._rose_at = now if measured > self.applied else None
            if not is_in_month_peak_transition_window(now=now):
                # Just after midnight this can still be the old month's last peak.
                self._month = month
        if self._rose_at is not None and now - self._rose_at >= _SETTLE:
            self.applied, self._rose_at = measured, None
        return self.applied

    def to_store(self) -> dict[str, Any] | None:
        """Return the values for the storage file."""
        if self._seen is None:
            return None
        return {
            "applied": self.applied,
            "seen": self._seen,
            "rose_at": self._rose_at.isoformat() if self._rose_at else None,
            "month": self._month,
        }

    def restore(self, stored: Any) -> None:
        """Take over stored values; damaged ones are ignored."""
        if not isinstance(stored, dict):
            return
        applied, seen = stored.get("applied"), stored.get("seen")
        month, rose_at = stored.get("month"), stored.get("rose_at")
        if not isinstance(month, str) or not all(
            isinstance(value, (int, float)) and isfinite(value)
            for value in (applied, seen)
        ):
            _LOGGER.warning("Ignoring the damaged stored month peak")
            return
        parsed = dt_util.parse_datetime(rose_at) if isinstance(rose_at, str) else None
        self.applied, self._seen = float(applied), float(seen)
        self._rose_at = dt_util.as_utc(parsed) if parsed else None
        self._month = month
