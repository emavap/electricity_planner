"""The stored day of a second meter: one reader that judges, one writer that counts.

These tests use real files. The first ones are the reproductions of the final gate.
"""

from __future__ import annotations

import asyncio
import json
import threading
from copy import deepcopy
from datetime import timedelta

import pytest
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from custom_components.electricity_planner import meter_connection, meter_file
from custom_components.electricity_planner import stored_file as module
from tests.test_meter_connection import FILE, _problems, house  # noqa: F401
from tests.test_smart_charging_setup import ready  # noqa: F401

# flake8: noqa: F811
_LOAD, _WRITE = Store._async_load, Store._async_write_data
_REMOVE = Store.async_remove


@pytest.fixture
def patch():
    """Undone before the test kit takes its own changes to Store back."""
    with pytest.MonkeyPatch.context() as made:
        yield made


@pytest.fixture
def disk(house, patch, tmp_path):
    """Keep the file of the meter on a real disk, and all others in memory."""
    load, write = Store._async_load, Store._async_write_data

    async def real_load(store):
        return await (_LOAD if store.key == FILE else load)(store)

    async def real_write(store, *data):
        await (_WRITE if store.key == FILE else write)(store, *data)

    patch.setattr(Store, "_async_load", real_load)
    patch.setattr(Store, "_async_write_data", real_write)
    patch.setattr(Store, "async_remove", _REMOVE)
    house.hass.config.config_dir = str(tmp_path)
    return tmp_path / ".storage" / FILE


async def moment():
    """Wait a little in real time; the clock of these tests stands still."""
    await asyncio.get_running_loop().run_in_executor(None, threading.Event().wait, 0.01)


async def _unload(house):
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    await house.settle()


async def _setup(house):
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await house.refresh()
    house.watch.update()


def _use(file):
    return json.loads(file.read_text())["data"]["account"]["use_kwh"]


async def _half_an_hour(house):
    await house.begin()
    await house.go(1800)
    await _unload(house)


# -- one reader -----------------------------------------------------------------------
async def test_a_good_file_goes_on_without_a_word(house, disk):
    await _half_an_hour(house)
    assert _use(disk) == pytest.approx(0.5)
    await _setup(house)
    assert house.number("use_today") == pytest.approx(0.5)
    assert house.state("status").state == "ok" and _problems(house) == []


def _account(**changes):
    return lambda record: record["data"]["account"].update(changes)


def _data(**changes):
    return lambda record: record["data"].update(changes)


WRONG = {
    "nan": _account(cost_eur=float("nan")),
    "infinite": _account(use_kwh=float("inf")),
    "too large to be finite": lambda r: r["data"]["account"].update(use_kwh="1e999"),
    "a day of 5,000 kWh": _account(use_kwh=5000.0, priced_kwh=5000.0),
    "parts that are not the whole": _account(priced_kwh=0.1),
    "a cost that no price gives": _account(cost_eur=40.0),
    "below zero": _account(missing_h=-1.0),
    "more hours than a day": _account(missing_h=30.0),
    "a field less": lambda r: r["data"]["account"].pop("power_kwh"),
    "no account": _data(account=None),
    "no moment": _data(at=None),
    "a moment without zone": _data(at="2026-12-15T12:00:00"),
    "another time": _data(at="2031-01-01T00:00:00+00:00"),
    "a price of 900": _data(price=900.0),
    "a nan counter": _data(total=float("nan")),
    "another planner": lambda r: r.update(key=FILE.replace("0123", "9999")),
    "another version": lambda r: r.update(version=7),
    "data is a list": lambda r: r.update(data=[1]),
}


@pytest.mark.parametrize("what", [*WRONG, "no json", "empty", "a list", "bytes"])
async def test_anything_else_starts_the_day_flagged(house, disk, what):
    await _half_an_hour(house)
    record = json.loads(disk.read_text())
    if what in WRONG:
        WRONG[what](record)
        disk.write_text(json.dumps(record).replace('"1e999"', "1e999"))
    else:
        other = {"no json": b"{", "empty": b"", "a list": b"[]", "bytes": b"\xff\xfe"}
        disk.write_bytes(other[what])
    await _setup(house)
    assert house.number("use_today") == pytest.approx(0, abs=1e-3)
    assert house.state("status").state == "attention"
    (told,) = _problems(house)
    assert "stored day" in told
    await house.go(600)
    await house.reload()
    assert _problems(house) == [told]  # for the rest of that day
    assert house.number("use_today") == pytest.approx(1 / 6, abs=1e-3)


async def test_a_long_time_without_a_measurement_is_told(house, disk):
    await _half_an_hour(house)
    house.freezer.tick(14 * 60)
    await _setup(house)
    assert _problems(house) == []  # a slow restart
    await _unload(house)
    house.freezer.tick(16 * 60)
    await _setup(house)
    (told,) = _problems(house)
    assert "nothing was measured from" in told


