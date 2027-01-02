"""The settings of the shared targets: what is stored, and what it must be.

One block in the options, ``shared_targets``. The planner of the first house never gets
it. ``settings_from`` is used by the pages and at run time, so what a page refuses is
also refused when it was written by hand.

    mode: off | trial | on
    battery: {level_entity, capacity, lowest_level, reserve_level, highest_level, ...,
              lending, charge_limit_entity, charge_limit_alive_entity,
              discharge_limit_entity, discharge_limit_alive_entity}
    first, second: {name, meter_entity, inverter_entity, import_limit, ...,
                    contracts: [...], phases: [3x], private: [...]}
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

from .convert import finite_number
from .shared_types import (
    BatterySettings,
    HouseSettings,
    PhaseSettings,
    PrivateSettings,
    Settings,
)

OFF, TRIAL, ON = "off", "trial", "on"
HOUSES = ("first", "second")

# key: (words, lowest, highest, default). ...: it must be filled in.
BATTERY_NUMBERS: dict[str, tuple[str, float, float, Any]] = {
    "capacity": ("battery capacity", 0.1, 1000, ...),
    "lowest_level": ("lowest level", 0, 100, ...),
    "reserve_level": ("reserve level", 0, 100, ...),
    "highest_level": ("highest level", 0, 100, ...),
    "charge_limit": ("battery charge limit", 1, 200000, ...),
    "discharge_limit": ("battery discharge limit", 1, 200000, ...),
    "first_part": ("part of the first house", 0, 1, 0.5),
    "charge_efficiency": ("charge efficiency", 0.5, 1, 0.89),
    "battery_efficiency": ("battery efficiency", 0.5, 1, 0.965),
    "discharge_efficiency": ("discharge efficiency", 0.5, 1, 0.93),
    "lowest_discharge_efficiency": ("lowest discharge efficiency", 0.5, 1, 0.85),
    "wear_cost": ("wear cost", 0, 1, 0.02),
    "margin": ("margin", 0, 1, 0.02),
}
HOUSE_NUMBERS: dict[str, tuple[str, float, float, Any]] = {
    "import_limit": ("import limit", 1, 200000, ...),
    "breaker_limit": ("breaker limit", 1, 200000, ...),
    "allowed_peak": ("allowed month peak", 1, 200000, ...),
    "max_charge": ("largest charge power", 0, 200000, ...),
    "max_discharge": ("largest discharge power", 0, 200000, ...),
    "export_limit": ("export limit", 0, 200000, 0.0),
    "peak_price": ("price of the month peak", 0, 100, 0.0),
    "lowest_price": ("lowest believable price", -10, 10, -0.60),
    "highest_price": ("highest believable price", -10, 10, 1.50),
}
PHASE_NUMBERS = {
    key: HOUSE_NUMBERS[key]
    for key in (
        "import_limit",
        "breaker_limit",
        "allowed_peak",
        "max_charge",
        "max_discharge",
    )
}
PRIVATE_NUMBERS: dict[str, tuple[str, float, float, Any]] = {
    "capacity": ("capacity", 0.1, 1000, ...),
    "lowest_level": ("lowest level", 0, 100, 5.0),
    "max_charge": ("largest charge power", 0, 100000, ...),
    "max_discharge": ("largest discharge power", 0, 100000, ...),
}
# Of the battery, optional: the sensor of a limit. The setting stays the highest value.
LIMIT_SENSORS = ("charge_limit_entity", "discharge_limit_entity")
# One sensor can only be one of these.
_ONE_PLACE = ("meter_entity", "inverter_entity", "solar_entity", "car_entity")


def _dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _rows(value: Any) -> list[Mapping[str, Any]]:
    rows = value if isinstance(value, (list, tuple)) else ()
    return [row for row in rows if isinstance(row, Mapping)]


def mode_of(block: Any) -> str:
    """Return the position; anything unknown is off."""
    mode = _dict(block).get("mode")
    return mode if mode in (TRIAL, ON) else OFF


def name_of(block: Any, role: str) -> str:
    """Return the name for people."""
    name = str(_dict(_dict(block).get(role)).get("name") or "").strip()
    return name or f"{role.title()} house"


def alive_of(key: str) -> str:
    """Return the key of the alive signal of a limit sensor: another entity of the same
    source, that reports regularly."""
    return key.replace("_entity", "_alive_entity")


def sharing_of(block: Any) -> tuple[bool, tuple[bool, ...]]:
    """Return whether lending is on, and which limits come from a sensor."""
    bank = _dict(_dict(block).get("battery"))
    return bank.get("lending") is True, tuple(bool(bank.get(k)) for k in LIMIT_SENSORS)


def price_range(house: Mapping[str, Any]) -> tuple[float, float]:
    """Return the lowest and the highest believable price of a house."""
    found = []
    for key in ("lowest_price", "highest_price"):
        value = finite_number(house.get(key))
        found.append(HOUSE_NUMBERS[key][3] if value is None else value)
    return found[0], found[1]


def phases_of(house: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return the three phases, or nothing."""
    return _rows(house.get("phases"))


