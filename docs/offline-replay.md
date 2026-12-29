# Offline replay

`tools/offline_replay/` runs the **production** coordinator in simulated time. Home
Assistant does not use it.

`closed_loop.py` lets the planner drive a simulated battery. The battery keeps the
grid at the planner's setpoint, as a Victron ESS does, and the next step sees the new
battery level. The charger obeys the planner's charger limit.

```bash
# old release against the working tree, tuned on some months, judged on others
python -m tools.offline_replay.scoreboard --site site.json --old v6.8.1 \
    --months 2026-01,2026-03 --judge 2026-02,2026-04 --yardstick
# rules that always hold, difficult days; many random households
REPLAY_SEEDS=400 pytest tests/test_closed_loop.py
# plant mistakes in the decision code and check that a test fails
python -m tools.offline_replay.planted_mistakes
```

A site file is the JSON form of `closed_loop.Site`: house, sun and car power on a fixed
step, raw prices per 15 minutes and the planner settings. It holds private household
data: keep it outside the repository.

**Accept a change only with a gain on the unseen months.** Differences of one or two
euros a year are noise.

**First prove the bench on your own site:** replay a recorded week and compare import,
cost and battery level with the meter.

`best` is the cheapest plan with every price and load known beforehand, using the
planner's own commands. It helps to find bad days. It is not a reachable saving.

Steps are five minutes. With 15-minute steps the battery overshoots its reserve, which
looks like repeated short charges that do not happen in reality.

Limits: one round-trip efficiency (80%), no taper near full, only the largest battery
(others keep their recorded level), hourly loads hide short peaks, and without a
stored forecast the sun of the day before is used.

## A simulated car

`tools/offline_replay/car_world.py` adds a car and a charger that follow the planner:
pass `world=CarWorld(...)` to `run()`. `tests/test_car_ready.py` uses it; set `CAR_SEEDS`
for more random sessions.
