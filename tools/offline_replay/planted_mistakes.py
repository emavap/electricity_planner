"""Plant one mistake at a time in the decision code; some test must fail.

    python -m tools.offline_replay.planted_mistakes [--jobs 8]

Works in temporary copies; the repository itself is never changed.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = Path("custom_components/electricity_planner")

# (file, original text, mistake); the original must occur in the file.
MISTAKES = [
    ("smart_charge_optimizer.py", "limit - slot.car_kw)", "limit + slot.car_kw)"),
    ("smart_charge_optimizer.py", "- max(net, 0.0),", "+ max(net, 0.0),"),
    ("smart_charge_optimizer.py", "energy + bought * one_way", "energy + bought"),
    (
        "smart_charge_optimizer.py",
        "bought * params.wear_cost",
        "-bought * params.wear_cost",
    ),
    (
        "smart_charge_optimizer.py",
        "params.capacity_kwh * params.reserve_soc / 100",
        "0.0",
    ),
    ("smart_charge_optimizer.py", "(-net - power) * hours * slot.feedin_price", "0.0"),
    (
        "smart_charge_optimizer.py",
        "saving = idle_cost - charge_cost",
        "saving = charge_cost - idle_cost",
    ),
    (
        "smart_charge_optimizer.py",
        "-index * width * one_way * params.future_price",
        "-index * width * params.future_price",
    ),
    (
        "smart_charge_optimizer.py",
        "if slot.grid_limit_kw is None else slot.grid_limit_kw",
        "if True else slot.grid_limit_kw",
    ),
    (
        "smart_charge_optimizer.py",
        "shortfall * slot.hours * RESERVE_SHORTFALL_COST",
        "0.0",
    ),
    ("smart_charging.py", "if other_month or late else", "if late else"),
    (
        "smart_charging.py",
        "if feedin_price >= minimum_feedin else 0.0",
        "if True else 0.0",
    ),
    (
        "smart_charging.py",
        "soc > maximum - _START_MARGIN_SOC",
        "soc > maximum + _START_MARGIN_SOC",
    ),
    (
        "smart_charging.py",
        "elapsed < minimum - timedelta(minutes=1) and price <= level",
        "False",
    ),
    (
        "smart_charging.py",
        "result.gain_per_kwh >= -tolerance",
        "result.gain_per_kwh >= tolerance",
    ),
    (
        "smart_charging.py",
        "(raw * multiplier + offset + transport) * vat",
        "(raw * multiplier + offset + transport)",
    ),
    ("smart_charging.py", "max(0.0, watts) / 1000", "max(0.0, watts)"),
    (
        "smart_charging.py",
        'battery["capacity"] * soc / 100',
        'battery["capacity"] * soc',
    ),
    ("smart_charging.py", "start != expected_start", "False"),
    ("smart_charging.py", "slots[-1][1] - now < _MIN_HORIZON", "False"),
    ("smart_charging.py", 'if plan["charge"] and soc >= maximum:', "if False:"),
    ("smart_charging.py", "and soc <= limit", "and soc >= limit"),
    ("smart_charging.py", "self._from_yesterday(entity_id, day)", "False"),
    (
        "grid_setpoint.py",
        "max(applied_monthly_peak, base_setpoint)",
        "min(applied_monthly_peak, base_setpoint)",
    ),
    (
        "grid_setpoint.py",
        "0 if month_peak_transition_active else monthly_peak_value",
        "monthly_peak_value",
    ),
    (
        "grid_setpoint.py",
        "controlling_peak * DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN",
        "controlling_peak",
    ),
    ("grid_setpoint.py", "max(0.0, load - ctx.solar_production)", "load"),
    (
        "grid_setpoint.py",
        "remaining_capacity = max(0, max_setpoint - car_grid_need)",
        "remaining_capacity = max_setpoint",
    ),
    ("helpers.py", "if local_now.month == 12:", "if False:"),
    ("helpers.py", "if weekday >= 5:", "if weekday >= 6:"),
    (
        "helpers.py",
        "<= local_time.hour < TARIFF_DAY_END_HOUR",
        "<= local_time.hour <= TARIFF_DAY_END_HOUR",
    ),
    ("nordpool_service.py", "old[-10:] >= today.isoformat()", "True"),
    (
        "nordpool_service.py",
        "self._count_prices(prices) >= self._count_prices(known)",
        "True",
    ),
    (
        "negative_buy.py",
        "float(current_slot_price) <= threshold",
        "float(current_slot_price) >= threshold",
    ),
    ("battery_charging.py", "if charge and solar_reason:", "if False:"),
    ("car_ready_optimizer.py", "charge += START_COST", "charge += 0"),
    ("car_ready_optimizer.py", "if short > _SMALL_KWH:", "if False:"),
    ("car_ready_optimizer.py", "energy > battery_kwh", "False"),
    ("car_ready_optimizer.py", "elif battery_value is not None:", "elif False:"),
    (
        "car_ready.py",
        "_UNPLUGGED_AFTER = timedelta(minutes=3)",
        "_UNPLUGGED_AFTER = timedelta()",
    ),
    ("car_ready.py", "if state is None:  # unavailable", "if False:  # unavailable"),
    (
        "car_ready.py",
        "self.enabled = self.use_battery = False\n        self.ready_at",
        "self.use_battery = False\n        self.ready_at",
    ),
    ("car_ready.py", "added / self.kwh_per_percent", "0"),
    ("car_ready.py", "counter = self._counter_at_plug\n", "counter = self._counter\n"),
    (
        "car_ready.py",
        "enough = _IDLE_AFTER if soc >= target - 5 else _STOPPED_AFTER",
        "enough = timedelta(hours=24)",
    ),
    ("car_ready.py", 'return "zone.home" not in zones', "return False"),
    ("car_ready.py", "limit_new if new_month or late else limit_now", "limit_now"),
    ("car_ready.py", "- _HOUSE_JUMP_W - house", "- house"),
    (
        "car_ready.py",
        "return state is not None and _number(state.state) is not None",
        "return True",
    ),
    ("car_ready.py", 'battery["soc"] - smart._reserve_soc()', 'battery["soc"]'),
    (
        "car_ready.py",
        "elif now - self._over_import_since >= _IMPORT_TRIP:",
        "elif False:",
    ),
    (
        "car_ready.py",
        "if now - self._changed_at < _MIN_RUN - timedelta(minutes=1):",
        "if False:",
    ),
    ("car_ready.py", "time_needed += top * _TAPER_EXTRA", "pass"),
    (
        "car_ready.py",
        "until = now + timedelta(hours=12) if overdue else self.ready_at",
        "until = self.ready_at + timedelta(hours=1)",
    ),
    (
        "car_ready.py",
        "dt_util.as_utc(dt_util.start_of_local_day(now)),  # also past hours",
        "now,",
    ),
    (
        "car_ready.py",
        "if now - self._charger_off_since >= _BLOCKED_AFTER:",
        "if False:",
    ),
    ("car_charging.py", 'if plan.get("control"):', "if False:"),
    ("charger_limit.py", "and not ctx.car_ready_charge", ""),
    (
        "smart_charging.py",
        'if plan["charge"] and car_plan.get("battery_help_w"):',
        "if False:",
    ),
    ("coordinator.py", 'if data["current_price"] is None:', "if False:"),
    (
        "nordpool_service.py",
        "or 0 < self._covered_seconds(known)",
        "or False and 0 < self._covered_seconds(known)",
    ),
    (
        "car_ready.py",
        "self._idle_since = None  # a missing reading is not a stopped car",
        "self._follow_power(now, 0.0)",
    ),
    ("charger_limit.py", "if not ctx.main_battery_missing:", "if True:"),
    ("diagnostics.py", '.pop("slots", None)', '.pop("none", None)'),
    # -- the battery rests (7.2.0)
    (
        "smart_charge_optimizer.py",
        "from_grid <= _EPSILON:\n        return None\n    above = replace(slot, load_kw=net - from_grid",
        "from_grid <= _EPSILON:\n        return None\n    above = replace(slot, load_kw=net",
    ),
    (
        "smart_charge_optimizer.py",
        "from_grid = min(net, max(0.0, limit - slot.car_kw))",
        "from_grid = net",
    ),
    (
        "smart_charge_optimizer.py",
        "limit - slot.car_kw))\n    if from_grid",
        "limit))\n    if from_grid",
    ),
    (
        "smart_charge_optimizer.py",
        "cost + from_grid * slot.hours * slot.buy_price",
        "cost",
    ),
    (
        "smart_charge_optimizer.py",
        "gain > -REST_STOP_MARGIN",
        "gain > REST_START_MARGIN",
    ),
    (
        "smart_charge_optimizer.py",
        "elif kept_gain > REST_START_MARGIN:",
        "elif kept_gain > 0:",
    ),
    (
        "smart_charge_optimizer.py",
        "return planned >= rule.min_hours - 1 / 60",
        "return planned > 0",
    ),
    ("smart_charge_optimizer.py", "    if rule.unfinished:\n", "    if False:\n"),
    ("smart_charge_optimizer.py", "((kept_level - idle_level) * one_way)", "one_way"),
    (
        "smart_charge_optimizer.py",
        "rest_cost(index * width, slot, after_slot[number])[0],",
        "inf,",
    ),
    (
        "smart_charge_optimizer.py",
        "        if number in charge_slots:\n            break",
        "        if False:\n            break",
    ),
    ("smart_charging.py", "mode_of(targets_of(self._coordinator.entry)) != ON", "True"),
    ("smart_charging.py", "if result.rest and rule.unfinished:", "if False:"),
    ("smart_charging.py", 'result.rest and not decision["charge"]', "result.rest"),
    (
        "battery_charging.py",
        '"battery_reserve_hold": hold or rest',
        '"battery_reserve_hold": hold',
    ),
    ("manual_overrides.py", "                        and not rested\n", ""),
    (
        "charger_limit.py",
        'if held and not ctx.smart_charge_plan.get("rest"):',
        "if True:",
    ),
    (
        "number.py",
        "    CONF_SMART_CHARGE_ENABLED,\n    CONF_SMART_CHARGE_REST,\n    *",
        "    CONF_SMART_CHARGE_ENABLED,\n    *",
    ),
    ("__init__.py", "    CONF_SMART_CHARGE_REST,\n    CONF_MAIN", "    CONF_MAIN"),
    ("smart_charging.py", 'key += ("rest", tuple(slots))', 'key += ("rest",)'),
    ("smart_charging.py", "if not self.rest_enabled or", "if"),
    (
        "smart_charging.py",
        '"battery_help_w"\n        ):\n            return False',
        '"battery_help_w"\n        ):\n            pass',
    ),
    (
        "smart_charging.py",
        "        values.append(main_battery_level(coordinator.config, levels))\n",
        "",
    ),
    ("smart_charging.py", 'if not i.get("soc_held")', ""),
    (
        "smart_charging.py",
        "ages.too_old(entity, now) for entity in entities",
        "ages.too_old(e, now) for e in [*entities, *(i['entity_id'] for i in levels)]",
    ),
    (
        "smart_charging.py",
        "_METERS = (CONF_GRID_POWER_ENTITY, CONF_HOUSE",
        "_METERS = (CONF_HOUSE",
    ),
    (
        "smart_charging.py",
        "sources = [(phase or {}, _PHASE_METERS) for phase in phases]",
        "pass",
    ),
    (
        "smart_charging.py",
        "any(ages.too_old(entity, now) for entity in entities)",
        "False",
    ),
    ("smart_charging.py", "        self._pause_rest(dt_util.utcnow())\n", ""),
    (
        "smart_charging.py",
        "        if self._resting_since is not None:\n            self._rest_from",
        "        if True:\n            self._rest_from",
    ),
    ("smart_charging.py", "now >= self._rest_from", "True"),
    (
        "smart_charging.py",
        "_REST_PAUSE = timedelta(minutes=30)",
        "_REST_PAUSE = timedelta(minutes=15)",
    ),
    (
        "smart_charging.py",
        "= self._rest_rule(slots[0][0]) if may_rest else ()",
        "= self._rest_rule(slots[0][0])",
    ),
    (
        "smart_charging.py",
        "if self._decision_key and self._decision_key[0] == start:",
        "if False:",
    ),
    ("smart_charging.py", 'plan["rest"] and not plan["hold"]', 'plan["rest"]'),
    (
        "explanation.py",
        '            data.get("battery_rest")\n            and (finite_number(data.get("grid_setpoint")) or 0.0) > 0',
        '            data.get("battery_rest")',
    ),
    (
        "explanation.py",
        'and -(finite_number(data.get("grid_power")) or 0.0) > _BATTERY_W',
        "and True",
    ),
    (
        "explanation.py",
        'if not data.get("battery_rest") or self._rest_feeds(data):',
        "if True:",
    ),
    ("explanation.py", 'and not data.get("battery_rest")', ""),
    (
        "smart_charging.py",
        "all(finite_number(value) is not None for value in values)",
        "True",
    ),
    ("smart_charging.py", '            and not data.get("main_battery_wrong")\n', ""),
    (
        "smart_charging.py",
        "return waited and await self._rest_readings(data, now)",
        "return waited",
    ),
    (
        "smart_charging.py",
        "            and slots[-1][1] - now >= _MIN_HORIZON\n        )",
        "        )",
    ),
    ("smart_charging.py", "        self._follow_rest(now)\n", ""),
    ("smart_charging.py", "if last - self._resting_since < _REST_PAUSE:", "if True:"),
    ("smart_charging.py", "if last - self._resting_since < _REST_PAUSE:", "if False:"),
    (
        "smart_charging.py",
        "if last - self._resting_since < _REST_PAUSE:",
        "if last - self._resting_since <= _REST_PAUSE:",
    ),
    (
        "smart_charging.py",
        "self._resting_since = self._resting_since or last",
        "self._resting_since = last",
    ),
    (
        "smart_charging.py",
        'if (self._coordinator.data or {}).get("battery_rest"):',
        'if (self._coordinator.data or {}).get("smart_charge_plan", {}).get("rest"):',
    ),
    (
        "smart_charging.py",
        "if self._resting_since is not None and not await self._rest_readings(data, now):",
        "if False:",
    ),
]


def attempt(mistake: tuple[str, str, str], directory: Path, number: int) -> str:
    name, original, wrong = mistake
    tree = directory / str(number)
    shutil.copytree(
        ROOT, tree, ignore=shutil.ignore_patterns(".git", "__pycache__", ".*_cache")
    )
    path = tree / PACKAGE / name
    text = path.read_text()
    if original not in text:
        return "OUTDATED"
    path.write_text(text.replace(original, wrong, 1))
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"],
        cwd=tree,
        capture_output=True,
        text=True,
    )
    shutil.rmtree(tree)
    if done.returncode == 0:
        return "MISSED"
    failed = [line for line in done.stdout.splitlines() if line.startswith("FAILED")]
    return "caught by " + failed[0].split("::")[-1][:60] if failed else "ERROR"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    jobs = parser.parse_args().jobs
    with tempfile.TemporaryDirectory() as temp, ThreadPoolExecutor(jobs) as pool:
        waiting = [
            pool.submit(attempt, mistake, Path(temp), number)
            for number, mistake in enumerate(MISTAKES)
        ]
        results = [job.result() for job in waiting]
    for (name, original, wrong), result in zip(MISTAKES, results):
        print(f"{result:70s} {name}: {original[:50]} -> {wrong[:40]}")
    bad = [r for r in results if not r.startswith("caught")]
    print(f"{len(results) - len(bad)} of {len(results)} planted mistakes caught")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
