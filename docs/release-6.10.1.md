# Release 6.10.1

One new, optional setting. Three settings of two removed rules are gone.

## New

- **A battery level that is clearly wrong.** Choose a second sensor for the level of the
  main battery, for example the average of its packs: *Configure*, page *Battery
  Capacities*. The planner stops buying for the battery and warns when the two levels
  are more than 10 points apart for 20 minutes, or more than 25 points for 2 minutes.
  It goes on when they are 5 points apart or less, or when both are at 25% or less:
  an almost empty battery must be charged, whichever level is wrong. Small corrections of the level are
  no fault. When the second sensor is silent, the last verdict counts for an hour at
  most. A forced battery charge pauses. Buying at negative prices goes on. Without a
  second sensor nothing changes.
- **Ready by without prices.** When no price is known at all, a car with *Car Ready By*
  charges at once, within the import limit. At the battery reserve the house goes
  first. Without *Car Ready By* nothing is bought without a price, as before.

## Repaired

- *Battery waits* for some hours no longer ends *Never charge from the grid*: after the
  wait that choice counts again. The switch only shows *Never charge*, not a wait.
- Without a sun forecast the charging limit of the simple rules has its margin of 2
  points again, so charging does not switch on and off.
- When battery and car share the power, they go on until 3 points above the level, so
  the charger does not jump between half and full power.
- When the power reading of a charging car is lost, the grid goes on feeding the car for
  30 minutes at most, not the house battery.
- When the reading of the house load is lost, the reserve for peaks stays: the usual
  load of that hour is used. This works only with smart charging on. With smart charging
  off the reserve still ends after three minutes without a reading, as before.
- A sun reading that stands still counts as 0 from one hour after sunset.
- An error in the words about a forced charge no longer stops the planner. An error in
  the reserve is logged once.
- Labels that a phone cut off, and three texts on the page *Now*.

## Removed

Two rules that did not change what the car does, or what the battery does while the
charging limit of the simple rules is 40% or lower:

- **Bottom part of the day** (*Very Low Price Threshold*), with its sensor. The car only
  got another text from it; it still charges below the day's average, and starts with
  enough cheap time ahead.
- **Confidence** (*Use Dynamic Threshold*, *Dynamic Threshold Confidence*), with its line
  in the price chart.

Without a plan the battery now charges below the day's average up to *Charge up to*, one
plain rule. With that limit above 40% and a lot of extra sun, it now waits for the sun
also at a very low price. It can also wait for a clearly cheaper block when the price is
already very low. The old settings stay stored and do nothing.

## Rollback

HACS > Electricity Planner > Redownload > `v6.10.0`, then restart Home Assistant. The
older version finds *Never charge* where a wait stood before it, and the removed rules
with their old settings.
