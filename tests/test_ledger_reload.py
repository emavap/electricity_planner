# flake8: noqa: F811
"""The cost account of the first battery over a reload, with real files (H15)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta

import pytest
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.electricity_planner import const as c
from custom_components.electricity_planner.energy_ledger import EnergyOrigin
from tests.test_smart_charging_setup import _setup, ready  # noqa: F401

LEVEL = "sensor.battery_soc_1"
# The test kit keeps files in memory; here they are real.
_LOAD, _WRITE = Store._async_load, Store._async_write_data


class Site:
    """The planner of one house, with its files in a folder of its own."""

    def __init__(self, hass, freezer, folder):
        self.hass, self.freezer, self.folder = hass, freezer, folder
        self.writes = []  # (store object, lots)

    async def begin(self):
        self.entry, _ = await _setup(self.hass)
        await self.level(50)
        return self

    @property
    def keeper(self):
        return self.hass.data[c.DOMAIN][self.entry.entry_id].ledger_keeper

    @property
    def lots(self):
        return self.keeper.energy_ledger.as_dict()

    @property
    def file(self):
        return (
            self.folder / ".storage" / f"{c.DOMAIN}.{self.entry.entry_id}.energy_ledger"
        )

    def stored(self):
        return json.loads(self.file.read_text())["data"]

    async def settle(self):
        await self.hass.async_block_till_done(wait_background_tasks=True)

    async def level(self, percent):
        unit = {"unit_of_measurement": "%"}
        self.hass.states.async_set(LEVEL, str(percent), unit, force_update=True)
        await self.hass.data[c.DOMAIN][self.entry.entry_id].async_refresh()
        await self.settle()

    async def go(self, seconds):
        for _ in range(seconds // 30):
            self.freezer.tick(30)
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await self.settle()

    def charging(self, price):
        """The planner has told the battery to charge at this price, and not before."""
        self.keeper._set_ledger_charge_intent(None)
        self.keeper._set_ledger_charge_intent(
            {
                "at": dt_util.utcnow(),
                "origin": EnergyOrigin.GRID,
                "buy_cost": price,
                "power_w": 30_000.0,
            }
        )

    async def charge(self, percent, price):
        if price is not None:
            self.charging(price)
        else:
            self.keeper._set_ledger_charge_intent(None)
        self.freezer.tick(60)
        await self.level(percent)

    async def reload(self):
        assert await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.settle()


@pytest.fixture
async def house(ready, freezer, tmp_path):
    ready.config.config_dir = str(tmp_path)
    site = Site(ready, freezer, tmp_path)

    async def watched(store, data):
        if store.key.endswith("energy_ledger"):
            await site.before_write(store)
            site.writes.append(store)
        await _WRITE(store, data)

    async def nothing(_store):
        return None

    site.before_write = nothing
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Store, "_async_load", _LOAD)
        patch.setattr(Store, "_async_write_data", watched)
        yield await site.begin()


def _own_store(keeper):
    return keeper._energy_ledger_store._store


@pytest.mark.parametrize("price", [0.21, -0.08, 0.0, None])
async def test_one_minute_after_a_charge(house, price):
    await house.go(330)  # the first write has been done: an old file is there
    before = house.stored()
    await house.charge(52, price)
    lots, old, store = house.lots, house.keeper, _own_store(house.keeper)
    assert lots != before["ledger"]  # not in the file yet
    origins = [(lot["origin"], lot["buy_cost_eur_per_kwh"]) for lot in lots["lots"]]
    if price is not None:
        assert ("grid", price) in origins
    await house.go(60)
    lots = house.lots
    house.writes.clear()
    await house.reload()
    assert house.keeper is not old
    assert house.lots == lots and house.stored()["ledger"] == lots
    assert house.writes == [store]
    # Later the new one writes; the old one never, also not after a late update.
    old._energy_ledger.reset_to_unknown(1)
    old._schedule_energy_ledger_save()
    await house.charge(53, 0.33)
    lots = house.lots
    await house.go(600)
    assert house.stored()["ledger"] == lots
    assert store not in house.writes[1:] and len(house.writes) > 1


async def test_after_twenty_quiet_minutes(house):
    await house.charge(52, 0.21)
    await house.go(330)
    lots, count = house.lots, len(house.writes)
    await house.go(1200)
    assert len(house.writes) == count  # without a change there is no write
    await house.reload()
    assert house.lots == lots
    assert house.keeper.energy_ledger_status != "observation_gap"
    await house.go(600)
    assert house.stored()["ledger"] == lots


async def test_during_a_charge(house):
    await house.charge(52, 0.21)
    house.charging(0.21)
    lots = house.lots
    await house.reload()
    assert house.lots == lots
    assert house.keeper.energy_ledger_diagnostics()["observed_energy_kwh"] > 0
    await house.go(600)
    assert house.stored()["ledger"] == lots


async def _last_good(house):
    await house.charge(52, 0.21)
    await house.go(330)
    good = house.file.read_text()
    await house.charge(53, 0.40)
    return good


async def test_a_refused_write_keeps_the_last_good_file(house, caplog):
    good = await _last_good(house)

    async def refuse(_store):
        raise WriteError("no space left")

    house.before_write = refuse
    await house.reload()
    assert house.file.read_text() == good
    assert "no space left" in caplog.text
    assert house.keeper.energy_ledger_initialized


async def test_another_error_does_not_stop_the_reload(house, caplog):
    good = await _last_good(house)

    async def fail(_store):
        raise RuntimeError("something else")

    house.before_write = fail
    await house.reload()
    assert house.file.read_text() == good
    assert "is not written before the reload" in caplog.text


@pytest.mark.parametrize("already", [False, True])
async def test_a_write_that_hangs(house, caplog, already):
    """Also when an earlier write hangs, and the next one is waiting behind it."""
    good = await _last_good(house)
    store, go_on = _own_store(house.keeper), asyncio.Event()

    async def hang(one):
        if one is store:
            await go_on.wait()
            raise WriteError("the disk came back too late")

    house.before_write = hang
    if already:
        earlier = house.hass.loop.create_task(store._async_handle_write_data())
        await asyncio.sleep(0)
        house.keeper._schedule_energy_ledger_save()
        assert store._delay_handle is not None
    house.writes.clear()
    # The limit follows the same clock as the test, so time must go on.
    reload, waited = house.hass.loop.create_task(house.reload()), 0
    while not reload.done() and waited < 60:
        time.sleep(0.002)
        await asyncio.sleep(0)
        house.freezer.tick(0.05)
        waited += 0.05
    await reload
    assert 9 <= waited <= 30
    assert "is not written before the reload" in caplog.text
    assert house.file.read_text() == good
    if already:
        go_on.set()
        await earlier
    house.before_write = lambda _one: asyncio.sleep(0)
    await house.charge(54, 0.5)
    lots = house.lots
    await house.go(600)
    assert store not in house.writes
    assert house.stored()["ledger"] == lots


async def test_an_unload_that_fails_goes_on_with_the_same_ledger(house, monkeypatch):
    async def refuse(*_args):
        return False

    await house.charge(52, 0.21)
    house.writes.clear()
    with monkeypatch.context() as patch:
        patch.setattr(house.hass.config_entries, "async_unload_platforms", refuse)
        assert not await house.hass.config_entries.async_unload(house.entry.entry_id)
    assert not house.writes and house.keeper._energy_ledger_store is not None
    await house.go(330)
    assert house.stored()["ledger"] == house.lots


async def test_a_ledger_that_never_started_writes_nothing(house):
    await house.charge(52, 0.21)
    await house.go(330)
    good = house.file.read_text()
    house.keeper._reset_energy_ledger("uninitialized")
    await house.keeper.async_close()
    assert house.file.read_text() == good


async def test_only_the_ledger_file_is_written_differently(house):
    """Same name, version and fields as in 7.0.0."""
    await house.go(330)
    usual = json.loads(house.file.read_text())
    await house.reload()
    after = json.loads(house.file.read_text())
    assert {k: v for k, v in usual.items() if k != "data"} == {
        k: v for k, v in after.items() if k != "data"
    }
    assert set(usual["data"]) == set(after["data"])
    assert (
        timedelta(0)
        <= dt_util.utcnow() - dt_util.parse_datetime(after["data"]["observed_at"])
        < timedelta(minutes=1)
    )
