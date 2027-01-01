"""One connection without a price: it rests, the other goes on, nothing is invented."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner.bank_account import UNKNOWN, BankAccount
from custom_components.electricity_planner.contracts import (
    Contract,
    DynamicPrice,
    FixedPrice,
)
from custom_components.electricity_planner.joint_plan import (
    CHARGE,
    HOLD,
    SERVE,
    Bank,
    Inverter,
    JointSlot,
    SideFlow,
    SideSlot,
    possible_modes,
    simulate,
)
from custom_components.electricity_planner.site_plan import (
    REST,
    WATCH,
    Private,
    coarser,
    follow,
    plan_site,
    simulate_site,
)
from tests.test_coordinator import _base_config
from tests.test_extra_connections import SECOND
from tests.test_shared_plan import INVERTER, _own, _update, site  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

pytestmark = pytest.mark.usefixtures("unlocked")

E = 1e-6
BANK = Bank(30, 20, 95, 0.82, 0.02, 0.2, empty_soc=5)
UNIT = Inverter(3.5, 4.4, 0.018)
OWN = Bank(10, 5, 100, 0.9, 0.01, 0.2)


# -- the plan ---------------------------------------------------------------
def _side(buy, load, **more):
    return SideSlot(buy, None if buy is None else 0.03, load, **more)


def _nights(rng, count=24, hours=1.0):
    """Random slots of one house with a known price."""
    return [
        JointSlot(
            hours,
            (
                _side(
                    rng.uniform(0.05, 0.6),
                    rng.uniform(0.1, 3),
                    solar_kw=rng.choice([0, 0, rng.uniform(0, 5)]),
                    car_kw=rng.choice([0, 0, 0, 3]),
                    grid_limit_kw=5,
                    peak_kw=4,
                    peak_cost=rng.choice([0, 0.5]),
                ),
            ),
            rng.uniform(1, 7),
            rng.uniform(1, 8),
        )
        for _ in range(count)
    ]


def _beside(rng, slots, place, **more):
    """The same slots with a second house without a price, below its own limit."""
    result = []
    for slot in slots:
        other = _side(
            None, rng.uniform(0, 4), solar_kw=rng.choice([0, 3]), grid_limit_kw=5
        )
        sides = list(slot.sides)
        sides.insert(place, replace(other, **more))
        result.append(replace(slot, sides=tuple(sides)))
    return result


@pytest.mark.parametrize("place", [0, 1])
@pytest.mark.parametrize("battery", [None, "priced", "unpriced"])
def test_the_other_house_gets_the_plan_it_would_have_alone(place, battery):
    """Same modes, same flows, same energy; with and without private batteries."""
    rng = random.Random(5 + place)
    used = set()
    for turn in range(25):
        alone = _nights(rng, rng.choice([6, 24]))
        both = _beside(rng, alone, place)
        energy = rng.uniform(2, 29)
        one, two, levels = [], [], []
        if battery:
            control = rng.choice([WATCH, REST])
            private = Private(0, OWN, Inverter(3, 3), control)
            levels = [rng.uniform(1, 9)]
            if battery == "priced":
                one, two = [private], [replace(private, side=1 - place)]
            else:
                two = [replace(private, side=place)]
        mine = plan_site(energy, levels if one else [], alone, BANK, (UNIT,), one)
        joint = plan_site(energy, levels, both, BANK, (UNIT, UNIT), two)
        assert [(row[1 - place],) for row in joint.schedule] == list(mine.schedule)
        assert {row[place] for row in joint.schedule} == {HOLD}
        flows = [
            follow(
                energy,
                levels if who else [],
                plan.schedule,
                plan.private_schedule,
                slots,
                BANK,
                (UNIT,) * len(slots[0].sides),
                who,
                plan.private_first,
            )[1]
            for plan, slots, who in ((mine, alone, one), (joint, both, two))
        ]
        for before, after in zip(*flows):
            assert after.shared[1 - place] == before.shared[0]
            assert after.energy == pytest.approx(before.energy)
            resting = after.shared[place]
            assert resting.grid_charge_kw == resting.discharge_kw == 0
            assert resting.solar_charge_kw == 0
        used |= {mode for row in mine.schedule for mode in row}
        assert turn or joint.modes[place] == HOLD
    assert used == {CHARGE, SERVE, HOLD}  # the comparison saw every mode


def _gaps(rng, slots):
    """Two houses; prices are missing here and there, never of both."""
    result = []
    for slot in slots:
        sides = [
            _side(
                rng.uniform(0.05, 0.6),
                rng.choice([rng.uniform(0, 3), 7]),
                solar_kw=rng.choice([0, 0, 4]),
                car_kw=rng.choice([0, 0, 3]),
                grid_limit_kw=rng.choice([3, 5]),
                peak_kw=4,
            )
            for _ in range(2)
        ]
        if (gone := rng.choice([None, 0, 1])) is not None:
            sides[gone] = replace(sides[gone], buy_price=None, sell_price=None)
        result.append(replace(slot, sides=tuple(sides)))
    return result


def test_power_level_and_peaks_stay_safe_with_gaps():
    """Random gaps and deliberately wrong wishes: every limit holds."""
    rng, peaks = random.Random(8), 0
    for _ in range(1500):
        (slot,) = _gaps(rng, _nights(rng, 1, rng.choice([0.25, 1.0])))
        energy = rng.uniform(0, 30)
        wish = [rng.choice((CHARGE, SERVE, HOLD)) for _ in range(2)]
        step = simulate_site(energy, [], wish, [], slot, BANK, (UNIT, UNIT), [])
        into = sum(f.grid_charge_kw + f.solar_charge_kw for f in step.shared)
        out = sum(f.discharge_kw for f in step.shared)
        assert into <= slot.max_charge_kw + E and out <= slot.max_discharge_kw + E
        assert min(energy, 30 * 0.05) - E <= step.energy <= 30
        for side, flow in zip(slot.sides, step.shared):
            assert flow.grid_charge_kw + flow.solar_charge_kw <= 3.5 + E
            assert flow.discharge_kw <= 4.4 + E
            if side.buy_price is not None:
                continue
            assert flow.grid_charge_kw == flow.solar_charge_kw == 0
            net = side.load_kw - side.solar_kw
            meter = net + side.car_kw + UNIT.standby_kw
            over = max(0.0, min(net, meter - side.grid_limit_kw))
            assert flow.discharge_kw <= over + E
            peaks += flow.discharge_kw > 0
    assert peaks > 50
    for _ in range(12):
        slots = _gaps(rng, _nights(rng, 24))
        plan = plan_site(15, [], slots, BANK, (UNIT, UNIT))
        for modes, slot in zip(plan.schedule, slots):
            for mode, side in zip(modes, slot.sides):
                assert side.buy_price is not None or mode == HOLD


@pytest.mark.parametrize("place", [0, 1])
def test_a_load_peak_is_still_taken_over(place):
    """The limit of the meter does not depend on a price; nothing else is given."""
    high = _side(None, 6, grid_limit_kw=4)
    other = _side(0.5, 1, grid_limit_kw=4)
    sides = [other, other]
    sides[place] = high
    slot = JointSlot(1, tuple(sides), 7, 8)
    _energy, flows, _cost = simulate(20, (HOLD, HOLD), slot, BANK, (UNIT, UNIT))
    # With the 18 W that the inverter uses itself.
    assert flows[place].discharge_kw == pytest.approx(2.018)
    assert flows[place].import_kw == pytest.approx(4)
    assert flows[1 - place].discharge_kw == 0
    # The house with a price comes first when there is not enough for both peaks.
    sides[1 - place] = replace(other, load_kw=6)
    slot = JointSlot(1, tuple(sides), 7, 2.5)
    _energy, flows, _cost = simulate(20, (HOLD, HOLD), slot, BANK, (UNIT, UNIT))
    assert flows[1 - place].discharge_kw == pytest.approx(2.018)
    assert flows[place].discharge_kw == pytest.approx(2.5 - 2.018)


def test_nothing_is_bought_to_feed_a_peak_without_a_price():
    """Nobody can tell that such a transfer pays."""
    slot = JointSlot(
        1, (_side(0.05, 0.5, grid_limit_kw=5), _side(None, 6, grid_limit_kw=4)), 7, 8
    )
    _energy, flows, _cost = simulate(20, (CHARGE, HOLD), slot, BANK, (UNIT, UNIT))
    assert flows[0].grid_charge_kw == 0
    assert flows[1].discharge_kw == pytest.approx(2.018)


def test_only_the_missing_hours_are_treated_so():
    """Dear, then a gap of the second house, then dear again: it is served around it."""
    full = JointSlot(1, (_side(0.1, 0.5), _side(0.6, 1)), 7, 8)
    gap = replace(full, sides=(full.sides[0], _side(None, 1)))
    slots = [full] * 3 + [gap] * 3 + [full] * 3
    plan = plan_site(29, [], slots, BANK, (UNIT, UNIT))
    assert [row[1] for row in plan.schedule] == [SERVE] * 3 + [HOLD] * 3 + [SERVE] * 3


def test_hours_with_and_without_a_price_are_not_mixed():
    known = JointSlot(0.25, (_side(0.1, 1), _side(0.3, 1)), 7, 8)
    gap = replace(known, sides=(known.sides[0], _side(None, 1)))
    slots = [known] * 10 + [gap] * 6
    joined = coarser(slots)
    assert sum(count for count, _slot in joined) == len(slots)
    prices = [slot.sides[1].buy_price for _count, slot in joined]
    assert prices == [pytest.approx(0.3)] * 9 + [None] * 2


@pytest.mark.parametrize("control", [WATCH, REST, "charge", "setpoint"])
def test_a_private_battery_without_a_price_serves_its_house(control):
    """It does as it does alone: serve, take its sun, buy nothing."""
    private = Private(1, OWN, Inverter(3, 3), control)
    night = JointSlot(1, (_side(0.2, 1), _side(None, 1)), 7, 8)
    noon = replace(night, sides=(night.sides[0], _side(None, 1, solar_kw=3)))
    slots = [noon, night, night]
    plan = plan_site(15, [5], slots, BANK, (UNIT, UNIT), [private])
    assert set(plan.private_schedule) == {(SERVE,)}
    _cost, flows = follow(
        15,
        [5],
        plan.schedule,
        plan.private_schedule,
        slots,
        BANK,
        (UNIT, UNIT),
        [private],
        plan.private_first,
    )
    assert flows[0].private[0].solar_charge_kw == pytest.approx(2 - 0.018)
    assert all(step.private[0].grid_charge_kw == 0 for step in flows)
    assert flows[1].private[0].discharge_kw == pytest.approx(1)
    assert flows[1].shared[1].import_kw == pytest.approx(0.018)


@pytest.mark.parametrize("wish", [CHARGE, SERVE])
def test_a_wrong_wish_does_nothing_without_a_price(wish):
    """Each layer refuses it by itself."""
    slot = JointSlot(1, (_side(0.2, 1), _side(None, 1, grid_limit_kw=5)), 7, 8)
    assert all(modes[1] == HOLD for modes in possible_modes(slot, BANK))
    after, flows, _cost = simulate(15, (HOLD, wish), slot, BANK, (UNIT, UNIT))
    assert after == 15 and flows[1].import_kw == pytest.approx(1.018)
    # The private battery there is not told to rest for a charge that does not come.
    private = Private(1, OWN, Inverter(3, 3), REST)
    step = simulate_site(
        15, [5], (HOLD, wish), (SERVE,), slot, BANK, (UNIT, UNIT), [private]
    )
    assert step.energy == 15
    assert step.private[0].discharge_kw == pytest.approx(1)


def test_a_private_battery_does_not_rush_before_a_gap():
    """What it gives in the gap is not worthless: no reason to empty it cheaply."""
    private = Private(1, replace(OWN, wear_cost=0), Inverter(3, 3), REST)
    cheap = JointSlot(1, (_side(0.3, 1), _side(0.05, 2)), 0, 0)
    gap = replace(cheap, sides=(cheap.sides[0], _side(None, 3)))
    plan = plan_site(6, [6], [cheap, cheap, gap, gap], BANK, (UNIT, UNIT), [private])
    assert [row[0] for row in plan.private_schedule] == [HOLD, HOLD, SERVE, SERVE]


def test_sun_of_unknown_worth_stays_out_of_the_shared_battery():
    """A fixed contract that sells at the exchange price, without that price."""
    sun = SideSlot(0.3, None, 0.5, solar_kw=3)
    slot = JointSlot(1, (sun, _side(0.3, 1)), 7, 8)
    for modes in possible_modes(slot, BANK):
        _energy, flows, _cost = simulate(10, modes, slot, BANK, (UNIT, UNIT))
        assert flows[0].solar_charge_kw == 0
        assert flows[0].export_kw == pytest.approx(2.5 - 0.018)


# -- prices without the exchange --------------------------------------------
def test_which_contract_needs_the_exchange_price():
    when = datetime(2026, 12, 16, 11, tzinfo=timezone.utc)
    hourly = Contract(DynamicPrice(1, 0.01), 1.06, 1, 0)
    fixed = Contract(FixedPrice(0.2), 1.06, 0, 0.04)
    assert hourly.buy_price(None, 0.1, when) is None
    assert hourly.sell_price(None) is None
    assert fixed.buy_price(None, 0.1, when) == pytest.approx(0.318)
    assert fixed.sell_price(None) == fixed.sell_price(0.5) == 0.04


# -- the cost ---------------------------------------------------------------
DAY = date(2026, 12, 15)
KNOWN = (0.3, 0.05)


def _flow(grid=0.0, sun=0.0, out=0.0, buys=0.0, sells=0.0):
    return SideFlow(grid, sun, out, buys, sells)


@pytest.mark.parametrize("place", [0, 1])
def test_the_kwh_are_booked_and_the_cost_is_marked(place):
    """The gap of one house leaves the cost of the other one exact."""
    account, whole = BankAccount(["a", "b"]), BankAccount(["a", "b"])
    flows = [_flow(buys=1.5), _flow(buys=1.5)]
    flows[1 - place] = _flow(grid=2, buys=3)
    prices = [KNOWN, KNOWN]
    prices[place] = (None, None)
    for book in (account, whole):
        book.set_energy(10, 0.2)
    account.step(DAY, 1, flows, prices, 0.81, 0.02)
    whole.step(DAY, 1, flows, [KNOWN] * 2, 0.81, 0.02)
    gone, good = ("a", "b")[place], ("a", "b")[1 - place]
    totals, exact = account.totals("2026"), whole.totals("2026")
    assert totals[good] == exact[good]
    assert totals[gone]["bought_kwh"] == 1.5 and totals[gone]["bought_eur"] == 0
    assert totals[gone]["bought_unknown_kwh"] == 1.5
    assert totals[gone]["house_unknown_kwh"] == 1.5
    assert account.stock == whole.stock and account.unknown == {"all": 0}


@pytest.mark.parametrize("sharing", [True, False])
def test_the_energy_in_the_battery_keeps_its_cost_and_owner(sharing):
    account = BankAccount(["a", "b"], sharing)
    account.set_energy(20, 0.25)
    before = {name: list(stock) for name, stock in account.stock.items()}
    account.step(DAY, 1, [_flow(buys=2)] * 2, [KNOWN, (None, None)], 0.81, 0.02)
    assert account.stock == before
    # A load peak of the house without a price costs what the energy had cost.
    account.step(DAY, 1, [_flow(), _flow(out=0.9)], [KNOWN, (None, None)], 0.81, 0.02)
    row = account.totals("2026")["b"]
    assert row["house_eur"] == pytest.approx(1 * 0.25 + 1 * 0.02)
    assert row["house_unknown_kwh"] == 2  # only what came from the grid


def test_sun_without_a_price_makes_a_private_stock_partly_unknown():
    account = BankAccount(["a"])
    account.set_energy(3, 0.2)
    account.step(DAY, 1, [_flow(sun=1)], [(None, None)], 1, 0)
    assert account.stock["all"] == pytest.approx([4, 0.6])
    assert account.unknown["all"] == pytest.approx(1)
    account.step(DAY, 1, [_flow(out=2)], [KNOWN], 1, 0)
    row = account.totals("2026")["a"]
    assert row["house_eur"] == pytest.approx(0.3)
    assert row["house_unknown_kwh"] == pytest.approx(1 + 0.5)
    account.set_energy(1, 0.2)  # a loss takes its part of both
    assert account.stock["all"] == pytest.approx([1, 0.15])
    assert account.unknown["all"] == pytest.approx(0.25)
    account.step(DAY, 1, [_flow(out=0.9985)], [KNOWN], 1, 0)
    # The last trace goes to this house. No euro and no kWh is made up for it.
    assert account.unknown["all"] == 0
    assert account.stock["all"] == pytest.approx([0.0015, 0.15 * 0.0015])
    row = account.totals("2026")["a"]
    assert row["house_unknown_kwh"] == pytest.approx(1 + 0.5 + 0.25)


# -- the whole planner ------------------------------------------------------
# 15:07 in Brussels: both days of the exchange are published.
START = datetime(2026, 12, 15, 14, 7, tzinfo=timezone.utc)
STEP = 30
COSTS = {"grid_day": 0.1, "vat": 1.0}
WHOLE = {"type": "sensor", "price_entity": "sensor.two_price"}
HOURLY = {"type": "dynamic", "multiplier": 1.0, "offset": 0.0, **COSTS}
MONTHLY = {"type": "monthly", "price_entity": "sensor.two_price", **COSTS}
DAY_NIGHT = {"type": "day_night", "day": 0.6, "night": 0.2, **COSTS}
FIXED = {"type": "fixed", "day": 0.5, **COSTS}


class Site:
    """Two houses on one battery; the exchange list and a price sensor can go."""

    def __init__(self, hass, freezer):
        self.hass, self.freezer = hass, freezer
        # Hours of the list that are there, counted from today's midnight.
        self.listed = (0, 48)

    async def prices(self, _coordinator, _entry, day):
        first = dt_util.start_of_local_day() + timedelta(days=day == "tomorrow")
        base = 24 if day == "tomorrow" else 0
        rows = []
        for number in range(96):
            hour = base + number / 4
            if self.listed and self.listed[0] <= hour < self.listed[1]:
                start = first + timedelta(minutes=15 * number)
                dear = time(7) <= start.time() < time(21)
                rows.append(
                    {
                        "start": start.isoformat(),
                        "end": (start + timedelta(minutes=15)).isoformat(),
                        "price": 400.0 if dear else 50.0,
                    }
                )
        return {"BE": rows} if rows else None

    def price_two(self, value):
        unit = {"unit_of_measurement": "EUR/kWh"}
        self.hass.states.async_set("sensor.two_price", value, unit)

    async def begin(self, contract, *batteries, extra=None, known_cost=True, **shared):
        second = {**SECOND, **INVERTER, "contracts": [contract], **(extra or {})}
        entry = MockConfigEntry(
            domain=c.DOMAIN,
            title="Electricity Planner",
            version=24,
            data={
                **_base_config(),
                c.CONF_NORDPOOL_CONFIG_ENTRY: "nordpool",
                c.CONF_GRID_POWER_ENTITY: "sensor.main_meter",
                c.CONF_EXTRA_CONNECTIONS: [second],
                c.CONF_SHARED_BATTERY: shared,
                c.CONF_BATTERY_CAPACITIES: {
                    "sensor.battery_soc_1": 30,
                    "sensor.battery_soc_2": 10,
                },
            },
        )
        entry.add_to_hass(self.hass)
        assert await self.hass.config_entries.async_setup(entry.entry_id)
        await self.hass.async_block_till_done(wait_background_tasks=True)
        self.entry = entry
        self.coordinator = self.hass.data[c.DOMAIN][entry.entry_id]
        self.plan = self.coordinator.shared_plan
        self.coordinator.config[c.CONF_PRIVATE_BATTERIES] = list(batteries)
        self.plan._plan_key = None
        self.seen = []
        real = self.plan._async_plan

        async def keep(slots, *args):
            self.seen.append(slots)
            return await real(slots, *args)

        self.plan._async_plan = keep
        result = await self.next()
        if known_cost:
            # Of the energy at the start nobody knows the cost. For what is tested here
            # it has one; ``test_in_memory.py`` is about the start itself.
            for account in (self.plan.account, *self.plan.private.values()):
                for name, stock in account.stock.items():
                    stock[1], account.unknown[name] = stock[0] * 0.2, 0.0
                for rows in account.days.values():
                    for row in rows.values():
                        row["house_unknown_kwh"] = 0.0
        return result

    def meter_one(self):
        """The first meter takes 700 W; import is below zero there."""
        unit = {"unit_of_measurement": "W"}
        self.hass.states.async_set("sensor.main_meter", "-700", unit, force_update=True)

    async def next(self, seconds=STEP):
        self.meter_one()
        return await _update(self.hass, self.coordinator, self.freezer, seconds)

    def row(self, key):
        """What is booked until now, without rounding."""
        return dict(self.plan.account.totals("20")[key])


@pytest.fixture
async def here(freezer, site, monkeypatch, unlocked):  # noqa: F811
    await site.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(START)
    made = Site(site, freezer)

    async def prices(coordinator, entry, day):
        return await made.prices(coordinator, entry, day)

    monkeypatch.setattr(
        "custom_components.electricity_planner.coordinator."
        "ElectricityPlannerCoordinator._fetch_nordpool_prices",
        prices,
    )
    made.price_two("0.60")
    made.meter_one()
    for name in ("sensor.battery_soc_1", "sensor.battery_soc_2"):
        site.states.async_set(name, "90")
    return made


def _lose(here, which):
    """Take the price of the first or the second house; return (without, with)."""
    if which == "main":
        here.listed = None
        return "main", "annex"
    here.price_two("unavailable")
    return "annex", "main"


def _give_back(here):
    here.listed = (0, 48)
    here.price_two("0.60")


NAMES = {"main": "main", "annex": "Annex"}


@pytest.mark.parametrize("which", ["main", "annex"])
async def test_the_other_connection_goes_on(here, which):
    before = await here.begin(WHOLE)
    assert before["problem"] is None and set(before["modes"].values()) == {SERVE}
    assert "without_price" not in before
    gone, good = _lose(here, which)
    result = await here.next()
    assert result["state"] == "active"
    assert result["modes"] == {gone: HOLD, good: SERVE}
    assert result["problem"] == f"no price known for {NAMES[gone]}"
    # Its use is still known and shown, and its inverter still counts.
    load = round(here.plan._live(here.coordinator.data, *_now(here))[gone].load * 1000)
    assert load > 0 and result["without_price"] == {gone: {"load_w": load}}
    assert result["discharge_limit_w"] == before["discharge_limit_w"]
    number = ["main", "annex"].index(gone)
    for slot in here.seen[-1]:
        assert slot.sides[number].buy_price is None
        assert slot.sides[1 - number].buy_price is not None
    assert here.plan.log[-1]["buy"][gone] is None
    shown = here.hass.states.get("sensor.electricity_planner_shared_battery_plan")
    await here.next()
    shown = here.hass.states.get("sensor.electricity_planner_shared_battery_plan")
    assert shown.state == "active" and gone in shown.attributes["without_price"]


def _now(here):
    plan = here.plan
    return plan._connections(plan._members()), dt_util.utcnow()


@pytest.mark.parametrize("contract", [FIXED, DAY_NIGHT, MONTHLY, WHOLE])
async def test_every_contract_without_the_exchange_goes_on(here, contract):
    """The first house is hourly; the list is late."""
    await here.begin(contract)
    here.listed = None
    result = await here.next()
    assert result["modes"]["main"] == HOLD and result["modes"]["annex"] == SERVE
    slots = here.seen[-1]
    # To the end of tomorrow, as long as there is no list.
    assert sum(slot.hours for slot in slots) == pytest.approx(
        (datetime(2026, 12, 16, 23, tzinfo=timezone.utc) - dt_util.utcnow()).seconds
        / 3600
        + 24
    )


@pytest.mark.parametrize("which", ["main", "annex"])
async def test_the_kwh_count_and_the_cost_is_unknown(here, which):
    """Nothing is added to the amounts of that house, and both totals are marked."""
    await here.begin(WHOLE)
    await here.next()
    gone, good = _lose(here, which)
    await here.next()
    first = {key: here.row(key) for key in (gone, good)}
    stock = list(here.plan.account.stock["all"])
    for _ in range(4):
        result = await here.next()
    rows = {key: here.row(key) for key in (gone, good)}
    bought = rows[gone]["bought_kwh"] - first[gone]["bought_kwh"]
    assert bought > 0
    for field in UNKNOWN:
        assert rows[gone][field] == first[gone][field]
    assert rows[gone]["bought_unknown_kwh"] - first[gone][
        "bought_unknown_kwh"
    ] == pytest.approx(bought)
    assert rows[gone]["measured_unknown_kwh"] > first[gone]["measured_unknown_kwh"]
    # The other house: served, at what the energy had cost, and without any mark.
    assert rows[good]["house_eur"] > first[good]["house_eur"]
    assert all(rows[good][field] == 0 for field in UNKNOWN.values())
    kwh, eur = here.plan.account.stock["all"]
    assert kwh < stock[0] and eur / kwh == pytest.approx(stock[1] / stock[0])
    for period in ("today", "month"):
        shown = result[period][gone]
        assert {"bought_eur", "house_eur", "measured_eur"} <= set(shown["incomplete"])
        assert shown["bought_unknown_kwh"] > 0
        assert "incomplete" not in result[period][good]
        assert not set(UNKNOWN.values()) & set(result[period][good])


async def test_an_amount_without_any_known_part_is_not_zero(here):
    here.price_two("unavailable")
    await here.begin(WHOLE)
    for _ in range(3):
        result = await here.next()
    shown = result["today"]["annex"]
    assert shown["bought_kwh"] > 0
    assert shown["bought_eur"] is None and shown["house_eur"] is None
    assert result["today"]["main"]["house_eur"] is not None


@pytest.mark.parametrize("which", ["main", "annex"])
async def test_the_price_comes_back(here, which):
    """A normal plan at the next update, it stays so, and the gap is booked once."""
    await here.begin(WHOLE)
    await here.next()
    gone, _good = _lose(here, which)
    for _ in range(4):
        await here.next()
    gap = here.row(gone)
    plans = len(here.seen)
    _give_back(here)
    result = await here.next()
    assert len(here.seen) == plans + 1
    assert result["problem"] is None and "without_price" not in result
    assert set(result["modes"].values()) == {SERVE}
    after = here.row(gone)
    seconds = STEP / 3600
    # Only the use since the last update is new. The price was not there yet then.
    bought = after["bought_kwh"] - gap["bought_kwh"]
    assert 0 < bought < 1.5 * seconds
    assert after["bought_unknown_kwh"] - gap["bought_unknown_kwh"] == (
        pytest.approx(bought)
    )
    assert after["bought_eur"] == gap["bought_eur"]
    modes = [(await here.next())["modes"] for _ in range(5)]
    assert all(mode == result["modes"] for mode in modes)
    assert len(here.seen) == plans + 1  # 15:07 to 15:14: no other reason to plan
    for field in UNKNOWN.values():
        assert here.row(gone)[field] == after[field]


async def test_a_forced_rest_is_no_choice_to_hold_on_to(here):
    """Without the gap the plan gets the same last modes, also of a private battery."""
    battery = _own(here.hass, "luna", "annex", "hold")
    await here.begin(WHOLE, battery)
    plan = here.plan
    plan._chosen = {("shared", "main"): HOLD, ("shared", "annex"): SERVE}
    plan._chosen["private", "luna"] = HOLD
    here.price_two("unavailable")
    await here.next()
    assert plan._plan.modes[1] == HOLD and plan._plan.private_modes == (SERVE,)
    before = plan._before(plan._plan, ("main", "annex"))
    assert before.modes[1] == SERVE and before.private_modes == (HOLD,)
    assert plan._chosen["shared", "main"] == plan._plan.modes[0]


async def test_a_short_gap_does_not_make_the_plan_jump(here):
    """Gone for one update, again and again: the other house never changes."""
    await here.begin(WHOLE)
    for number in range(12):
        here.price_two("unavailable" if number % 2 else "0.60")
        result = await here.next()
        assert result["modes"]["main"] == SERVE
        assert result["modes"]["annex"] == (HOLD if number % 2 else SERVE)
    # Six gaps. Each counts from the update that saw it, so the last one is still open.
    for gaps in (5, 6):
        row = here.row("annex")
        expected = gaps * 0.818 * STEP / 3600
        assert row["bought_unknown_kwh"] == pytest.approx(expected, rel=0.01)
        await here.next()


@pytest.mark.parametrize("contract", [WHOLE, HOURLY])
async def test_both_without_a_price(here, contract):
    """No plan and a clear reason; what is used is still booked, as unknown."""
    await here.begin(contract)
    await here.next()
    here.listed = None
    here.price_two("unavailable")
    await here.next()
    level, before = here.plan.account.energy, here.row("annex")
    for _ in range(3):
        result = await here.next()
    assert result["state"] == "waiting" and "modes" not in result
    assert result["problem"] == "no price known now for any connection"
    assert here.plan.account.energy == level
    after = here.row("annex")
    used = after["bought_kwh"] - before["bought_kwh"]
    assert used == pytest.approx(3 * 0.818 * STEP / 3600, rel=0.01)
    assert after["bought_unknown_kwh"] - before["bought_unknown_kwh"] == (
        pytest.approx(used)
    )
    assert {"bought_eur", "house_eur"} <= set(result["today"]["main"]["incomplete"])
    _give_back(here)
    result = await here.next()
    assert result["problem"] is None and set(result["modes"].values()) == {SERVE}


async def test_both_gone_one_after_the_other(here):
    await here.begin(WHOLE)
    here.listed = None
    assert (await here.next())["modes"] == {"main": HOLD, "annex": SERVE}
    here.price_two("unavailable")
    assert (await here.next())["state"] == "waiting"
    here.listed = (0, 48)
    assert (await here.next())["modes"] == {"main": SERVE, "annex": HOLD}


async def test_a_list_of_only_a_part(here):
    """The list stops at 18:00: until then a normal plan, then only the other house."""
    here.listed = (0, 18)
    result = await here.begin(FIXED)
    assert result["problem"] is None and set(result["modes"].values()) == {SERVE}
    known = [slot.sides[0].buy_price is not None for slot in here.seen[-1]]
    # From 15:00 to 18:00 in quarters; the rest of the day without a price.
    assert known == [True] * 12 + [False] * 24
    assert all(slot.sides[1].buy_price is not None for slot in here.seen[-1])
    modes = [row[0] for row in here.plan._plan.schedule]
    assert set(modes[12:]) == {HOLD}
    # The rest comes: a new plan at once, and nothing was booked as unknown.
    plans = len(here.seen)
    here.listed = (0, 48)
    assert (await here.next())["problem"] is None
    assert len(here.seen) == plans + 1
    assert all(slot.sides[0].buy_price is not None for slot in here.seen[-1])
    assert all(here.row("main")[field] == 0 for field in UNKNOWN.values())


async def test_a_hole_in_the_list(here):
    """The hours after the hole count again."""
    here.listed = (18, 48)
    result = await here.begin(FIXED)
    assert result["modes"] == {"main": HOLD, "annex": SERVE}
    known = [slot.sides[0].buy_price is not None for slot in here.seen[-1]]
    assert known == [False] * 12 + [True] * 120


async def test_the_normal_morning_does_not_look_further_than_the_list(here):
    """Tomorrow is not published yet: that is no gap."""
    here.listed = (0, 24)
    result = await here.begin(FIXED)
    assert result["problem"] is None
    assert len(here.seen[-1]) == 36
    assert all(side.buy_price is not None for s in here.seen[-1] for side in s.sides)


async def test_the_list_of_tomorrow_stays_away(here):
    """At 23:07 one hour of the list is left: the other house plans on."""
    here.listed = (0, 24)
    here.freezer.move_to(START + timedelta(hours=8))
    result = await here.begin(FIXED)
    assert result["problem"] is None
    known = [slot.sides[0].buy_price is not None for slot in here.seen[-1]]
    assert known == [True] * 4 + [False] * 96


async def test_too_few_prices_of_both_still_wait(here):
    here.listed = (0, 24)
    here.freezer.move_to(START + timedelta(hours=8))
    result = await here.begin(HOURLY)
    assert result["state"] == "waiting"
    assert result["problem"] == "fewer than two hours of prices are known"


async def test_a_contract_that_ends_leaves_the_other_alone(here):
    """Until midnight both, after it only the first house."""
    result = await here.begin({**FIXED, "last_day": "2026-12-15"})
    assert result["problem"] is None
    known = [slot.sides[1].buy_price is not None for slot in here.seen[-1]]
    assert known == [True] * 36 + [False] * 96


@pytest.mark.parametrize("which", ["main", "annex"])
@pytest.mark.parametrize("sharing", [True, False])
async def test_the_energy_keeps_its_owner(here, which, sharing):
    """Without sharing the part of the house without a price stays untouched."""
    await here.begin(WHOLE, sharing=sharing)
    account = here.plan.account
    gone, good = _lose(here, which)
    await here.next()
    before = {name: list(stock) for name, stock in account.stock.items()}
    for _ in range(3):
        result = await here.next()
    assert here.plan.account is account
    assert result["modes"] == {gone: HOLD, good: SERVE}
    if sharing:
        assert account.stock["all"][0] < before["all"][0]
    else:
        assert account.stock[gone] == before[gone]
        assert account.stock[good][0] < before[good][0]


@pytest.mark.parametrize("control", ["watch", "hold", "charge"])
async def test_a_private_battery_in_the_second_house(here, control):
    """It goes on by itself, buys nothing, and is never charged by the shared one."""
    battery = _own(here.hass, "luna", "annex", control)
    await here.begin(WHOLE, battery)
    here.price_two("unavailable")
    await here.next()
    before = here.row("annex"), here.plan.private["luna"].totals("20")["annex"]
    for _ in range(4):
        result = await here.next()
    assert result["modes"] == {"main": SERVE, "annex": HOLD}
    assert result["private"]["luna"]["mode"] == SERVE
    own = here.plan.private["luna"].totals("20")["annex"]
    hours = 4 * STEP / 3600
    given = own["from_battery_kwh"] - before[1]["from_battery_kwh"]
    assert given == pytest.approx(0.8 * hours, rel=0.01)
    assert own["into_battery_kwh"] == before[1]["into_battery_kwh"]
    # Only the use of the inverter itself comes from the grid.
    bought = here.row("annex")["bought_kwh"] - before[0]["bought_kwh"]
    assert bought == pytest.approx(0.018 * hours, rel=0.01)
    # What the battery gave has a known cost; what the grid gave has not.
    assert own["house_eur"] > before[1]["house_eur"] and own["house_unknown_kwh"] == 0
    assert "house_eur" in result["today"]["annex"]["incomplete"]


async def test_the_mark_of_a_private_battery_counts_for_its_house(here):
    """Energy of unknown cost from the own battery, after the price came back."""
    await here.begin(WHOLE, _own(here.hass, "luna", "annex", "hold"))
    own = here.plan.private["luna"]
    own.step(dt_util.now().date(), 1, [_flow(sun=2)], [(None, None)], 1, 0)
    shown = here.plan._totals("20")["annex"]
    assert here.row("annex")["house_unknown_kwh"] == 0
    assert shown["house_unknown_kwh"] == pytest.approx(2)
    assert shown["incomplete"] == ["house_eur"]


@pytest.mark.parametrize("which", ["main", "annex"])
async def test_a_charge_stops_in_the_same_update(here, which):
    """Bought until the price went, at that price. Then nothing, whatever a plan says."""
    await here.begin(WHOLE)
    gone, good = _lose(here, which)
    modes = {gone: CHARGE, good: HOLD}
    charge = replace(here.plan._plan, modes=(modes["main"], modes["annex"]))
    here.plan._plan = charge
    before = here.plan.account.energy
    result = await here.next()
    assert here.plan.account.energy > before and result["modes"][gone] == HOLD
    assert here.plan.account.unknown == {"all": 0}
    before, row = here.plan.account.energy, here.row(gone)
    here.plan._plan = charge
    await here.next()
    assert here.plan.account.energy == before
    assert here.row(gone)["into_battery_kwh"] == row["into_battery_kwh"]


async def test_the_usual_price_of_the_house_without_one_does_not_count(here):
    """What is left is worth what it is worth for the house that goes on."""
    await here.begin(FIXED)
    worth = {}
    real = here.plan._with_future_price

    async def keep(bank, connections, now):
        result = await real(bank, connections, now)
        worth["keys"], worth["price"] = set(connections), result.future_price
        return result

    here.plan._with_future_price = keep
    await here.next()
    assert worth["keys"] == {"main", "annex"}
    here.listed = None
    await here.next()
    assert worth["keys"] == {"annex"}
    share = here.plan._coordinator._smart_charging_planner.setting(
        c.CONF_SMART_CHARGE_FUTURE_VALUE
    )
    assert worth["price"] == pytest.approx(0.6 * share / 100)
