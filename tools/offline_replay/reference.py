"""Reference replay: every decision of one release, frozen for exact comparison.

The real coordinator runs over invented input series. Everything it decides is
stored in ``tests/reference`` and compared value by value, so code can be moved
without changing a decision.

    python3 -m tools.offline_replay.reference check [scenario ...]
    python3 -m tools.offline_replay.reference record --reason "why" [scenario ...]

The harness touches the integration only where Home Assistant does: entity
states, the Nord Pool service, the recorder statistics, storage, the clock and
the entities. Internal functions may therefore move freely.

Four layers are kept apart:

* ``decisions``: flags, limits, setpoints and plans. A refactor never changes them.
* ``texts``: reasons and explanations.
* ``entities``: state and attributes of every entity, sampled.
* ``final``: what is on disk at the end, and which entities trigger an update.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gzip
import hashlib
import json
import logging
import math
import sys
import time as real_time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from statistics import fmean
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from custom_components.electricity_planner import (
    binary_sensor,
)
from custom_components.electricity_planner import coordinator as coordinator_module
from custom_components.electricity_planner import number, sensor, switch
from custom_components.electricity_planner import time as time_platform
from custom_components.electricity_planner.const import DOMAIN

from .car_world import CarWorld
from .closed_loop import SLOT, Plant, Site, _Prices
from .runtime import (
    ENT,
    LOCAL_TZ,
    FakeHass,
    ForbiddenServiceCall,
    SimClock,
    base_entity_config,
    isolated_runtime,
)

REPO = Path(__file__).resolve().parents[2]
REFERENCE_DIR = REPO / "tests" / "reference"
PACKAGE = "custom_components.electricity_planner"
ENTRY_ID = "reference"

# Values from the update result that are commands, limits or plans.
DECISION_KEYS = (
    "battery_grid_charging",
    "battery_reserve_hold",
    "car_grid_charging",
    "car_grid_import_allowed",
    "car_solar_only",
    "car_peak_limited",
    "car_peak_limit_threshold",
    "charger_limit",
    "grid_setpoint",
    "grid_components",
    "feedin_solar",
    "feedin_effective_price",
    "inverter_derating_target",
    "inverter_derating_alarm",
    "inverter_derating_unreached_since",
    "sunny_day_active",
    "battery_effective_threshold",
    "battery_stable_threshold",
    "average_threshold",
    "average_threshold_active",
    "car_charging_locked_threshold",
    "has_min_charging_window",
    "main_battery_missing",
    "solar_forecast_production",
    "grid_tracking_charger_limit",
    "grid_tracking_waiting_for_application",
    "arbitrage_mode_active",
    "arbitrage_mode_export_power",
    "arbitrage_mode_reserve_soc",
    "negative_buy_mode_active",
    "negative_buy_import_power",
    "phase_results",
)
SMART_KEYS = (
    "available",
    "charge",
    "hold",
    "hold_load_w",
    "target_soc",
    "planned_slots",
    "next_charge_start",
    "usual_price",
    "saving_now_per_kwh",
)
CAR_KEYS = (
    "state",
    "control",
    "charge",
    "battery_help_w",
    "target_soc",
    "battery_soc",
    "needed_kwh",
    "planned_windows",
    "expected_soc_at_ready",
    "estimated_cost_eur",
    "battery_kwh_planned",
)
PRICE_KEYS = ("current_price", "price_threshold", "is_low_price")
ALLOCATION_KEYS = (
    "solar_for_batteries",
    "solar_for_car",
    "car_current_solar_usage",
    "remaining_solar",
)
# Longer attributes are kept as a hash: equal or not is all that matters.
_LONG_VALUE = 600


class MemoryStore:
    """Home Assistant's Store, kept in memory over simulated restarts."""

    files: dict[str, Any] = {}

    def __init__(self, _hass: Any, _version: int, key: str, **_kwargs: Any) -> None:
        self.key = key
        self._pending: Callable[[], Any] | None = None

    async def async_load(self) -> Any:
        stored = self.files.get(self.key)
        return None if stored is None else json.loads(stored)

    async def async_save(self, data: Any) -> None:
        self.files[self.key] = json.dumps(data)

    def async_delay_save(self, data_func: Callable[[], Any], _delay: float = 0) -> None:
        self._pending = data_func
        _PENDING[self.key] = self

    def flush(self) -> None:
        if self._pending is not None:
            self.files[self.key] = json.dumps(self._pending())
            self._pending = None


_PENDING: dict[str, MemoryStore] = {}