def private_of(house: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return the private batteries."""
    return _rows(house.get("private"))


def contracts_of(house: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return the contracts; one sensor with the whole price is also one."""
    if name := house.get("price_entity"):
        return [{"name": "price sensor", "type": "sensor", "price_entity": name}]
    return _rows(house.get("contracts"))


class _Check:
    """Reads numbers and remembers what is wrong, as (path, words, why)."""

    def __init__(self) -> None:
        self.wrong: list[tuple[tuple[Any, ...], str, str]] = []

    def add(self, path: tuple[Any, ...], words: str, why: str) -> None:
        self.wrong.append((path, words, why))

    def numbers(
        self,
        source: Mapping[str, Any],
        fields: Mapping[str, tuple[str, float, float, Any]],
        path: tuple[Any, ...],
        before: str = "",
    ) -> dict[str, float]:
        result = {}
        for key, (words, low, high, default) in fields.items():
            stored = source.get(key)
            value = finite_number(stored)
            if stored is None and default is not ...:
                value = float(default)
            if value is None or isinstance(stored, bool):
                why = "number_missing" if stored is None else "number_wrong"
                self.add((*path, key), before + words, why)
            elif not low <= value <= high:
                self.add((*path, key), before + words, "number_wrong")
            else:
                result[key] = value
        return result

    def sensor(
        self, source: Mapping[str, Any], key: str, path: tuple[Any, ...], words: str
    ) -> None:
        if not isinstance(source.get(key), str) or not source[key]:
            self.add((*path, key), words, "sensor_missing")


def _places(block: Mapping[str, Any]) -> Iterator[tuple[tuple[Any, ...], str]]:
    """Return every sensor that can only have one place."""
    yield ("battery", "level_entity"), _dict(block.get("battery")).get("level_entity")
    for role in HOUSES:
        house = _dict(block.get(role))
        for key in (*_ONE_PLACE, "month_peak_entity"):
            yield (role, key), house.get(key)
        for number, row in enumerate(phases_of(house)):
            for key in ("meter_entity", "inverter_entity", "car_entity"):
                yield (role, "phases", number, key), row.get(key)
        for number, row in enumerate(private_of(house)):
            for key in ("level_entity", "power_entity"):
                yield (role, "private", number, key), row.get(key)


def check(
    block: Any,
) -> tuple[Settings | None, list[tuple[tuple[Any, ...], str, str]]]:
    """Return the settings, or None, and everything that is wrong or not filled in."""
    block, see = _dict(block), _Check()
    trial = mode_of(block) == TRIAL
    bank = _dict(block.get("battery"))
    see.sensor(bank, "level_entity", ("battery",), "level of the shared battery")
    numbers = see.numbers(bank, BATTERY_NUMBERS, ("battery",))
    for key in LIMIT_SENSORS:
        alive = alive_of(key)
        for name in (key, alive):
            if bank.get(name) is not None:
                see.sensor(bank, name, ("battery",), f"battery {name}")
        if bank.get(alive) and not bank.get(key):
            see.add(("battery", alive), "alive signal without a sensor", "alive_alone")
    levels = [numbers.get(f"{k}_level") for k in ("lowest", "reserve", "highest")]
    if None not in levels and not levels[0] <= levels[1] <= levels[2]:
        see.add(("battery", "reserve_level"), "order of the levels", "levels_order")
    houses = {}
    for role in HOUSES:
        house, path = _dict(block.get(role)), (role,)
        see.sensor(house, "meter_entity", path, f"{role} meter")
        if not (trial and role == "second"):
            see.sensor(house, "inverter_entity", path, f"{role} inverter")
        found = see.numbers(house, HOUSE_NUMBERS, path, f"{role} ")
        prices = found.get("lowest_price"), found.get("highest_price")
        if None not in prices and not prices[0] < prices[1]:
            see.add((role, "highest_price"), f"{role} price range", "prices_order")
        sells = house.get("sell_from_battery") is True
        if sells and not found.get("export_limit"):
            see.add((role, "export_limit"), f"{role} export limit", "export_missing")
        phases = []
        rows = phases_of(house)
        if rows and len(rows) != 3:
            see.add((role, "phases"), f"{role} phases", "phases_wrong")
        for number, row in enumerate(rows):
            place, words = (role, "phases", number), f"{role} phase {number + 1} "
            see.sensor(row, "meter_entity", place, words + "meter")
            values = see.numbers(row, PHASE_NUMBERS, place, words)
            power = values.get("max_charge") or values.get("max_discharge")
            if power and not (trial and role == "second"):
                see.sensor(row, "inverter_entity", place, words + "inverter")
            if len(values) == len(PHASE_NUMBERS):
                phases.append(PhaseSettings(*(values[k] for k in PHASE_NUMBERS)))
        control = house.get("phase_control") is True
        if control and not rows:
            see.add((role, "phases"), f"{role} phases", "phases_wrong")
        private = []
        for number, row in enumerate(private_of(house)):
            place = (role, "private", number)
            words = f"{role} private battery "
            see.sensor(row, "level_entity", place, words + "level")
            see.sensor(row, "power_entity", place, words + "power")
            values = see.numbers(row, PRIVATE_NUMBERS, place, words)
            if len(values) == len(PRIVATE_NUMBERS):
                private.append(
                    PrivateSettings(
                        name=str(row.get("name") or "private battery"),
                        capacity_kwh=values["capacity"],
                        lowest_level=values["lowest_level"],
                        max_charge_w=values["max_charge"],
                        max_discharge_w=values["max_discharge"],
                        can_rest=row.get("can_rest") is True,
                    )
                )
        if len(found) == len(HOUSE_NUMBERS):
            houses[role] = HouseSettings(
                name=name_of(block, role),
                import_limit_w=found["import_limit"],
                breaker_limit_w=found["breaker_limit"],
                allowed_month_peak_w=found["allowed_peak"],
                max_charge_w=found["max_charge"],
                max_discharge_w=found["max_discharge"],
                sell_from_battery=sells,
                export_limit_w=found["export_limit"],
                peak_price=found["peak_price"],
                lowest_price=found["lowest_price"],
                highest_price=found["highest_price"],
                has_car=bool(house.get("car_entity")),
                private=tuple(private),
                phases=tuple(phases),
                phase_control=control,
            )
    taken: set[str] = set()
    for path, name in _places(block):
        if name and name in taken:
            see.add(path, f"{name} twice", "sensor_used")
        taken.add(name)
    if see.wrong:
        return None, see.wrong
    battery = BatterySettings(
        capacity_kwh=numbers["capacity"],
        charge_limit_w=numbers["charge_limit"],
        discharge_limit_w=numbers["discharge_limit"],
        **{
            key: numbers[key]
            for key in BATTERY_NUMBERS
            if key not in ("capacity", "charge_limit", "discharge_limit")
        },
    )
    return Settings(houses["first"], houses["second"], battery), []


def settings_from(block: Any) -> tuple[Settings | None, list[str]]:
    """Return the settings, or None with the words for what is wrong."""
    settings, wrong = check(block)
    return settings, list(dict.fromkeys(words for _path, words, _why in wrong))