async def test_a_start_late_on_another_day_is_told(house, disk):
    await _half_an_hour(house)
    house.freezer.tick(18 * 3600)
    await _setup(house)
    (told,) = _problems(house)
    assert "today counts from" in told
    await house.reload()
    assert _problems(house) == [told]


async def test_an_energy_meter_catches_up_what_was_not_measured(house, disk):
    house.counter = ["1000.000"]
    await house.begin(energy_entities=["sensor.counter_0"])
    await house.go(600)
    await _unload(house)
    house.freezer.tick(3600)
    house.counter = ["1001.000"]
    await _setup(house)
    assert house.number("use_today") == pytest.approx(1, abs=0.01)
    assert _problems(house) == []


async def test_a_file_that_cannot_be_read_is_told_and_kept_beside(house, disk, patch):
    await _half_an_hour(house)
    good = disk.read_bytes()
    with pytest.MonkeyPatch.context() as unread:

        def refuse(_self):
            raise PermissionError("not now")

        unread.setattr(meter_connection.MeterFile, "_bytes", refuse)
        await _setup(house)
    (told,) = _problems(house)
    assert "stored day could not be read" in told
    await house.go(600)
    await house.reload()
    assert _problems(house) == [told]
    assert house.number("use_today") == pytest.approx(1 / 6, abs=1e-3)
    assert disk.with_name(FILE + ".unread").read_bytes() == good


# -- one writer -------------------------------------------------------------------------
async def test_an_older_writer_that_wakes_up_late_writes_nothing(house, disk, patch):
    """The gate: a write is held, the meter starts again, and then it goes on."""
    await house.begin()
    await house.go(600)
    old, released = house.watch, asyncio.Event()
    reached, write = asyncio.Event(), Store._async_write_data

    async def held(store, *data):
        if store is old.store and not reached.is_set():
            reached.set()
            await released.wait()
        await write(store, *data)

    patch.setattr(Store, "_async_write_data", held)
    late = asyncio.ensure_future(old.async_save())
    await reached.wait()
    await house.start_again()
    house.watch.account.use(1.0, 0.24)
    await house.watch.async_save()
    fresh = disk.read_bytes()
    assert _use(disk) > 1 and not late.done()
    released.set()
    await late
    assert disk.read_bytes() == fresh


async def test_a_write_that_hangs_in_the_disk_writes_nothing_when_it_wakes_up(
    house, disk, patch
):
    """Also when it hangs in its thread, just before the file would be replaced."""
    await house.begin()
    await house.go(600)
    old = house.watch
    reached, released = threading.Event(), threading.Event()
    make = module.write_side_file

    def slow(path, *more):
        make(path, *more)
        if not reached.is_set():
            reached.set()
            released.wait(60)

    patch.setattr(module, "write_side_file", slow)
    late = asyncio.ensure_future(old.async_save())
    while not reached.is_set():
        await moment()
    try:
        await house.start_again()
        house.watch.account.use(1.0, 0.24)
        await house.watch.async_save()
        fresh = disk.read_bytes()
        assert _use(disk) > 1 and not late.done()
    finally:
        released.set()
    await late
    assert disk.read_bytes() == fresh
    assert [p.name for p in disk.parent.iterdir()] == [FILE]  # no side file is left


async def test_an_old_write_never_lands_after_the_file_has_a_new_owner(
    hass, tmp_path, patch
):
    """Also when the new one has only read the file, and has not written yet."""
    patch.setattr(Store, "_async_write_data", _WRITE)
    hass.config.config_dir = str(tmp_path)
    old = module.OneWriterStore(hass, 1, FILE)
    await old.async_save({"n": 1})
    reached, released = threading.Event(), threading.Event()
    make = module.write_side_file

    def slow(path, *more):
        make(path, *more)
        reached.set()
        released.wait(60)

    patch.setattr(module, "write_side_file", slow)
    late = asyncio.ensure_future(old.async_save({"n": 2}))
    while not reached.is_set():
        await moment()
    module.OneWriterStore(hass, 1, FILE)
    released.set()
    await late
    file = tmp_path / ".storage" / FILE
    assert json.loads(file.read_text())["data"] == {"n": 1}


