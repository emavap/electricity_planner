# Release 6.10.2

One text is repaired, and the code is cleaned up. The planner decides exactly as in
6.10.1.

## Repaired

- **"The battery is full" while it was not.** From 97 % the page *Now* said that the
  battery was full, also while a forced charge was just starting. It now says so only at
  100 %. From 97 % to 100 % it gives the level, for example "The battery is at 97% and
  takes little or no power now". When the level is clearly wrong, it never says full.

## Cleaned up

Nothing here changes what the planner does, shows or stores.

- The heart of the planner went from 3,154 to about 1,200 lines. What a running charge,
  the month peak or the meter must remember now stands with the rule that uses it.
- The settings screens existed twice, for the first setup and for changing them later.
  They now share one set.
- The price formula, the choice of the main battery and the conversion of readings were
  written five to seven times each. Now once.
- The rules for the battery, the charger, the grid power, the average price and the
  inverter are shorter. Code that nothing used is gone.

All settings, entities, names and stored files are the same. Going back to 6.10.1 is
possible at any time.
