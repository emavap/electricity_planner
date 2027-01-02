"""A second grid connection that is only a meter: watched beside the planner.

It runs by itself: its own listeners, clock, sensors and file. The planner of the first
connection does not know that it exists, so nothing here can change, stop or delay it.
It orders nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .connections import DAY_NIGHT, DYNAMIC, connection_from_settings, meters_of
from .const import DOMAIN
from .convert import finite_number
from .inputs import Reading, read
from .meter_account import DayAccount, counted
from .meter_file import ODD_KW, ODD_PRICE, RESTART, Found, MeterFile
from .meter_sensors import meter_sensors, unique_ids
from .shared_targets import SharedTargets

_LOGGER = logging.getLogger(__name__)

_TICK = timedelta(seconds=30)
# State changes come faster than this is worth showing.
_SHOW = timedelta(seconds=10)
# A power value counts this long after its last report.
POWER_MAX_AGE = timedelta(minutes=10)
# A longer step means that Home Assistant stood still, or that its clock was set.
_LONGEST_STEP = timedelta(seconds=150)
# After midnight the counter has this long to tell the last use of the day before.
_LATE = timedelta(minutes=15)
# A price that was away and comes back the same counts for the time between.
_AWAY_HOURLY, _AWAY = timedelta(hours=1), timedelta(hours=24)
_FINE_KWH = 0.01
_SAVE_S = 60
_FILE_S = 20
_STOP_S = 2
# More than this, and than five times the limit, is no power of a house.
_ODD_W = ODD_KW * 1000


def _step_of(state: Any, factor: float) -> float:
    """Return the smallest step that the number of a state shows."""
    _whole, _dot, decimals = str(state).partition(".")
    return factor * 10 ** -len(decimals)


class MeterWatch:
    """One meter: reads it, counts the day, and shows it."""

    def __init__(
        self, hass: HomeAssistant, entry: Any, planner: Any, item: Mapping[str, Any]
    ) -> None:
        self.hass, self.entry, self._planner = hass, entry, planner
        self.item = item
        self.key = str(item["key"])
        self.sensors: list[Any] = []
        self.account: DayAccount | None = None
        # What the sensors show.
        self.price: float | None = None
        self.power: float | None = None
        self.contract: str | None = None
        self.contract_ends: str | None = None
        self.problems: list[str] = []
        self.store = MeterFile(hass, file_key(entry, self.key))
        # Why the day is not complete. Until midnight.
        self.incomplete: str | None = None
        self._saving = self._broken = self._on = False
        self._listeners: list[Callable[[], None]] = []
        self._at: datetime | None = None
        self._started: datetime | None = None
        self._shown: datetime | None = None
        self._power_until: datetime | None = None
        # The last price that was known, and since when it is away.
        self._known: float | None = None
        self._lost: datetime | None = None
        # The counter: its last number, when that was, and the finest step it showed.
        self._total: float | None = None
        self._total_at: datetime | None = None
        self._seen: datetime | None = None
        self._step = 1000.0
        # The time since then, as [day, price, seconds]. "gone": never known.
        self._parts: list[list[Any]] = []

    # -- life ---------------------------------------------------------------
    @property
    def by_counter(self) -> bool:
        """Return whether an energy meter counts; else the power is added up."""
        return bool(self.item.get("energy_entities"))

    async def async_start(self, add_entities: Callable | None) -> None:
        """Take up the day where it was left, and begin. Never raises."""
        try:
            self._take_up(await self.store.async_read(self.by_counter, _FILE_S))
            # From now on the file is not closed, whatever happens to this program.
            try:
                await asyncio.wait_for(self.async_save(closed=False), _STOP_S)
            except Exception as err:
                _LOGGER.warning("The day of %s is not saved: %r", self.key, err)
            self._on = True
            self.update()
            self._listen()
            self.sensors = meter_sensors(self)
            if add_entities is not None:
                add_entities(self.sensors, False)
        except Exception:
            _LOGGER.exception("The connection %s could not start", self.key)

    def _take_up(self, found: Found) -> None:
        now = self._started = dt_util.utcnow()
        self.incomplete = found.wrong
        if found.account is None:
            self.account = DayAccount(dt_util.as_local(now).date(), now)
            self._at = now
            return
        self.account, data = found.account, found.data
        self._at = self._lost = found.at
        self._known = data["price"]
        if data["counter"] == self.item.get("energy_entities"):
            self._total, self._total_at = data["total"], data["total_at"]

    def _listen(self) -> None:
        self._quiet()
        names = {self.item.get("grid_power_entity")}
        names.update(self.item.get("energy_entities") or ())
        names.update(c.get("price_entity") for c in self.item.get("contracts") or ())
        self._listeners = [
            async_track_time_interval(self.hass, self._on_time, _TICK),
            async_track_state_change_event(
                self.hass, sorted(name for name in names if name), self._on_change
            ),
            # So that the last write, which closes the file, always comes.
            self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._on_time),
        ]

    def _quiet(self) -> None:
        for stop in self._listeners:
            stop()
        self._listeners = []

    def change(self, item: Mapping[str, Any]) -> None:
        """Go on with other settings; what was counted today stays."""
        self.update()
        if item.get("energy_entities") != self.item.get("energy_entities"):
            self._total = self._total_at = self._seen = None
            self._parts, self._step = [], 1000.0
        self.item = item
        for sensor in self.sensors:
            sensor.take_name()
        if self._on:
            self._listen()
        self.update()

    def stop(self) -> None:
        """Count up to now, show it a last time, and be quiet."""
        if self._on:
            self.update()
        self._on = False
        self._quiet()

    # -- file ---------------------------------------------------------------
    def _stored(self) -> dict[str, Any]:
        if self._on:
            self.update(show=False)
        self._saving = False
        return self.as_dict(closed=self.hass.is_stopping)

    def as_dict(self, closed: bool = False) -> dict[str, Any]:
        """Return what has to survive a restart."""
        return {
            "account": self.account.as_dict() if self.account else None,
            "at": self._at.isoformat() if self._at else None,
            "price": self._known if self.price is None else self.price,
            "total": self._total,
            "total_at": self._total_at.isoformat() if self._total_at else None,
            "counter": self.item.get("energy_entities"),
            # Only the last write of a start says True: nothing came after it.
            "closed": closed,
            "incomplete": self.incomplete,
        }

    async def async_save(self, closed: bool = True) -> None:
        """Write the file now."""
        if self.account is not None:
            await self.store.async_save(self.as_dict(closed))

    # -- every change and every half minute ---------------------------------
    @callback
    def _on_time(self, _now: Any) -> None:
        self.update()

    @callback
    def _on_change(self, _event: Any) -> None:
        last = self._shown
        self.update(show=last is None or dt_util.utcnow() - last >= _SHOW)

    def update(self, show: bool = True) -> None:
        """Count the time until now with the old values, then read the new ones."""
        if self.account is None:
            return
        try:
            now = dt_util.utcnow()
            self._advance(now)
            self._look(now)
            self._broken = False
        except Exception as err:
            if not self._broken:
                _LOGGER.warning("The connection %s: %r", self.key, err, exc_info=True)
            self._broken = True
            self.price = self.power = None
            self.problems = [f"internal error: {err!r}"]
        if show:
            self._show()
        if self._on and not self._saving:
            self._saving = True
            self.store.async_delay_save(self._stored, _SAVE_S)

    def _show(self) -> None:
        self._shown = dt_util.utcnow()
        for sensor in self.sensors:
            try:
                sensor.show()
            except Exception:
                _LOGGER.debug("%s is not shown", sensor.entity_id, exc_info=True)

    # -- counting -----------------------------------------------------------
    def _advance(self, now: datetime) -> None:
        start, self._at = self._at, now
        if start is None or now <= start:
            if start is not None and self._total_at is not None:
                self._total_at = min(self._total_at, now)
            return
        sure = now - start <= _LONGEST_STEP
        midnight = self._midnight(now)
        if start < midnight < now:
            self._count(start, midnight, sure)
            self._count(midnight, now, sure)
        else:
            self._count(start, now, sure)

    def _count(self, start: datetime, end: datetime, sure: bool) -> None:
        """Count a time within one day."""
        day = dt_util.as_local(start).date()
        seconds = (end - start).total_seconds()
        fresh = False
        if not self.by_counter and day > self.account.day:
            fresh = not sure
            self._new_day(day, start if sure else end)
        seen = 0.0
        if sure and self.power is not None and self._power_until is not None:
            seen = max(0.0, (min(end, self._power_until) - start).total_seconds())
            kwh = self.power / 1000 * seen / 3600
            self.account.power_kwh += max(0.0, kwh)
            self.account.returned_kwh += max(0.0, -kwh)
            if kwh > 0 and not self.by_counter:
                self.account.use(kwh, self.price)
        if self.by_counter:
            # A gap of the program itself has an unknown price at first, as in a restart.
            last = self._parts[-1] if self._parts else None
            if last and last[:2] == [day, self.price]:
                last[2] += seconds
            else:
                self._parts.append([day, self.price, seconds])
        elif not fresh:
            self.account.missing_h += (seconds - seen) / 3600

    def _new_day(self, day: date, since: datetime) -> None:
        """Show the day before a last time, then begin at zero."""
        self._show()
        self.account, self.incomplete = DayAccount(day, since), None
        if since - self._midnight(since) > RESTART:
            self.incomplete = (
                f"today counts from {dt_util.as_local(since):%H:%M}: nothing was "
                "measured before"
            )

    def _take_price(self, price: float | None, now: datetime, away: timedelta) -> None:
        if price is None:
            if self.price is not None:
                self._known, self._lost = self.price, now
        elif self.price is None:
            same = (
                price == self._known
                and self._lost is not None
                and now - self._lost <= away
            )
            self.account.price_is_back(price, same)
            for part in self._parts:
                if part[1] is None:
                    part[1] = price if same else "gone"
        self.price = price

    def _take_total(self, reading: Reading, step: float, now: datetime) -> None:
        """Take a new number of the counter."""
        self._step = min(self._step, step)
        if reading.measured_at is not None and reading.measured_at == self._seen:
            return
        self._seen = reading.measured_at
        before, since = self._total, self._total_at
        more = 0.0
        if before is not None and since is not None:
            hours = (now - since).total_seconds() / 3600
            resets = self._resets()
            limit = finite_number(self.item.get("max_grid_power")) or 50000.0
            found = counted(before, reading.value, hours, limit / 1000, resets)
            if found is None:
                # Another meter: its number is no use. What was used meanwhile is lost.
                self.account.missing_h += min(hours, 24.0)
            elif not found:
                # A counter in whole kWh may have been counting all this time.
                if self._step > _FINE_KWH:
                    return
                reading = Reading(reading.source, max(before, reading.value))
            else:
                more = found
        self._divide(more, now)
        self._total, self._total_at, self._parts = reading.value, now, []

    def _resets(self) -> bool:
        names = self.item["energy_entities"]
        state = self.hass.states.get(names[0])
        return len(names) == 1 and (
            state is not None
            and state.attributes.get("state_class") == "total_increasing"
        )

    def _divide(self, kwh: float, now: datetime) -> None:
        """Count energy over the time in which it was used, per day and price."""
        today = dt_util.as_local(now).date()
        whole = sum(seconds for _day, _price, seconds in self._parts)
        parts = self._parts if whole > 0 else [[today, self.price, 1.0]]
        whole = whole or 1.0
        for earlier in (True, False):
            if not earlier and today > self.account.day:
                self._new_day(today, self._midnight(now))
            for day, price, seconds in parts:
                if kwh > 0 and (day < today) is earlier:
                    known = None if price == "gone" else price
                    self.account.use(kwh * seconds / whole, known)

    @staticmethod
    def _midnight(now: datetime) -> datetime:
        # The local day: near midnight the date of UTC is another one.
        return dt_util.as_utc(dt_util.start_of_local_day(dt_util.as_local(now)))

    # -- reading ------------------------------------------------------------
    def _raw(self) -> float | None:
        """Return the exchange price of now, as the planner has it."""
        if not self._planner.last_update_success:
            return None
        data = self._planner.data or {}
        return finite_number(
            (data.get("price_analysis") or {}).get("raw_current_price")
        )

    def _look(self, now: datetime) -> None:
        """Read the price, the meter and the counter."""

        def reader(name: str | None, kind: str | None, age: timedelta | None):
            return read(self.hass, name, kind, age, now)

        connection, problems = connection_from_settings(self.item, reader, now)
        contract = connection.contracts.at(now)
        raw = self._raw()
        price = None if contract is None else contract.buy_price(raw, 0.0, now)
        gap = connection.contracts.first_gap(dt_util.as_local(now).date(), 30)
        if gap is not None:
            problems.append(f"no contract on {gap:%d %b %Y}")
        elif price is None and not problems:
            problems.append("the exchange price is not known")
        if price is not None and abs(price) > ODD_PRICE:
            problems.append(f"a price of {price:.2f} EUR/kWh cannot be right")
            price = None
        kinds = {
            c.get("type")
            for c in self.item.get("contracts") or ()
            if contract is None or c.get("name") in (contract.name, "", None)
        }
        hourly = bool(kinds & {DYNAMIC, DAY_NIGHT})
        self._take_price(price, now, _AWAY_HOURLY if hourly else _AWAY)
        self.contract = None if contract is None else contract.name
        ends = None if contract is None else contract.last_day
        self.contract_ends = None if ends is None else ends.isoformat()

        meter = reader(connection.grid_power_entity, "power", POWER_MAX_AGE)
        self.power = None if meter.value is None else connection.import_w(meter.value)
        limit = finite_number(self.item.get("max_grid_power")) or 0.0
        if self.power is not None and not abs(self.power) <= max(_ODD_W, 5 * limit):
            problems.append(f"{meter.source} shows a power that cannot be right")
            self.power = None
        if meter.problem:
            problems.append(f"{meter.source} {meter.problem}")
        if meter.measured_at is not None:
            self._power_until = meter.measured_at + POWER_MAX_AGE
        if self.by_counter:
            problems.extend(self._look_at_counter(now))
        problems.extend(self._doubts())
        if self.incomplete:
            problems.append(self.incomplete)
        self.problems = problems

    def _look_at_counter(self, now: datetime) -> list[str]:
        names = self.item["energy_entities"]
        found = [read(self.hass, name, "energy", None, now) for name in names]
        wrong = [f"{r.source} {r.problem}" for r in found if r.problem]
        if not wrong:
            times = [r.measured_at for r in found if r.measured_at is not None]
            total = Reading(
                names[0], sum(r.value for r in found), max(times, default=None)
            )
            steps = []
            for name in names:
                state = self.hass.states.get(name)
                unit = state.attributes.get("unit_of_measurement")
                factor = {"Wh": 0.001, "MWh": 1000.0}.get(unit, 1.0)
                steps.append(_step_of(state.state, factor))
            self._take_total(total, max(steps), now)
        today = dt_util.as_local(now).date()
        midnight = self._midnight(now)
        if today > self.account.day and now >= max(midnight, self._started) + _LATE:
            self._new_day(today, midnight)
        return wrong

    def _doubts(self) -> list[str]:
        """Name what is measured but cannot be right, when there is enough of it."""
        day = self.account
        if day.returned_kwh > 1 and day.returned_kwh > 2 * day.power_kwh:
            return ["the meter mostly shows export: check the sign of the power sensor"]
        if self.by_counter and day.power_kwh > 2 and day.use_kwh < day.power_kwh / 2:
            return [
                "the energy meter counts much less than the power sensor: "
                "are all its counters chosen (day and night)?"
            ]
        return []


def file_key(entry: Any, key: str) -> str:
    """Return the name of the file of a meter."""
    return f"{DOMAIN}.{entry.entry_id}.meter_{key}"


class MeterConnections:
    """All connections of one planner that are only a meter."""

    def __init__(self, hass: HomeAssistant, entry: Any, planner: Any) -> None:
        self._hass, self._entry, self._planner = hass, entry, planner
        self.add_entities: Callable | None = None
        # The targets for two houses go the same way: beside the planner.
        self.shared = SharedTargets(hass, entry, planner)
        self.watches: dict[str, MeterWatch] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._running = False
        # One file at a time: a meter that returns must not meet its own removal.
        self._files = asyncio.Lock()

    def unique_ids(self) -> set[str]:
        """Return the ids of all sensors that should exist."""
        return {
            unique_id
            for item in meters_of(self._entry)
            for unique_id in unique_ids(self._entry, str(item["key"]))
        }

    def start(self) -> None:
        """Begin beside the planner; returns at once and never raises."""
        self._running = True
        self.apply()
        self._share(self.shared.start, self.add_entities)

    def apply(self) -> None:
        """Follow the settings: add, change and remove meters. Never raises."""
        if not self._running:
            return
        self._share(self.shared.apply)
        try:
            wanted = {str(i["key"]): deepcopy(dict(i)) for i in meters_of(self._entry)}
        except Exception:
            _LOGGER.exception("The second connections cannot be read")
            return
        for key in {*self.watches, *wanted}:
            try:
                if key not in wanted:
                    self._remove(key)
                elif key not in self.watches:
                    self._begin(key, wanted[key])
                elif self.watches[key].item != wanted[key]:
                    self.watches[key].change(wanted[key])
            except Exception:
                _LOGGER.exception("The connection %s could not change", key)

    def _share(self, do: Callable, *args: Any) -> None:
        try:
            do(*args)
        except Exception:
            _LOGGER.exception("The shared targets could not follow")

    def _begin(self, key: str, item: Mapping[str, Any]) -> None:
        watch = MeterWatch(self._hass, self._entry, self._planner, item)
        self.watches[key] = watch

        async def begin() -> None:
            async with self._files:
                await watch.async_start(self.add_entities)

        self._tasks[key] = self._hass.async_create_background_task(
            begin(), f"{DOMAIN} meter {key}"
        )

    def _remove(self, key: str) -> None:
        """Stop a meter, and clean up its sensors and its file."""
        watch = self.watches.pop(key)
        self._end(key)
        watch.stop()
        registry = er.async_get(self._hass)
        ids = unique_ids(self._entry, key)
        for found in er.async_entries_for_config_entry(registry, self._entry.entry_id):
            if found.unique_id in ids:
                registry.async_remove(found.entity_id)

        async def remove() -> None:
            async with self._files:
                await watch.store.async_remove()

        self._hass.async_create_background_task(remove(), f"{DOMAIN} meter {key}")

    def _end(self, key: str) -> None:
        if task := self._tasks.pop(key, None):
            task.cancel()

    async def async_stop(self) -> None:
        """Count and show the last moment, and write it. Never raises, never waits long."""
        self._running = False
        self._share(self.shared.stop)
        watches, self.watches = list(self.watches.values()), {}
        for watch in watches:
            self._end(watch.key)
            watch.stop()
        try:
            await asyncio.wait_for(
                asyncio.gather(*(w.async_save() for w in watches)), _STOP_S
            )
        except Exception as err:
            _LOGGER.warning("The day of a second connection is not saved: %r", err)
