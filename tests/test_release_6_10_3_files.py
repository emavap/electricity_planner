"""Release 6.10.3: stored files that are damaged, missing or slow."""

from __future__ import annotations

import json
import time
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electricity_planner import manual_overrides
from custom_components.electricity_planner.const import DOMAIN
from custom_components.electricity_planner.coordinator import (
    ElectricityPlannerCoordinator,
)
from custom_components.electricity_planner.energy_ledger import LEDGER_STORAGE_VERSION

# The test kit keeps the Store in memory; here the files are what is tested.
REAL = {name: getattr(Store, name) for name in ("_async_load", "_async_write_data")}

BATTERY, CAR = "battery_grid_charging", "car_grid_charging"
CHOICES, SESSIONS = "manual_overrides", "battery_charging_state"
FILES = (
    "car_permissive_mode",
    CHOICES,
    "runtime_modes",
    SESSIONS,
    "energy_ledger",
    "car_ready",
)


class Planner:
    """The real coordinator with real files in a directory of its own."""

    def __init__(self, hass, folder: Path) -> None:
        self.hass, self.folder = hass, folder / ".storage"
        self.folder.mkdir()
        hass.config.config_dir = str(folder)
        self.entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="one")
        self.now = None

    def file(self, name: str) -> Path:
        return self.folder / f"{DOMAIN}.one.{name}"

    def aside(self, name: str) -> list[Path]:
        return sorted(self.folder.glob(f"{DOMAIN}.one.{name}.corrupt.*"))

    def write(self, name: str, data) -> None:
        self.file(name).write_text(json.dumps({"version": 1, "key": "x", "data": data}))

    def read(self, name: str):
        return json.loads(self.file(name).read_text())["data"]

    async def start(self):
        self.now = ElectricityPlannerCoordinator(self.hass, self.entry)
        await self.now.async_initialize_persistent_state()
        return self.now

    @property
    def slots(self):
        return self.now._manual_override_manager.slots

    def stopped(self) -> bool:
        return all((self.slots[key] or {}).get("value") is False for key in SLOTS)

    def page(self) -> str:
        now = dt_util.utcnow()
        found = self.now._explainer._warning({"price_analysis": {}}, now)
        return found["warning"] or ""


SLOTS = (BATTERY, CAR)


@pytest.fixture
async def planner(hass, tmp_path):
    with pytest.MonkeyPatch.context() as patch:
        for name, method in REAL.items():
            patch.setattr(Store, name, method)
        yield Planner(hass, tmp_path)


async def test_the_first_start_needs_no_choice(planner):
    await planner.start()
    assert planner.slots[BATTERY] is None and planner.slots[CAR] is None
    assert planner.read(CHOICES) == {"overrides": {}}
    await planner.start()
    assert planner.slots[BATTERY] is None and planner.page() == ""


async def test_an_update_from_an_older_version_without_choices(planner):
    planner.write(SESSIONS, {"previous_battery_grid_charging": False})
    await planner.start()
    assert planner.slots[BATTERY] is None
    assert planner.read(SESSIONS)["choices_stored"] is True


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b'{"version": 1, "data": {"overr',
        b"{}",
        b"\x00\xff\x00",
        b'{"version": 1}',
        b'{"version": 1, "data": [1, 2]}',
        b'{"version": 1, "data": {"overrides": [1]}}',
        b'{"version": 1, "data": {"overrides": {"battery_grid_charging": 1}}}',
        b'{"version": 1, "data": {"overrides": {"battery_grid_charging":'
        b' {"value": "no"}}}}',
        b'{"version": 1, "data": {"overrides": {"battery_grid_charging":'
        b' {"value": false, "expires_at": "2026-02-31T01:00:00+00:00"}}}}',
    ],
)
async def test_damaged_choices_stop_all_charging(planner, content):
    await planner.start()
    planner.file(CHOICES).write_bytes(content)
    await planner.start()
    assert planner.stopped()
    assert [path.read_bytes() for path in planner.aside(CHOICES)] == [content]
    assert "could not be read" in planner.page()
    # Also after the next start, until the owner chooses.
    await planner.start()
    assert planner.stopped() and "could not be read" in planner.page()
    await planner.now.async_end_never_charge()
    assert planner.slots[BATTERY] is None and planner.slots[CAR] is None
    await planner.start()
    assert planner.slots[BATTERY] is None and planner.page() == ""


async def test_a_lost_file_with_choices_stops_all_charging(planner):
    await planner.start()
    planner.file(CHOICES).unlink()
    await planner.start()
    assert planner.stopped()


async def test_choices_and_sessions_lost_together(planner):
    await planner.start()
    planner.file(CHOICES).unlink()
    planner.file(SESSIONS).write_text("damaged")
    await planner.start()
    assert planner.stopped()


async def test_the_owner_chooses_the_car_only(planner):
    await planner.start()
    planner.file(CHOICES).write_text("damaged")
    await planner.start()
    await planner.now.async_start_force_charge("car")
    assert planner.slots[CAR]["value"] is True
    assert not planner.slots[CAR].get("suspended")
    assert planner.slots[BATTERY]["value"] is False
    await planner.now.async_set_manual_override("battery", False, None, "x")
    assert planner.page() == "The file with your choices could not be read"


