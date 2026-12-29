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
