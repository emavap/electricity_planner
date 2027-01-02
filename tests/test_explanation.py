"""The sentences of the pages: true in every case, and never permission as charging."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import re

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electricity_planner import dashboard, explanation, sensor
from custom_components.electricity_planner.const import (
    CONF_BATTERY_CAPACITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_CAR_READY_SOC_ENTITY,
    CONF_SMART_CHARGE_ENABLED,
)
from custom_components.electricity_planner.smart_charge_optimizer import (
    SmartChargeParams,
    SmartChargeSlot,
    follow_plan,
    optimize,
)
from tests.test_release_6_7_16 import NOW, _refresh, site  # noqa: F401
from tests.test_smart_charging import smart  # noqa: F401

ZONE = ZoneInfo("Europe/Brussels")
EVENING = datetime(2026, 12, 15, 21, 40, tzinfo=ZONE)


@pytest.fixture(autouse=True)
def brussels():
    """Local times of the house."""
    before = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(ZONE)
    yield
    dt_util.set_default_time_zone(before)


def _rows(start, quarters, price=0.13, soc=(49, 100), kwh=0.9):
    step = (soc[1] - soc[0]) / quarters
    return [
        {
            "start": start + timedelta(minutes=15 * i),
            "end": start + timedelta(minutes=15 * (i + 1)),
            "price": price,
            "soc_before": soc[0] + step * i,
            "soc_after": soc[0] + step * (i + 1),
            "kwh": kwh,
        }
        for i in range(quarters)
    ]


class World:
    """One cycle of the planner; every reading can be changed."""

    def __init__(self, monkeypatch):
        self.now = EVENING
        monkeypatch.setattr(
            explanation.dt_util, "utcnow", lambda: self.now.astimezone(timezone.utc)
        )
        self.cable = "off"
        self.car_limit = 90.0
        self.ready = SimpleNamespace(
            enabled=False,
            _state=lambda key: (
                SimpleNamespace(state=self.cable) if self.cable else None
            ),
            _reading=lambda key: self.car_limit,
        )
        self.smart = SimpleNamespace(schedule=None)
        self.coordinator = SimpleNamespace(
            config={
                CONF_BATTERY_SOC_ENTITIES: ["sensor.big", "sensor.small"],
                CONF_BATTERY_CAPACITIES: {"sensor.big": 30, "sensor.small": 10},
            },
            car_ready=self.ready,
            _smart_charging_planner=self.smart,
            smart_charge_setting=lambda key: 100.0,
        )
        self.explainer = explanation.PlanExplainer(self.coordinator)
        self.data = {
            "price_analysis": {"data_available": True, "current_price": 0.187},
            "smart_charge_plan": {
                "enabled": True,
                "available": True,
                "charge": False,
                "usual_price": 0.262,
                "battery_soc": 47.0,
                "known_until": "2026-12-17T00:00:00+01:00",
            },
            "battery_analysis": {"average_soc": 36.0, "max_soc_threshold": 40.0},
            "battery_grid_charging": False,
            "grid_power": -60,
            "solar_production": 0,
            "house_consumption": 1500,
            "car_charging_power": 0,
            "car_grid_charging": False,
            "car_price_limit": 0.212,
            "average_threshold": 0.212,
            "charger_limit": 4320,
            "grid_setpoint": 0,
            "manual_overrides": {},
        }

    def plan_tonight(self):
        midnight = datetime(2026, 12, 16, tzinfo=ZONE)
        rows = _rows(midnight, 2, 0.14, (42, 46))
        rows += _rows(midnight + timedelta(hours=1, minutes=45), 19, 0.13, (46, 100))
        self.smart.schedule = {"rows": rows, "benefit_eur": 1.62}

    def charge(self, watts=3400):
        self.now = datetime(2026, 12, 16, 2, 45, tzinfo=ZONE)
        self.data["battery_grid_charging"] = True
        self.data["smart_charge_plan"]["charge"] = True
        self.data["price_analysis"]["current_price"] = 0.13
        self.data["house_consumption"] = 600
        self.data["grid_power"] = -600 - watts
        self.data["grid_setpoint"] = 4000

    def text(self):
        return self.explainer.build(self.data)


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


# --- battery ----------------------------------------------------------------


def test_evening_before_a_charge_over_midnight(world):
    world.plan_tonight()
    out = world.text()
    assert (out["state"], out["mode"]) == ("powering_house", "plan")
    assert out["now"] == "The battery powers the house"
    assert out["why"] == "Power costs 19 cent now. Tonight it drops to 13 cent."
    assert out["next"] == "Tonight 00:00 to 06:30"
    assert out["next_detail"] == (
        "The main battery charges from the grid, mostly between 01:45 and 06:30, "
        "from 42% to about 100%."
    )
    assert out["money"] == (
        "About 19 kWh for €2.48 (13 cent per kWh). "
        "Expected benefit about €1.62, after losses and wear."
    )
    assert [w["start"][11:16] for w in out["windows"]] == ["00:00", "01:45"]
    assert out["kwh"] == 18.9
    assert out["warning"] is None


def test_charging_is_measured(world):
    world.plan_tonight()
    world.charge()
    out = world.text()
    assert out["state"] == "charging"
    assert out["now"] == "The battery charges from the grid with 3.4 kW"
    assert out["why"] == "Power costs 13 cent now. The usual price is 26 cent."
    assert out["next"] == "Charging until 06:30"
    assert "from 47% to about 100%" in out["next_detail"]
    assert out["money"].startswith("Still about ")


def test_permission_is_never_shown_as_charging(world):
    world.plan_tonight()
    world.charge(watts=0)
    out = world.text()
    assert out["state"] == "may_charge"
    assert out["now"] == "The battery may charge, but takes no power now"
    assert out["next"] == "May charge until 06:30"
    assert out["next_detail"] == (
        "The plan is about 100% then, but the battery takes no power now."
    )
    assert out["money"] is None and out["kwh"] is None
    world.charge(watts=-600)
    out = world.text()
    assert out["now"] == "The battery powers the house"
    assert out["why"].startswith("It may charge, but takes no power from the grid")


def test_allowed_without_power_for_a_while_warns(world):
    world.plan_tonight()
    world.charge(watts=0)
    assert world.text()["warning"] is None
    world.now += timedelta(minutes=16)
    assert world.text()["warning"] == "The battery should charge, but takes no power"
    world.data["car_charging_power"] = 4000  # the car takes the room
    assert world.text()["warning"] is None


def test_guard_stops_and_slows_a_charge(world):
    """Case M02 and M01: say what is measured, not what was planned."""
    world.plan_tonight()
    world.charge(watts=3400)
    assert world.text()["now"].startswith("The battery charges from the grid")
    world.now += timedelta(minutes=5)
    world.data["grid_power"] = -600  # stopped at the battery, permission stays
    out = world.text()
    assert out["state"] == "may_charge"
    assert "charges" not in f"{out['now']} {out['why']} {out['next']}"
    assert out["money"] is None

    world.data["grid_power"] = -1600  # slowed to 1000 W
    out = world.text()
    assert out["now"] == "The battery charges from the grid with 1.0 kW"
    assert out["money"]  # a short dip of the power says nothing
    world.now += timedelta(minutes=6)
    out = world.text()
    assert "slower than planned" in out["next_detail"]
    assert out["money"] is None
    world.data["grid_power"] = -4000
    assert "slower" not in world.text()["next_detail"]


@pytest.mark.parametrize("paid", [False, True])
def test_full_battery_is_no_fault(world, paid):
    """99 % with 0.2 kW at the end of a charge, and 100 % while paid to use power."""
    world.plan_tonight()
    world.charge(watts=0 if paid else 200)
    soc = 100 if paid else 99
    world.data["smart_charge_plan"]["battery_soc"] = soc
    world.data["battery_details"] = [
        {"entity_id": "sensor.small", "soc": 5},
        {"entity_id": "sensor.big", "soc": soc},
    ]
    if paid:
        world.data["negative_buy_mode_active"] = True
        world.data["smart_charge_plan"] = {"enabled": False, "available": False}
        world.data["price_analysis"]["current_price"] = -0.03
    assert world.text()["now"] == (
        "The battery is full"
        if paid
        else "The battery is at 99% and takes little or no power now"
    )
    world.now += timedelta(minutes=20)
    assert world.text()["warning"] is None
    # Below 97 % it is a fault, also when the small battery is full.
    world.data["battery_details"][0]["soc"] = 100
    world.data["battery_details"][1]["soc"] = 96
    assert world.text()["warning"] is None  # the 15 minutes start now
    world.now += timedelta(minutes=16)
    assert world.text()["warning"] == "The battery should charge, but takes no power"


@pytest.mark.parametrize("watts", [0, 200])
@pytest.mark.parametrize("soc", [97, 98.4, 99.9])
def test_forced_charge_that_starts_is_not_called_full(world, soc, watts):
    """A force goes on to its own percentage: while it starts nothing is full yet."""
    world.charge(watts=watts)
    world.data["battery_details"] = [{"entity_id": "sensor.big", "soc": soc}]
    until = world.now + timedelta(hours=12)
    world.data["manual_overrides"] = {
        "battery_grid_charging": {"value": True, "expires_at": until.isoformat()}
    }
    world.data["force_charge"] = {
        "battery_active": True,
        "battery_target": 100.0,
        "battery_until": until,
    }
    out = world.text()
    assert out["now"] == (
        f"The battery is at {int(soc)}% and takes little or no power now"
    )
    assert "full" not in " ".join(str(out[key]) for key in ("now", "why", "next"))
    # Once it takes power, only that is said.
    world.data["grid_power"] = -600 - 3000
    assert world.text()["now"] == "The battery charges from the grid with 3.0 kW"


def test_a_wrong_level_is_never_called_full(world):
    world.charge(watts=0)
    world.data["negative_buy_mode_active"] = True
    world.data["battery_details"] = [{"entity_id": "sensor.big", "soc": 100}]
    assert world.text()["now"] == "The battery is full"
    world.data["main_battery_wrong"] = True
    assert world.text()["now"] == "The battery may charge, but takes no power now"


@pytest.mark.parametrize("target", [1600, 4400])
def test_sun_that_flows_out_is_not_called_used(world, target):
    world.coordinator.config["max_inverter_power"] = 4400
    world.data.update(
        solar_production=3000,
        house_consumption=1400,
        grid_power=1500,
        feedin_solar=False,
        feedin_effective_price=-0.03,
        inverter_derating_target=target,
        inverter_derating_alarm=True,
    )
    world.text()
    world.now += timedelta(minutes=31)
    out = world.text()
    assert out["sun_now"] == "Extra sun flows out: 1.5 kW"
    assert out["sun_why"] == "Selling sun would cost 3 cent per kWh now."
    assert out["warning"] == "Too much sun power still flows out"


def test_charging_that_nobody_asked_for(world):
    world.data["grid_power"] = -4000
    out = world.text()
    assert out["now"] == "The battery charges with 2.5 kW"
    assert out["why"].startswith("The planner did not ask for this.")


def test_sun(world):
    world.data.update(solar_production=3500, house_consumption=500, grid_power=0)
    out = world.text()
    assert out["state"] == "charging_sun"
    assert out["now"] == "The battery charges with 3.0 kW from the sun"
    assert out["why"] == "There is more sun than the house uses."


def test_sun_takes_over_a_planned_charge(world):
    world.data["smart_charge_plan"]["charge"] = True
    assert "the sun takes over" in world.text()["why"]


def test_reserve_is_kept(world):
    world.data.update(battery_reserve_hold=True, grid_power=-1500)
    out = world.text()
    assert out["now"] == "The battery rests"
    assert "kept for high peaks" in out["why"]


def test_plan_without_charging(world):
    out = world.text()
    assert out["why"] == (
        "Power costs 19 cent now. Charging from the grid does not pay now."
    )
    assert out["next"] == "No grid charging until 24:00 tomorrow"
    assert out["next_detail"] == "It does not pay with the prices known."
    assert out["money"] is None


def test_full_battery(world):
    world.data["smart_charge_plan"]["battery_soc"] = 98
    assert world.text()["why"] == "It is full enough."


@pytest.mark.parametrize(
    ("reason", "words"),
    [
        ("battery level or capacity unavailable", "level of the main battery"),
        ("fewer than two hours of prices are known", "Too few prices"),
        ("not enough price history yet", "price history"),
        ("house consumption unavailable", "The house use is not known"),
        ("solar forecast unavailable", "The sun forecast is missing"),
        ("internal error, see the log", "could not make one"),
    ],
)
def test_smart_without_a_plan(world, reason, words):
    world.data["smart_charge_plan"] = {
        "enabled": True,
        "available": False,
        "reason": f"Smart grid charging uses the ordinary rules: {reason}",
    }
    out = world.text()
    assert out["mode"] == "simple_rules"
    assert out["why"].endswith("Without a plan the simple rules decide.")
    assert out["next"] == "No plan at the moment"
    assert words in out["next_detail"]
    assert "up to 40%, both batteries together" in out["next_detail"]
    assert out["money"] is None and out["windows"] is None
    assert out["warning"] is None
    world.now += timedelta(minutes=61)
    assert world.text()["warning"] == "No plan since 21:40"


def test_smart_off(world):
    world.data["smart_charge_plan"] = {"enabled": False, "available": False}
    out = world.text()
    assert out["mode"] == "smart_off"
    assert "Smart charging is off, the simple rules decide." in out["why"]
    assert out["next"] == "No plan: smart charging is off"
    world.now += timedelta(hours=9)
    assert world.text()["warning"] is None  # chosen by the user


def test_no_prices(world):
    world.data["price_analysis"] = {"data_available": False}
    out = world.text()
    assert out["mode"] == "no_prices"
    assert out["now"] == "The battery powers the house"  # still measured
    assert out["why"] == (
        "There are no prices, so the battery does not charge from the grid."
    )
    assert out["next"] == "Starts again when the prices are back"
    assert out["car_why"].endswith("without prices it gets no power from the grid.")
    assert out["warning"] is None
    world.now += timedelta(minutes=61)
    assert world.text()["warning"] == "No prices since 21:40"


def test_main_battery_reading_lost(world):
    world.data["main_battery_missing"] = True
    world.data["smart_charge_plan"] = {
        "enabled": True,
        "available": False,
        "reason": "battery level or capacity unavailable",
    }
    out = world.text()
    assert out["why"] == "The level of the main battery is missing."
    assert out["next"] == "No charging from the grid"
    assert "simple rules" not in out["next_detail"]
    assert out["warning"] is None
    world.now += timedelta(minutes=6)
    out = world.text()
    assert out["warning"] == "The level of the main battery is missing"
    assert "sensor.big" in out["warning_action"]


@pytest.mark.parametrize(
    "lost", ["grid_power", "solar_production", "house_consumption"]
)
def test_unknown_power_is_said(world, lost):
    world.plan_tonight()
    world.data[lost] = None
    out = world.text()
    assert out["state"] == "unknown"
    assert out["now"] == "Not known what the battery does"
    assert out["next"] == "Tonight 00:00 to 06:30"  # the plan is still known
    world.charge()
    world.data[lost] = None
    out = world.text()
    assert out["now"] == "The battery may charge from the grid"
    assert out["next"] == "May charge until 06:30"


def test_negative_prices(world):
    world.plan_tonight()
    for row in world.smart.schedule["rows"]:
        row["price"] = -0.02
    out = world.text()
    assert "Tonight it drops to minus 2 cent." in out["why"]
    assert "You get about €0.38 for it." in out["money"]
    world.data["negative_buy_mode_active"] = True
    world.data["battery_grid_charging"] = True
    world.data["price_analysis"]["current_price"] = -0.03
    out = world.text()
    assert out["mode"] == "paid_to_use"
    assert "Power costs minus 3 cent now. You get money for using it." in out["why"]


def test_by_hand(world):
    world.data["manual_overrides"] = {
        "battery_grid_charging": {
            "value": False,
            "expires_at": "2026-12-15T22:40:00+00:00",
        }
    }
    world.data["battery_grid_charging"] = False
    out = world.text()
    assert out["why"].endswith("You chose this by hand, until 23:40.")
    assert out["next"] == "From 23:40 the planner decides again"


@pytest.mark.parametrize("smart_on", [True, False])
def test_reserve_without_a_plan(world, smart_on):
    """The reserve for peaks also counts without a plan, and the page says so."""
    world.data["smart_charge_plan"] = {"enabled": smart_on, "available": False}
    world.data["battery_grid_charging"] = False
    world.data["battery_reserve_hold"] = True
    world.data.update(grid_power=-600.0, house_consumption=600.0)
    world.data.update(solar_production=0.0, car_charging_power=0.0)
    out = world.text()
    assert out["now"] == "The battery rests"
    assert out["why"] == "The grid powers the house. The rest is kept for high peaks."
    world.data["manual_overrides"] = {
        "battery_grid_charging": {"value": False, "expires_at": None}
    }
    out = world.text()
    assert out["why"].startswith("Grid charging is switched off by hand. The grid")
    assert out["next"] == "No charging from the grid"


def _forced(world, **more):
    world.data["force_charge"] = {
        "battery_active": True,
        "battery_target": 80.0,
        "battery_until": datetime.fromisoformat("2026-12-16T01:30:00+00:00"),
        "battery_detail": "The main battery is at 52 %, ready about 01:10.",
        **more,
    }


def test_forced_battery_stops_at_the_percentage(world):
    _forced(world)
    world.data["manual_overrides"] = {
        "battery_grid_charging": {
            "value": True,
            "expires_at": "2026-12-16T01:30:00+00:00",
        }
    }
    world.data["battery_grid_charging"] = True
    out = world.text()
    assert out["why"].endswith("You chose this by hand, at any price.")
    assert "at 80%, at the latest at 02:30" in out["next"]
    assert out["next"] == "Stops at 80%, at the latest at 02:30"
    assert "ready about 01:10. “Stop” on the page Settings" in out["next_detail"]
    assert out["money"] is None


def test_paused_forced_battery(world):
    _forced(world, battery_paused=True)
    world.data["main_battery_missing"] = True
    world.data["battery_grid_charging"] = False
    out = world.text()
    assert "Your forced charge is paused" in out["why"]
    assert out["next"] == "Goes on when the battery level is back"
    assert "at the latest at 02:30" in out["next_detail"]


def test_forced_car(world):
    world.data["force_charge"] = {"car_active": True, "car_until": None}
    world.data["manual_overrides"] = {
        "car_grid_charging": {"value": True, "expires_at": None}
    }
    world.data["car_grid_charging"] = True
    assert "stops at the car's own limit." in world.text()["car_why"]
    world.data["car_grid_charging"] = False
    world.data["charger_limit"] = 0
    assert "No grid power is free for it now." in world.text()["car_why"]


def test_never_charge(world):
    world.plan_tonight()
    world.data["manual_overrides"] = {
        "battery_grid_charging": {"value": False, "expires_at": None}
    }
    out = world.text()
    assert out["why"] == "Grid charging is switched off by hand."
    assert out["next"] == "No charging from the grid"
    assert out["money"] is None  # no promise of a charge that will not come


def test_emergency(world):
    world.data["battery_grid_charging"] = True
    world.data["battery_analysis"]["average_soc"] = 4
    assert "The battery is almost empty." in world.text()["why"]


def test_selling_and_helping_the_car(world):
    world.data["arbitrage_mode_active"] = True
    assert world.text()["now"] == "The battery sells power to the grid"
    world.data["arbitrage_mode_active"] = False
    world.data["car_ready_plan"] = {"battery_help_w": 900}
    assert world.text()["now"] == "The battery powers the house and helps the car"


def test_two_charges_name_the_second(world):
    world.plan_tonight()
    later = datetime(2026, 12, 16, 13, tzinfo=ZONE)
    world.smart.schedule["rows"] += _rows(later, 4, 0.15, (60, 70))
    out = world.text()
    assert out["next"] == "Tonight 00:00 to 06:30"
    assert out["next_detail"].endswith("After that again tomorrow from 13:00.")
    assert "Expected benefit of the whole plan" in out["money"]


def test_small_benefit_is_not_promised(world):
    world.plan_tonight()
    world.smart.schedule["benefit_eur"] = 0.01
    assert "benefit" not in world.text()["money"]


def test_a_charge_that_adds_almost_nothing(world):
    world.plan_tonight()
    for row in world.smart.schedule["rows"]:
        row["soc_before"], row["soc_after"] = 95.8, 96.2
    assert "and stays at about 96%." in world.text()["next_detail"]


def test_charging_car_takes_the_promise_away(world):
    world.plan_tonight()
    world.data["car_charging_power"] = 4200
    world.data["grid_power"] = -4244
    out = world.text()
    assert "little or no power is left" in out["next_detail"]
    assert out["money"] is None and out["benefit_eur"] is None


def test_solar_held_back_is_explained_and_normal(world):
    world.data.update(
        solar_production=1300,
        inverter_derating_target=1200,
        feedin_solar=False,
        feedin_effective_price=-0.03,
    )
    out = world.text()
    assert out["sun_now"] == "The solar panels are held back to 1.2 kW"
    assert out["sun_why"] == (
        "Selling sun would cost 3 cent per kWh now. So they make only what the "
        "house, the batteries and the car can use. This is normal."
    )
    assert out["warning"] is None
    world.data["feedin_effective_price"] = 0.004
    assert "pays only 0 cent" in world.text()["sun_why"]
    world.data["inverter_derating_alarm"] = True
    assert "normal" not in world.text()["sun_why"]
    for change in (
        {"feedin_solar": True},
        {"inverter_derating_target": 0, "solar_production": 0},  # night
    ):
        world.data.update(change)
        assert world.text()["sun_now"] is None, change


def test_sun_that_is_sold_or_kept(world):
    world.data.update(
        solar_production=3000,
        house_consumption=700,
        grid_power=1500,
        feedin_solar=True,
        feedin_effective_price=0.06,
    )
    out = world.text()
    assert out["sun_now"] == "Extra sun is sold: 1.5 kW"
    assert out["sun_why"].startswith("It pays 6 cent per kWh.")
    world.data.update(
        grid_power=0,
        feedin_solar=False,
        inverter_derating_target=4400,
        feedin_effective_price=-0.03,
    )
    world.coordinator.config["max_inverter_power"] = 4400
    out = world.text()
    assert out["sun_now"] == "No sun is sold now"
    assert out["sun_why"].startswith("Selling sun would cost 3 cent per kWh now.")


def test_summer_with_full_batteries(world):
    """Held back, both batteries nearly full: normal, no warning and no alarm."""
    world.now = datetime(2026, 8, 2, 14, 30, tzinfo=ZONE)
    world.data.update(
        solar_production=900,
        house_consumption=870,
        grid_power=30,
        feedin_solar=False,
        feedin_effective_price=-0.04,
        inverter_derating_target=900,
    )
    world.data["smart_charge_plan"].update(
        battery_soc=98, known_until="2026-08-03T00:00:00+02:00"
    )
    world.data["battery_analysis"]["average_soc"] = 97.5
    out = world.text()
    assert out["now"] == "The battery rests"
    assert out["why"] == "The batteries are full enough."
    assert out["sun_now"] == "The solar panels are held back to 0.9 kW"
    assert out["next"] == "No grid charging until 24:00 today"
    assert out["warning"] is None


def test_sunny_day_limit_of_the_simple_rules(world):
    world.data["smart_charge_plan"] = {"enabled": False, "available": False}
    world.data["battery_analysis"]["max_soc_threshold"] = 30
    world.data["sunny_day_active"] = True
    assert world.text()["next_detail"].endswith(
        "up to 30%, both batteries together, to leave room for the sun of a sunny day."
    )


def test_inverter_that_does_not_follow_warns_late(world):
    world.data["inverter_derating_alarm"] = True
    assert world.text()["warning"] is None
    world.now += timedelta(minutes=31)
    assert world.text()["warning"] == "Too much sun power still flows out"


# --- car --------------------------------------------------------------------


def _car(world, **changes):
    world.data.update(changes)
    out = world.text()
    return out["car_state"], out["car_now"], out["car_why"]


def test_car_without_cable(world):
    assert _car(world) == (
        "no_cable",
        "No cable in the charger",
        "If you plug it in now, it waits: the price stays low for less than 2 hours.",
    )
    assert _car(world, car_grid_charging=True)[2] == (
        "If you plug it in now, it may charge: 19 cent is below the day's average of 21 cent."
    )


def test_car_with_cable(world):
    world.cable = "on"
    assert _car(world, car_grid_charging=True)[:2] == (
        "may_charge",
        "The car may charge, but takes no power now",
    )
    assert _car(world, car_grid_charging=False, car_price_limit=0.15) == (
        "waiting",
        "The car waits",
        "19 cent is above its limit of 15 cent.",
    )
    assert "no room" in _car(world, car_grid_charging=True, charger_limit=0)[2]


def test_where_the_limit_of_the_car_comes_from(world):
    world.cable = "on"
    world.data["average_threshold"] = None
    assert _car(world, car_grid_charging=True, car_price_limit=0.25)[2] == (
        "19 cent is below its fixed limit of 25 cent (the day's average is not known)."
    )
    world.data["average_threshold"] = 0.212
    world.data["car_permissive_mode_active"] = True
    assert "of 25 cent (you accept a higher price)" in _car(world)[2]
    world.data["car_price_limit"] = 0.187
    world.data["average_threshold"] = 0.187
    assert _car(world)[2] == "19 cent is just within the day's average of 19 cent."


def test_car_charges(world):
    world.cable = "on"
    state, now, why = _car(world, car_grid_charging=True, car_charging_power=4230)
    assert (state, now) == ("charging", "Charging with 4.2 kW, up to 90%")
    assert why == "19 cent is below the day's average of 21 cent."
    why = _car(world, car_grid_charging=False, car_price_limit=0.15)[2]
    assert why.startswith("The planner did not ask for this.")


def test_car_sun_only(world):
    world.cable = "on"
    out = _car(world, car_grid_charging=True, car_solar_only=True, car_price_limit=0.15)
    assert out[1] == "The car may use power from the sun"
    assert out[2] == "Only the sun, because 19 cent is above its limit of 15 cent."


def test_unknown_cable_and_power(world):
    world.cable = None
    assert _car(world, car_charging_power=None)[1] == "The car may not charge now"
    assert _car(world, car_grid_charging=True)[1] == "The car may charge now"


def test_ready_by(world):
    world.ready.enabled = True
    ready = {"ready_at": datetime(2026, 12, 16, 7, tzinfo=ZONE)}
    world.data["car_ready_plan"] = {**ready, "state": "not_connected"}
    assert _car(world)[2] == "Plug it in before 07:00."
    world.cable = "on"
    world.data["car_ready_plan"] = plan = {
        **ready,
        "control": True,
        "state": "waiting",
        "next_start": "2026-12-16T02:15:00+01:00",
        "expected_soc_at_ready": 90,
        "estimated_cost_eur": 3.2,
        "reason": "Cheaper from 02:15, 90% at 07:00",
    }
    assert _car(world)[1:] == (
        "The car waits",
        "It is cheaper from 02:15. About 90% at 07:00. Costs about €3.20.",
    )
    plan.update(state="charging")
    assert _car(world, car_grid_charging=True)[1:] == (
        "The car may charge, but takes no power now",
        "About 90% at 07:00. Costs about €3.20.",
    )
    plan.update(state="late", reason="Not enough time: about 71% at 07:00")
    out = world.text()
    assert out["warning"] == "The car will not be ready in time"
    assert "71%" in out["warning_action"]
    plan.update(state="blocked", reason="Charger is switched off")
    assert world.text()["warning"] == "The car does not follow the plan"


# --- half data, days, robustness ----------------------------------------------


def test_half_or_no_data_never_raises(world):
    full = world.text()
    for key in list(world.data):
        saved = world.data.pop(key)
        out = world.text()
        assert set(out) == set(full) and out["now"], key
        world.data[key] = saved
    out = world.explainer.build({})
    assert out["state"] == "unknown" and out["now"]
    assert explanation.PlanExplainer(None).build({})["now"]


def test_state_is_always_an_option(world):
    for watts in (-4000, -200, 0, 200, 4000):
        for allowed in (False, True):
            world.data.update(grid_power=watts - 1500, battery_grid_charging=allowed)
            assert world.text()["state"] in explanation.STATES


@pytest.mark.parametrize(
    ("now", "moment", "word"),
    [
        ("2026-12-15T21:40", "2026-12-16T00:00", "Tonight"),
        ("2026-12-15T21:40", "2026-12-15T23:00", "Tonight"),
        ("2026-12-15T21:40", "2026-12-16T13:00", "Tomorrow"),
        ("2026-12-16T01:00", "2026-12-16T03:00", "Tonight"),
        ("2026-12-16T01:00", "2026-12-17T03:00", "Tomorrow"),
        ("2026-12-15T09:00", "2026-12-15T13:00", "Today"),
        ("2026-12-15T09:00", "2026-12-17T13:00", "Thursday"),
    ],
)
def test_day_words(now, moment, word):
    now, moment = (
        datetime.fromisoformat(text).replace(tzinfo=ZONE) for text in (now, moment)
    )
    assert explanation.day_word(moment, now) == word


# --- the same plan that acts --------------------------------------------------


def test_schedule_follows_the_optimizer():
    params = SmartChargeParams(30, 20, 100, 0.8, 0.02, 4.5, 4.256, 0.24)
    prices = [0.19] * 8 + [0.13] * 20 + [0.30] * 40
    slots = [SmartChargeSlot(0.25, price, 0.05, 0.8, 0.0) for price in prices]
    result = optimize(15.0, slots, params)
    rows, cost = follow_plan(15.0, slots, params, result.charge_slots)
    assert {row[0] for row in rows} <= set(result.charge_slots)
    assert max(row[2] for row in rows) / 30 * 100 == pytest.approx(result.target_soc)
    assert follow_plan(15.0, slots, params, ())[1] > cost
    # A charge for the last few percent is not promised.
    assert follow_plan(29.5, slots, params, {0, 1}, 29.1)[0] == []


async def test_real_cycle_publishes_the_plan(smart):  # noqa: F811
    smart.prices = lambda start: 60.0 if start < NOW + timedelta(hours=8) else 5.0
    coordinator = smart.build()
    data = await _refresh(coordinator)
    out, plan = data["explanation"], data["smart_charge_plan"]
    assert out["mode"] == "plan"
    start = datetime.fromisoformat(out["windows"][0]["start"])
    assert start == datetime.fromisoformat(plan["next_charge_start"])
    assert out["target_soc"] == pytest.approx(plan["target_soc"], abs=1)
    assert out["benefit_eur"] > 0 and out["cost_eur"] > 0
    # Nothing extra on the switch that the big screen reads.
    assert "schedule" not in plan

    entity = sensor.PlanSensor(
        coordinator, MockConfigEntry(title="Electricity Planner")
    )
    assert entity.entity_id == "sensor.electricity_planner_plan"
    assert entity.native_value in entity.options
    assert set(entity.extra_state_attributes) == entity._unrecorded_attributes


async def test_real_cycle_car_limit_is_the_one_compared(smart):  # noqa: F811
    data = await _refresh(smart.build())
    limit = data["car_price_limit"]
    assert limit == data["price_analysis"]["price_threshold"]
    assert data["explanation"]["car_price_limit"] == round(limit, 3)


async def test_broken_explanation_never_stops_the_planner(
    smart, monkeypatch  # noqa: F811
):
    before = await _refresh(smart.build())
    monkeypatch.setattr(
        "custom_components.electricity_planner.smart_charging.follow_plan",
        lambda *_: (_ for _ in ()).throw(ValueError("x")),
    )
    monkeypatch.setattr(
        explanation.PlanExplainer,
        "_battery",
        lambda *_: (_ for _ in ()).throw(ValueError("x")),
    )
    after = await _refresh(smart.build())
    for key in ("battery_grid_charging", "grid_setpoint", "charger_limit"):
        assert after[key] == before[key]
    assert after["smart_charge_plan"]["available"]


async def test_smart_off_has_no_schedule(smart):  # noqa: F811
    coordinator = smart.build(**{CONF_SMART_CHARGE_ENABLED: False})
    data = await _refresh(coordinator)
    assert data["explanation"]["mode"] == "smart_off"
    assert coordinator._smart_charging_planner.schedule is None


# --- pages ---------------------------------------------------------------------


def test_pages_get_the_configured_batteries_and_car():
    import yaml

    config = yaml.safe_load(dashboard._load_template_text())
    entry = MockConfigEntry(
        data={},
        options={
            CONF_BATTERY_SOC_ENTITIES: ["sensor.small", "sensor.big"],
            CONF_BATTERY_CAPACITIES: {"sensor.big": 30.0, "sensor.small": 10.0},
            CONF_CAR_READY_SOC_ENTITY: "sensor.car",
        },
    )
    dashboard._add_device_cards(SimpleNamespace(data={}), entry, config)
    cards = [c for s in config["views"][4]["sections"] for c in s["cards"]]
    # Whole percents, as on the first page; a tile would show the decimals of its sensor.
    words = [c["content"] for c in cards if "sensor." in c.get("content", "")][-2:]
    assert re.findall(r"states\('([^']+)'\)", words[0])[0] == "sensor.car"
    assert words[1].startswith("| Battery, 30 kWh | {{ (states('sensor.big')")
    assert "sensor.small" in words[1].splitlines()[2]
    assert not [c for c in cards if c["type"].startswith("electricity_planner:")]

    config = yaml.safe_load(dashboard._load_template_text())
    dashboard._add_device_cards(SimpleNamespace(data={}), MockConfigEntry(), config)
    force = yaml.safe_load(dashboard._load_template_text(dashboard.FORCE_FILENAME))
    dashboard._replace_cards(config, dashboard.FORCE_CARD, force)
    standard = yaml.safe_load(
        dashboard._load_template_text(dashboard.STANDARD_FILENAME)
    )
    dashboard._replace_cards(config, dashboard.FIRST_PAGE_CARD, standard["cards"])
    dashboard._replace_cards(config, dashboard.PRICES_CARD, standard["prices"])
    dashboard._add_device_cards(SimpleNamespace(data={}), MockConfigEntry(), config)
    assert "electricity_planner:" not in str(config).replace(
        "electricity_planner:.", ""
    )


# --- the same in a few words -------------------------------------------------


def _brief(world):
    out = world.text()
    assert len(out["short"].split()) <= 4
    return out["short"], out["next_short"]


def test_short_texts_of_an_evening_and_a_night(world):
    world.plan_tonight()
    assert _brief(world) == ("Battery powers house", "Next: charges 00:00-06:30")
    world.charge()
    short, following = _brief(world)
    assert short == "Charging from grid"
    assert following == "Until 06:30, to 100%"


def test_short_text_without_a_planned_charge(world):
    world.smart.schedule = {"rows": [], "benefit_eur": 0}
    assert _brief(world)[1] in ("No grid charging today", "No grid charging planned")


def test_short_text_from_the_sun(world):
    world.data.update(solar_production=4000, house_consumption=500, grid_power=0)
    assert _brief(world)[0] == "Charging from sun"


def test_short_text_never_charge(world):
    world.data["manual_overrides"] = {
        "battery_grid_charging": {"value": False, "expires_at": None}
    }
    assert _brief(world)[1] == "Never charge is on"


def test_short_text_without_prices(world):
    world.data["price_analysis"]["data_available"] = False
    assert _brief(world)[1] == "Waiting for prices"


def test_short_text_when_nothing_can_be_read(world):
    world.data["grid_power"] = None
    assert _brief(world)[0] == "Not known"


def test_short_text_of_a_battery_that_keeps_its_rest(world):
    world.data.update(
        solar_production=0,
        house_consumption=600,
        grid_power=-600,
        battery_reserve_hold=True,
    )
    assert _brief(world)[0] == "Grid powers house"