@dataclass
class Scenario:
    """One input series. ``states`` may change what the planner sees."""

    name: str
    about: str
    site: Site
    start: datetime
    hours: float
    config: dict[str, Any] = field(default_factory=dict)
    step: int = 60
    soc: float = 50.0
    peak_w: float = 2500.0
    car: Callable[[], CarWorld] | None = None
    # (minutes after the start, action(run)); an action may be a coroutine function
    events: list[tuple[float, Callable[["Run"], Any]]] = field(default_factory=list)
    # (from minute, to minute, input names): these sensors read "unavailable"
    outages: list[tuple[float, float, tuple[str, ...]]] = field(default_factory=list)
    # (from minute, to minute): the Nord Pool service does not answer
    price_outages: list[tuple[float, float]] = field(default_factory=list)
    states: Callable[["Run", dict[str, Any]], None] | None = None
    statistics: bool = True


class _FailingPrices(_Prices):
    down = False

    def response_for(self, day: date, now: datetime) -> dict[str, Any] | None:
        if self.down:
            from homeassistant.exceptions import ServiceValidationError

            raise ServiceValidationError("offline")
        return super().response_for(day, now)


class Run:
    """One running scenario."""

    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario
        self.clock = SimClock(scenario.start)
        self.prices = _FailingPrices(scenario.site.prices, (13, 0))
        self.config = {
            **base_entity_config(),
            **scenario.site.config,
            "battery_capacities": {ENT.soc_victron: 30.0, ENT.soc_huawei: 10.0},
            **scenario.config,
        }
        self.car = scenario.car() if scenario.car else CarWorld(60.0, [])
        self.coordinator: Any = None
        self.hass: Any = None
        self.entities: list[Any] = []
        self.minute = 0.0
        self.t = 0
        self.tracked: list[str] = []
        self.seconds = 0.0
        self.cycles = 0

    async def start_planner(self) -> None:
        """Start the integration the way Home Assistant does."""
        from pytest_homeassistant_custom_component.common import MockConfigEntry

        old = self.hass
        self.hass = FakeHass(self.prices, self.clock)
        self.hass.config = SimpleNamespace(
            latitude=50.85,
            longitude=4.35,
            elevation=20,
            time_zone="Europe/Brussels",
            units=SimpleNamespace(),
        )
        if old is not None:
            self.hass.states = old.states
        entry = MockConfigEntry(
            domain=DOMAIN, data=self.config, options={}, entry_id=ENTRY_ID
        )

        def track(_hass: Any, entity_ids: Any, _action: Any) -> Callable[[], None]:
            self.tracked = sorted(set(entity_ids))
            return lambda: None

        with patch.object(coordinator_module, "async_track_state_change_event", track):
            self.coordinator = coordinator_module.ElectricityPlannerCoordinator(
                self.hass, entry
            )
            await self.coordinator.async_initialize_persistent_state()
            self.coordinator._setup_entity_listeners()
        self.hass.data[DOMAIN] = {ENTRY_ID: self.coordinator}
        self.entities = []
        for platform in (sensor, binary_sensor, switch, number, time_platform):
            await platform.async_setup_entry(
                self.hass, entry, lambda new, *_a, **_k: self.entities.extend(new)
            )

    async def restart(self) -> None:
        """Stop and start Home Assistant; only stored data survives."""
        for store in list(_PENDING.values()):
            store.flush()
        _PENDING.clear()
        await self.start_planner()

    async def statistics(self, ids: Any, since: datetime, until: datetime) -> Any:
        """Hourly means of completed hours, like the recorder."""
        if not self.scenario.statistics:
            return {}
        site = self.scenario.site
        first = int(since.timestamp())
        last = int(until.timestamp()) - 3600
        result: dict[str, list[dict[str, float]]] = {}
        for entity_id in ids:
            rows = []
            for hour in range(first - first % 3600, last + 1, 3600):
                if hour < first:
                    continue
                if entity_id == ENT.current_price:
                    values = [
                        site.prices[t]
                        for t in range(hour, hour + 3600, SLOT)
                        if t in site.prices
                    ]
                else:
                    values = [
                        v
                        for t in range(hour, hour + 3600, site.step)
                        if (v := site.at(site.house, t)) is not None
                    ]
                if values:
                    rows.append({"start": float(hour), "mean": fmean(values)})
            result[entity_id] = rows
        return result


