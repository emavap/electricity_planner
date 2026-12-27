# Release 6.8.1

Fixes the ordinary charging rules. Smart Grid Charging, settings, defaults and the
config schema (24) are unchanged.

- **No more rapid switching near the price limit.** With a low battery the rules
  accept a higher price. That limit falls while the battery fills, so a charge
  started at the limit stopped within seconds and started again when the level
  dropped. A running charge is now judged as if the battery were 3 points emptier:
  it stops once, about 3% later. The accepted price is at most a few percent higher
  during that time.
- **Sustained sun stops charging once.** The solar check restarted its timing each
  time charging stopped, because the charging limit it used moves by 2 points with
  the charging state. It now uses the configured limit.

## Rollback

HACS > Electricity Planner > Redownload > `v6.8.0`, then restart Home Assistant.
