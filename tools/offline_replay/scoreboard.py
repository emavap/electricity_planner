"""Old versus new planner in EUR per month on the same recorded data.

    python -m tools.offline_replay.scoreboard --site site.json --old v6.8.1 \
        --months 2026-01,2026-02 --judge 2026-03,2026-04 [--new REV]

Without ``--new`` the working tree is the new version. Both versions run in
their own process with their own integration code and the same simulator.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def month_bounds(month: str) -> tuple[datetime, datetime]:
    from .runtime import LOCAL_TZ

    year, number = map(int, month.split("-"))
    following = (year + number // 12, number % 12 + 1)
    return (
        datetime(year, number, 1, tzinfo=LOCAL_TZ),
        datetime(*following, 1, tzinfo=LOCAL_TZ),
    )


def worker(args: argparse.Namespace) -> None:
    from statistics import median

    from .closed_loop import Site, run_sync, score
    from .yardstick import best_possible

    logging.disable(logging.CRITICAL)
    site = Site.load(args.site)
    if args.step and args.step != site.step:
        site = site.finer(args.step)
    start, end = month_bounds(args.worker)
    options = json.loads(args.options)
    result = run_sync(site, start, end, **options)
    if not result.rows:
        print(json.dumps({}))
        return
    out = score(result, site)
    if args.yardstick:
        limit = max(4.0, out["peak_kw"]) * 0.9
        best = best_possible(
            site,
            result,
            start_soc=50.0,
            limit_kw=limit,
            end_price=median(r["buy"] for r in result.rows),
        )
        out["best_eur"] = round(best.cost, 2)
        if args.keep:
            Path(args.keep).mkdir(parents=True, exist_ok=True)
            (Path(args.keep) / f"{args.worker}.json").write_text(
                json.dumps({"rows": result.rows, "best": best.slots})
            )
    print(json.dumps(out))


def checkout(revision: str | None, directory: Path, side: str) -> Path:
    """Return a tree with that revision's integration and this simulator."""
    if revision is None:
        return ROOT
    tree = directory / f"{side}-{revision.replace('/', '_')}"
    tree.mkdir()
    archive = subprocess.run(
        ["git", "archive", revision, "custom_components"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(tree)], input=archive, check=True)
    shutil.copytree(ROOT / "tools", tree / "tools")
    return tree


def one(tree: Path, month: str, args: argparse.Namespace, options: str) -> dict:
    command = [sys.executable, "-m", "tools.offline_replay.scoreboard"]
    command += ["--site", str(Path(args.site).resolve()), "--worker", month]
    command += ["--options", options, "--step", str(args.step)]
    if args.yardstick:
        command.append("--yardstick")
    if args.keep:
        command += ["--keep", str(Path(args.keep).resolve() / tree.name)]
    done = subprocess.run(
        command,
        cwd=tree,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                filter(None, [str(tree), os.environ.get("PYTHONPATH")])
            ),
        },
        capture_output=True,
        text=True,
    )
    if done.returncode:
        raise RuntimeError(f"{month}: {done.stderr[-2000:]}")
    return json.loads(done.stdout.strip().splitlines()[-1])


COLUMNS = (
    "eur",
    "import_kwh",
    "peak_kw",
    "cycles",
    "charge_starts",
    "car_short_kwh",
    "errors",
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True)
    parser.add_argument("--old")
    parser.add_argument("--new")
    parser.add_argument("--months", default="")
    parser.add_argument("--judge", default="")
    parser.add_argument("--jobs", type=int, default=os.cpu_count())
    parser.add_argument("--options", default="{}", help="JSON arguments for run()")
    parser.add_argument("--new-options", help="other JSON arguments for the new side")
    parser.add_argument("--step", type=int, default=300, help="seconds per step")
    parser.add_argument("--yardstick", action="store_true")
    parser.add_argument("--keep", help="directory for the full rows (private data)")
    parser.add_argument("--worker", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(args)
        return
    groups = {"tuning": args.months, "unseen": args.judge}
    with tempfile.TemporaryDirectory() as temp, ThreadPoolExecutor(args.jobs) as pool:
        old = checkout(args.old, Path(temp), "old") if args.old else None
        new = checkout(args.new, Path(temp), "new")
        plan = []
        for group, months in groups.items():
            for month in filter(None, months.split(",")):
                a = old and pool.submit(one, old, month, args, args.options)
                b = pool.submit(one, new, month, args, args.new_options or args.options)
                plan.append((group, month, a, b))
        print(
            "group   month    "
            + " ".join(f"{c:>17s}" for c in COLUMNS)
            + "   old - new EUR"
        )
        totals: dict[str, float] = {}
        for group, month, a, b in plan:
            before, after = (a.result() if a else {}), b.result()
            cells = " ".join(
                f"{str(before.get(c, '-')):>8s}/{str(after.get(c, '-')):>8s}"
                for c in COLUMNS
            )
            gain = (before.get("eur") or 0) - (after.get("eur") or 0) if a else 0.0
            totals[group] = totals.get(group, 0) + gain
            best = f"  best {after['best_eur']}" if "best_eur" in after else ""
            print(f"{group:7s} {month}  {cells}   {gain:+8.2f}{best}", flush=True)
        for group, gain in totals.items():
            print(f"{group}: new saves {gain:+.2f} EUR")


if __name__ == "__main__":
    main()
