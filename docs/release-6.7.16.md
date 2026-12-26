# Release 6.7.16

Fixes only. No strategy, threshold, default, priority or option meaning changed.
Config schema stays at 24 and the stored files keep their format.

## Safety

- `nan` and `inf` sensor values count as "no reading". A `nan` price passed the
  price guard and authorized charging; a `nan` monthly peak failed the update.
- A configured house-load sensor without a reading means "surplus unknown" (0 W).
  All PV used to be claimed as surplus. Also applies per phase.
- The EV grid allowance and all grid-setpoint parts respect `max_grid_power`,
  also when the monthly peak is higher.
- A manual battery stop also holds during Negative Arbitrage Buy when no SOC is
  available.
- EV P1 feedback (opt-in) restarts its three-minute window after a P1 outage
  instead of stretching the last sample.

## Money

- A solar-only EV session is not a grid session. It must pass the minimum
  low-price window before it may import.
- Export curtailment uses the present operating point, not the three-minute
  average, to decide how far to curtail. The average still decides whether.
- The energy ledger credits a command that is repeated every refresh for its full
  duration. It credited only the last 10-30 s, so most charged energy became
  "unknown" and could never be exported. A SOC step that spans two prices is
  booked at the dearer one. **Arbitrage export can therefore become active where
  it was blocked before**, within the configured reserve and profit limits.
- The rolling average threshold works on the 23-hour DST day.
- Three-phase mode keeps the locked EV threshold.

## Robustness and speed

- `after_dependencies: nordpool`; a Nord Pool service that is not ready is retried
  on the next refresh instead of sleeping inside the current one.
- Four arbitrage number entities no longer reload the whole integration.
- A failed first refresh no longer leaves an active listener behind.
- Outage warnings are logged once per outage.
- "All SOC sensors unavailable" is no longer reported as "no batteries configured".
- The Nord Pool price attributes only change when the prices or the window do.
- The forecast is no longer deep-copied for a debug line that is not logged.

## Rollback to 6.7.15

1. HACS > Electricity Planner > three dots > Redownload > `v6.7.15`.
2. Restart Home Assistant once.

Nothing has to be restored: options and stored state are compatible both ways.
