"""The page "Two houses": its ready-made sentences and its view of the dashboard.

It shows, it never sets a target. The sentences are attributes of one sensor; the view
holds only cards of Home Assistant itself. Without a second house there is neither.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import yaml
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from . import shared_hand
from . import shared_settings as form
from .connections import meters_of, targets_of
from .const import DOMAIN
from .convert import finite_number
from .shared_types import BatterySettings

_LOGGER = logging.getLogger(__name__)

TEMPLATE = "dashboard_template_two_houses.yaml"
# In the mark of the dashboard, only with this page.
STAMP = 1
TRIAL_WORDS = "TRIAL, controls nothing"
STARTING = "starting"
# A longer step: the program stood still, or the clock was set.
_LONGEST_S = 60.0
_MODE_WORDS = {
    "charge": "buys for the battery",
    "serve": "uses the battery",
    "hold": "the battery rests, or stores own sun",
    "sell": "sells from the battery",
    "safe": "waits, asks nothing of the battery",
}
_NOTHING = ("unknown", "unavailable", "", None)


def has_inverter(block: Any) -> bool:
    """Return whether the second house has an inverter on the shared battery."""
    house = block.get("second") if isinstance(block, Mapping) else None
    if not isinstance(house, Mapping):
        return False
    return bool(house.get("inverter_entity")) or any(
        phase.get("inverter_entity") for phase in form.phases_of(house)
    )


def kind_of(entry: Any) -> str | None:
    """Return which page: "shared", "meter", or none without a second house."""
    block = targets_of(entry)
    if has_inverter(block) or form.mode_of(block) == form.TRIAL:
        return "shared"
    return "meter" if meters_of(entry) else None


def name_of(entry: Any, role: str) -> str:
    """Return the name of a house for people, only from the settings.

    The name in the shared targets counts first. Without it: that of the meter, and for
    the first house the optional name on the page of the meter.
    """
    block = targets_of(entry)
    if role == "first":
        names = [meter.get("first_name") for meter in meters_of(entry)]
    else:
        key = meter_of_house(entry, role)
        meters = meters_of(entry)
        if kind_of(entry) == "meter":
            return str(meters[0].get("name") or meters[0]["key"])
        names = [m.get("name") for m in meters if str(m["key"]) == key]
    house = block.get(role)
    own = house.get("name") if isinstance(house, Mapping) else None
    for name in (own, *names):
        if name := str(name or "").strip():
            return name
    return form.name_of({}, role)


def signature(entry: Any) -> tuple[Any, ...] | None:
    """Return everything of the settings that the view itself shows."""
    kind = kind_of(entry)
    if kind is None:
        return None
    block = targets_of(entry)
    names = tuple(name_of(entry, role) for role in shared_hand.ROLES)
    if kind == "shared":
        return (kind, form.mode_of(block), *names)
    meter = meters_of(entry)[0]
    return (kind, str(meter["key"]), names[1], names[0])


# -- the entities that the page reads ----------------------------------------------
def _entity(hass: HomeAssistant, entry: Any, platform: str, unique: str, end: str):
    found = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.entry_id}_{unique}"
    )
    return found or f"{platform}.{slugify(entry.title or DOMAIN)}_{end}"


def meter_entity(hass: HomeAssistant, entry: Any, key: str, value: str) -> str:
    end = f"{slugify(key)}_{value}"
    return _entity(hass, entry, "sensor", f"connection_{key}_{value}", end)


def _number(hass: HomeAssistant, entity_id: str):
    state = hass.states.get(entity_id)
    if state is None or state.state in _NOTHING:
        return None
    return finite_number(state.state)


# -- sentences ----------------------------------------------------------------------
def meter_of_house(entry: Any, role: str) -> str | None:
    """Return the key of the meter connection of a house that counts its cost."""
    house = targets_of(entry).get(role) or {}
    for item in meters_of(entry):
        if role == "second" and (
            str(item["key"]) == house.get("connection")
            or item.get("grid_power_entity") == house.get("meter_entity")
        ):
            return str(item["key"])
    return None


@dataclass
class GridCost:
    """What the grid costs one house today, by its meter. Only for the page.

    Nothing of it is stored: after a start it begins again, and the page says since when.
    """

    since: datetime | None = None
    eur: float = 0.0
    counted: bool = False  # some time had both a power and a price
    unpriced_kwh: float = 0.0
    gap_h: float = 0.0
    _at: datetime | None = None
    _last: tuple[float | None, float | None, float | None] = (None, None, None)

    def follow(
        self,
        now: datetime,
        watt: float | None,
        buy: float | None,
        sell: float | None,
    ) -> None:
        """Count until now with the values of before, then take the new ones."""
        start, self._at = self._at, now
        if self.since is None:
            self.since = now
        elif start is not None and now > start:
            sure = (now - start).total_seconds() <= _LONGEST_S
            midnight = dt_util.as_utc(
                dt_util.start_of_local_day(dt_util.as_local(now).date())
            )
            if self.since < midnight:
                # Another day: what is from before midnight belongs to the old one.
                self.since, start = midnight, max(start, midnight)
                self.eur = self.unpriced_kwh = self.gap_h = 0.0
                self.counted = False
            self._count((now - start).total_seconds() / 3600, sure)
        self._last = (watt, buy, sell)

    def _count(self, hours: float, sure: bool) -> None:
        watt, buy, sell = self._last
        if watt is None or not sure:
            self.gap_h += hours
            return
        kwh, price = watt / 1000 * hours, buy if watt >= 0 else sell
        if price is None:
            self.unpriced_kwh += abs(kwh)
            return
        self.eur += kwh * price
        self.counted = True

    def words(self) -> str:
        """Return it; what is not counted is never called 0."""
        words = f"EUR {round(self.eur, 2) + 0.0:.2f}" if self.counted else "not counted"
        if round(self.unpriced_kwh, 2) > 0:
            words += f"; {self.unpriced_kwh:.2f} kWh without a price"
        if round(self.gap_h, 1) > 0:
            words += f"; {self.gap_h:.1f} h without measurement"
        if self.counted and self.since is not None:
            since = dt_util.as_local(self.since)
            if since != dt_util.start_of_local_day(since.date()):
                words += f"; counted since {since:%H:%M}"
        return f"Cost today: {words}"


def cost_words(
    hass: HomeAssistant, entry: Any, role: str, own: GridCost | None = None
) -> str:
    """Return the cost of today: that of a meter connection, else our own count."""
    key = meter_of_house(entry, role)
    if key is None:
        return "Cost today: not counted" if own is None else own.words()
    entity_id = meter_entity(hass, entry, key, "cost_today")
    cost = _number(hass, entity_id)
    state = hass.states.get(entity_id)
    attributes = {} if state is None else state.attributes
    # Also without a cost: then no price was known for any of it.
    missing = finite_number(attributes.get("use_without_price_kwh"))
    words = "not counted" if cost is None else f"EUR {cost:.2f}"
    if missing:
        words += f"; {missing:g} kWh without a price"
    return f"Cost today: {words}"


def _target_words(values: Mapping[str, Any], role: str) -> str:
    grid = values[f"{role}_grid_target_w"]
    way = "to the grid" if grid < 0 else "from the grid"
    return (
        f"Target: {way} {abs(grid)} W; charge at most "
        f"{values[f'{role}_max_charge_w']} W, give at most "
        f"{values[f'{role}_max_discharge_w']} W"
    )


def house_words(
    name: str,
    mode: str,
    role: str,
    values: Mapping[str, Any] | None,
    waiting: str | None,
    by_hand: list[str],
    cost: str,
) -> str:
    """Return one house. ``values`` is the last set, or None after its end."""
    lines = [f"**{name}**"]
    if mode != form.OFF:
        if waiting:
            lines.append(waiting)
        elif values is None:
            lines.append("no valid target")
        else:
            word = values[f"{role}_mode"]
            lines.append(f"Mode: {_MODE_WORDS.get(word, word)}")
            lines.append(_target_words(values, role))
            lines.append(f"Reason: {values[f'{role}_reason']}")
        lines += by_hand
    lines.append(cost)
    if mode == form.TRIAL:
        lines.insert(0, TRIAL_WORDS)
    return "\n\n".join(lines)


def round_trip_words(bank: BatterySettings, measured: float | None) -> str:
    """Return the measured round trip beside the setting. Nothing decides with it."""
    losses = bank.charge_efficiency * bank.battery_efficiency
    words = f"Round trip: setting {losses * bank.discharge_efficiency:.0%}, "
    if measured is None:
        return words + "measured: not enough measured yet"
    if not 0 < measured <= 1:
        return words + "measured: not believable, check the sensors and the capacity"
    return words + f"measured about {measured:.0%} (information only)"


def _money(amount: float) -> str:
    return f"EUR {amount:.2f}"


def balance_words(hass: HomeAssistant, entry: Any, names: Mapping[str, str]) -> str:
    """Return who owes whom now, and what belongs to it."""

    def entity(key: str) -> str:
        return _entity(hass, entry, "sensor", f"shared_{key}", f"shared_{key}")

    main = entity("balance")
    balance = _number(hass, main)
    if balance is None:
        return "Balance between the houses: not available."
    first, second = names["first"], names["second"]
    if round(balance, 2) > 0:
        now = f"Now: {second} owes {first} {_money(balance)}."
    elif round(balance, 2) < 0:
        now = f"Now: {first} owes {second} {_money(-balance)}."
    else:
        now = "Now: nobody owes anything, EUR 0.00."
    lines = [
        "**Balance between the houses**",
        now,
        f"Above zero: {second} owes {first}; below zero: the reverse.",
    ]
    attributes = hass.states.get(main).attributes
    for role, name in names.items():
        parts = []
        for words, key in (
            ("money still in the battery", "in_battery"),
            ("in corrections", "corrections"),
        ):
            value = finite_number(attributes.get(f"{role}_{key}"))
            if value is not None:
                parts.append(f"{words} {_money(value)}")
        for words, key in (
            ("paid in", "paid_in"),
            ("taken out", "taken_out"),
            ("wear", "wear"),
        ):
            value = _number(hass, entity(f"{role}_{key}"))
            if value is not None:
                parts.append(f"{words} {_money(value)}")
        gap = _number(hass, entity(f"{role}_gap"))
        if gap is not None:
            parts.append(f"{gap:.1f} h without measurement")
        lines.append(f"{name}: {', '.join(parts)}.")
    unknown = finite_number(attributes.get("unknown_cost_kwh"))
    if unknown is not None:
        lines.append(f"Energy of unknown cost in the battery: {unknown:.2f} kWh.")
    since = dt_util.parse_datetime(str(attributes.get("counting_since")))
    if since is not None:
        lines.append(f"Counted since {dt_util.as_local(since):%d %b %Y %H:%M}.")
    lines.append(
        "An estimate, not an invoice. After a start the money in the battery is no "
        "longer settled. Hours in which the planner did not run are not counted."
    )
    return "\n\n".join(lines)


class TwoHousesSensor(SensorEntity):
    """The words of the page; the state is the position of the targets."""

    _attr_should_poll = False
    _attr_icon = "mdi:home-group"
    _unrecorded_attributes = frozenset(
        {"first", "second", "battery", "balance", "notice"}
    )

    def __init__(self, entry: Any) -> None:
        """Set the ids."""
        self._there = self._gone = False
        self._attr_unique_id = self.unique_id_of(entry)
        self.entity_id = f"sensor.{slugify(entry.title or DOMAIN)}_two_houses"
        self._attr_name = f"{entry.title} two houses"

    @staticmethod
    def unique_id_of(entry: Any) -> str:
        """Return the unique id."""
        return f"{entry.entry_id}_two_houses"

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

    def show(self, state: str, words: Mapping[str, str]) -> None:
        """Show it, when something changed."""
        words = dict(words)
        if state == self._attr_native_value and words == getattr(
            self, "_attr_extra_state_attributes", None
        ):
            return
        self._attr_native_value = state
        self._attr_extra_state_attributes = words
        if self._there:
            self.async_write_ha_state()

    def withdraw(self, for_good: bool) -> None:
        """Go, or only be quiet."""
        self._gone = for_good
        if for_good and self._there:
            self._remove()


# -- the view ------------------------------------------------------------------------
def _meter_card(hass: HomeAssistant, entry: Any, card: str) -> str:
    key = str(meters_of(entry)[0]["key"])
    for value in ("use_today", "price", "status", "cost_today"):
        entity_id = meter_entity(hass, entry, key, value)
        card = card.replace(f"METER_{value.upper()}", entity_id)
    return card


def _same_names(entry: Any, content: str) -> str:
    """Let the page call the houses as the other pages do.

    The sensor knows only the names in the shared targets: the optional name for the
    dashboard is in no entity.
    """
    block = targets_of(entry)
    rows = [
        # A private mark per house, which no new name can hold.
        (role, form.name_of(block, role), name_of(entry, role), mark)
        for role, mark in zip(shared_hand.ROLES, "\ue000\ue001")
    ]
    if all(told == name for _role, told, name, _mark in rows):
        return content
    if rows[0][1] == rows[1][1]:
        # Told the same: only the card of one house says which one is meant.
        rows = [row for row in rows if f"'{row[0]}')" in content]
    # One exchange: first both told names into marks, the longer one first because the
    # other can be a part of it; only then the marks into the new names.
    steps = [
        (told, mark)
        for _role, told, _name, mark in sorted(rows, key=lambda row: -len(row[1]))
    ]
    steps += [
        (mark, re.sub("[<>*{}\ue000\ue001]", "", name))
        for _role, _told, name, mark in rows
    ]
    change = "".join(
        f" | replace({json.dumps(old)}, {json.dumps(new)})" for old, new in steps
    )
    end = " or 'Not available.'"
    return content.replace(end, f" | default('', true){change}{end}")


def view(hass: HomeAssistant, entry: Any, text: str) -> dict[str, Any] | None:
    """Return the page of this entry, or None without a second house."""
    found = signature(entry)
    if found is None:
        return None
    sensor = _entity(hass, entry, "sensor", "two_houses", "two_houses")
    text = text.replace("PAGE_SENSOR", sensor)
    text = text.replace(
        "BALANCE_SENSOR",
        _entity(hass, entry, "sensor", "shared_balance", "shared_balance"),
    )
    if found[0] == "meter":
        text = _meter_card(hass, entry, text)
    parts = yaml.safe_load(text)
    title = "Two houses"
    if found[0] == "meter":
        cards = [parts["meter"]]
        cards[0]["title"] = found[2]
    else:
        mode, first, second = found[1:]
        for card in (*parts["houses"], parts["battery"], parts["balance"]):
            card["content"] = _same_names(entry, card["content"])
        cards = [*parts["houses"]]
        if mode == form.OFF:
            cards.append(parts["notice"])
        else:
            cards += [parts["battery"], parts["balance"]]
            if mode == form.ON:
                for card in parts["periods"]:
                    inner = card["card"]
                    inner["name"] += f" (above zero: {second} owes {first})"
                    cards.append(card)
                cards.append(_controls_card(hass, entry, parts["controls"]))
            cards.append(parts["notice"])
        if mode == form.TRIAL:
            title = f"{TRIAL_WORDS}: {title}"
    return {"title": title, "path": "two-houses", "icon": "mdi:home-group"} | {
        "cards": cards
    }


def _controls_card(
    hass: HomeAssistant, entry: Any, card: dict[str, Any]
) -> dict[str, Any]:
    card["entities"] = [
        _entity(hass, entry, platform, f"shared_{key}", f"shared_{key}")
        for platform, keys in (
            ("button", shared_hand.BUTTON_KEYS),
            ("number", shared_hand.NUMBER_KEYS),
        )
        for key in keys
    ]
    return card


async def async_add_view(
    hass: HomeAssistant,
    entry: Any,
    dashboard: dict[str, Any],
    load: Callable[[HomeAssistant, str], Awaitable[str | None]],
    mark: str,
    shown: bool = False,
) -> None:
    """Put the page at the end. Whatever goes wrong: then the others stay as they are.

    ``shown``: the other pages already show the second house. Then a house with only a
    meter needs no page of its own.
    """
    try:
        kind = kind_of(entry)
        if kind is None or (shown and kind == "meter"):
            return
        page = view(hass, entry, await load(hass, TEMPLATE))
        marked = {**dashboard[mark], "two_houses": STAMP}
        dashboard.update({"views": [*dashboard["views"], page], mark: marked})
    except Exception:
        _LOGGER.exception("The page of the two houses is left out")
