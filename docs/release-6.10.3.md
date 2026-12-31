# Release 6.10.3

Repairs. The planner decides as in 6.10.2, except in the cases below.

## Check this before you update

**The power sensors for sun, house, car, grid and month peak must have the unit W, kW or
MW.** Before, a sensor in kW was read as watts. A sensor without a unit, or with another
one, is no longer used: a wrong guess would look like extra sun or free room on the
connection. The log names it once ("... is not used"). A template sensor gets its unit
with `unit_of_measurement: W`.

## Repaired

- **Start.** The planner could decide once before the stored choices were read, against
  "never charge", and lose what it knew about the energy in the battery. It now listens to
  the sensors only after reading everything.
- **Damaged or slow files.** Reading a stored file takes ten seconds at most. A damaged
  file is kept next to the old place, with `.corrupt` in its name; one that cannot be read
  is left as it is and read again at the next start. The page *Now* and the log say so,
  and what the other files hold stays. **When the file with your choices is lost ("never
  charge", a forced charge), nothing is charged from the grid, battery or car, until you
  choose again:** switch *Never charge from the grid* off, or off and on again.
- **Car without the main battery.** While the level of the main battery is missing, the
  car got at least 1,400 W, also when the house left less. It now stops, and starts again
  when 1,900 W (or the car's own maximum, when lower) is free for five minutes without a
  gap, also after a restart. One moment without room, or in which the car may not charge,
  starts the five minutes again. With a car measured on three phases it needs three times
  1,400 W. The same when the house load is not known. Car power that you type still counts
  as typed, but it is not given without room.
- **New month.** The peak of last month could set the import limit again half an hour
  after midnight, when the meter was late. Now the starting value counts until the meter
  shows a lower peak than last month's: that is the proof that it started again. When it
  never does, the starting value counts all month and the page *Now* says so. After that
  proof, exactly the old value is doubted for one day at most, and the page says so; if it
  stays, it counts after the usual twelve hours. A first start
  on the first day of a month also waits for that.
- **Wrong sign.** A negative house load no longer looks like extra sun. House, sun and car
  below -50 W count as "no reading", a little below zero as zero.
- **Old battery level.** A forced charge of the battery pauses when a tenth of the
  capacity has gone in and the level still has not moved, and says so. It goes on with the
  next other level. A restart does not start the count again, and what another battery
  took does not count. Only the force pauses: the planner then decides as without it.
- **A price that is no number** is skipped; it made the average price unusable.
- Diagnostics: "emergency override active" now follows the rule exactly, and `price_ratio`
  of *Price: Below Threshold* is filled: the price divided by the limit.

## Clearer words

- When no charge is planned, the page *Now* gives the numbers: "No grid charging until
  24:00 tomorrow. Cheapest power 19 cent, with losses and wear 26 cent. Dearest hour 24
  cent."
- When you set the grid power yourself, it says "Set by hand: 2.4 kW from the grid, until
  01:30", not "The planner did not ask for this".

All settings and entities stay the same. The stored files keep their format; a few values
were added, which 6.10.2 ignores. Going back to 6.10.2 is possible at any time, but it does
not know the pause for an old battery level: a paused force then goes on.
