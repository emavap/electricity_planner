"""Compare the main battery's level with an optional second reading of it.

A battery system can count its level wrong for days: it says 5% while the packs are
half full, or stands still. Buying from the grid by such a level is buying blind.

The limits leave room for a level that something else corrects every few minutes: it
may be some points off for a while, and a large correction may wait for a second look.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Clearly wrong: this many points apart, for this long.
_WRONG = 10.0
_WRONG_FOR = timedelta(minutes=20)
# A level that suddenly reads 0 must not buy for twenty minutes.
_FAR_OFF = 25.0
_FAR_OFF_FOR = timedelta(minutes=2)
# Right again from this difference, so that it does not switch to and fro.
_RIGHT = 5.0
# At or below this both levels ask for a charge. A script that corrects the level may
# wait until no cell is low any more: without buying that would never happen.
_BOTH_LOW = 25.0
# An older second reading proves nothing.
_FRESH = timedelta(minutes=10)
# Without a second reading the last verdict counts no longer than this.
_KEEP = timedelta(hours=1)


class BatteryLevelCheck:
    """Remember for how long the two levels differ."""

    def __init__(self) -> None:
        self._apart_since: datetime | None = None
        self._far_since: datetime | None = None
        self._compared_at: datetime | None = None
        self.wrong = False

    def update(
        self,
        level: float | None,
        second: float | None,
        second_at: datetime | None,
        now: datetime,
    ) -> dict[str, Any] | None:
        """Return both levels while the main one is clearly wrong, else None."""
        if (
            level is None
            or second is None
            or not 0 <= second <= 100
            or (second_at is not None and now - second_at > _FRESH)
        ):
            self._apart_since = self._far_since = None
            if self._compared_at is None or now - self._compared_at > _KEEP:
                self.wrong = False
            return {"level": level, "second": None} if self.wrong else None
        self._compared_at = now
        # Both say nearly empty: buying is right, whichever of the two is wrong.
        apart = 0.0 if max(level, second) <= _BOTH_LOW else abs(level - second)
        self._apart_since = (self._apart_since or now) if apart > _WRONG else None
        self._far_since = (self._far_since or now) if apart > _FAR_OFF else None
        before = self.wrong
        if apart <= _RIGHT:
            self.wrong = False
        elif (self._apart_since and now - self._apart_since >= _WRONG_FOR) or (
            self._far_since and now - self._far_since >= _FAR_OFF_FOR
        ):
            self.wrong = True
        if self.wrong != before:
            _LOGGER.warning(
                "Main battery level %.0f%%, second reading %.0f%%: %s",
                level,
                second,
                (
                    "clearly wrong, no buying for the battery"
                    if self.wrong
                    else "right again"
                ),
            )
        return {"level": level, "second": second} if self.wrong else None
