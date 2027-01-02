"""The file with the day of a second meter: the one place that reads and judges it.

Only a file that is right in everything goes on as if nothing happened: of this meter,
with every field, every number possible, and closed by the program that wrote it. With
anything else the caller also gets the words that say what is wrong with the day.
"""

from __future__ import annotations

import asyncio
import json
import logging
from copy import deepcopy
from dataclasses import fields
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.util import dt as dt_util

from .meter_account import DayAccount
from .stored_file import OneWriterStore

_LOGGER = logging.getLogger(__name__)

_VERSION = 1
_UTC = timedelta(0)
# More €/kWh than this is no price of electricity, but cents or €/MWh.
ODD_PRICE = 3.0
# A power or a use above this is not of a house.
ODD_KW = 100.0
# A program that starts again is ready within this time.
RESTART = timedelta(minutes=15)
_ROUNDING = 1e-6
_NOT_USED = "the stored day {}: it is not used, and today counts from {}"


class Found(NamedTuple):
    """What a file says. Without ``account`` the day begins now."""

    account: DayAccount | None = None
    at: datetime | None = None  # until then it was counted
    data: dict[str, Any] = {}  # the other fields, each one possible
    wrong: str | None = None  # why the day is not complete


# The fields of a file, exactly as ``MeterWatch.as_dict`` and Home Assistant write them.
_RECORD = {"version", "minor_version", "key", "data"}
_DATA = set("account at price total total_at counter closed incomplete".split())
_ACCOUNT = {field.name for field in fields(DayAccount)}
_AMOUNTS = _ACCOUNT - {"day", "since"}
# No counter of a house stands higher (kWh).
_MOST = 1e9


def _number(value: Any) -> bool:
    """Return whether this is a number; no bool, no text, not endless."""
    return type(value) in (int, float) and -_MOST <= value <= _MOST


def _moment(value: Any) -> datetime | None:
    """Return a moment in the only form that is written: UTC, as ``isoformat``."""
    try:
        found = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return found if found.utcoffset() == _UTC and found.isoformat() == value else None


def _sensors(value: Any) -> bool:
    """Return whether this is a list of different entities."""
    return (
        isinstance(value, list)
        and all(isinstance(one, str) and valid_entity_id(one) for one in value)
        and len(set(value)) == len(value)
    )


def _account(stored: Any, now: datetime) -> DayAccount | None:
    """Return the account when every field is there, right, and nothing else."""
    if not isinstance(stored, dict) or set(stored) != _ACCOUNT:
        return None
    if not all(_number(stored[name]) for name in _AMOUNTS):
        return None
    since, day = _moment(stored["since"]), DayAccount.from_dict(stored, now)
    if since is None or day is None or day.day.isoformat() != stored["day"]:
        return None
    # The day is the local one; its date in UTC is at most one other.
    return day if abs((day.day - since.date()).days) <= 1 else None


def _possible(day: DayAccount, at: datetime) -> bool:
    """Return whether these amounts can belong to one day of a house."""
    hours = (at - day.since).total_seconds() / 3600
    most = ODD_KW * max(0.0, hours) + 2
    return (
        hours >= 0
        and max(day.use_kwh, day.returned_kwh, day.power_kwh) <= most
        and abs(day.use_kwh - day.priced_kwh - day.unpriced_kwh) <= _ROUNDING
        and day.waiting_kwh <= day.unpriced_kwh + _ROUNDING
        and abs(day.cost_eur) <= ODD_PRICE * day.priced_kwh + _ROUNDING
        # A counter that was replaced can lose up to a day from before this one began.
        and day.missing_h <= hours + 24 + _ROUNDING
    )


def _right(data: dict[str, Any], day: DayAccount | None, now: datetime) -> bool:
    """Return whether all fields of the data are as they can be written."""
    at, price, total = _moment(data["at"]), data["price"], data["total"]
    total_at, counter = _moment(data["total_at"]), data["counter"]
    return (
        day is not None
        and at is not None
        and at <= now
        and _possible(day, at)
        and (price is None or _number(price) and abs(price) <= ODD_PRICE)
        and (counter is None or _sensors(counter))
        # The number of a counter, its moment and its sensors belong together.
        and (
            data["total_at"] is None
            if total is None
            else _number(total)
            and total_at is not None
            and total_at <= at
            and bool(counter)
        )
        and type(data["closed"]) is bool
        and (
            data["incomplete"] is None
            or isinstance(data["incomplete"], str)
            and bool(data["incomplete"].strip())
        )
    )


def judge(record: Any, key: str, catches_up: bool, now: datetime) -> Found:
    """Judge a whole file. ``catches_up``: a counter tells later what was missed."""

    def unused(why: str) -> Found:
        since = f"{dt_util.as_local(now):%H:%M}"
        return Found(wrong=_NOT_USED.format(why, since))

    if not isinstance(record, dict):
        return unused("is damaged")
    # Home Assistant: a file without this field is of version 1.
    record = {"minor_version": 1, **record}
    if set(record) != _RECORD:
        return unused("is damaged")
    if record["key"] != key:
        return unused("belongs to another planner")
    for name in ("version", "minor_version"):
        if type(record[name]) is not int or record[name] != _VERSION:
            return unused("is of another version")
    data = record["data"]
    if not isinstance(data, dict) or set(data) != _DATA:
        return unused("is damaged")
    day = _account(data["account"], now)
    if not _right(data, day, now):
        return unused("is damaged")
    at, wrong = _moment(data["at"]), data["incomplete"]
    until = f"{dt_util.as_local(at):%d %b %H:%M}"
    if not data["closed"]:
        wrong = (
            f"what was counted after {until} was not saved: today may not be complete"
        )
    elif now - at > RESTART and not catches_up:
        wrong = f"nothing was measured from {until} to {dt_util.as_local(now):%H:%M}"
    given = {name: data[name] for name in ("price", "total", "counter")}
    return Found(day, at, {**given, "total_at": _moment(data["total_at"])}, wrong)


class MeterFile(OneWriterStore):
    """The file of one meter."""

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        """From now on no older object writes this file."""
        super().__init__(hass, _VERSION, key)

    def _bytes(self) -> bytes | None:
        try:
            with open(self.path, "rb") as file:
                return file.read()
        except FileNotFoundError:
            return None

    async def _async_load_data(self) -> Any:
        """Return the whole record, also a wrong one; None: there is no file."""
        if self._data is not None:
            return deepcopy(self._data)
        found = await self.hass.async_add_executor_job(self._bytes)
        if found is None:
            return None
        try:
            return json.loads(found)
        except ValueError:
            return "damaged"

    async def async_read(self, catches_up: bool, seconds: float) -> Found:
        """Read and judge the file. Never raises.

        A file that cannot be read now may be a good one: it is kept beside the new one.
        """
        try:
            record = await asyncio.wait_for(self.async_load(), seconds)
        except Exception as err:
            self.keep_aside = ".unread"
            _LOGGER.warning("%s could not be read: %r", self.key, err)
            return Found(
                wrong="the stored day could not be read: it is kept beside the new "
                f"file, and today counts from {dt_util.as_local(dt_util.utcnow()):%H:%M}"
            )
        if record is None:
            return Found()
        return judge(record, self.key, catches_up, dt_util.utcnow())
