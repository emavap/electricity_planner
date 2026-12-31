# Electricity Planner 6.11.2

- **A battery reading from an earlier trip no longer looks current.** A reading
  from this plug-in or the 30 minutes before it can guide the plan, even across
  a replug. It stays usable while parked,
  with energy added by the charger meter. Short plug dropouts and restarts do
  not start a new session. A long silence is shown without changing the plan.
- **A late report won't automatically start a paid run.** If the first usable
  level or charge limit has not arrived, Car Ready waits up to 15 minutes after
  plug-in when more than three hours remain. The wait survives a restart and
  does not hold a known free or negative-price slot.
- **A missing charge limit does not reset a known limit.** The last known limit
  remains in use, even after replug, with a warning until a new reading arrives.
  If the limit is still unknown after the wait, the plan assumes 90%, as in
  v6.11.1. With no limit sensor configured, the planner does not wait for one
  and keeps the existing fallback plan. The car's setting is not changed.
- **The plan tells you what is missing.** The car plan says why it cannot use a
  battery level or charge limit. Entity Status names configured car inputs that
  have no usable reading. If the battery level is unknown, the existing
  Ready By fallback may still schedule earlier charging to meet the deadline;
  this is not a measured level or a promise to reach the target.
- **A repeated level does not erase counted energy.** Without a usable car
  report time, the planner uses Home Assistant's level update time, not the
  time of every re-send. An unchanged value does not reset the meter estimate.
  If the configured report-time sensor is invalid, the plan shows a warning.
- **Frequently corrected prices don't cause extra switching within a slot.**
  Ready By keeps the established slot cadence and minimum charge-run time.
- **An old current-price sensor is replaced by the published price for the
  exact current interval**, when that interval is available.
- **Yesterday's solar forecast for “tomorrow” is not treated as tomorrow's
  forecast today.** A forecast written yesterday may still be used for today
  during the existing overnight window.

No configuration migration is required.
