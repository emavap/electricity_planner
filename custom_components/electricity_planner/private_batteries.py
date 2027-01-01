"""The batteries that belong to one house: their settings and what they do now."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from .const import CONF_PRIVATE_BATTERIES
from .convert import finite_number
from .inputs import Reading, read
from .joint_plan import Bank, Inverter
from .site_plan import CONTROLS, WATCH, Private

LEVEL_MAX_AGE = timedelta(minutes=10)
POWER_MAX_AGE = timedelta(minutes=2)
_AT_REST_W = 100.0


@dataclass(frozen=True)
class PrivateState:
    """One battery now: what the plan needs, and what is wrong with it."""

    key: str
    name: str
    connection: str
    private: Private
    # The measured level (kWh); None when it is not known.
    energy: float | None
    problem: str | None = None


def private_settings(config: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return the settings of the private batteries that have a key and a house."""
    items = config.get(CONF_PRIVATE_BATTERIES)
    if not isinstance(items, (list, tuple)):
        return []
    return [
        item
        for item in items
        if isinstance(item, Mapping) and item.get("key") and item.get("connection")
    ]


def private_from_settings(item: Mapping[str, Any], side: int, shared: Bank) -> Private:
    """Return the battery; raises ValueError without its size or power."""
    amounts = [
        finite_number(item.get(key)) or 0.0
        for key in ("capacity", "max_charge_power", "max_discharge_power")
    ]
    if min(amounts) <= 0:
        raise ValueError("its capacity or power is missing")
    lowest = min(100.0, max(0.0, finite_number(item.get("min_level")) or 0.0))
    percent = finite_number(item.get("efficiency"))
    wear = finite_number(item.get("wear_cost"))
    control = item.get("control")
    bank = replace(
        shared,
        capacity_kwh=amounts[0],
        reserve_soc=lowest,
        empty_soc=lowest,
        max_soc=100.0,
        efficiency=(
            percent / 100 if percent and 50 <= percent <= 100 else shared.efficiency
        ),
        wear_cost=shared.wear_cost if wear is None else max(0.0, wear),
    )
    return Private(
        side,
        bank,
        Inverter(amounts[1] / 1000, amounts[2] / 1000),
        control if control in CONTROLS else WATCH,
        item.get("accepted") is True,
    )


def read_private(
    hass: Any, item: Mapping[str, Any], side: int, shared: Bank, now: datetime
) -> PrivateState:
    """Read one battery. Whatever is not known makes it a battery that may do anything."""
    private = private_from_settings(item, side, shared)
    level = read(hass, item.get("level_entity"), None, LEVEL_MAX_AGE, now)
    power = read(hass, item.get("power_entity"), "power", POWER_MAX_AGE, now)
    problem = _problem(level) or _problem(power)
    if level.value is not None and not 0 <= level.value <= 100:
        level, problem = replace(level, value=None), f"{level.source} is not a level"
    working = True
    if switch := item.get("working_entity"):
        state = hass.states.get(switch)
        if state is not None and state.state == "off":
            if power.value is not None and abs(power.value) <= _AT_REST_W:
                # Switched off or in alarm, and it is seen to do nothing.
                working, problem = False, None
            else:
                problem = "it is switched off, but not seen at rest"
                level = replace(level, value=None)
        elif state is None or state.state != "on":
            problem = f"{switch} has no value"
            level = replace(level, value=None)
    known = working and level.value is not None and power.value is not None
    energy = None
    if level.value is not None:
        energy = private.bank.capacity_kwh * level.value / 100
    name = str(item.get("name") or item["key"])
    return PrivateState(
        str(item["key"]),
        name,
        str(item["connection"]),
        replace(private, working=working, known=known or not working),
        energy,
        f"{name}: {problem}" if problem else None,
    )


def _problem(reading: Reading) -> str | None:
    if reading.source is None:
        return "a sensor is not chosen"
    return f"{reading.source} {reading.problem}" if reading.problem else None
