"""The plan for one battery on several connections, in shadow: it orders nothing.

Everything here is an estimate since the last start. It lives in memory: a start of Home
Assistant and a reload of the settings begin at zero. The history of the totals is in the
statistics of Home Assistant, through the sensors of ``connection_sensors.py``.

It keeps a battery of its own in memory. That one follows the plan with the real use,
prices and limits, so that its cost can be compared with the real one. Everything runs
beside the update of the planner, never inside it: an error or a slow calculation here
cannot touch a decision.

A connection without a known price buys nothing for the battery and is not served by it.
The other one goes on. Its kWh are booked, its cost is unknown, never zero.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from statistics import fmean, median
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.util import dt as dt_util

from .bank_account import PRICED, UNKNOWN, BankAccount
from .bank_limits import LimitFollower
from .batteries import main_battery, main_battery_capacity, main_battery_level
from .connections import settings_of
from .const import (
    CONF_CURRENT_PRICE_ENTITY,
    CONF_MIN_SOC_THRESHOLD,
    CONF_SHARED_BATTERY,
    CONF_SMART_CHARGE_EFFICIENCY,
    CONF_SMART_CHARGE_FUTURE_VALUE,
    CONF_SMART_CHARGE_HISTORY_DAYS,
    CONF_SMART_CHARGE_MAX_SOC,
    CONF_SMART_CHARGE_SOLAR_CONFIDENCE,
    CONF_SMART_CHARGE_WEAR_COST,
    DEFAULT_MIN_SOC,
    DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN,
    PRICE_INTERVAL_MINUTES,
)
from .contracts import Contract, Contracts, MonthlyPrice
from .convert import finite_number
from .inputs import Reading, read
from .joint_plan import (
    HOLD,
    Bank,
    Inverter,
    JointSlot,
    SideSlot,
)
from .load_forecast import forecast
from .month_index import month_index
from .private_batteries import PrivateState, private_settings, read_private
from .site import MAIN_CONNECTION, GridConnection, site_from_config
from .site_plan import SERVE, WATCH, SiteFlows, SitePlan, plan_site, simulate_site

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

_LIMIT_MAX_AGE = timedelta(minutes=3)
_SOON = timedelta(hours=1)
# A longer silence is not filled in: the shadow battery stands still.
_LONGEST_STEP = timedelta(minutes=5)
_HISTORY_REFRESH = timedelta(hours=1)
_HISTORY_DAYS = 15
# A monthly price needs all of this month and the last one.
_MONTHS_DAYS = 62
_LEAST_PRICES = 24
_LEAST_HORIZON = timedelta(hours=2)
# A price list that ends this close to midnight is a whole one: the days of the
# exchange are those of Brussels.
_WHOLE_DAY = timedelta(hours=3)
# For comparing prices and limits: a smaller difference is rounding (€/kWh).
_PRICE_DIGITS = 6
_KEEP_LOG = 14 * 96
# Less than a few seconds is rounding (h).
_SHOWN_HOURS = 0.001

DEFAULT_MARGIN = 0.02


@dataclass(frozen=True)
class Now:
    """What one connection does now (kW)."""

    load: float = 0.0
    solar: float = 0.0
    car: float = 0.0
    # Why the inverter there cannot be used; None when it can.
    lost: str | None = None


class Paid(NamedTuple):
    """The prices of one connection in a slot, with the range of the first one.

    None: not known.
    """

    buy: float | None
    sell: float | None
    low: float | None = None
    high: float | None = None


# The prices of every connection from one moment to another.
Row = tuple[datetime, datetime, dict[str, Paid]]


class NotReady(Exception):
    """Something needed is missing; the text says what."""


class NoPrices(NotReady):
    """There is no plan without prices, but the use is known and booked."""


def inverter_from_settings(item: Mapping[str, Any]) -> Inverter | None:
    """Return the inverter of an extra connection, None when it has none."""
    charge = finite_number(item.get("max_charge_power")) or 0.0
    discharge = finite_number(item.get("max_battery_power")) or 0.0
    if item.get("has_inverter") is not True or charge <= 0 or discharge <= 0:
        return None
    standby = finite_number(item.get("standby_power")) or 0.0
    return Inverter(charge / 1000, discharge / 1000, standby / 1000)


def _part(slot: JointSlot, side: int, count: int) -> JointSlot:
    """Return the slot of one connection with its share of the limits."""
    return JointSlot(
        slot.hours,
        (slot.sides[side],),
        slot.max_charge_kw / count,
        slot.max_discharge_kw / count,
    )


def _has_price(sides: Mapping[str, Paid]) -> bool:
    """Return whether a connection has a price then."""
    return any(paid.buy is not None for paid in sides.values())


def _amounts(prices: Sequence[Row]) -> tuple[Any, ...]:
    """Return every price, to see whether one changed."""
    return tuple(
        (
            start,
            tuple(
                None if value is None else round(value, _PRICE_DIGITS)
                for paid in sides.values()
                for value in paid
            ),
        )
        for start, _end, sides in prices
    )


def _valid_at(prices: Sequence[Row], moment: datetime) -> dict[str, Paid] | None:
    """Return the prices at a moment; None when this list does not tell."""
    return next((paid for start, end, paid in prices if start <= moment < end), None)


def _parts(
    before: datetime, now: datetime, prices: Sequence[Row]
) -> Iterator[tuple[datetime, datetime]]:
    """Divide a time at each local midnight and at each new price slot."""
    cuts = {start for start, _end, _paid in prices} | {
        end for _start, end, _paid in prices
    }
    cuts.add(_midnight(before, 1))
    edges = [before, *sorted(cut for cut in cuts if before < cut < now), now]
    return zip(edges, edges[1:])


def _midnight(moment: datetime, days: int) -> datetime:
    """Return the local midnight so many days after the start of this day (UTC)."""
    first = dt_util.as_local(moment).date() + timedelta(days=days)
    return dt_util.as_utc(dt_util.start_of_local_day(first))


def _own(bank: Bank, count: int) -> Bank:
    """Return the part of the battery that one connection has without sharing."""
    return replace(bank, capacity_kwh=bank.capacity_kwh / count)


def _together(plans: Sequence[SitePlan], sides: Sequence[int]) -> SitePlan:
    """Join the plans of connections that do not share."""

    def joined(rows: Sequence[tuple[str, ...]]) -> tuple[str, ...]:
        left = [list(row) for row in rows]
        return tuple(left[side].pop(0) for side in sides)

    return SitePlan(
        tuple(plan.modes[0] for plan in plans),
        joined([plan.private_modes for plan in plans]),
        all(plan.private_first for plan in plans),
        tuple(
            tuple(m[0] for m in row) for row in zip(*(plan.schedule for plan in plans))
        ),
        tuple(joined(row) for row in zip(*(plan.private_schedule for plan in plans))),
        sum(plan.cost for plan in plans),
    )


class SharedPlan:
    """Calculate the shared plan and follow it on paper."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        self.account: BankAccount | None = None
        self.log: list[dict[str, Any]] = []
        self.result: dict[str, Any] | None = None
        self._charge, self._discharge = LimitFollower(), LimitFollower()
        self._history: dict[str, dict[datetime, float]] = {}
        self._history_at: datetime | None = None
        self._plan: SitePlan | None = None
        self._plan_key: tuple[Any, ...] | None = None
        # The last booking: its time of day, and that of a clock that nobody can set.
        self._stepped_at: datetime | None = None
        self._ticked: float | None = None
        # Since when this account counts, and how long it is that in seconds.
        self.counting_since: datetime | None = None
        self._first_tick = 0.0
        # Whose use, and whose meter, was known at the last booking.
        self._seen: tuple[set[str], set[str]] = (set(), set())
        # The prices and the limits of the meters at the last booking: what is used from
        # then until the next one counts with these prices.
        self._last: tuple[list[Row], dict[str, tuple[float, float]]] = ([], {})
        # Import above a limit that no battery can take over now (W).
        self._short: dict[str, int] = {}
        self._running = False
        self._logged_problem: str | None = None
        self._sun: dict[str, dict[date, float]] = {}
        # Every private battery has its own stock and level, never an average.
        self.private: dict[str, BankAccount] = {}
        # Their level was never known yet, so their account has not started.
        self._without_level: set[str] = set()
        self._states: list[PrivateState] = []
        # The last mode of a connection, and of a private battery, that was a choice.
        self._chosen: dict[tuple[str, str], str] = {}

    # -- settings and storage -----------------------------------------------
    @property
    def settings(self) -> Mapping[str, Any]:
        """Return the settings of the shared battery."""
        value = self._coordinator.config.get(CONF_SHARED_BATTERY)
        return value if isinstance(value, Mapping) else {}

    def _members(self) -> dict[str, Inverter]:
        """Return the inverters: the main one, and each extra one."""
        extra = {
            str(item["key"]): inverter
            for item in settings_of(self._coordinator.config)
            if (inverter := inverter_from_settings(item))
        }
        if not extra:
            return {}
        discharge = float(
            site_from_config(self._coordinator.config).main.max_battery_power
        )
        charge = finite_number(self.settings.get("main_max_charge_power")) or discharge
        standby = finite_number(self.settings.get("main_standby_power")) or 0.0
        main = Inverter(charge / 1000, discharge / 1000, standby / 1000)
        return {MAIN_CONNECTION: main, **extra}

    @property
    def wanted(self) -> bool:
        """Return whether a second inverter is configured."""
        return bool(self._members())

    # -- every update -------------------------------------------------------
    def start(self, data: dict[str, Any]) -> dict[str, Any] | None:
        """Begin a calculation beside this update; return the last result."""
        try:
            if not self._running:
                self._running = True
                self._coordinator.hass.async_create_background_task(
                    self._async_run(dict(data)), "electricity_planner shared plan"
                )
        except Exception:
            self._running = False
            _LOGGER.debug("The shared plan could not start", exc_info=True)
        return self.result

    async def _async_run(self, data: dict[str, Any]) -> None:
        try:
            self.result = await self.async_calculate(data, dt_util.utcnow())
            problem = None
        except NoPrices as err:
            # The time of the last booking stays, so that no use is left out.
            problem, self._plan, self._plan_key = str(err), None, None
            self.result = self._waiting(problem)
        except NotReady as err:
            problem = str(err)
            self._stop(problem)
        except Exception as err:
            _LOGGER.debug("Shared plan", exc_info=True)
            problem = f"internal error: {err!r}"
            self._stop(problem)
        finally:
            self._running = False
        if problem != self._logged_problem:
            if problem:
                _LOGGER.info("The shared plan waits: %s", problem)
            self._logged_problem = problem

    def show_last(self) -> None:
        """Show what was counted after the last update, before everything stops."""
        try:
            if self.wanted and self.result is not None and self.account is not None:
                coordinator = self._coordinator
                shown = {**self.result, **self._account_result()}
                coordinator.data = {**(coordinator.data or {}), "shared_plan": shown}
                coordinator.async_update_listeners()
        except Exception:
            _LOGGER.debug("The last moment is not shown", exc_info=True)

    def _stop(self, problem: str) -> None:
        """Let the shadow battery rest until everything is known again."""
        self._plan = self._plan_key = self._stepped_at = self._ticked = None
        self._short = {}
        self.result = self._waiting(problem)

    def _waiting(self, problem: str) -> dict[str, Any]:
        return {
            **self._account_result(),
            **self._short_result(),
            "state": "waiting",
            "problem": problem,
        }

    def _short_result(self) -> dict[str, Any]:
        """Name the load peaks that stay; without one there is nothing extra."""
        return {"peak_short_w": dict(self._short)} if self._short else {}

    async def async_calculate(
        self, data: dict[str, Any], now: datetime
    ) -> dict[str, Any]:
        """Follow the plan since the last time, and make a new one per price slot."""
        inverters = self._members()
        connections = self._connections(inverters)
        bank = self._bank(data, connections, now)
        live = self._live(data, connections, now)
        limits = self._limits(inverters, live, now)
        await self._async_refresh_history(connections, now)
        estimated, ranges = self._estimate_months(connections, now)
        prices = self._prices(data, estimated, ranges, now)
        # The usual price of a house that has none now does not count.
        priced = {
            key: connection
            for key, connection in connections.items()
            if any(paid[key].buy is not None for _start, _end, paid in prices)
        }
        bank = await self._with_future_price(bank, priced or connections, now)
        account = self._account(tuple(inverters), bank, data, now)
        self._states = self._read_privates(tuple(inverters), bank, now)
        connections = estimated

        self._follow(now, data, connections, inverters, bank, limits, live, prices)
        args = (data, connections, inverters, bank, limits, live, prices[0][2])
        if problem := self._price_problem(prices, now):
            self._plan = None
            self._short = self._peaks_left(*args)
            raise NoPrices(problem)
        blocked = (
            *(limit <= 0 for limit in limits),
            *(here.lost is None for here in live.values()),
            *((s.private.working, s.private.known) for s in self._states),
        )
        key = (
            prices[0][0],
            tuple(inverters),
            bank.capacity_kwh,
            account.sharing,
            blocked,
            # A price that goes, comes back or changes: a new plan at once. The same
            # prices again: none.
            _amounts(prices),
        )
        if self._plan is None or key != self._plan_key:
            slots = self._slots(data, connections, limits, live, prices, now)
            before = self._before(self._plan, tuple(inverters))
            self._plan = await self._async_plan(slots, bank, inverters, before)
            self._remember(self._plan, prices[0][2])
            self._plan_key = key
            self._write_log(now, prices[0], live, limits, bank)
        self._short = self._peaks_left(*args)
        return self._result(bank, limits, connections, live, prices)

    def _before(self, plan: SitePlan | None, keys: tuple[str, ...]) -> SitePlan | None:
        """Return the last plan with the last modes that were chosen.

        A rest without a price was no choice. It must not count as one when the price
        comes back: then the plan would hold on to it.
        """
        if plan is None or len(plan.private_modes) != len(self._states):
            return plan
        return replace(
            plan,
            modes=tuple(
                self._chosen.get(("shared", key), mode)
                for key, mode in zip(keys, plan.modes)
            ),
            private_modes=tuple(
                self._chosen.get(("private", state.key), mode)
                for state, mode in zip(self._states, plan.private_modes)
            ),
        )

    def _remember(self, plan: SitePlan, paid: dict[str, Paid]) -> None:
        for key, mode in zip(paid, plan.modes):
            if paid[key].buy is not None:
                self._chosen["shared", key] = mode
        for state, mode in zip(self._states, plan.private_modes):
            if paid[state.connection].buy is not None:
                self._chosen["private", state.key] = mode

    def _account_result(self) -> dict[str, Any]:
        if self.account is None:
            return {}
        today = dt_util.as_local(dt_util.utcnow())
        periods = {
            "since_start": "",
            "today": f"{today:%Y-%m-%d}",
            "month": f"{today:%Y-%m}",
        }
        result: dict[str, Any] = {
            name: self._totals(prefix) for name, prefix in periods.items()
        }
        corrected = {name: self._corrected(prefix) for name, prefix in periods.items()}
        if any(corrected.values()):
            result["level_corrections"] = corrected
        if self.counting_since is not None:
            result["counting_since"] = dt_util.as_local(self.counting_since).isoformat()
        if (ticked := self._ticked) is not None:
            hours = (ticked - self._first_tick) / 3600
            for total in result["since_start"].values():
                if (missing := hours - total["known_h"]) >= _SHOWN_HOURS:
                    total["missing_h"] = round(missing, 3)
        if (unknown := self.account.whole()[2]) > 0:
            # At the start nobody knows what the energy in the battery had cost.
            result["battery_unknown_cost_kwh"] = round(unknown, 3)
        return result

    def _corrected(self, prefix: str) -> dict[str, dict[str, float]]:
        """Return what came or went because a level was measured, per battery."""
        assert self.account is not None
        result = {}
        for name, account in (("shared", self.account), *self.private.items()):
            kwh, eur, unknown = account.corrected(prefix)
            if kwh or eur or unknown:
                result[name] = {"kwh": kwh, "eur": eur}
                if unknown:
                    result[name]["unknown_kwh"] = unknown
        return result

    def _totals(self, prefix: str) -> dict[str, dict[str, Any]]:
        """Return the totals per connection; a private battery counts for its house."""
        assert self.account is not None
        totals: dict[str, dict[str, Any]] = {
            **self.account.totals(prefix),
        }
        for key, account in self.private.items():
            ((connection, row),) = account.totals(prefix).items()
            if connection not in totals:
                continue
            total = totals[connection]
            for field in ("house_eur", UNKNOWN["house_eur"], PRICED["house_eur"]):
                total[field] += row[field]
            total.setdefault("private", {})[key] = {
                "into_kwh": row["into_battery_kwh"],
                "from_kwh": row["from_battery_kwh"],
            }
        for total in totals.values():
            self._mark_unknown(total)
        return totals

    @staticmethod
    def _mark_unknown(total: dict[str, Any]) -> None:
        """Name the amounts that miss kWh without a price; all known: nothing extra.

        Such an amount is only the known part. Without any energy of a known price it is
        None; a known part that adds up to zero stays zero.
        """
        incomplete = []
        for field, unknown in UNKNOWN.items():
            priced = total.pop(PRICED[field])
            if not total[unknown]:
                del total[unknown]
                continue
            incomplete.append(field)
            if not priced and not total[field]:
                total[field] = None
        if incomplete:
            total["incomplete"] = incomplete

    # -- inputs -------------------------------------------------------------
    def _connections(self, inverters: Mapping[str, Any]) -> dict[str, GridConnection]:
        found = {
            MAIN_CONNECTION: replace(
                site_from_config(self._coordinator.config).main,
                inverter_online_entity=self.settings.get("main_inverter_online_entity"),
            ),
            **self._coordinator.connection_watcher.connections,
        }
        missing = [key for key in inverters if key not in found]
        if missing:
            raise NotReady(f"the settings of {', '.join(missing)} are not usable")
        return {key: found[key] for key in inverters}

    def _bank(
        self,
        data: dict[str, Any],
        connections: dict[str, GridConnection],
        now: datetime,
    ) -> Bank:
        coordinator = self._coordinator
        smart = coordinator._smart_charging_planner
        capacity = main_battery_capacity(coordinator.config)
        if not capacity or capacity <= 0:
            raise NotReady("the capacity of the battery is not set")
        margin = finite_number(self.settings.get("margin"))
        return Bank(
            capacity_kwh=capacity,
            reserve_soc=smart._reserve_soc(),
            max_soc=smart.setting(CONF_SMART_CHARGE_MAX_SOC),
            efficiency=smart.setting(CONF_SMART_CHARGE_EFFICIENCY) / 100,
            wear_cost=smart.setting(CONF_SMART_CHARGE_WEAR_COST),
            future_price=0.0,
            margin=DEFAULT_MARGIN if margin is None else max(0.0, margin),
            empty_soc=finite_number(
                coordinator.config.get(CONF_MIN_SOC_THRESHOLD, DEFAULT_MIN_SOC)
            )
            or 0.0,
        )

    def _read(
        self, key: str, kind: str | None, age: timedelta, now: datetime
    ) -> Reading:
        entity_id = self.settings.get(key)
        return read(self._coordinator.hass, entity_id, kind, age, now)

    def _limits(
        self, inverters: Mapping[str, Inverter], live: Mapping[str, Now], now: datetime
    ) -> tuple[float, float]:
        """Return what the battery may take and give now (kW).

        An inverter that does not answer may still run on its last order. Its power is
        kept free, so that both together stay within the limit.
        """
        lost = [inverters[key] for key, here in live.items() if here.lost]
        kept = (
            sum(inverter.max_charge_kw for inverter in lost),
            sum(inverter.max_discharge_kw for inverter in lost),
        )
        result = []
        for name, follower, total in (
            ("charge", self._charge, sum(i.max_charge_kw for i in inverters.values())),
            (
                "discharge",
                self._discharge,
                sum(i.max_discharge_kw for i in inverters.values()),
            ),
        ):
            fixed = finite_number(self.settings.get(f"max_{name}_power"))
            highest = min(total * 1000, fixed) if fixed else total * 1000
            told = self._read(f"{name}_limit_entity", "power", _LIMIT_MAX_AGE, now)
            value = highest if told.source is None else told.value
            if self._fault():
                value = 0.0
            result.append(follower.update(value, highest, now) / 1000)
        return max(0.0, result[0] - kept[0]), max(0.0, result[1] - kept[1])

    def _fault(self) -> bool:
        """Return whether the battery says stop; silence counts as stop."""
        entity_id = self.settings.get("fault_entity")
        if not entity_id:
            return False
        # A switch reports only when it changes, so its age says nothing.
        state = self._coordinator.hass.states.get(entity_id)
        return state is None or state.state != "off"

    def _live(
        self,
        data: dict[str, Any],
        connections: dict[str, GridConnection],
        now: datetime,
    ) -> dict[str, Now]:
        """Return what every connection does now; one that is lost does nothing."""
        watched = data.get("connections") or {}
        main = {
            "load_w": data.get("house_consumption"),
            "solar_w": data.get("solar_production"),
            "car_w": data.get("car_charging_power"),
            "import_w": data.get("grid_power"),
        }
        result = {
            key: self._now(
                key,
                connection,
                main if key == MAIN_CONNECTION else watched.get(key) or {},
                now,
            )
            for key, connection in connections.items()
        }
        if all(here.lost for here in result.values()):
            raise NotReady("; ".join(f"{here.lost}" for here in result.values()))
        return result

    def _now(
        self,
        key: str,
        connection: GridConnection,
        measured: Mapping[str, Any],
        now: datetime,
    ) -> Now:
        name = connection.name or key
        load = finite_number(measured.get("load_w"))
        lost = None
        if connection.grid_power_entity and measured.get("import_w") is None:
            lost = f"the meter of {name} is silent"
        elif load is None:
            lost = f"the use of {name} is not known"
        elif connection.inverter_online_entity:
            state = self._coordinator.hass.states.get(connection.inverter_online_entity)
            if state is None or state.state != "on":
                lost = f"the inverter of {name} does not answer"
        if lost:
            return Now(lost=lost)
        solar = finite_number(measured.get("solar_w")) or 0.0
        car = finite_number(measured.get("car_w")) or 0.0
        return Now(
            max(0.0, load or 0.0) / 1000,
            max(0.0, solar) / 1000,
            max(0.0, car) / 1000,
        )

    def _read_privates(
        self, keys: Sequence[str], bank: Bank, now: datetime
    ) -> list[PrivateState]:
        """Read the private batteries, and give each its account."""
        states = []
        for item in private_settings(self._coordinator.config):
            if item["connection"] not in keys:
                continue
            side = keys.index(item["connection"])
            try:
                state = read_private(self._coordinator.hass, item, side, bank, now)
            except ValueError as err:
                raise NotReady(f"{item.get('name') or item['key']}: {err}") from err
            states.append(state)
            account = self.private.get(state.key)
            if account is None or account.keys != (state.connection,):
                account = BankAccount((state.connection,))
                self.private[state.key] = account
                self._without_level.add(state.key)
            if state.energy is None:
                continue
            if state.key in self._without_level:
                account.set_energy(state.energy, None)
                self._without_level.discard(state.key)
            elif state.private.control == WATCH or not state.private.working:
                # It does what it wants: the real level counts, not a planned one.
                today = dt_util.as_local(now).date()
                account.set_energy(state.energy, bank.future_price, today)
        for gone in set(self.private) - {state.key for state in states}:
            del self.private[gone]
        return states

    def _estimate_months(
        self, connections: dict[str, GridConnection], now: datetime
    ) -> tuple[dict[str, GridConnection], dict[str, tuple[Contracts, Contracts]]]:
        """Put the expected index of this month in the monthly contracts.

        Also returns the contracts with the lowest and the highest likely index.
        """
        result, ranges = {}, {}
        for key, connection in connections.items():
            versions = [
                Contracts(tuple(rows))
                for rows in zip(
                    *(
                        self._estimated(contract, now)
                        for contract in connection.contracts.contracts
                    )
                )
            ]
            if versions and versions[0] != connection.contracts:
                connection = replace(connection, contracts=versions[0])
                ranges[key] = (versions[1], versions[2])
            result[key] = connection
        return result, ranges

    def _estimated(self, contract: Contract, now: datetime) -> tuple[Contract, ...]:
        """Return the contract with the expected, the lowest and the highest index."""
        buy = contract.buy
        if not isinstance(buy, MonthlyPrice) or not buy.follows_exchange:
            return (contract,) * 3
        month = f"{dt_util.as_local(now):%Y-%m}"
        last = dict(buy.index).get(month)
        found = month_index(self._history.get("price", {}), last, now)
        if found is None:
            return (contract,) * 3
        # Slots after the end of the month: nothing is known of that month yet.
        after = now + timedelta(days=2)
        return tuple(
            replace(contract, buy=buy.with_index(after, value).with_index(now, value))
            for value in (found.expected, found.low, found.high)
        )

    def _prices(
        self,
        data: dict[str, Any],
        connections: dict[str, GridConnection],
        ranges: dict[str, tuple[Contracts, Contracts]],
        now: datetime,
    ) -> list[Row]:
        """Return gap-free slots with (buying, selling) per connection.

        They go on to the last slot in which a connection has a price. A slot before it
        without any price stays in between: everything rests there. The first slot is
        always there, because what is used now is booked also without any price.
        """
        lists = self._coordinator.price_lists
        lookup, cost = data.get("transport_cost_lookup"), data.get("transport_cost")
        result: list[Row] = []
        last = 1
        for start, end, raw in self._timeline(data, now):
            transport = lists._transport(lookup, cost, start, now)
            sides = {}
            for key, connection in connections.items():
                buy = connection.contracts.buy_price(raw, transport, start)
                sell = connection.contracts.sell_price(raw, start)
                low, high = (
                    prices.buy_price(raw, transport, start)
                    for prices in ranges.get(key, (connection.contracts,) * 2)
                )
                sell = None if sell is None else max(0.0, sell)
                sides[key] = Paid(buy, sell, low, high)
            result.append((start, end, sides))
            if _has_price(sides):
                last = len(result)
        return result[:last]

    @staticmethod
    def _price_problem(prices: list[Row], now: datetime) -> str | None:
        """Return why there can be no plan with these prices, if so."""
        known = [row for row in prices if _has_price(row[2])]
        if not known:
            return "no price known now for any connection"
        ahead = sum((end - max(start, now) for start, end, _ in known), timedelta())
        if ahead < _LEAST_HORIZON:
            return "fewer than two hours of prices are known"
        return None

    def _timeline(
        self, data: dict[str, Any], now: datetime
    ) -> Iterator[tuple[datetime, datetime, float | None]]:
        """Return gap-free slots with the exchange price, None where that is missing.

        They go on to the end of the list, or of the day when the list stops halfway.
        Without a list, or with little left of it, to the end of tomorrow.
        """
        published = (
            data.get("nordpool_prices_today"),
            data.get("nordpool_prices_tomorrow"),
        )
        raw = self._coordinator.price_lists.parse_intervals(
            *published, now, lambda _slot, price, _start: price
        )
        listed = [slot for slot in raw if slot.end > now]
        step = timedelta(minutes=PRICE_INTERVAL_MINUTES)
        seconds = now.timestamp() // step.total_seconds() * step.total_seconds()
        start = datetime.fromtimestamp(seconds, timezone.utc)
        until = now
        if listed:
            until = listed[-1].end
            midnights = [_midnight(until, days) for days in (0, 1)]
            if all(abs(until - midnight) > _WHOLE_DAY for midnight in midnights):
                until = midnights[1]
            if listed[0].start <= now:
                start = listed[0].start
        if until - now < _LEAST_HORIZON:
            until = _midnight(now, 2)
        while start < until:
            if listed and listed[0].start == start:
                slot = listed.pop(0)
                yield start, slot.end, slot.price
                start = slot.end
                continue
            if listed and listed[0].start < start:
                listed = []  # slots over each other: the rest cannot be trusted
            end = min(start + step, until)
            if listed:
                end = min(end, listed[0].start)
            yield start, end, None
            start = end

    async def _async_refresh_history(
        self, connections: dict[str, GridConnection], now: datetime
    ) -> None:
        if self._history_at and now - self._history_at < _HISTORY_REFRESH:
            return
        smart = self._coordinator._smart_charging_planner
        price = self._coordinator.config.get(CONF_CURRENT_PRICE_ENTITY)
        sources: dict[str, tuple[str, ...]] = {
            key: (
                smart._load_entities()
                if key == MAIN_CONNECTION
                else tuple(
                    e
                    for e in (connection.load_entity or connection.grid_power_entity,)
                    if e
                )
            )
            for key, connection in connections.items()
        }
        wanted = {e for entities in sources.values() for e in entities} | {price}
        days = max(_HISTORY_DAYS, smart.setting(CONF_SMART_CHARGE_HISTORY_DAYS))
        if any(
            isinstance(contract.buy, MonthlyPrice) and contract.buy.follows_exchange
            for connection in connections.values()
            for contract in connection.contracts.contracts
        ):
            days = max(days, _MONTHS_DAYS)
        rows = await smart._async_read_statistics(
            {e for e in wanted if e}, now - timedelta(days=days), now
        )
        history = {"price": dict(rows.get(price) or [])}
        for key, entities in sources.items():
            series = [dict(rows.get(e) or []) for e in entities]
            hours = set.intersection(*(set(s) for s in series)) if series else set()
            turned = key != MAIN_CONNECTION and not connections[key].load_entity
            total = {hour: sum(s[hour] for s in series) for hour in hours}
            history[key] = {
                hour: (connections[key].import_w(watt) if turned else watt) / 1000
                for hour, watt in total.items()
            }
        self._history, self._history_at = history, now

    async def _with_future_price(
        self, bank: Bank, connections: dict[str, GridConnection], now: datetime
    ) -> Bank:
        """Value what is left by the usual prices, weighed by the use of each house."""
        smart = self._coordinator._smart_charging_planner
        first = now - timedelta(days=smart.setting(CONF_SMART_CHARGE_HISTORY_DAYS))
        rows = [(h, p) for h, p in self._history.get("price", {}).items() if h >= first]
        if len(rows) < _LEAST_PRICES:
            raise NotReady("not enough price history yet")
        worth = weight = 0.0
        for key, connection in connections.items():
            paid = []
            for hour, raw in rows:
                transport = self._coordinator._resolve_transport_cost(
                    None, hour, reference_now=now
                )
                price = connection.contracts.buy_price(raw, transport or 0.0, hour)
                if price is not None:
                    paid.append(price)
            if not paid:
                # A monthly price is only known for this month.
                price = connection.contracts.buy_price(rows[-1][1], 0.0, now)
                paid = [] if price is None else [price]
            use = self._history.get(key) or {}
            if not use:
                raise NotReady(f"no history of the use of {connection.name or key}")
            mean = max(0.05, fmean(use.values()))
            if paid:
                worth, weight = worth + mean * median(paid), weight + mean
        if not weight:
            raise NotReady("no usual price known")
        share = smart.setting(CONF_SMART_CHARGE_FUTURE_VALUE) / 100
        return replace(bank, future_price=worth / weight * share)

    def _account(
        self, keys: tuple[str, ...], bank: Bank, data: dict[str, Any], now: datetime
    ) -> BankAccount:
        """Return the account; it starts at the real level, of which the cost is unknown.

        Other connections or another way of sharing come with a reload, so with a new one.
        """
        if self.account is not None:
            return self.account
        level = main_battery_level(
            self._coordinator.config, data.get("battery_details")
        )
        if level is None:
            raise NotReady(f"no level of {main_battery(self._coordinator.config)}")
        self.account = BankAccount(keys, self.settings.get("sharing") is not False)
        self.account.set_energy(bank.capacity_kwh * level / 100, None)
        self.counting_since, self._first_tick = now, time.monotonic()
        return self.account

    def history_of(self, key: str) -> dict[datetime, float]:
        """Return the hourly use of a house (kW), as far as it is known."""
        return self._history.get(key) or {}

    # -- plan ---------------------------------------------------------------
    def _slots(
        self,
        data: dict[str, Any],
        connections: dict[str, GridConnection],
        limits: tuple[float, float],
        live: dict[str, Now],
        prices: list[Row],
        now: datetime,
    ) -> list[JointSlot]:
        smart = self._coordinator._smart_charging_planner
        for key, connection in connections.items():
            self._read_sun(key, connection, now)
        confidence = smart.setting(CONF_SMART_CHARGE_SOLAR_CONFIDENCE) / 100
        cars = self._car_plans(data)
        expected = {key: forecast(self._history[key], now) for key in connections}
        later = (self._charge.expected() / 1000, self._discharge.expected() / 1000)
        month = dt_util.as_local(now).month
        slots = []
        for number, (start, end, paid) in enumerate(prices):
            begin = max(start, now)
            hours = (end - begin).total_seconds() / 3600
            other_month = dt_util.as_local(start).month != month
            sides = []
            for key, connection in connections.items():
                usual = expected[key]
                here = live[key]
                load, solar, car = here.load, here.solar, here.car
                soon = start - now < _SOON
                if number:
                    load = usual(start) if usual else load
                    solar = smart._solar_kwh(begin, end, self._sun[key]) / hours
                    solar *= confidence
                    # Without a plan a charging car goes on for a while.
                    planned = cars.get(key)
                    if planned is not None:
                        car = planned.get(dt_util.as_utc(start), (0.0, 0.0))[0]
                    elif not soon:
                        car = 0.0
                usable = here.lost is None or not soon
                limit, peak = self._grid_limit(key, connection, data, other_month)
                price = paid[key]
                cost = self._peak_cost(key)
                sides.append(
                    SideSlot(
                        price.buy,
                        price.sell,
                        load,
                        solar,
                        car,
                        limit,
                        peak,
                        cost,
                        usable,
                        buy_low=price.low,
                        buy_high=price.high,
                    )
                )
            # Later slots count on the usual limit; in the next hour never on more
            # than is possible now.
            soon = start - now < _SOON
            charge, discharge = (
                (min(now_, mean) if number else now_) if soon else mean
                for now_, mean in zip(limits, later)
            )
            slots.append(JointSlot(hours, tuple(sides), charge, discharge))
        return slots

    def _read_sun(self, key: str, connection: GridConnection, now: datetime) -> None:
        """Keep the forecast per day; after midnight a sensor may still show the old."""
        today = dt_util.as_local(now).date()
        known = self._sun.setdefault(key, {})
        for old in [day for day in known if day < today]:
            del known[old]
        for day, entity_id in (
            (today, connection.solar_today_entity),
            (today + timedelta(days=1), connection.solar_tomorrow_entity),
        ):
            found = read(self._coordinator.hass, entity_id, None, None, now)
            if found.value is None or found.measured_at is None:
                continue
            if dt_util.as_local(found.measured_at).date() == today:
                known[day] = max(0.0, found.value)

    @staticmethod
    def _car_plans(data: dict[str, Any]) -> dict[str, dict[datetime, Any]]:
        """Return the planned car power per connection that has such a plan."""
        plans = {
            MAIN_CONNECTION: data.get("car_ready_plan") or {},
            **(data.get("connection_cars") or {}),
        }
        return {
            key: plan.get("slots") or {}
            for key, plan in plans.items()
            if plan.get("control")
        }

    def _grid_limit(
        self,
        key: str,
        connection: GridConnection,
        data: dict[str, Any],
        other_month: bool,
    ) -> tuple[float, float]:
        """Return the import limit for charging and the present month peak (kW)."""
        if key == MAIN_CONNECTION:
            measured = finite_number(data.get("monthly_grid_peak"))
        else:
            watched = (data.get("connections") or {}).get(key) or {}
            measured = finite_number(watched.get("month_peak_w"))
        base = float(connection.base_grid_setpoint)
        peak = max(base, 0.0 if other_month or measured is None else measured)
        limit = min(
            peak * DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN, float(connection.max_grid_power)
        )
        return limit / 1000, peak / 1000

    def _peak_cost(self, key: str) -> float:
        """Return what a kW more of month peak costs on a connection (€)."""
        if key == MAIN_CONNECTION:
            return max(0.0, finite_number(self.settings.get("main_peak_cost")) or 0.0)
        for item in settings_of(self._coordinator.config):
            if item["key"] == key:
                return max(0.0, finite_number(item.get("peak_cost")) or 0.0)
        return 0.0

    async def _async_plan(
        self,
        slots: list[JointSlot],
        bank: Bank,
        inverters: dict[str, Inverter],
        before: SitePlan | None,
    ) -> SitePlan:
        run = self._coordinator.hass.async_add_executor_job
        assert self.account is not None
        sides = tuple(inverters.values())
        privates = [state.private for state in self._states]
        levels = [self.private[state.key].energy for state in self._states]
        if before and len(before.private_modes) != len(privates):
            before = None
        if self.account.sharing:
            return await run(
                plan_site,
                self.account.energy,
                levels,
                slots,
                bank,
                sides,
                privates,
                before.modes if before else None,
                before.private_modes if before else None,
            )
        plans = []
        for k, key in enumerate(self.account.keys):
            mine = [n for n, private in enumerate(privates) if private.side == k]
            plans.append(
                await run(
                    plan_site,
                    self.account.energy_of(key),
                    [levels[n] for n in mine],
                    [_part(slot, k, len(sides)) for slot in slots],
                    _own(bank, len(sides)),
                    (sides[k],),
                    [replace(privates[n], side=0) for n in mine],
                    (before.modes[k],) if before else None,
                    tuple(before.private_modes[n] for n in mine) if before else None,
                )
            )
        return _together(plans, [private.side for private in privates])

    def _now_slot(
        self,
        hours: float,
        connections: dict[str, GridConnection],
        limits: tuple[float, float],
        live: dict[str, Now],
        paid: dict[str, Paid],
        data_limits: dict[str, tuple[float, float]],
    ) -> JointSlot:
        sides = []
        for key in connections:
            here = live[key]
            limit, peak = data_limits[key]
            sides.append(
                SideSlot(
                    paid[key].buy,
                    paid[key].sell,
                    here.load,
                    here.solar,
                    here.car,
                    limit,
                    peak,
                    0.0,
                    here.lost is None,
                    buy_low=paid[key].low,
                    buy_high=paid[key].high,
                )
            )
        return JointSlot(hours, tuple(sides), *limits)

    def _follow(
        self,
        now: datetime,
        data: dict[str, Any],
        connections: dict[str, GridConnection],
        inverters: dict[str, Inverter],
        bank: Bank,
        limits: tuple[float, float],
        live: dict[str, Now],
        prices: list[Row],
    ) -> None:
        """Move the shadow battery with the real use since the last time.

        It was used before this update, so it counts with the prices that were known at
        the last one: a price that came, went or changed since then only counts from now
        on. That list also holds the next slots, so what was used after a new price slot,
        day, month or year began is booked there.
        """
        tick, before = time.monotonic(), self._ticked
        # Never back: what is counted once does not count again.
        self._ticked = tick if before is None else max(tick, before)
        self._stepped_at = now
        grid = {
            key: self._grid_limit(key, connection, data, False)
            for key, connection in connections.items()
        }
        (old_prices, old_grid), self._last = self._last, (prices, grid)
        seen = (
            {key for key, here in live.items() if here.lost is None},
            {key for key in connections if self._meter_w(data, connections, key)[0]},
        )
        # Only the time between two readings counts. What was used while a sensor was
        # silent is not known, also not when it comes back.
        known, metered = (now_ & then for now_, then in zip(seen, self._seen))
        self._seen = seen
        live = {
            key: here if key in known else Now(lost=here.lost or "no reading before")
            for key, here in live.items()
        }
        if before is None or self.account is None:
            return
        plan = self._plan or self._resting(inverters)
        # The length is that of the clock that nobody can set. The time of day only
        # tells which prices and which day it belongs to.
        passed = timedelta(seconds=round(tick - before, 3))
        if not timedelta(0) < passed <= _LONGEST_STEP:
            return
        unknown = dict.fromkeys(connections, Paid(None, None))
        for start, end in _parts(now - passed, now, [*old_prices, *prices]):
            paid = _valid_at(old_prices, start) or {}  # not told: not known then
            limit = grid if start >= prices[0][0] else {**grid, **old_grid}
            part = (end - start).total_seconds() / 3600
            slot = self._now_slot(
                part, connections, limits, live, {**unknown, **paid}, limit
            )
            self._book(
                dt_util.as_local(start).date(),
                slot,
                self._flows(plan, slot, bank, inverters),
                data,
                connections,
                bank,
                [key in known for key in connections],
                metered,
            )

    @staticmethod
    def _meter_w(
        data: dict[str, Any], connections: dict[str, GridConnection], key: str
    ) -> tuple[bool, float]:
        """Return whether the meter of a connection is known, and its import (W)."""
        if key != MAIN_CONNECTION:
            watched = (data.get("connections") or {}).get(key) or {}
            meter = finite_number(watched.get("import_w"))
        elif (meter := finite_number(data.get("grid_power"))) is not None:
            meter = connections[key].import_w(meter)
        return meter is not None, meter or 0.0

    def _book(
        self,
        day: date,
        slot: JointSlot,
        flows: SiteFlows,
        data: dict[str, Any],
        connections: dict[str, GridConnection],
        bank: Bank,
        known: list[bool],
        metered: set[str],
    ) -> None:
        """Book a time within one price slot and one day."""
        assert self.account is not None
        hours = slot.hours
        paid = [(side.buy_price, side.sell_price) for side in slot.sides]
        price = dict(zip(connections, paid))
        self.account.step(
            day, hours, flows.shared, paid, bank.efficiency, bank.wear_cost, known
        )
        for state, flow in zip(self._states, flows.private):
            own = state.private.bank
            self.private[state.key].step(
                day,
                hours,
                [flow],
                [price[state.connection]],
                own.efficiency,
                own.wear_cost,
            )
        for key, connection in connections.items():
            there, meter = self._meter_w(data, connections, key)
            if not there or key not in metered:
                continue
            buy, sell = price[key]
            real = unknown = priced = 0.0
            for kwh, paid_ in (
                (max(0.0, meter) / 1000 * hours, buy),
                (-max(0.0, -meter) / 1000 * hours, sell),
            ):
                if paid_ is None:
                    unknown += abs(kwh)
                else:
                    real += kwh * paid_
                    priced += abs(kwh)
            self.account.add_measured(day, key, real, unknown, priced)

    def _peaks_left(
        self,
        data: dict[str, Any],
        connections: dict[str, GridConnection],
        inverters: dict[str, Inverter],
        bank: Bank,
        limits: tuple[float, float],
        live: dict[str, Now],
        paid: dict[str, Paid],
    ) -> dict[str, int]:
        """Return what is used above each limit and cannot be taken over now (W)."""
        grid = {
            key: self._grid_limit(key, connection, data, False)
            for key, connection in connections.items()
        }
        hours = PRICE_INTERVAL_MINUTES / 60  # so long it must be able to last
        slot = self._now_slot(hours, connections, limits, live, paid, grid)
        plan = self._plan or self._resting(inverters)
        flows = self._flows(plan, slot, bank, inverters)
        short = {k: round(f.short_kw * 1000) for k, f in zip(connections, flows.shared)}
        return {key: watt for key, watt in short.items() if watt}

    def _resting(self, inverters: Mapping[str, Inverter]) -> SitePlan:
        """Return what happens without a plan: a private battery does as it does alone."""
        count, own = len(inverters), len(self._states)
        return SitePlan((HOLD,) * count, (SERVE,) * own, True, (), (), 0.0)

    def _flows(
        self,
        plan: SitePlan,
        slot: JointSlot,
        bank: Bank,
        inverters: dict[str, Inverter],
    ) -> SiteFlows:
        """Return the flows of these modes with the energy that is there."""
        assert self.account is not None
        sides = tuple(inverters.values())
        privates = [state.private for state in self._states]
        levels = [self.private[state.key].energy for state in self._states]
        own = plan.private_modes
        if len(own) != len(privates):
            own = ("serve",) * len(privates)
        if self.account.sharing:
            return simulate_site(
                self.account.energy,
                levels,
                plan.modes,
                own,
                slot,
                bank,
                sides,
                privates,
                plan.private_first,
            )
        shared: list[Any] = []
        private: list[Any] = [None] * len(privates)
        for k, key in enumerate(self.account.keys):
            mine = [n for n, p in enumerate(privates) if p.side == k]
            step = simulate_site(
                self.account.energy_of(key),
                [levels[n] for n in mine],
                (plan.modes[k],),
                [own[n] for n in mine],
                _part(slot, k, len(sides)),
                _own(bank, len(sides)),
                (sides[k],),
                [replace(privates[n], side=0) for n in mine],
                plan.private_first,
            )
            shared += step.shared
            for n, flow in zip(mine, step.private):
                private[n] = flow
        return SiteFlows(0.0, tuple(shared), (), tuple(private), 0.0)

    # -- result -------------------------------------------------------------
    def _write_log(
        self,
        now: datetime,
        price: Row,
        live: dict[str, Now],
        limits: tuple[float, float],
        bank: Bank,
    ) -> None:
        assert self.account is not None and self._plan is not None
        self.log.append(
            {
                "at": now.isoformat(timespec="seconds"),
                "modes": dict(zip(self.account.keys, self._plan.modes)),
                "buy": {
                    key: None if paid.buy is None else round(paid.buy, 4)
                    for key, paid in price[2].items()
                },
                "load_kw": {key: round(here.load, 2) for key, here in live.items()},
                "level": round(100 * self.account.energy / bank.capacity_kwh, 1),
                "limits_kw": [round(limit, 2) for limit in limits],
            }
        )
        del self.log[:-_KEEP_LOG]

    def _result(
        self,
        bank: Bank,
        limits: tuple[float, float],
        connections: dict[str, GridConnection],
        live: dict[str, Now],
        prices: list[Row],
    ) -> dict[str, Any]:
        assert self.account is not None and self._plan is not None
        modes = dict(zip(connections, self._plan.modes))
        following = next(
            (
                (prices[n][0], row)
                for n, row in enumerate(self._plan.schedule)
                if row != self._plan.modes
            ),
            None,
        )
        without = [key for key, paid in prices[0][2].items() if paid.buy is None]
        # Its use is still known, and booked.
        gap = {
            "without_price": {
                key: {"load_w": round(live[key].load * 1000)} for key in without
            }
        }
        return {
            **self._account_result(),
            **(gap if without else {}),
            **self._short_result(),
            "state": "resting" if set(modes.values()) == {HOLD} else "active",
            "problem": "; ".join(
                [here.lost for here in live.values() if here.lost]
                + [f"no price known for {connections[k].name or k}" for k in without]
                + [
                    f"{connections[k].name or k} uses more than its import limit, "
                    "and no battery can take that over"
                    for k in self._short
                ]
                + [state.problem for state in self._states if state.problem]
            )
            or None,
            "modes": modes,
            "transfer": "charge" in modes.values() and "serve" in modes.values(),
            "level": round(100 * self.account.energy / bank.capacity_kwh, 1),
            "private": {
                state.key: {
                    "name": state.name,
                    "connection": state.connection,
                    "mode": mode if state.private.working else "off",
                    "level": round(
                        100
                        * self.private[state.key].energy
                        / state.private.bank.capacity_kwh,
                        1,
                    ),
                }
                for state, mode in zip(self._states, self._plan.private_modes)
            },
            "charge_limit_w": round(limits[0] * 1000),
            "discharge_limit_w": round(limits[1] * 1000),
            "next_change": (
                None
                if following is None
                else {
                    "at": dt_util.as_local(following[0]).isoformat(),
                    "modes": dict(zip(connections, following[1])),
                }
            ),
        }