async def test_of_one_writer_the_last_write_counts(hass, tmp_path, patch):
    patch.setattr(Store, "_async_write_data", _WRITE)
    hass.config.config_dir = str(tmp_path)
    store = module.OneWriterStore(hass, 1, FILE)
    reached, released = threading.Event(), threading.Event()
    make = module.write_side_file

    def slow(path, *more):
        make(path, *more)
        if not reached.is_set():
            reached.set()
            released.wait(60)

    patch.setattr(module, "write_side_file", slow)
    first = asyncio.ensure_future(store.async_save({"n": 1}))
    while not reached.is_set():
        await moment()
    first.cancel()  # as at a time limit; its thread goes on
    await asyncio.wait([first])
    await store.async_save({"n": 2})
    released.set()
    await hass.async_add_executor_job(lambda: None)
    for _ in range(50):
        await moment()
    file = tmp_path / ".storage" / FILE
    assert json.loads(file.read_text())["data"] == {"n": 2}


async def test_a_late_write_does_not_bring_a_removed_meter_back(house, disk, patch):
    await house.begin()
    await house.go(600)
    old = house.watch
    await old.async_save()
    await house.store()
    await house.settle()
    assert not disk.exists()
    await old.async_save()
    assert not disk.exists()


async def test_the_file_is_as_home_assistant_writes_it(hass, tmp_path, patch):
    """Same bytes and same rights, so nothing of the first house's file changes."""
    patch.setattr(Store, "_async_write_data", _WRITE)
    hass.config.config_dir = str(tmp_path)
    data = {"a": [1.5, None, "é"], "b": {"c": True}}
    found = []
    for kind in (Store, module.OneWriterStore):
        await kind(hass, 2, "one.file").async_save(deepcopy(data))
        file = tmp_path / ".storage" / "one.file"
        found.append((file.read_bytes(), file.stat().st_mode))
        file.unlink()
    assert found[0] == found[1]


async def test_what_was_saved_is_counted_from_the_right_moment(house, disk):
    await _half_an_hour(house)
    at = dt_util.parse_datetime(json.loads(disk.read_text())["data"]["at"])
    assert dt_util.utcnow() - at < timedelta(seconds=1)


# -- the complete proof: real files, and every field of them wrong in every way ----------
async def _power(house):
    await house.begin()
    await house.go(1800)


async def _no_price(house):
    house.price = None
    await _power(house)


async def _paid_to_use(house):
    house.price = -0.2
    await _power(house)


async def _gives_back(house):
    house.watts = -1500
    await _power(house)


async def _price_goes(house):
    await _power(house)
    house.hass.states.async_set("input_number.price", "unavailable")
    house.price = None
    await house.go(600)


async def _meter_goes(house):
    await _power(house)
    await house.go(1800, report=False)


async def _just_begun(house):
    await house.begin()


async def _counter(house):
    house.counter = ["1000.000"]
    await house.begin(energy_entities=["sensor.counter_0"])
    await house.go(900)
    house.counter = ["1000.500"]
    await house.go(900)


async def _two_counters(house):
    house.counter = ["1000", "20"]
    await house.begin(energy_entities=["sensor.counter_0", "sensor.counter_1"])
    house.counter = ["1001", "20"]
    await house.go(1800)


async def _silent_counter(house):
    await house.begin(energy_entities=["sensor.counter_0"])
    await house.go(1800)


async def _replaced_counter(house):
    """The hours that were lost begin before this day did."""
    house.freezer.move_to("2026-12-15 20:00:00+00:00")
    await _counter(house)
    house.counter = None  # it says nothing until the night
    await house.go(5 * 3600, 120)
    house.counter = ["3.000"]
    await house.go(60)
    day = house.watch.account
    assert day.missing_h > (dt_util.utcnow() - day.since).total_seconds() / 3600 + 1


async def _over_midnight(house):
    house.freezer.move_to("2026-12-15 22:30:00+00:00")
    await house.begin()
    await house.go(3600)


async def _counter_over_midnight(house):
    house.freezer.move_to("2026-12-15 22:30:00+00:00")
    await _counter(house)
    await house.go(300)


KINDS = {
    kind.__name__[1:]: kind
    for kind in (
        _power,
        _no_price,
        _paid_to_use,
        _gives_back,
        _price_goes,
        _meter_goes,
        _just_begun,
        _counter,
        _two_counters,
        _silent_counter,
        _replaced_counter,
        _over_midnight,
        _counter_over_midnight,
    )
}


@pytest.mark.parametrize("kind", KINDS)
async def test_every_file_of_our_own_writer_goes_on_without_a_word(house, disk, kind):
    await KINDS[kind](house)
    await _unload(house)
    record = json.loads(disk.read_text())
    assert record["data"]["closed"] is True
    before = record["data"]["account"]
    house.freezer.tick(60)
    await _setup(house)
    assert house.watch.incomplete is None
    assert not [told for told in _problems(house) if "stored day" in told]
    assert house.watch.account.use_kwh >= before["use_kwh"] - 1e-9
    assert house.watch.account.since.isoformat() == before["since"]


