# Electricity Planner 7.0.0

**It decides as 6.11.3.** New are warnings about old readings and a setting for the breaker guard.

Version 6.11.3 was not published separately. Coming from 6.11.2, its restart repair is the
change you will notice.

## From 6.11.3: a restart no longer starts the car at a high price

- Just after a start of Home Assistant the prices can come some seconds later than the rest.
  Car Ready took that for "no prices known" and charged at once. It now waits up to five
  minutes for them. A charge that was already running goes on.
- Being ready in time still comes first. If the car cannot be ready when it starts five
  minutes later, it starts at once.
- A start without prices is judged again when the prices arrive.

Details: [6.11.3 release notes](release-6.11.3.md).

## New in 7.0.0

- **The decisions are those of 6.11.3.** All names of entities stay, and nothing has to be
  filled in.
- **Old readings are named.** Entity Status tells when an input has not reported for a long
  time. It still counts. A new setting, off at first, lets it count as missing.
- **The breaker guard for the car is now a setting**, on the page of the car. An
  installation that used the old helper keeps it. See [Force charge](force-charge.md).
- **Two planners in one Home Assistant** no longer share the names of new entities, the
  warnings or the dashboard.

Support for a second grid connection comes later.

## Update and way back

- No configuration migration is required. The format of the settings stays 24.
- Back to 6.11.2: install that version and restart. The settings also load there.
- Going back also brings back the restart fault that 6.11.3 repaired.
- Make a backup before the update, as always.