@pytest.mark.parametrize("file", FILES)
@pytest.mark.parametrize("content", ["", '{"version": 1, "data": ["x"]}'])
async def test_one_damaged_file_leaves_the_other_choices(planner, file, content):
    await planner.start()
    await planner.now.async_set_manual_override("battery", False, None, "mine")
    await planner.now.async_set_arbitrage_mode("mine")
    planner.file(file).write_text(content)
    await planner.start()
    assert planner.slots[BATTERY]["value"] is False
    assert planner.now.is_arbitrage_mode_enabled() is (file != "runtime_modes")
    if file != CHOICES:
        assert planner.slots[BATTERY]["reason"] == "mine"
        assert planner.slots[CAR] is None
    assert [path.read_text() for path in planner.aside(file)] == [content]
    assert "could not be read" in planner.page()


@pytest.mark.parametrize("bad", ["2026-02-31T02:00:00+00:00", 5])
async def test_one_damaged_part_of_the_sessions(planner, bad):
    peak = {"applied": 3000, "seen": 3000, "rose_at": bad, "month": "2026-12"}
    planner.write(
        SESSIONS, {"battery_grid_charging_locked_threshold": 0.2, "month_peak": peak}
    )
    await planner.start()
    assert planner.now.battery_session.locked_threshold == 0.2
    assert planner.now.month_peak.applied is None
    assert len(planner.aside(SESSIONS)) == 1


@pytest.mark.parametrize("name", ["plugged_at", "ready_at"])
async def test_a_damaged_car_plan_is_off(planner, name):
    planner.write(
        "car_ready",
        {"enabled": True, "ready_at": "2099-01-01T06:00:00+00:00"}
        | {name: "2026-02-31T01:00:00+00:00"},
    )
    await planner.start()
    assert planner.now.car_ready.enabled is False
    assert len(planner.aside("car_ready")) == 1


async def test_a_damaged_force_leaves_never_charge(planner):
    await planner.start()
    await planner.now.async_set_manual_override("battery", False, None, "mine")
    stored = planner.read(CHOICES)
    planner.write(CHOICES, {**stored, "force": {"battery": {"target_soc": "x"}}})
    await planner.start()
    assert planner.slots[BATTERY]["reason"] == "mine"
    assert planner.slots[CAR] is None
    assert len(planner.aside(CHOICES)) == 1


@pytest.mark.parametrize("file", FILES)
@pytest.mark.parametrize("fault", ["slow", "error"])
async def test_a_file_that_cannot_be_read_now(planner, monkeypatch, file, fault):
    from custom_components.electricity_planner import stored_file

    await planner.start()
    await planner.now.async_set_manual_override("battery", False, None, "mine")
    ledger = {
        "ledger": {"version": LEDGER_STORAGE_VERSION, "lots": []},
        "observed_energy_kwh": 0,
        "observed_at": dt_util.utcnow().isoformat(),
        "inventory": [["sensor.battery", 10.0]],
    }
    for name in FILES:
        if not planner.file(name).exists():
            planner.write(name, ledger if name == "energy_ledger" else {})
    before = planner.file(file).read_bytes()
    monkeypatch.setattr(stored_file, "_LIMIT_SECONDS", 0.2)
    from homeassistant.util import json as json_util

    load = json_util.load_json
    broken = [True]

    def read(path, *args):
        if broken[0] and str(path) == str(planner.file(file)):
            if fault == "error":
                raise json_util.HomeAssistantError("I/O error") from OSError(5, "x")
            time.sleep(0.6)
        return load(path, *args)

    monkeypatch.setattr(json_util, "load_json", read)
    began = time.monotonic()
    await planner.start()
    assert time.monotonic() - began < 0.6 or fault == "error"
    assert planner.slots[BATTERY]["value"] is False
    assert (planner.slots[CAR] is not None) is (file == CHOICES)
    await planner.now._async_save_sessions()
    planner.now.ledger_keeper._schedule_energy_ledger_save()
    await planner.now.car_ready.async_save()
    assert planner.file(file).read_bytes() == before
    assert planner.aside(file) == []
    assert "could not be read" in planner.page()
    # The next start reads it again.
    broken[0] = False
    await planner.start()
    assert planner.slots[BATTERY]["reason"] == "mine"
    assert planner.slots[CAR] is None and planner.page() == ""


async def test_a_new_choice_moves_the_unread_file_away(planner, monkeypatch):
    from homeassistant.util import json as json_util

    await planner.start()
    before = planner.file(CHOICES).read_bytes()

    def fail(*_args):
        raise json_util.HomeAssistantError("I/O error") from OSError(5, "x")

    with monkeypatch.context() as patch:
        patch.setattr(json_util, "load_json", fail)
        await planner.start()
    assert planner.stopped()
    await planner.now.async_set_manual_override("battery", False, None, "new")
    assert [path.read_bytes() for path in planner.aside(CHOICES)] == [before]
    await planner.start()
    assert planner.slots[BATTERY]["reason"] == "new"


async def test_a_stop_of_some_hours_still_counts_after_a_start(planner):
    await planner.start()
    await planner.now.async_set_manual_override("both", False, timedelta(hours=2), "x")
    await planner.start()
    assert planner.stopped() and planner.page() == ""
    assert planner.slots[CAR]["reason"] != manual_overrides.UNREAD_CHOICE
