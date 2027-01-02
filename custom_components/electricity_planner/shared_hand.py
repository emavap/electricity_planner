"""The choices by hand on the shared battery: which one runs, and until when.

The decision gets a choice as data and does the rest. Here are the presses, the time
limit, Stop and the end at a level. Nothing is stored. Of the first house the force
charge and the typed grid setpoint are only read; only Stop ends them, in the way the
present buttons do.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import DOMAIN
from .convert import finite_number
from .shared_types import Settings

ROLES = ("first", "second")
CHARGE, SELL = "charge", "sell"
LONGEST = timedelta(hours=12)
HOURS = "hours"
# A level that is older says nothing any more, as in the decision.
_LEVEL_AGE_S = 300.0
_WHAT = {CHARGE: "charge", SELL: "sale"}


@dataclass
class Choice:
    """One running choice of one house."""

    kind: str
    level: float  # % of the shared battery
    at: datetime  # when it was pressed
    until: datetime
    power_w: float | None = None
    # "force" or "typed" with its ``set_at``; None: a button of the shared battery.
    source: tuple[str, datetime] | None = None


def level_key(role: str, kind: str) -> str:
    """Return the key of the number with the level of a button."""
    return f"{role}_{kind}_level"


def _clock(moment: datetime) -> str:
    return dt_util.as_local(moment).strftime("%H:%M")


class Hand:
    """The choices of both houses."""

    def __init__(self, planner: Any) -> None:
        self._planner = planner
        self.settings: Settings | None = None
        self.names = {role: f"{role.title()} house" for role in ROLES}
        # What the numbers were set to; without one the normal value counts.
        self.chosen: dict[str, float] = {}
        self.choices: dict[str, Choice] = {}
        self.notes: dict[str, str] = {}
        self._began: datetime | None = None
        # The force and typed setpoint that were there before, or are followed.
        self._seen: dict[str, datetime | None] = {}
        self._before: set[str] = set()

    # -- the numbers ----------------------------------------------------------
    def value(self, key: str) -> float:
        """Return what a number shows: 12 hours, the highest level, or the reserve."""
        if key in self.chosen:
            return self.chosen[key]
        if key == HOURS:
            return LONGEST.total_seconds() / 3600
        bank = None if self.settings is None else self.settings.battery
        if key.endswith(f"{CHARGE}_level"):
            return 100.0 if bank is None else bank.highest_level
        return 0.0 if bank is None else bank.reserve_level

    # -- the first house ------------------------------------------------------
    def _records(self) -> dict[str, dict[str, Any] | None]:
        """Read the force charge of the battery and the typed setpoint."""
        now = dt_util.utcnow()
        typed = self._planner._manual_override_manager.slots.get("grid_setpoint")
        found = {"force": self._planner.force.record("battery"), "typed": typed}
        for key, record in found.items():
            ends = (record or {}).get("expires_at")
            if not record or not record.get("set_at") or (ends and ends <= now):
                found[key] = None
        # A number typed for the car says nothing about the battery.
        if found["typed"] and found["typed"].get("with") == "car":
            found["typed"] = None
        return found

    def begin_again(self) -> None:
        """Forget every choice. What runs in the first house now is not followed."""
        self.choices, self.notes = {}, {}
        self._began = dt_util.utcnow()
        records = self._records()
        self._seen = {k: r["set_at"] if r else None for k, r in records.items()}
        self._before = {
            key
            for key, record in records.items()
            if record and (key == "force" or (finite_number(record["value"]) or 0) < 0)
        }

    @property
    def not_followed(self) -> bool:
        """Return whether a force or typed sale from before is still running."""
        records = self._records()
        return any(
            records[key] and records[key]["set_at"] == self._seen.get(key)
            for key in self._before
        )

    def _follow_first(self) -> None:
        records = self._records()
        new = []
        for key, record in records.items():
            set_at = record["set_at"] if record else None
            if set_at != self._seen.get(key):
                # What ran before the start has ended, or was pressed again.
                self._before.discard(key)
                if set_at is not None and self._began is not None:
                    if set_at >= self._began:
                        new.append((set_at, key != "force", key, record))
            self._seen[key] = set_at
        choice = self.choices.get("first")
        if choice and choice.source:
            key, set_at = choice.source
            if self._seen.get(key) != set_at:
                what = "force charge" if key == "force" else "typed setpoint"
                self._end("first", f"ended with the {what}")
        # At the same moment the force, which charges, comes first and stays.
        for set_at, _second, key, record in sorted(new, key=lambda n: n[:2]):
            if key == "force":
                level = finite_number(record.get("target_soc"))
                until = min(
                    record.get("expires_at") or set_at + LONGEST, set_at + LONGEST
                )
                if level is not None:
                    source = (key, set_at)
                    self._press("first", CHARGE, level, set_at, until, source)
                continue
            power = finite_number(record["value"])
            if power is not None and power < 0:
                until = min(
                    record.get("expires_at") or set_at + LONGEST, set_at + LONGEST
                )
                level = self.value(level_key("first", SELL))
                source = (key, set_at)
                self._press("first", SELL, level, set_at, until, source, -power)
        choice = self.choices.get("first")
        if choice and choice.source and choice.source[0] == "force":
            # A setpoint typed with the force is the most it asks.
            typed = records["typed"]
            power = finite_number(typed["value"]) if typed else None
            fresh = typed and typed["set_at"] >= choice.source[1]
            choice.power_w = power if fresh and power and power > 0 else None

    # -- presses and ends -----------------------------------------------------
    def refusal(self, role: str, kind: str) -> str | None:
        """Return why a press can start nothing."""
        if self.settings is None:
            return (
                "Nothing started: the settings of the shared battery are not complete."
            )
        if kind == SELL and not getattr(self.settings, role).sell_from_battery:
            name = self.names[role]
            return f"No sale by hand: selling from the battery is off for {name}."
        return None

    def press(self, role: str, kind: str) -> str | None:
        """Start by a button of the shared battery; return why not."""
        self._follow_first()
        if why := self.refusal(role, kind):
            self.notes[role] = why
            return why
        now = dt_util.utcnow()
        until = now + timedelta(hours=min(12.0, self.value(HOURS)))
        level = self.value(level_key(role, kind))
        self._press(role, kind, level, now, until)
        return None

    def _press(
        self,
        role: str,
        kind: str,
        level: float,
        at: datetime,
        until: datetime,
        source: tuple[str, datetime] | None = None,
        power_w: float | None = None,
    ) -> None:
        if why := self.refusal(role, kind):
            self.notes[role] = why
            return
        bank = self.settings.battery
        if kind == CHARGE:
            level = min(level, bank.highest_level)
        else:
            level = max(level, bank.reserve_level)
        mine = self.choices.get(role)
        if mine and mine.at == at and mine.kind == CHARGE and kind == SELL:
            return
        other_role = ROLES[1 - ROLES.index(role)]
        other = self.choices.get(other_role)
        if other and other.kind != kind:
            # The later one wins; at exactly the same moment charging.
            if other.at > at or (other.at == at and other.kind == CHARGE):
                self._end(
                    role,
                    f"ended: {self.names[other_role]} chose the opposite",
                    kind,
                )
                return
            self._end(other_role, f"ended: {self.names[role]} chose the opposite")
        self.notes.pop(role, None)
        if mine and (mine.kind, mine.level, mine.power_w) == (kind, level, power_w):
            # The same again: it goes on, only longer.
            mine.at, mine.until, mine.source = at, until, source
            return
        self.choices[role] = Choice(kind, level, at, until, power_w, source)

    def _end(self, role: str, how: str, kind: str | None = None) -> None:
        choice = self.choices.get(role)
        if choice is not None and kind in (None, choice.kind):
            del self.choices[role]
            kind = choice.kind
        if kind:
            now = _clock(dt_util.utcnow())
            self.notes[role] = f"The {_WHAT[kind]} by hand {how}, {now}."

    def follow(self, level: float | None, age_s: float | None) -> None:
        """Look at the first house, at the end times and at the level."""
        self._follow_first()
        now = dt_util.utcnow()
        known = (
            level is not None
            and 0 <= level <= 100
            and (age_s is None or age_s <= _LEVEL_AGE_S)
        )
        for role, choice in list(self.choices.items()):
            if now >= choice.until:
                self._end(role, "stopped at its end time")
            elif known and (
                level >= choice.level
                if choice.kind == CHARGE
                else level <= choice.level
            ):
                self._end(role, f"ended at {choice.level:.0f} %")

    async def async_stop(self) -> None:
        """End both choices, and the force or typed setpoint one of them came from."""
        self._follow_first()
        first = self.choices.get("first")
        source = first.source if first else None
        for role in list(self.choices):
            self._end(role, "was stopped")
        if source and source[0] == "force":
            await self._planner.async_stop_force_charge("battery")
        elif source:
            await self._planner.async_clear_manual_override("grid_setpoint")
        if source:
            await self._planner.async_request_refresh()

    def words(self, role: str) -> str:
        """Return the choice of a house with its end, or how the last one ended."""
        choice = self.choices.get(role)
        if choice is None:
            return self.notes.get(role, "")
        verb = "charge to" if choice.kind == CHARGE else "sell down to"
        return f"By hand: {verb} {choice.level:.0f} %, until {_clock(choice.until)}."


# -- the buttons and numbers ------------------------------------------------------
_LABELS = {
    "charge_start": "charge the shared battery by hand",
    "charge_level": "charge by hand up to",
    "sell_start": "sell from the shared battery by hand",
    "sell_level": "sell by hand down to",
    "stop": "stop the choices by hand",
    HOURS: "choices by hand last at most",
}
BUTTON_KEYS = (
    *(f"{role}_{kind}_start" for role in ROLES for kind in (CHARGE, SELL)),
    "stop",
)
NUMBER_KEYS = (
    *(level_key(role, kind) for role in ROLES for kind in (CHARGE, SELL)),
    HOURS,
)


def unique_id_of(entry: Any, key: str) -> str:
    """Return the unique id of a button or number."""
    return f"{entry.entry_id}_shared_{key}"


class _Control(Entity):
    """A button or number that exists only while the targets are on."""

    _attr_should_poll = False
    _domain: str

    def __init__(self, entry: Any, hand: Hand, key: str) -> None:
        """Set the ids."""
        self._entry, self._hand, self._key = entry, hand, key
        self._there = self._gone = False
        self._attr_unique_id = unique_id_of(entry, key)
        title = slugify(entry.title or DOMAIN)
        self.entity_id = f"{self._domain}.{title}_shared_{key}"
        self.take_name()

    def take_name(self) -> None:
        """Take the name from the settings."""
        role, _, rest = self._key.partition("_")
        if role in ROLES:
            label = f"{self._hand.names[role]}: {_LABELS[rest]}"
        else:
            label = f"shared battery: {_LABELS[self._key]}"
        self._attr_name = f"{self._entry.title} {label}"
        if self._there:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """From now on it can show something, unless it is not wanted any more."""
        self._there = True
        if self._gone:
            # A moment later: Home Assistant still writes its first state after this.
            self.hass.loop.call_soon(self._remove)

    async def async_will_remove_from_hass(self) -> None:
        """Be quiet."""
        self._there = False

    def _remove(self) -> None:
        registry = er.async_get(self.hass)
        if registry.async_get(self.entity_id):
            registry.async_remove(self.entity_id)

    def withdraw(self, for_good: bool) -> None:
        """Go, or only be unavailable until Home Assistant removes the platform."""
        self._gone = for_good
        self._attr_available = False
        if self._there:
            self.async_write_ha_state()
            if for_good:
                self._remove()


class HandButton(_Control, ButtonEntity):
    """Start a charge or sale by hand, or stop."""

    _domain = "button"

    def __init__(
        self, entry: Any, hand: Hand, key: str, look: Callable[[], None]
    ) -> None:
        """Set the icon."""
        super().__init__(entry, hand, key)
        self._look = look
        self._attr_icon = (
            "mdi:stop-circle-outline" if key == "stop" else "mdi:hand-back-right"
        )

    async def async_press(self) -> None:
        """Do it; the next set follows."""
        if self._key == "stop":
            await self._hand.async_stop()
        else:
            role, kind, _start = self._key.split("_")
            if why := self._hand.press(role, kind):
                self._look()
                raise HomeAssistantError(why)
        self._look()


class HandNumber(_Control, NumberEntity):
    """The level of the next press, or how long a choice lasts at most."""

    _domain = "number"

    def __init__(self, entry: Any, hand: Hand, key: str) -> None:
        """Set the range."""
        super().__init__(entry, hand, key)
        hours = key == HOURS
        self._attr_native_min_value = 0.5 if hours else 0
        self._attr_native_max_value = 12 if hours else 100
        self._attr_native_step = 0.5 if hours else 1
        self._attr_native_unit_of_measurement = (
            UnitOfTime.HOURS if hours else PERCENTAGE
        )
        self._attr_mode = NumberMode.BOX if hours else NumberMode.SLIDER

    @property
    def native_value(self) -> float:
        """Return what the next press takes."""
        return self._hand.value(self._key)

    async def async_set_native_value(self, value: float) -> None:
        """Keep it until the next start; a running choice keeps its own."""
        self._hand.chosen[self._key] = value
        self.async_write_ha_state()


def controls(entry: Any, hand: Hand, look: Callable[[], None]) -> dict[str, list[Any]]:
    """Return the buttons and numbers, per platform."""
    return {
        "button": [HandButton(entry, hand, key, look) for key in BUTTON_KEYS],
        "number": [HandNumber(entry, hand, key) for key in NUMBER_KEYS],
    }