@contextlib.contextmanager
def _boundaries(run: Run):
    """Replace the recorder, the storage and the monotonic clock."""
    from homeassistant.components import recorder
    from homeassistant.components.recorder import statistics as recorder_statistics

    class Recorder:
        async def async_add_executor_job(self, func, *args):
            return await func(*args)

    async def during(_hass, start, end, ids, *_args):
        return await run.statistics(ids, start, end)

    fake_time = SimpleNamespace(
        monotonic=lambda: run.clock.now.timestamp(),
        time=lambda: run.clock.now.timestamp(),
    )
    patches = [
        patch.object(recorder, "get_instance", lambda _hass: Recorder()),
        patch.object(recorder_statistics, "statistics_during_period", during),
        patch.object(MemoryStore, "files", {}),
    ]
    for name, module in list(sys.modules.items()):
        if module is None or not name.startswith(PACKAGE):
            continue
        if getattr(module, "Store", None) is not None:
            patches.append(patch.object(module, "Store", MemoryStore))
        if getattr(module, "time", None) is real_time:
            patches.append(patch.object(module, "time", fake_time))
    _PENDING.clear()
    with contextlib.ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        yield


def plain(value: Any) -> Any:
    """Return a value that JSON keeps exactly, with noise-free floats."""
    if isinstance(value, Enum):
        return plain(value.value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return round(value, 9) + 0.0 if math.isfinite(value) else str(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, dict):
        return {
            str(plain(k)): plain(v)
            for k, v in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (set, frozenset)):
        return sorted(plain(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return str(value)


def _short(value: Any) -> Any:
    text = json.dumps(value, sort_keys=True)
    if len(text) <= _LONG_VALUE:
        return value
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()[:24]


def _decisions(data: dict[str, Any]) -> dict[str, Any]:
    out = {key: data.get(key) for key in DECISION_KEYS}
    for prefix, source, keys in (
        ("smart", "smart_charge_plan", SMART_KEYS),
        ("car", "car_ready_plan", CAR_KEYS),
        ("price", "price_analysis", PRICE_KEYS),
        ("solar", "power_allocation", ALLOCATION_KEYS),
    ):
        part = data.get(source) or {}
        out.update({f"{prefix}.{key}": part.get(key) for key in keys})
    out["battery.average_soc"] = (data.get("battery_analysis") or {}).get("average_soc")
    ledger = data.get("energy_ledger") or {}
    out["ledger.status"] = ledger.get("status")
    out["ledger.energy_by_origin"] = ledger.get("energy_by_origin")
    out["overrides"] = sorted(data.get("manual_overrides") or {})
    return out


def _texts(data: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in data.items() if k.endswith("_reason")}
    for name in ("smart_charge_plan", "car_ready_plan"):
        out[f"{name}.reason"] = (data.get(name) or {}).get("reason")
    out["strategy_trace"] = [
        [item.get("strategy"), item.get("should_charge"), item.get("reason")]
        for item in data.get("strategy_trace") or []
    ]
    return out


def _entity_states(entities: list[Any]) -> dict[str, Any]:
    out = {}
    for entity in entities:
        values = {}
        for name in ("available", "native_value", "is_on", "extra_state_attributes"):
            if not hasattr(type(entity), name):
                continue
            try:
                value = plain(getattr(entity, name))
            except Exception as err:  # an entity that fails is an output too
                value = f"{type(err).__name__}: {err}"
            if isinstance(value, dict):
                values.update({f"attr.{k}": _short(v) for k, v in value.items()})
            else:
                values[name] = value
        out[str(entity.unique_id)] = values
    return out


class _Columns:
    """Run-length encoded columns: most decisions change rarely."""

    def __init__(self) -> None:
        self.runs: dict[str, list[list[Any]]] = {}
        self.length = 0

    def add(self, row: dict[str, Any]) -> None:
        for key in sorted(set(row) | set(self.runs)):
            value = plain(row.get(key))
            runs = self.runs.setdefault(
                key, [[self.length, None]] if self.length else []
            )
            if runs and _same(runs[-1][1], value):
                runs[-1][0] += 1
            else:
                runs.append([1, value])
        self.length += 1


def _same(a: Any, b: Any) -> bool:
    """Equal, and of the same kind: False is not 0."""
    return type(a) is type(b) and json.dumps(a, sort_keys=True) == json.dumps(
        b, sort_keys=True
    )


async def _replay(run: Run, entity_every: int) -> dict[str, Any]:
    scenario, site = run.scenario, run.scenario.site
    plant = Plant()
    decisions, texts, entities = _Columns(), _Columns(), _Columns()
    errors: list[list[Any]] = []
    begin = int(scenario.start.timestamp())
    energy = plant.capacity_kwh * scenario.soc / 100
    peak, month, quarter, grid = scenario.peak_w, None, [], 0.0
    events = sorted(scenario.events, key=lambda item: item[0])
    hours = scenario.step / 3600
    solar_days: dict[date, float] = {}
    for i, watts in enumerate(site.solar):
        day = datetime.fromtimestamp(site.start + i * site.step, LOCAL_TZ).date()
        solar_days[day] = solar_days.get(day, 0.0) + (watts or 0) * site.step / 3.6e6

    await run.start_planner()
    for index in range(int(scenario.hours * 3600 / scenario.step)):
        t = run.t = begin + index * scenario.step
        run.minute = index * scenario.step / 60
        run.clock.set(datetime.fromtimestamp(t + 5, timezone.utc))
        local = datetime.fromtimestamp(t, LOCAL_TZ)
        if local.month != month:
            peak = peak if month is None else 0.0
            month = local.month
        slot = t - t % SLOT
        raw = site.prices.get(slot)
        house, solar = site.at(site.house, t) or 0.0, site.at(site.solar, t) or 0.0
        day_prices = [site.prices[x] for x in run.prices.days.get(local.date(), [])]
        today = local.date()
        states: dict[str, Any] = {
            "current_price": raw,
            "next_price": site.prices.get(slot + SLOT, raw),
            "highest_price": max(day_prices, default=None),
            "lowest_price": min(day_prices, default=None),
            "soc_victron": round(energy / plant.capacity_kwh * 200) / 2,
            "soc_huawei": site.at(site.other_soc, t) if site.other_soc else 40.0,
            "solar": solar,
            "house": house,
            "car": run.car.watts,
            # The planner's meter convention: import is negative.
            "grid": round(-grid * 1000, 3),
            "monthly_peak": round(peak, 3),
            "forecast_today": round(solar_days.get(today, 0.0), 3),
            "forecast_tomorrow": round(
                solar_days.get(today + timedelta(days=1), 0.0), 3
            ),
        }
        if scenario.states:
            scenario.states(run, states)
        for since, until, names in scenario.outages:
            if since <= run.minute < until:
                states.update({name: "unavailable" for name in names})
        for name, value in states.items():
            entity_id = getattr(ENT, name, name)
            unit = {"unit_of_measurement": "%"} if name.startswith("soc_") else None
            run.hass.states.set(
                entity_id, "unavailable" if value is None else value, unit
            )
        run.prices.down = any(a <= run.minute < b for a, b in scenario.price_outages)
        while events and events[0][0] <= run.minute:
            result = events.pop(0)[1](run)
            if hasattr(result, "__await__"):
                await result
        await run.car.before(run.hass, run.coordinator, t)

        started = real_time.perf_counter()
        try:
            data = await run.coordinator._async_update_data()
            run.coordinator.data = data
            run.coordinator.last_update_success = True
        except Exception as err:
            errors.append([index, str(err)])
            run.coordinator.last_update_success = False
            data = None
        run.seconds += real_time.perf_counter() - started
        run.cycles += 1
        # Tasks the planner started, such as writing an expired override.
        await asyncio.sleep(0)

        decisions.add(_decisions(data or {}))
        texts.add(_texts(data or {}))
        if index % entity_every == 0:
            entities.add(
                {
                    f"{unique_id}|{name}": value
                    for unique_id, values in _entity_states(run.entities).items()
                    for name, value in values.items()
                }
            )

        setpoint = float((data or {}).get("grid_setpoint") or 0)
        car = run.car.step(t, data or {}, hours)
        net = (house + car - solar) / 1000
        energy, grid = plant.step(energy, net, setpoint / 1000, hours)
        if data and data.get("inverter_derating_target") is not None and grid < 0:
            if not data.get("feedin_solar"):
                grid = max(grid, min(0.0, (house - solar) / 1000))
        quarter.append(grid)
        if (t + scenario.step) % SLOT == 0:
            peak = max(peak, fmean(quarter) * 1000)
            quarter = []

    for store in list(_PENDING.values()):
        store.flush()
    if run.hass.services.forbidden_calls:
        raise ForbiddenServiceCall(str(run.hass.services.forbidden_calls))
    return {
        "scenario": scenario.name,
        "about": scenario.about,
        "steps": decisions.length,
        "decisions": decisions.runs,
        "texts": texts.runs,
        "entities": entities.runs,
        "final": plain(
            {
                "stores": {k: json.loads(v) for k, v in MemoryStore.files.items()},
                "tracked": run.tracked,
                "errors": errors,
                "notifications": [n for _, n in run.hass.services.notifications],
            }
        ),
    }


def replay(scenario: Scenario, *, entity_every: int = 15) -> tuple[dict[str, Any], Run]:
    """Run one scenario; return its outputs and the finished run."""
    run = Run(scenario)
    with isolated_runtime(run.clock), _boundaries(run):
        result = asyncio.run(_replay(run, entity_every))
    # The same detour through JSON as the stored file.
    return json.loads(json.dumps(result)), run


def _expand(runs: list[list[Any]]) -> list[Any]:
    return [value for count, value in runs for _ in range(count)]


# Entities added after the references were frozen. A file that does not know them
# yet stays valid; everything it does contain must still be equal.
_ADDED_ENTITIES = (
    "reference_battery_rest|",
    "reference_force_charge|",
    "reference_car_force_charge|",
    "reference_force_charge_target|",
    "reference_main_breaker_limit|",
)


def differences(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Return every difference as one line, decisions first."""
    lines = []
    if old["steps"] != new["steps"]:
        lines.append(f"steps: {old['steps']} -> {new['steps']}")
    for layer in ("decisions", "texts", "entities"):
        for key in sorted(set(old[layer]) | set(new[layer])):
            before, after = old[layer].get(key), new[layer].get(key)
            if json.dumps(before) == json.dumps(after):
                continue
            if (
                before is None
                and layer == "entities"
                and key.startswith(_ADDED_ENTITIES)
            ):
                continue
            if before is None or after is None:
                lines.append(f"{layer}.{key}: {'new' if before is None else 'gone'}")
                continue
            pairs = list(zip(_expand(before), _expand(after)))
            wrong = [i for i, (a, b) in enumerate(pairs) if not _same(a, b)]
            if not wrong:
                lines.append(f"{layer}.{key}: other length")
                continue
            a, b = pairs[wrong[0]]
            lines.append(
                f"{layer}.{key}: {len(wrong)} of {len(pairs)} differ, "
                f"first at {wrong[0]}: {a!r} -> {b!r}"
            )
    for key in sorted(set(old["final"]) | set(new["final"])):
        a, b = old["final"].get(key), new["final"].get(key)
        if json.dumps(a, sort_keys=True) != json.dumps(b, sort_keys=True):
            lines.append(f"final.{key}: {str(a)[:300]} -> {str(b)[:300]}")
    return lines


def reference_path(name: str) -> Path:
    return REFERENCE_DIR / f"{name}.json.gz"


def load_reference(name: str) -> dict[str, Any]:
    return json.loads(gzip.decompress(reference_path(name).read_bytes()))


def save_reference(result: dict[str, Any]) -> None:
    REFERENCE_DIR.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, sort_keys=True, separators=(",", ":"))
    reference_path(result["scenario"]).write_bytes(
        gzip.compress(text.encode(), 9, mtime=0)
    )


def source_sha256() -> str:
    """Return one hash over the integration's Python files."""
    digest = hashlib.sha256()
    folder = REPO / "custom_components" / "electricity_planner"
    for path in sorted(folder.glob("*.py")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def main() -> int:
    from .reference_scenarios import SCENARIOS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "record"))
    parser.add_argument("names", nargs="*")
    parser.add_argument("--reason", help="why the reference may change (record)")
    args = parser.parse_args()
    if args.action == "record" and not args.reason:
        parser.error("record needs --reason: a refactor never records again")
    logging.getLogger(PACKAGE).setLevel(logging.CRITICAL)
    names = args.names or list(SCENARIOS)
    failed, total_cycles, total_seconds = 0, 0, 0.0
    for name in names:
        began = real_time.perf_counter()
        result, run = replay(SCENARIOS[name]())
        total_cycles += run.cycles
        total_seconds += run.seconds
        status = f"{run.cycles} cycles, {run.seconds / run.cycles * 1000:.1f} ms each"
        if args.action == "record":
            save_reference(result)
            print(
                f"{name}: recorded, {status}, {len(result['final']['errors'])} errors"
            )
            continue
        lines = differences(load_reference(name), result)
        failed += bool(lines)
        took = real_time.perf_counter() - began
        print(f"{name}: {'DIFFERENT' if lines else 'equal'} ({status}, {took:.1f} s)")
        for line in lines[:40]:
            print("   ", line)
    if args.action == "record":
        path = REFERENCE_DIR / "MANIFEST.json"
        old = json.loads(path.read_text()) if path.exists() else {"history": []}
        old["history"].append(
            {
                "reason": args.reason,
                "scenarios": sorted(names),
                "source_sha256": source_sha256(),
            }
        )
        path.write_text(json.dumps(old, indent=2) + "\n")
    print(f"{total_cycles} cycles, {total_seconds / total_cycles * 1000:.2f} ms each")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
