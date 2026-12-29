# Release 6.9.1

One repair. All settings stay as they are.

## The level of the main battery is lost

- **Before:** after three minutes without a level of the main battery, the planner
  looked at the small battery alone. If that one was nearly empty, it could charge from
  the grid at any price, even when the main battery was full.
- **Now:** while the main battery's level is missing, the house battery is not charged
  from the grid. The last level still counts for the first three minutes.
- Buying in hours with a negative price, manual charging, sun, inverter limiting and
  the average battery level work as before.
- This needs the battery capacities in the settings. Without them the planner cannot
  tell which battery is the main one.
- Because the battery does not charge then, the car no longer has to share the import
  limit with it.

## Rollback

HACS > Electricity Planner > Redownload > `v6.9.0`, then restart Home Assistant.
