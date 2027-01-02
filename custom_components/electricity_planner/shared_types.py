"""What the parts of the shared battery targets tell each other. Data only, no logic.

Used by the decision (``shared_decision.py``), the publisher (``shared_targets.py``), the
simulator and the tests. Names, units and signs follow the contract of the targets.

For every power in this file, in W:
* at a meter: above zero is from the grid, below zero is to the grid;
* of an inverter or a private battery, AC side: above zero is charging, below zero is
  giving;
* of use, sun and car, and of every limit: zero or more.
Prices are EUR/kWh with their sign. Levels are percent, 0 to 100. Parts are 0 to 1.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

Mode = Literal["charge", "serve", "hold", "sell", "safe"]


# -- settings: what the user filled in. They never change while the planner runs ------
@dataclass(frozen=True)
class PhaseSettings:
    """The limits of one phase of one house."""

    import_limit_w: float
    breaker_limit_w: float
    allowed_month_peak_w: float
    # Of the inverter on this phase, AC side; both 0: no inverter on this phase.
    max_charge_w: float
    max_discharge_w: float


@dataclass(frozen=True)
class PrivateSettings:
    """A battery that serves only the house behind one meter."""

    name: str
    capacity_kwh: float
    lowest_level: float  # %; at or below it, it is empty
    max_charge_w: float  # AC side
    max_discharge_w: float  # AC side
    can_rest: bool  # it can be told to rest, in whatever way


@dataclass(frozen=True)
class HouseSettings:
    """One house. Nothing is copied from the other one."""

    name: str
    import_limit_w: float
    breaker_limit_w: float
    allowed_month_peak_w: float
    # Of its inverter on the shared battery, AC side.
    max_charge_w: float
    max_discharge_w: float
    sell_from_battery: bool = False
    export_limit_w: float = 0.0  # of the meter, only for selling from the battery
    peak_price: float = 0.0  # EUR per kW that the month peak gets higher
    # Believable, EUR per kWh: a price outside counts as missing; these two are allowed.
    lowest_price: float = -0.60
    highest_price: float = 1.50
    has_car: bool = False
    private: tuple[PrivateSettings, ...] = ()
    # Empty for one phase, otherwise phase 1, 2 and 3. They count beside the limits above.
    phases: tuple[PhaseSettings, ...] = ()
    # Whether the inverter can be controlled per phase. False: no targets per phase.
    phase_control: bool = False


@dataclass(frozen=True)
class BatterySettings:
    """The shared battery."""

    capacity_kwh: float
    # lowest <= reserve <= highest. Between lowest and reserve only a load peak is served.
    lowest_level: float
    reserve_level: float
    highest_level: float
    # Of both houses together, at the battery (DC).
    charge_limit_w: float
    discharge_limit_w: float
    # The part of both limits that the first house has; the second has the rest.
    first_part: float = 0.5
    # Losses for money and energy: kWh out per kWh in, per step.
    charge_efficiency: float = 0.89
    battery_efficiency: float = 0.965
    discharge_efficiency: float = 0.93
    # For the discharge limit only, never for money.
    lowest_discharge_efficiency: float = 0.85
    wear_cost: float = 0.02  # EUR per AC kWh given
    margin: float = 0.02  # EUR per AC kWh given, for both at once


@dataclass(frozen=True)
class Settings:
    """Everything that the user filled in for the shared targets."""

    first: HouseSettings
    second: HouseSettings
    battery: BatterySettings


# -- snapshot: everything that is known at one moment ---------------------------------
@dataclass(frozen=True)
class Input:
    """One reading, already in the unit and sign of its field.

    The one who reads converts, and gives None for what is not a usable number. The
    decision judges the age, by the limits of the contract.
    """

    name: str  # how it is named in ``missing``
    value: float | None
    # Seconds since the last REPORT, never since the last change. None: it has no age.
    age_s: float | None = None


@dataclass(frozen=True)
class PhaseSnapshot:
    """One phase of one house now."""

    meter_w: Input
    inverter_w: Input  # of the inverter on the shared battery; 0 without one here
    car_w: Input | None = None  # None: no car on this phase


@dataclass(frozen=True)
class PrivateSnapshot:
    """One private battery now."""

    level: Input  # %
    power_w: Input  # AC side, above zero is charging
    off: bool = False  # it says itself that it is switched off


@dataclass(frozen=True)
class HandChoice:
    """A choice by hand on the shared battery, through the house where it was made.

    Time, Stop, presses and the order of presses belong to the publisher: it gives the
    choice for as long as it lasts, and None from the moment that it has ended.
    """

    mode: Literal["charge", "sell"]
    # %, of the shared battery: charge up to it, or sell down to it.
    level: float
    # Highest power at the meter in W, above zero: from the grid for "charge", to the
    # grid for "sell". None: only the limits of the house.
    highest_w: float | None = None


@dataclass(frozen=True)
class HouseSnapshot:
    """One house now.

    The use of the house, without the shared battery, is ``meter_w - inverter_w``. Sun,
    car and private battery are already in it: never add or subtract them again.
    """

    meter_w: Input
    inverter_w: Input  # of its inverter on the shared battery
    inverter_off: bool = False  # the inverter says itself that it is off
    solar_w: Input | None = None  # None: no sun
    car_w: Input | None = None  # None: no car
    # What the "ready by" plan says now. None: there is no such plan.
    car_planned: bool | None = None
    month_peak_w: Input | None = None  # highest quarter of this month so far
    # Mean import since the start of this quarter of an hour. None: not known.
    quarter_import_w: float | None = None
    # In the order of HouseSettings.private and HouseSettings.phases.
    private: tuple[PrivateSnapshot, ...] = ()
    phases: tuple[PhaseSnapshot, ...] = ()
    by_hand: HandChoice | None = None  # None: no choice by hand


@dataclass(frozen=True)
class HouseSlot:
    """What is expected of one house in one price slot."""

    # None: not known. Never filled in, never zero.
    buy: float | None
    sell: float | None
    # Mean power. In the slot of now the measured values of HouseSnapshot come first.
    load_w: float  # house and own use of the inverter; without car and sun
    solar_w: float = 0.0
    car_w: float = 0.0


@dataclass(frozen=True)
class Slot:
    """One price slot, from ``start`` up to but not including ``end``."""

    start: datetime  # with time zone
    end: datetime
    first: HouseSlot
    second: HouseSlot
    # In another month than now: the month peak then starts again.
    next_month: bool = False


@dataclass(frozen=True)
class Snapshot:
    """One moment. All values belong together."""

    now: datetime  # with time zone; only to find the slot and the quarter
    # Seconds of a clock that nobody can set; only differences have a meaning.
    tick_s: float
    level: Input  # measured level of the shared battery, %
    # In order and without holes. The first slot holds ``now``. Empty: no price known.
    slots: tuple[Slot, ...]
    # EUR per kWh in the battery (DC), for what is left after the last slot.
    left_value: float
    first: HouseSnapshot
    second: HouseSnapshot


# -- memory: what one decision leaves for the next one --------------------------------
@dataclass(frozen=True)
class HouseMemory:
    """Of one house. Every time is a ``tick_s``; None: never, or not now."""

    mode: Mode | None = None
    changed_for_money_at: float | None = None
    last_charge_at: float | None = None  # last set with "charge"
    last_sell_at: float | None = None  # last set with "sell"
    price_missing: bool = False  # missing, or not yet back for long enough
    price_back_since: float | None = None
    # Per private battery: since when it is measured at rest.
    private_rest_since: tuple[float | None, ...] = ()


@dataclass(frozen=True)
class Memory:
    """What ``decide`` may remember. ``Memory()`` is a fresh start.

    Only modes, times and a plan that can be made again. Never a level, an amount of
    energy, money, or an input to use when the real one is missing. It is never stored.
    """

    first: HouseMemory = HouseMemory()
    second: HouseMemory = HouseMemory()
    # Belongs to the decision alone: its last plan, so that not every call plans again.
    # Immutable. Nobody else reads it.
    plan: Any = None


# -- the answer -----------------------------------------------------------------------
@dataclass(frozen=True)
class PhaseTarget:
    """The targets of one phase; whole W, the same signs as those of the house."""

    grid_target_w: int
    max_charge_w: int
    max_discharge_w: int


@dataclass(frozen=True)
class PlannedFlow:
    """What the decision expects to happen. NOT published as a target.

    For the trial, the simulator and the tests. ``meter_w`` may be below zero by own sun,
    and above the import aim, where the target may not.
    """

    meter_w: float
    charge_w: float  # zero or more, AC side
    discharge_w: float  # zero or more, AC side


@dataclass(frozen=True)
class HouseTarget:
    """The targets of one house. The keys of the contract, without the house in front."""

    mode: Mode
    grid_target_w: int  # above zero from the grid, below zero only with "sell"
    max_charge_w: int  # zero or more, AC side
    max_discharge_w: int  # zero or more, AC side
    short_w: int  # use above the import aim that nothing can take over
    reason: str  # one sentence, never empty
    planned: PlannedFlow
    # None: the key is absent.
    car_allowed: bool | None = None  # second house only
    car_limit_w: int | None = None  # second house only
    private_rest: bool | None = None
    # Phase 1, 2 and 3, or empty: then the keys are absent.
    phases: tuple[PhaseTarget, ...] = ()


@dataclass(frozen=True)
class TargetSet:
    """Both houses. The publisher adds names, contract, number and times."""

    first: HouseTarget
    second: HouseTarget
    # The names of all inputs that are missing or too old, without doubles.
    missing: tuple[str, ...] = ()


class Decide(Protocol):
    """The one function between the parts: ``shared_decision.decide``.

    It promises:
    * Pure: the same three arguments give the same answer. No clock, no Home Assistant,
      no file, no log, no state outside ``memory``. It changes none of its arguments.
    * It never raises because something is missing, old or impossible; that gives the
      answer of the contract. A mistake in the program may raise: the publisher catches
      it and publishes no new set.
    * It judges ages, limits, the two minutes of a returning price, the rest of a private
      battery, the five minutes between changes for money, and the time between "charge"
      and "sell".
    * It starts from the measured level, never from its last plan.
    * It may take long: it is called outside the event loop, one call at a time.

    The publisher does, and the decision does not know: the number, the times, the 180 s
    after a start, a jump of the clock, and the trial. After a start or a jump it begins
    with ``Memory()``. It keeps the new memory only when it kept the answer.
    """

    def __call__(
        self, snapshot: Snapshot, settings: Settings, memory: Memory
    ) -> tuple[TargetSet, Memory]:
        """Return the targets for now, and the memory for the next call."""
        ...
