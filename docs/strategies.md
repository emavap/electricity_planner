# Strategies

Strategies are ordered, composable decision policies. Each one inspects the snapshot, the running decision blob, and may:

- set or clear binary gates (e.g. `battery_charging_active`)
- propose numeric limits (later clamped by safety steps)
- append reason lines to the trace

## Chain order (typical)

1. `manual_overrides` — early read of user toggles (full overrides applied at the end as well).
2. `negative_buy` — opportunistic charging when prices are very low or negative.
3. `arbitrage_mode` — daily arbitrage based on the dynamic threshold and SOC headroom.
4. `battery_charging` — grid-charging policy for top-up / sunny-day / peak-shaving cases. After the `PriceThresholdGuard`, a `ForecastDeferralGuard` (conservative heuristic, not a reserve guarantee) may postpone a non-emergency charge when fresh, validated forecast data shows a contiguous ≥1h run of materially cheaper (≥15%, under threshold) slots starting within 6h, average SOC is above the predictive-charging reserve, and each battery alone can carry 2× the live house load above emergency SOC until then. Any missing or invalid input means no deferral.
5. `car_charging` — EV gating against price, SOC, and solar headroom.
6. `feedin_decision` — export gate (price floor, inverter derating, peak-export rules).
7. `charger_limit` — final power allocation across PV / battery / grid sources.
8. `grid_setpoint` — translate the unified decision into an inverter setpoint.

## Adding a strategy

1. Add a module under `custom_components/electricity_planner/` exposing a callable `(snapshot, decision) -> None` (or returning a partial update).
2. Wire it into the chain inside `decision_engine.py`.
3. Add a smoke test in `tests/test_strategies_smoke.py` plus targeted unit tests.
4. Document the new gate or limit here and in `decision-engine.md`.

## Battery solar takeover (6.7.15)

Minor allocated PV no longer hard-vetoes otherwise permitted grid charging
(including low-SOC buffer charging). SolarPriorityStrategy enters solar-only after
battery-allocated solar stays at or above configured significant_solar_threshold
for **60 seconds** (default 1000 W; a 1500 W setting means entry at 1500 W).
Once active, it releases only after **30 seconds below 80%** of that threshold
(1200 W for a 1500 W setting). Readings in the hysteresis band keep solar-only;
a short cloud dip does not restart grid charging. Entry interruptions restart
the entry timer, and recovered solar cancels a pending release.

The near-full solar-waste branch uses the same policy: remaining exportable
solar is added to battery allocation only within the existing near-full SOC
buffer. Tiny leftovers alone cannot bypass the significant-power requirement.
The separate high-SOC significant-surplus safety guard remains immediate.

Timers use monotonic elapsed time, not update counts. A gap over 90 seconds,
clock regression, changed threshold/SOC ceiling/near-full eligibility, unavailable
SOC, price/forecast guards, or outer battery safety/arbitrage exits clears history.
After reload the policy starts fresh. This deliberately bounds blind persistence:
normal updates must continue at least every 90 seconds. Emergency SOC never
retains a solar veto; immediate price ceilings, SOC/safety limits and manual
controls retain their existing priority. These timers affect solar preference
only, not a general minimum grid runtime or an override of charging guards.
