"""Safe conversion of values that come from sensors, settings and storage."""

from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import Any

from homeassistant.util import dt as dt_util


def optional_float(value: Any) -> float | None:
    """Best-effort conversion of arbitrary input to float."""
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def finite_number(value: Any) -> float | None:
    """Return ``value`` as a finite float; booleans, NaN and infinity are None."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def optional_datetime(value: Any) -> datetime | None:
    """Best-effort conversion of arbitrary input to an aware datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value
        return value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        if parsed is None:
            return None
        if parsed.tzinfo is not None:
            return parsed
        return parsed.replace(tzinfo=timezone.utc)
    return None
