"""The site model: contracts, grid connections, and the present settings as N=1."""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner.contracts import (
    Contract,
    Contracts,
    DynamicPrice,
    FixedPrice,
    MonthlyPrice,
    contracts_from_config,
)
from custom_components.electricity_planner.site import (
    GridConnection,
    Site,
    site_from_config,
)

NOON = datetime(2026, 12, 16, 11, tzinfo=timezone.utc)  # a Wednesday


@pytest.fixture(autouse=True)
def _brussels():
    before = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/Brussels"))
    yield
    dt_util.set_default_time_zone(before)


def _contract(buy, **extra):
    return Contract(buy=buy, vat=1.06, sell_multiplier=1.0, sell_offset=0.0, **extra)


def _connection(key):
    return GridConnection(key, contracts_from_config({}), None, None, 5000, 3000)


def test_present_settings_give_exactly_the_old_price():
    """Bit for bit the formula of 6.11.1, over the whole range of settings."""
    rng = random.Random(7)
    for _ in range(2000):
        m, o, vat = rng.uniform(0.5, 2), rng.uniform(-0.1, 0.2), rng.uniform(1, 1.25)
        raw, transport = rng.uniform(-0.5, 1.5), rng.uniform(0, 0.3)
        contracts = contracts_from_config(
            {
                "price_adjustment_multiplier": m,
                "price_adjustment_offset": o,
                "buy_vat_multiplier": vat,
                "feedin_adjustment_multiplier": m,
                "feedin_adjustment_offset": o,
            }
        )
        expected = (raw * m + o + transport) * vat
        assert contracts.buy_price(raw, transport, NOON) == expected
        assert contracts.sell_price(raw, NOON) == raw * m + o


def test_present_settings_are_one_connection():
    site = site_from_config(
        {
            "grid_power_entity": "sensor.meter",
            "monthly_grid_peak_entity": "sensor.peak",
            "max_grid_power": 5200.0,
            "max_battery_power": 4500.0,
        }
    )
    assert len(site.connections) == 1
    main = site.main
    assert (main.grid_power_entity, main.month_peak_entity) == (
        "sensor.meter",
        "sensor.peak",
    )
    assert (main.max_grid_power, main.max_battery_power) == (5200.0, 4500.0)


def test_empty_settings_use_the_defaults():
    main = site_from_config({}).main
    assert (main.max_grid_power, main.max_battery_power) == (15000, 3000)
    assert main.contracts.buy_price(0.1, 0.05, NOON) is not None


def test_a_changed_setting_counts_at_once():
    config = {"max_grid_power": 4000}
    before = site_from_config(config).main
    config["max_grid_power"] = 3000
    assert site_from_config(config).main.max_grid_power == 3000
    assert before.max_grid_power == 4000


def test_fixed_price_ignores_the_hour():
    contracts = Contracts((_contract(FixedPrice(0.20)),))
    prices = {contracts.buy_price(raw, 0.1, NOON) for raw in (-0.5, 0.0, 0.9)}
    assert prices == {(0.20 + 0.1) * 1.06}


def test_day_and_night_price():
    price = FixedPrice(day=0.20, night=0.10)
    assert price.energy(0, NOON) == 0.20
    assert price.energy(0, NOON + timedelta(hours=11)) == 0.10  # 23:00
    assert price.energy(0, NOON + timedelta(days=3)) == 0.10  # Saturday


def test_monthly_price_uses_the_local_month_and_never_guesses():
    price = MonthlyPrice(1.02, 0.03, (("2026-12", 0.2), ("2027-01", 0.1)))
    last_hour = datetime(2026, 12, 31, 22, 30, tzinfo=timezone.utc)
    assert price.energy(0.9, last_hour) == 0.2 * 1.02 + 0.03
    assert price.energy(0.9, last_hour + timedelta(hours=1)) == 0.1 * 1.02 + 0.03
    assert price.energy(0.9, last_hour + timedelta(days=40)) is None
    assert Contracts((_contract(price),)).buy_price(0.9, 0.1, NOON) is not None


def test_a_temporary_contract_changes_by_itself_at_local_midnight():
    temporary = _contract(FixedPrice(0.30), last_day=date(2026, 12, 31))
    following = _contract(DynamicPrice(1.0, 0.0), first_day=date(2027, 1, 1))
    contracts = Contracts((following, temporary))
    midnight = datetime(2026, 12, 31, 23, tzinfo=timezone.utc)
    assert contracts.at(midnight - timedelta(seconds=1)) is temporary
    assert contracts.at(midnight) is following


def test_no_price_in_a_gap_between_contracts():
    contracts = Contracts((_contract(FixedPrice(0.3), last_day=date(2026, 12, 15)),))
    assert contracts.at(NOON) is None
    assert contracts.buy_price(0.1, 0.1, NOON) is None
    assert contracts.sell_price(0.1, NOON) is None


@pytest.mark.parametrize("second_first_day", [None, date(2026, 12, 31)])
def test_two_contracts_on_one_day_are_refused(second_first_day):
    with pytest.raises(ValueError):
        Contracts(
            (
                _contract(FixedPrice(0.3), last_day=date(2026, 12, 31)),
                _contract(FixedPrice(0.2), first_day=second_first_day),
            )
        )


def test_a_site_has_different_connections():
    assert Site((_connection("a"), _connection("b"))).main.key == "a"
    for wrong in ((), (_connection("a"), _connection("a"))):
        with pytest.raises(ValueError):
            Site(wrong)