REMOVED = object()
WAYS = {
    "removed": REMOVED,
    "null": None,
    "text": "x",
    "empty text": "",
    "a number as text": "0.5",
    "true": True,
    "false": False,
    "empty list": [],
    "list": [1],
    "object": {},
    "nan": float("nan"),
    "infinite": float("inf"),
    "below zero": -1.0,
    "far too large": 1e12,
    "a whole number without end": 10**400,
}
# A file with this change is itself a good one, so nobody can see that it was changed.
GOOD_TOO = {
    ("minor_version", "removed"): "Home Assistant: a file without it is of version 1",
    ("data.price", "null"): "no price was known at that moment",
    ("data.price", "below zero"): "prices below zero exist",
    ("data.account.cost_eur", "below zero"): "what was paid to use the energy",
    ("data.total", "below zero"): "a helper that counts may stand below zero",
    ("data.counter", "null"): "a connection that was stored without this choice",
    ("data.counter", "empty list"): "a connection without an energy meter",
    ("data.closed", "true"): "closed by the program",
    ("data.incomplete", "null"): "a complete day",
}
# In which kind of file each of them can be seen at all.
SEEN = {
    "power": {
        ("minor_version", "removed"),
        ("data.price", "null"),
        ("data.price", "below zero"),
        ("data.account.cost_eur", "below zero"),
        ("data.counter", "null"),
    },
    "no_price": {
        ("minor_version", "removed"),
        ("data.price", "below zero"),
        ("data.counter", "null"),
    },
    "counter": {
        ("minor_version", "removed"),
        ("data.price", "null"),
        ("data.price", "below zero"),
        ("data.account.cost_eur", "below zero"),
        ("data.total", "below zero"),
    },
    "silent_counter": {
        ("minor_version", "removed"),
        ("data.price", "null"),
        ("data.price", "below zero"),
        ("data.counter", "null"),
        ("data.counter", "empty list"),
    },
    "not closed": {("data.closed", "true")},
    "flagged": {("data.incomplete", "null")},
}


def _paths(value, before=()):
    """Return every field at every level."""
    for key, inner in value.items():
        yield (*before, key)
        if isinstance(inner, dict):
            yield from _paths(inner, (*before, key))


def _changed(record, path, new):
    record = deepcopy(record)
    place = record
    for key in path[:-1]:
        place = place[key]
    if new is REMOVED:
        del place[path[-1]]
    else:
        place[path[-1]] = new
    return record


@pytest.mark.parametrize("kind", SEEN)
async def test_every_field_wrong_in_every_way_is_flagged(house, disk, kind):
    await KINDS.get(kind, _power)(house)
    if kind == "flagged":
        house.watch.incomplete = "what was counted after 12:00 was not saved"
    await house.watch.async_save(closed=kind != "not closed")
    good = json.loads(disk.read_text())

    def flagged(record):
        # As it is read from the disk; "nan" and "infinite" exist in such a file.
        read = json.loads(json.dumps(record))
        found = meter_file.judge(read, FILE, False, dt_util.utcnow())
        assert found.wrong is None or found.wrong.strip()
        return found.wrong is not None

    assert flagged(good) is (kind in ("not closed", "flagged"))
    paths = list(_paths(good))
    assert len(paths) == 4 + 8 + 10  # of the file, its data, and the account
    passed, count = set(), 0
    for path in paths:
        now = good
        for key in path:
            now = now[key]
        for way, new in WAYS.items():
            if type(new) is type(now) and new == now:
                continue
            count += 1
            if not flagged(_changed(good, path, new)):
                passed.add((".".join(path), way))
    assert count > 300
    assert passed == SEEN[kind]
    assert passed <= set(GOOD_TOO)
    for path in ((), ("data",), ("data", "account")):
        assert flagged(_changed(good, (*path, "unknown"), 1)), path


def test_every_exception_is_really_seen():
    assert set().union(*SEEN.values()) == set(GOOD_TOO)


@pytest.mark.parametrize(
    "changes",
    [
        {"total_at": "not a date"},
        {"total_at": "2026-12-15T11:10:00+00:00"},
        {"counter": {"not": "entity ids"}},
        {"counter": ["no entity"]},
        {"day": "2026-12-10"},
        {"day": "20261215"},
        {"counter": ["sensor.a", "sensor.a"]},
        {"at": "2026-12-15 11:30:00+00:00"},
        {"at": "2026-12-15T12:30:00+01:00"},
    ],
)
async def test_the_form_counts_too(house, disk, changes):
    await _power(house)
    await _unload(house)
    record = json.loads(disk.read_text())
    day = changes.pop("day", None)
    record["data"].update(changes)
    if day:
        record["data"]["account"]["day"] = day
    found = meter_file.judge(record, FILE, False, dt_util.utcnow())
    assert found.account is None and "is damaged" in found.wrong
