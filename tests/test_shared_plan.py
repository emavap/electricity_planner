"""The shared plan in a whole planner: it only watches, whatever happens."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner import shared_plan as module
from tests.test_extra_connections import FIXED, SECOND, _setup
from tests.test_smart_charging_setup import ready  # noqa: F401

pytestmark = pytest.mark.usefixtures("unlocked")

INVERTER = {
    "has_inverter": True,
    "max_charge_power": 3500,
    "max_battery_power": 4400,
    "standby_power": 18,
}
WITH = {**SECOND, **INVERTER, "contracts": [{**FIXED, "day": 0.05}]}


@pytest.fixture
def site(ready, monkeypatch):  # noqa: F811
    """Two houses with history, meters and a level."""
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)

    async def statistics(_self, entity_ids, _start, _end):
        values = {"sensor.current_price": 0.10}
        return {
            e: [(now - timedelta(hours=h), values.get(e, 600.0)) for h in range(1, 360)]
            for e in entity_ids
        }

    monkeypatch.setattr(
        "custom_components.electricity_planner.smart_charging."
        "SmartChargingPlanner._async_read_statistics",
        statistics,
    )
    watt = {"unit_of_measurement": "W"}
    for entity_id, value in (
        ("sensor.annex_meter", 800),
        ("sensor.annex_peak", 3000),
        ("sensor.take", 7000),
        ("sensor.give", 8800),
    ):
        ready.states.async_set(entity_id, str(value), watt)
    return ready


async def _planner(hass, extra=None, **shared):
    capacity = {"sensor.battery_soc_1": 30, "sensor.battery_soc_2": 10}
    settings = {c.CONF_SHARED_BATTERY: shared, c.CONF_BATTERY_CAPACITIES: capacity}
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.test_coordinator import _base_config

    entry = MockConfigEntry(
        domain=c.DOMAIN,
        title="Electricity Planner",
        version=24,
        data={
            **_base_config(),
            c.CONF_NORDPOOL_CONFIG_ENTRY: "nordpool",
            c.CONF_EXTRA_CONNECTIONS: [{**WITH, **(extra or {})}],
            **settings,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry, hass.data[c.DOMAIN][entry.entry_id]


async def _update(hass, coordinator, freezer=None, seconds=0):
    """One update, and the calculation that runs beside it."""
    if freezer:
        freezer.tick(seconds)
        for entity in (
            "sensor.annex_meter",
            "sensor.annex_peak",
            "sensor.take",
            "sensor.give",
            *(f"sensor.two_{name}" for name in ("load", "sun", "car")),
            *(f"sensor.{key}_level" for key in ("luna", "one", "two")),
            *(f"sensor.{key}_power" for key in ("luna", "one", "two")),
        ):
            if state := hass.states.get(entity):
                hass.states.async_set(
                    entity, state.state, state.attributes, force_update=True
                )
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.last_update_success
    return coordinator.shared_plan.result


async def test_it_plans_and_shows_the_result(site):
    _, coordinator = await _planner(site)
    result = await _update(site, coordinator)
    assert result["problem"] is None, result
    assert set(result["modes"]) == {"main", "annex"}
    assert result["level"] == pytest.approx(45)
    assert result["discharge_limit_w"] > 4400
    await _update(site, coordinator)
    state = site.states.get("sensor.electricity_planner_shared_battery_plan")
    assert state.state in ("active", "resting")
    assert state.attributes["modes"] == result["modes"]
    assert len(coordinator.shared_plan.log) == 1  # one line per price slot


async def test_without_an_inverter_there_is_no_plan(site):
    _, coordinator = await _setup(site, [SECOND])
    assert "shared_plan" not in coordinator.data
    assert site.states.get("sensor.electricity_planner_shared_battery_plan") is None


async def test_every_decision_is_the_same_with_and_without_it(site, freezer):
    """The outputs with the shadow plan, and with the plan taken out."""
    entry, coordinator = await _planner(site)
    await _update(site, coordinator)
    first = {k: repr(v) for k, v in coordinator.data.items()}
    site.config_entries.async_update_entry(
        entry, data={**entry.data, c.CONF_EXTRA_CONNECTIONS: []}
    )
    await site.async_block_till_done(wait_background_tasks=True)
    alone = site.data[c.DOMAIN][entry.entry_id]
    await alone.async_refresh()
    own = ("connections", "shared_plan")
    assert {k: v for k, v in first.items() if k not in own} == {
        k: repr(v) for k, v in alone.data.items()
    }


async def test_it_never_calls_a_service(site):
    calls = []
    _, coordinator = await _planner(site)
    site.bus.async_listen("call_service", lambda event: calls.append(event.data))
    for _ in range(3):
        await _update(site, coordinator)
    assert calls == []


async def test_the_shadow_battery_follows_the_plan(site, freezer):
    _, coordinator = await _planner(site)
    shared = coordinator.shared_plan
    await _update(site, coordinator)
    shared._plan = replace(shared._plan, modes=("hold", "charge"))
    before = shared.account.energy
    await _update(site, coordinator, freezer, 60)
    gained = shared.account.energy - before
    # Limit 0.9 x 3000 W peak, minus 800 W house: 1900 W for a minute.
    assert gained == pytest.approx(1.9 / 60 * 0.8**0.5, rel=0.05)
    (day,) = shared.account.days.values()
    assert day["annex"]["measured_eur"] == pytest.approx(0.8 / 60 * 0.159, rel=0.01)
    assert day["annex"]["house_eur"] == pytest.approx(0.818 / 60 * 0.159, rel=0.01)


async def test_a_long_silence_is_not_filled_in(site, freezer):
    _, coordinator = await _planner(site)
    await _update(site, coordinator)
    before = coordinator.shared_plan.account.energy
    await _update(site, coordinator, freezer, 1200)
    assert coordinator.shared_plan.account.energy == before


@pytest.mark.parametrize(
    ("entity", "lost", "problem"),
    [
        ("sensor.annex_meter", "annex", "the meter of Annex is silent"),
        ("sensor.house_consumption", "main", "the use of main is not known"),
    ],
)
@pytest.mark.parametrize("state", ["unavailable", "nan"])
async def test_a_lost_connection_rests_and_the_other_goes_on(
    site, freezer, entity, lost, problem, state
):
    _, coordinator = await _planner(site)
    good = site.states.get(entity)
    before = await _update(site, coordinator, freezer, 30)
    assert before["discharge_limit_w"] > 4400
    site.states.async_set(entity, state, good.attributes)
    result = await _update(site, coordinator)
    assert result["problem"] == problem and result["state"] != "waiting"
    assert result["modes"][lost] == "hold"
    # The lost inverter may still run: its power is not given to the other one.
    kept = 4400 if lost == "annex" else before["discharge_limit_w"] - 4400
    assert result["discharge_limit_w"] == before["discharge_limit_w"] - kept
    site.states.async_set(entity, good.state, good.attributes)
    result = await _update(site, coordinator)
    assert result["problem"] is None
    assert result["discharge_limit_w"] == before["discharge_limit_w"]


async def test_both_lost_waits_and_moves_nothing(site, freezer):
    _, coordinator = await _planner(site)
    await _update(site, coordinator, freezer, 30)
    level = coordinator.shared_plan.account.energy
    for entity in ("sensor.annex_meter", "sensor.house_consumption"):
        site.states.async_set(entity, "unavailable")
    result = await _update(site, coordinator)
    assert result["state"] == "waiting" and "Annex" in result["problem"]
    assert coordinator.shared_plan.account.energy == pytest.approx(level, abs=0.05)


async def test_a_frozen_meter_counts_as_lost(site, freezer):
    _, coordinator = await _planner(site)
    await _update(site, coordinator)
    freezer.tick(90)  # nobody reports
    result = await _update(site, coordinator)
    assert "the meter of Annex is silent" in result["problem"]


@pytest.mark.parametrize("which", ["main", "annex"])
async def test_an_inverter_that_does_not_answer(site, freezer, which):
    site.states.async_set("binary_sensor.online", "on")
    online = {"inverter_online_entity": "binary_sensor.online"}
    shared = {f"main_{k}": v for k, v in online.items()} if which == "main" else {}
    extra = online if which == "annex" else {}
    _, coordinator = await _planner(site, extra, **shared)
    assert (await _update(site, coordinator))["problem"] is None
    site.states.async_set("binary_sensor.online", "off")
    result = await _update(site, coordinator, freezer, 30)
    assert "does not answer" in result["problem"]
    assert result["modes"][which] == "hold"


OWN = {
    "capacity": 10,
    "max_charge_power": 3300,
    "max_discharge_power": 4400,
    "min_level": 5,
}


def _own(site, key, connection, control="watch", level=60, power=0, **more):
    """A private battery with its sensors."""
    watt = {"unit_of_measurement": "W"}
    site.states.async_set(f"sensor.{key}_level", str(level))
    site.states.async_set(f"sensor.{key}_power", str(power), watt)
    return {
        **OWN,
        "key": key,
        "name": key.title(),
        "connection": connection,
        "control": control,
        "level_entity": f"sensor.{key}_level",
        "power_entity": f"sensor.{key}_power",
        **more,
    }


async def _with_private(site, *batteries, **shared):
    entry, coordinator = await _planner(site, **shared)
    coordinator.config[c.CONF_PRIVATE_BATTERIES] = list(batteries)
    coordinator.shared_plan._plan_key = None
    return entry, coordinator


@pytest.mark.parametrize("house", ["main", "annex"])
async def test_an_uncontrolled_battery_forbids_a_charge_in_its_house(
    site, freezer, house
):
    battery = _own(site, "luna", house)
    _, coordinator = await _with_private(site, battery)
    plan = coordinator.shared_plan
    seen = []
    real = module.plan_site

    def keep(*args):
        seen.append(real(*args))
        return seen[-1]

    module.plan_site = keep
    try:
        result = await _update(site, coordinator)
    finally:
        module.plan_site = real
    assert result["problem"] is None
    n = ["main", "annex"].index(house)
    assert all(modes[n] != "charge" for modes in seen[-1].schedule)
    assert plan.private["luna"].energy == pytest.approx(6.0)
    assert result["private"]["luna"]["connection"] == house


async def test_every_battery_keeps_its_own_level(site):
    """Two private ones and the shared one: three levels, never an average."""
    one, two = _own(site, "one", "main", level=20), _own(site, "two", "annex", level=90)
    _, coordinator = await _with_private(site, one, two)
    result = await _update(site, coordinator)
    assert result["level"] == pytest.approx(45, abs=0.5)
    levels = {key: item["level"] for key, item in result["private"].items()}
    assert levels == {"one": pytest.approx(20), "two": pytest.approx(90)}
    assert coordinator.shared_plan.account.energy == pytest.approx(13.5, abs=0.2)


async def test_a_watched_battery_follows_the_real_level(site, freezer):
    battery = _own(site, "luna", "main")
    _, coordinator = await _with_private(site, battery)
    await _update(site, coordinator)
    site.states.async_set("sensor.luna_level", "35")
    result = await _update(site, coordinator, freezer, 30)
    assert result["private"]["luna"]["level"] == pytest.approx(35, abs=0.3)


async def test_a_controlled_battery_follows_the_plan_on_paper(site, freezer):
    battery = _own(site, "luna", "main", "hold")
    _, coordinator = await _with_private(site, battery)
    await _update(site, coordinator)
    site.states.async_set("sensor.luna_level", "35")
    result = await _update(site, coordinator, freezer, 30)
    assert result["private"]["luna"]["level"] == pytest.approx(60, abs=1)


@pytest.mark.parametrize(
    ("change", "problem", "mode"),
    [
        ({"sensor.luna_level": "unavailable"}, "sensor.luna_level has no value", None),
        ({"sensor.luna_level": "140"}, "sensor.luna_level is not a level", None),
        ({"sensor.luna_power": "unavailable"}, "sensor.luna_power has no value", None),
        ({"binary_sensor.luna": "off"}, None, "off"),
        (
            {"binary_sensor.luna": "off", "sensor.luna_power": "900"},
            "it is switched off, but not seen at rest",
            None,
        ),
        (
            {"binary_sensor.luna": "unavailable"},
            "binary_sensor.luna has no value",
            None,
        ),
    ],
)
async def test_a_battery_that_fails(site, freezer, change, problem, mode):
    """Named, and until it is proven at rest there is no charge in that house."""
    site.states.async_set("binary_sensor.luna", "on")
    battery = _own(site, "luna", "annex", "hold", working_entity="binary_sensor.luna")
    _, coordinator = await _with_private(site, battery)
    assert (await _update(site, coordinator))["problem"] is None
    for entity, state in change.items():
        old = site.states.get(entity)
        site.states.async_set(entity, state, old.attributes)
    result = await _update(site, coordinator)
    (state,) = coordinator.shared_plan._states
    if problem:
        assert problem in result["problem"]
        assert not state.private.can_rest() and not state.private.harmless(0)
        assert result["modes"]["annex"] != "charge"
    else:
        assert result["problem"] is None and state.private.can_rest()
        assert result["private"]["luna"]["mode"] == mode


async def test_the_cost_of_a_house_includes_its_own_battery(site, freezer):
    battery = _own(site, "luna", "annex")
    _, coordinator = await _with_private(site, battery)
    plan = coordinator.shared_plan
    await _update(site, coordinator)
    plan._plan = replace(plan._plan, modes=("hold", "hold"))
    await _update(site, coordinator, freezer, 60)
    row = plan._totals("20")["annex"]
    # The own battery serves the 800 W of the house for a minute.
    assert row["private"]["luna"]["from_kwh"] == pytest.approx(0.8 / 60, rel=0.01)
    assert row["bought_kwh"] == pytest.approx(0.018 / 60, rel=0.01)
    assert row["house_eur"] > row["bought_eur"]


async def test_private_batteries_without_sharing(site):
    one, two = _own(site, "one", "main", "hold"), _own(site, "two", "annex", "watch")
    _, coordinator = await _with_private(site, one, two, sharing=False)
    result = await _update(site, coordinator)
    assert result["problem"] is None and set(result["private"]) == {"one", "two"}
    await _update(site, coordinator)


async def test_the_second_house_has_sun_and_a_car_like_the_first(site, freezer):
    watt, kwh = {"unit_of_measurement": "W"}, {"unit_of_measurement": "kWh"}
    for name, value, unit in (
        ("load", 700, watt),
        ("sun", 2500, watt),
        ("car", 3600, watt),
        ("today", 12, kwh),
        ("tomorrow", 9, kwh),
    ):
        site.states.async_set(f"sensor.two_{name}", str(value), unit)
    extra = {
        "load_entity": "sensor.two_load",
        "solar_entity": "sensor.two_sun",
        "car_entity": "sensor.two_car",
        "solar_today_entity": "sensor.two_today",
        "solar_tomorrow_entity": "sensor.two_tomorrow",
    }
    _, coordinator = await _planner(site, extra)
    plan = coordinator.shared_plan
    seen = {}
    real = plan._async_plan

    async def keep(slots, *args):
        seen["slots"] = slots
        return await real(slots, *args)

    plan._async_plan, plan._plan_key = keep, None
    assert (await _update(site, coordinator))["problem"] is None
    side = seen["slots"][0].sides[1]
    assert (side.load_kw, side.solar_kw, side.car_kw) == (0.7, 2.5, 3.6)
    assert sorted(plan._sun["annex"].values()) == [9, 12]
    assert seen["slots"][2].sides[1].car_kw == 3.6  # it goes on for a while
    assert seen["slots"][8].sides[1].car_kw == 0


async def test_the_live_limits_count_and_silence_is_zero(site, freezer):
    names = {
        "charge_limit_entity": "sensor.take",
        "discharge_limit_entity": "sensor.give",
    }
    _, coordinator = await _planner(site, **names)
    result = await _update(site, coordinator)
    assert (result["charge_limit_w"], result["discharge_limit_w"]) == (6500, 7400)
    watt = {"unit_of_measurement": "W"}
    site.states.async_set("sensor.give", "2500", watt)
    result = await _update(site, coordinator, freezer, 30)
    assert result["discharge_limit_w"] == 2500
    site.states.async_set("sensor.give", "7400", watt)
    seen = [
        (await _update(site, coordinator, freezer, 30))["discharge_limit_w"]
        for _ in range(24)
    ]
    assert seen[0] == 2500 and seen == sorted(seen) and seen[-1] == 7400
    site.states.async_set("sensor.give", "unavailable", watt)
    result = await _update(site, coordinator, freezer, 30)
    assert result["discharge_limit_w"] == 0
    assert "serve" not in result["modes"].values()


@pytest.mark.parametrize("state", ["on", "unavailable", None])
async def test_a_battery_fault_stops_both_connections(site, freezer, state):
    site.states.async_set("binary_sensor.fault", "off")
    _, coordinator = await _planner(site, fault_entity="binary_sensor.fault")
    result = await _update(site, coordinator)
    assert result["discharge_limit_w"] > 0
    # It reports only changes: standing still for an hour is no fault.
    for _ in range(3):
        result = await _update(site, coordinator, freezer, 240)
    assert result["discharge_limit_w"] > 0
    if state is None:
        site.states.async_remove("binary_sensor.fault")
    else:
        site.states.async_set("binary_sensor.fault", state)
    result = await _update(site, coordinator, freezer, 30)
    assert (result["charge_limit_w"], result["discharge_limit_w"]) == (0, 0)
    assert set(result["modes"].values()) == {"hold"}


async def test_an_error_inside_stays_inside(site, monkeypatch):
    _, coordinator = await _planner(site)

    def broken(*_args, **_kwargs):
        raise ZeroDivisionError("broken")

    monkeypatch.setattr(module, "simulate_site", broken)
    monkeypatch.setattr(module, "plan_site", broken)
    coordinator.shared_plan._plan_key = None
    result = await _update(site, coordinator)
    assert "internal error" in result["problem"]
    assert coordinator.data["grid_setpoint"] is not None


async def test_without_sharing_each_house_has_its_own_stock(site):
    _, coordinator = await _planner(site, sharing=False)
    result = await _update(site, coordinator)
    assert result["problem"] is None
    account = coordinator.shared_plan.account
    assert account.energy_of("main") == pytest.approx(6.75, abs=0.05)
    assert account.energy_of("annex") == pytest.approx(6.75, abs=0.05)


async def test_the_diagnostics_hold_the_log(site):
    from custom_components.electricity_planner.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    entry, coordinator = await _planner(site)
    await _update(site, coordinator)
    found = (await async_get_config_entry_diagnostics(site, entry))["diagnostics"]
    assert found["shared_plan_log"][0]["modes"].keys() == {"main", "annex"}


async def test_a_monthly_contract_uses_the_expected_index(site):
    """Exchange 0.10 all month against a last index of 0.20: in between, with a range."""
    unit = {"unit_of_measurement": "EUR/kWh"}
    site.states.async_set("sensor.index", "0.20", unit)
    monthly = {**FIXED, "type": "monthly", "price_entity": "sensor.index"}
    monthly |= {"multiplier": 1.0, "offset": 0.0, "grid_day": 0.0, "vat": 1.0}
    _, coordinator = await _planner(site, {"contracts": [monthly]})
    assert (await _update(site, coordinator))["problem"] is None
    plan = coordinator.shared_plan
    connections = plan._connections(plan._members())
    now = dt_util.utcnow()
    estimated, ranges = plan._estimate_months(connections, now)
    prices = plan._prices(coordinator.data, estimated, ranges, now)[0][2]
    assert 0.10 <= prices["annex"].buy <= 0.20
    assert prices["annex"].low < prices["annex"].buy < prices["annex"].high
    main = prices["main"]
    assert main.low == main.buy == main.high
    # What the user sees stays the published index.
    assert coordinator.data["connections"]["annex"]["price"] == 0.20
