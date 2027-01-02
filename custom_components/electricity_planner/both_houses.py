"""Two houses on the dashboard: one picture, and the name of its house at every card.

Only for the dashboard: no entity and no decision depends on it. With one house nothing
here runs. Whatever goes wrong: the pages stay as they were.
"""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import yaml
from homeassistant.core import HomeAssistant

from . import shared_page
from . import shared_settings as form
from .connections import meters_of, targets_of

_LOGGER = logging.getLogger(__name__)

TEMPLATE = "dashboard_template_both_houses.yaml"
# The longest name in a heading: on a phone the words after it must fit too.
NAME_LENGTH = 18
# A card about the whole planner, so of no house.
_OF_NO_HOUSE = ("Sensors",)
_BASE = "electricity_planner"
_VALUES = {
    "SECOND_PRICE": "price",
    "SECOND_USE": "use",
    "SECOND_COST": "cost",
    "SECOND_STATUS": "status",
}
_PRICE_NOW = "sensor.electricity_planner_current_electricity_price"


def plain(name: str) -> str:
    """Return a name that no card takes for a piece of program."""
    name = " ".join(str(name).split())
    while "[[[" in name:
        name = name.replace("[[[", "[[")
    return name


def short(name: str) -> str:
    """Return a name that fits in a heading on a phone."""
    name = plain(name)
    if len(name) <= NAME_LENGTH:
        return name
    words = name[:NAME_LENGTH].rpartition(" ")[0]
    return f"{words if len(words) > NAME_LENGTH // 2 else name[:NAME_LENGTH - 1]}…"


def _heading(text: str, icon: str = "mdi:home") -> dict[str, Any]:
    return {"type": "heading", "heading": text, "icon": icon}


# -- where the values come from ------------------------------------------------------
def _powers(house: Mapping[str, Any], key: str, turned: str) -> list[dict[str, Any]]:
    """Return the power sensors of a house, or of its phases."""
    rows = [house] if house.get(key) else form.phases_of(house)
    return [
        {"id": row[key], "turned": house.get(turned) is True}
        for row in rows
        if row.get(key)
    ]


def _second(hass: HomeAssistant, entry: Any) -> dict[str, Any]:
    """Return the sensors of the second house."""
    block = targets_of(entry)
    house = block.get("second")
    house = house if isinstance(house, Mapping) else {}
    if shared_page.kind_of(entry) == "meter":
        key, house = str(meters_of(entry)[0]["key"]), {}
    else:
        key = shared_page.meter_of_house(entry, "second")
    live = form.mode_of(block) == form.ON and shared_page.has_inverter(block)
    found: dict[str, Any] = {
        "name": plain(shared_page.name_of(entry, "second")),
        "live": live,
        "inverter": _powers(house, "inverter_entity", "charging_is_negative"),
        "grid": _powers(house, "meter_entity", "import_is_negative"),
        "sun": _powers(house, "solar_entity", ""),
        "price": house.get("price_entity"),
        "use": None,
        "cost": None,
        "status": None,
    }
    if key is not None:
        # These sensors say nothing when a reading is missing or old.
        ids = {
            value: shared_page.meter_entity(hass, entry, key, value)
            for value in ("import_w", "price", "use_today", "cost_today", "status")
        }
        # The power straight from the meter, as all other power in the picture.
        item = next(i for i in meters_of(entry) if str(i["key"]) == key)
        found["grid"] = _powers(item, "grid_power_entity", "import_is_negative")
        for row in found["grid"]:
            row["alive"] = ids["import_w"]
        found |= {"price": ids["price"], "status": ids["status"]}
        found |= {"use": ids["use_today"], "cost": ids["cost_today"]}
    return found


