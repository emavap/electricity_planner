"""A known cost of exactly zero is a cost; use without a price is something else."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.electricity_planner.bank_account import (
    PRICED,
    UNKNOWN,
    BankAccount,
)
from custom_components.electricity_planner.joint_plan import SideFlow
from custom_components.electricity_planner.shared_plan import SharedPlan
from tests.test_in_memory import _again, _meter, clock  # noqa: F401
from tests.test_price_gap import WHOLE, here, ready, site  # noqa: F401

DAY = date(2026, 12, 15)
NAME = "sensor.electricity_planner_annex_plan_"


def _shown(account):
    row = account.totals("")["annex"]
    SharedPlan._mark_unknown(row)
    return row


def _buy(account, kwh, price, sell=0.0):
    flow = SideFlow(0, 0, 0, max(0, kwh), max(0, -kwh))
    account.step(DAY, 1, [flow], [(price, sell)], 0.8, 0.0)


@pytest.mark.parametrize("field", ["bought_eur", "house_eur"])
@pytest.mark.parametrize("prices", [(0.25, -0.25), (0.0,)])
def test_what_adds_up_to_zero_stays_zero(field, prices):
    account = BankAccount(["annex"])
    for price in prices:
        _buy(account, 1, price)
    _buy(account, 0.1, None)
    row = _shown(account)
    assert row[field] == 0 and row[UNKNOWN[field]] == pytest.approx(0.1)
    assert not set(PRICED.values()) & set(row)


def test_sold_and_measured_amounts_follow_the_same_rule():
    account = BankAccount(["annex"])
    _buy(account, -1, 0.3, 0.1)
    _buy(account, -1, 0.3, -0.1)
    _buy(account, -1, 0.3, None)
    account.add_measured(DAY, "annex", 0.0, 0.5, priced_kwh=1.0)
    row = _shown(account)
    assert (row["sold_eur"], row["measured_eur"]) == (0, 0)


@pytest.mark.parametrize("amount", [*UNKNOWN])
def test_without_any_price_there_is_no_amount(amount):
    account = BankAccount(["annex"])
    _buy(account, 1, None, None)
    _buy(account, -1, None, None)
    account.add_measured(DAY, "annex", 0.0, 1.0)
    row = _shown(account)
    assert row[amount] is None and amount in row["incomplete"]


async def _sum(hass, start, entity):
    await async_wait_recording_done(hass)
    for minutes in (0, 5):
        do_adhoc_statistics(hass, start=start + timedelta(minutes=minutes))
    await async_wait_recording_done(hass)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        {entity},
        "5minute",
        None,
        {"sum"},
    )
    return found[entity][-1]["sum"]


async def test_the_statistics_do_not_keep_a_charge_that_was_cancelled(
    here,  # noqa: F811
):
    hass, start = here.hass, datetime(2026, 12, 15, 14, tzinfo=timezone.utc)
    here.freezer.move_to(start - timedelta(seconds=10))
    await here.begin(WHOLE)
    here.plan.account = BankAccount(here.plan.account.keys)
    seen = []

    async def show():
        plan = {**here.plan.result, **here.plan._account_result()}
        here.coordinator.async_set_updated_data(
            {**here.coordinator.data, "shared_plan": plan}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        seen.append(hass.states.get(f"{NAME}measured_eur").state)

    await show()
    here.freezer.move_to(start + timedelta(seconds=30))
    await show()
    for bookings in ([(0.25, 0.0)], [(0.0, 0.1), (-0.25, 0.0)]):
        here.freezer.tick(30)
        for eur, unknown in bookings:
            here.plan.account.add_measured(DAY, "annex", eur, unknown)
        await show()
    assert [float(value) for value in seen] == [0, 0, 0.25, 0]
    here.freezer.tick(265)
    await _again(here)
    await show()
    assert await _sum(hass, start, f"{NAME}measured_eur") == pytest.approx(0)


async def test_the_last_interval_before_a_reload_reaches_the_statistics(
    here, clock  # noqa: F811
):
    """Booked beside the last update, so not shown by it."""
    start = datetime(2026, 12, 15, 14, tzinfo=timezone.utc)
    here.freezer.move_to(start - timedelta(seconds=10))
    here.price_two("0.60")
    await here.begin(WHOLE)
    hass, entity = here.hass, f"{NAME}measured_eur"
    here.meter_one()
    _meter(here, "1300")
    await hass.async_block_till_done(wait_background_tasks=True)
    for _ in range(3):
        clock.now += 24
        here.freezer.tick(24)
        _meter(here, "1300")
        here.meter_one()
        data = await here.coordinator._async_update_data()
        here.coordinator.async_set_updated_data(data)
        await hass.async_block_till_done(wait_background_tasks=True)
    clock.now += 24
    here.freezer.tick(24)
    _meter(here, "1300")
    here.meter_one()
    await here.plan._async_run(dict(here.coordinator.data))
    total = here.plan._account_result()["since_start"]["annex"]["measured_eur"]
    missing = total - float(hass.states.get(entity).state)
    assert missing > 0.004  # the last 24 seconds at least
    here.freezer.tick(10)
    await _again(here)
    await here.coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await _sum(hass, start, entity) == pytest.approx(total, abs=2e-4)
