"""The month peak that may set the import limit."""

from __future__ import annotations

from datetime import datetime, timedelta
from math import isfinite
from typing import Any

from homeassistant.util import dt as dt_util

# A new month peak may raise the import limit after this time.
_SETTLE = timedelta(hours=12)
# With nothing stored, a reading this soon may still be the old month.
_FIRST_DAY = timedelta(days=1)
_SAY_WAITING_AFTER = timedelta(hours=12)
# After the meter started again, exactly the old value is doubted no longer than this.
_DOUBT = timedelta(days=1)


def _month_start(now: datetime) -> datetime:
    return dt_util.start_of_local_day(dt_util.as_local(now).replace(day=1))


def _month(moment: datetime) -> str:
    return dt_util.as_local(moment).strftime("%Y-%m")


class MonthPeak:
    """Follow the measured month peak, but not a jump that has just happened."""

    def __init__(self) -> None:
        self.applied: float | None = None
        self._seen: float | None = None
        self._rose_at: datetime | None = None
        self._month: str | None = None
        # What the meter said last month, until a second reading of this month.
        self._old: tuple[float, ...] = ()
        self._reset_at: datetime | None = None

    def settle(self, measured: float | None) -> float | None:
        """Return the month peak that may set the import limit.

        A peak that has just risen may come from an overload that still goes on.
        The limit must not follow it: it may rise after ``_SETTLE``.
        Within a month a peak never falls, so a lower or zero reading is a sensor
        fault and is ignored. That also makes a lower reading after the month has
        changed the proof that the meter started again. Until then the base limit
        counts, the whole month if need be.
        While the reading is missing the base limit counts; the known peak is kept
        for when it comes back.
        """
        if measured is None:
            return None
        now = dt_util.utcnow()
        if not self.applied and self._month != _month(now) or self._seen is None:
            return self._first(measured, now)
        if self._month != _month(now):
            if measured >= self.applied:
                self._seen = max(self._seen, measured)
                return None
            self._old = (self.applied, self._seen)
            return self._start(measured, now)
        if self._old:
            if 0 < measured < self.applied:
                # The proof was itself an old value: this is the better one.
                return self._start(measured, now)
            if measured in self._old:
                # Last month's peak once more, after the zero of a restarted sensor.
                doubted = self._seen in self._old
                if now - self._reset_at < (_DOUBT if doubted else _SETTLE):
                    self._seen = measured
                    return self.applied
                if doubted:
                    # It stays, so it may be real: the usual waiting starts now.
                    self._seen = self.applied
            if measured != self.applied:
                self._old = ()
        if measured < self.applied:
            return self.applied
        if measured != self._seen:
            # Also a fall back towards the applied peak: the higher one was false.
            self._seen = measured
            self._rose_at = now if measured > self.applied else None
        if self._rose_at is not None and now - self._rose_at >= _SETTLE:
            self.applied, self._rose_at = measured, None
        return self.applied

    def _first(self, measured: float, now: datetime) -> float | None:
        """Take the first reading; on the first day it proves nothing."""
        if measured <= 0:
            return measured
        self.applied = self._seen = measured
        start = _month_start(now)
        if now - start < _FIRST_DAY:
            self._month = _month(start - timedelta(hours=1))
            return None
        self._month = _month(now)
        return measured

    def _start(self, measured: float, now: datetime) -> float:
        """Begin the month with its first proven reading."""
        self.applied = self._seen = measured
        self._rose_at, self._reset_at, self._month = None, now, _month(now)
        return measured

    def waits(self) -> bool:
        """Return whether the meter should have shown the new month by now."""
        now = dt_util.utcnow()
        return (
            bool(self.applied)
            and self._month != _month(now)
            and now - _month_start(now) >= _SAY_WAITING_AFTER
        )

    def doubts(self) -> bool:
        """Return whether exactly last month's peak is left out for now."""
        return self._seen in self._old and dt_util.utcnow() - self._reset_at < _DOUBT

    def to_store(self) -> dict[str, Any] | None:
        """Return the values for the storage file."""
        if self._seen is None:
            return None
        return {
            "applied": self.applied,
            "seen": self._seen,
            "rose_at": self._rose_at.isoformat() if self._rose_at else None,
            "month": self._month,
            **(
                {"old": list(self._old), "reset_at": self._reset_at.isoformat()}
                if self._old
                else {}
            ),
        }

    def restore(self, stored: Any) -> None:
        """Take over stored values; raise ValueError when they are damaged."""
        if stored is None:
            return
        if not isinstance(stored, dict) or not isinstance(stored.get("month"), str):
            raise ValueError("month peak")
        applied, seen = _number(stored.get("applied")), _number(stored.get("seen"))
        rose_at, reset_at = _moment(stored.get("rose_at")), None
        old = tuple(_number(value) for value in stored.get("old") or ())
        if old:
            reset_at = _moment(stored.get("reset_at")) or dt_util.utcnow()
        self.applied, self._seen, self._month = applied, seen, stored["month"]
        self._rose_at, self._old, self._reset_at = rose_at, old, reset_at


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("no number")
    if not isfinite(value):
        raise ValueError("no finite number")
    return float(value)


def _moment(value: Any) -> datetime | None:
    if value is None:
        return None
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    if parsed is None:
        raise ValueError("no moment")
    return dt_util.as_utc(parsed)