def _batteries(
    entry: Any, batteries: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Return the battery in the middle, and the others of the first house."""
    block = targets_of(entry)
    bank = block.get("battery")
    level = bank.get("level_entity") if isinstance(bank, Mapping) else None
    named = [item for item in batteries if level and item["soc"] == level]
    if level and not named:
        # The planner itself does not use this battery.
        named = [{"soc": level, "power": None, "sign": None, "name": "Battery"}]
    middle = (named or batteries or [None])[0]
    others = [item for item in batteries if item is not middle]
    if middle is None:
        return None, others
    shared = form.mode_of(block) == form.ON and shared_page.has_inverter(block)
    return {**middle, "shared": bool(named) and shared}, others


# -- the pages -----------------------------------------------------------------------
def _draw(
    entry: Any,
    dashboard: dict[str, Any],
    picture: dict[str, Any],
    second: dict[str, Any],
    price_now: str,
) -> None:
    """Put the picture first, over the full width, in place of that of one house."""
    page = dashboard["views"][0]
    (section,) = page["sections"]
    cards = section["cards"]
    old = [card for card in cards if "variables.sources" in _body(card)]
    prices = [card for card in cards if 'class="now"' in _body(card)]
    if len(old) != 1:
        raise ValueError("the picture of one house is not there")
    base = dashboard["button_card_templates"][_BASE]
    middle, others = _batteries(entry, base["variables"]["batteries"])
    house = targets_of(entry).get("first")
    house = house if isinstance(house, Mapping) else {}
    both = {
        "first": plain(shared_page.name_of(entry, "first")),
        "inverter": _powers(house, "inverter_entity", "charging_is_negative"),
        "second": second,
        "middle": middle,
        "others": others,
    }
    picture["variables"] = {"both": both}
    used = [
        *(row["id"] for row in both["inverter"]),
        *(row["id"] for key in ("grid", "sun", "inverter") for row in second[key]),
        *(row.get("alive") for row in second["grid"]),
        *(second[key] for key in ("price", "use", "cost")),
        *((middle or {}).get(key) for key in ("soc", "power")),
        price_now,
    ]
    picture["triggers_update"] = list(dict.fromkeys(item for item in used if item))
    first = short(both["first"])
    rest = [card for card in cards if card not in (*old, *prices)]
    page["max_columns"] = 2
    page["sections"] = [
        {"type": "grid", "column_span": 2, "cards": [picture]},
        {"type": "grid", "cards": [_heading(first), *rest]},
    ]
    if prices:
        page["sections"].append({"type": "grid", "cards": [_heading(first), *prices]})


def _body(card: Mapping[str, Any]) -> str:
    return str((card.get("custom_fields") or {}).get("body"))


def _title(card: Mapping[str, Any]) -> str | None:
    return card.get("title") or (card.get("header") or {}).get("title")


def _name_cards(cards: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    """Return the cards with the name of their house."""
    done: list[dict[str, Any]] = []
    named = False
    for card in cards:
        if card.get("type") == "heading":
            card = {**card, "heading": f"{name} · {card['heading']}"}
            named = True
        elif (title := _title(card)) and title not in _OF_NO_HOUSE:
            above = {**_heading(name), "heading_style": "subtitle"}
            if "visibility" in card:
                above["visibility"] = card["visibility"]
            done.append(above)
            named = True
        done.append(card)
    return done if named or not cards else [_heading(name), *done]


def _values(
    card: dict[str, Any], second: Mapping[str, Any], without: tuple[str, ...]
) -> dict[str, Any]:
    """Return the values of the second house in words, only those that have a sensor."""
    text = card["content"]
    for word, key in _VALUES.items():
        if second[key] and key not in without:
            text = text.replace(word, second[key])
        else:
            lines = text.splitlines()
            text = "\n".join(x for x in lines if word not in x)
    grid = [[row["id"], row["turned"], row.get("alive", "")] for row in second["grid"]]
    return {**card, "content": text.replace("SECOND_GRID", json.dumps(grid))}


def _name_pages(
    dashboard: dict[str, Any], first: str, parts: dict, second: dict, drawn: bool
) -> None:
    """Say at every card whose values it shows, and add those of the second house."""
    name = short(second["name"])
    pages = {page.get("path"): page for page in dashboard["views"]}
    for page in dashboard["views"][1 if drawn else 0 :]:
        for section in page.get("sections") or []:
            section["cards"] = _name_cards(section["cards"], first)
        for card in page.get("cards") or []:
            if card.get("type") == "vertical-stack":
                card["cards"] = [_heading(first), *card["cards"]]
    if not drawn:
        cards = dashboard["views"][0]["sections"][0]["cards"]
        cards += [_heading(name), _values(parts["values"], second, ("status",))]
    if second["price"]:
        price = parts["price"]
        price["content"] = price["content"].replace("SECOND_PRICE", second["price"])
        pages["prices"]["sections"].append(
            {"type": "grid", "cards": [_heading(f"{name} · Now, per kWh"), price]}
        )
    if second["status"]:
        card = _values(parts["values"], second, ("price",))
        pages["technical"]["sections"].append(
            {"type": "grid", "cards": [_heading(name), card]}
        )


async def async_show(
    hass: HomeAssistant,
    entry: Any,
    dashboard: dict[str, Any],
    load: Callable[[HomeAssistant, str], Awaitable[str | None]],
    replace: Callable[[str], str],
    problem: Callable[[dict[str, Any]], str | None],
) -> bool:
    """Change the pages for two houses; return whether that is done."""
    try:
        if shared_page.kind_of(entry) is None:
            return False
        parts = yaml.safe_load(replace(await load(hass, TEMPLATE) or ""))
        new = copy.deepcopy(dashboard)
        second = _second(hass, entry)
        drawn = "button_card_templates" in new
        if drawn:
            picture = parts["picture"]
            if "both.second" not in _body(picture):
                raise ValueError("the picture of two houses is not complete")
            _draw(entry, new, picture, second, replace(_PRICE_NOW))
        first = short(shared_page.name_of(entry, "first"))
        _name_pages(new, first, parts, second, drawn)
        if found := problem(new):
            raise ValueError(found)
    except Exception:
        _LOGGER.exception("The pages for two houses are left out")
        return False
    dashboard.clear()
    dashboard.update(new)
    return True
