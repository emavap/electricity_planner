# Release 6.8.2

Three fixes for Smart Grid Charging and less database load. Settings, defaults,
entities and the config schema (24) are unchanged.

- **New month, new import limit.** The plan used this month's import limit for all
  known hours. On the last evening of a month it could therefore postpone charging
  to the night, expecting more power than the new month allows. Hours after the
  month change now count with the limit of a new month.
- **A failed price refresh no longer stops the plan.** Prices are refreshed every five
  minutes. When one refresh failed, today's published prices were dropped, and
  charging followed the ordinary rules until the next success. Published prices are
  final, so they are now kept.
- **Blocked export has no price.** Below the minimum feed-in price the export is
  stopped, but the plan counted it as a cost.
- **Smaller history.** Live readings and timestamps in the attributes of eleven
  entities are no longer stored in the recorder; they are still shown. Decisions and
  their reasons are stored as before.

## Test bench

`tools/offline_replay/` now replays months with a simulated battery, compares two
versions in euros and shows the distance to the best possible plan. See
[Offline replay](offline-replay.md).

## Rollback

HACS > Electricity Planner > Redownload > `v6.8.1`, then restart Home Assistant.
