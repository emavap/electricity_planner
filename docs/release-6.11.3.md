# Electricity Planner 6.11.3

- **A restart no longer starts the car at a high price.** Just after a start of
  Home Assistant the prices can come some seconds later than the rest. Car Ready
  took that for "no prices known" and charged at once. It now waits up to five
  minutes for them. A charge that was already running goes on.
- **Being ready in time still comes first.** If the car cannot be ready when it
  starts five minutes later, it starts at once. This is counted with the grid
  alone, without help from the house battery. After five minutes without any
  price the car charges, as before.
- **A start without prices is judged again when the prices arrive.** The minimum
  run of 30 minutes does not apply to it, and stopping it does not delay the
  planned start.

Versions 6.11.1 and 6.11.2 have this fault. No configuration migration is
required.
