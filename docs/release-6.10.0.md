# Release 6.10.0

New pages that say in plain words what the planner does, a better force charge, and the
repairs prepared as 6.9.2 (never released by itself). All settings stay as they are.

## Force charge

- **Battery:** choose a percentage and press "Charge the battery now". It charges at any
  price and stops at that percentage of the largest battery, at the latest after 12 hours.
- **Car:** "Charge the car now" charges at any price until the car's own limit. It also ends
  when the car is unplugged, or after 12 hours when no car was plugged in.
- **Stop** ends it at once. A restart of Home Assistant does not end it.
- **"Never charge from the grid"** waits during a forced charge and counts again afterwards.
  Before, a forced charge switched it off for good.
- Battery forced while the car charges: half of the grid power each. What one does not take
  goes to the other. A car that must be ready in time goes first; the page says so.
- The level of the largest battery is missing for more than three minutes: the forced charge
  pauses and goes on when the level is back.
- The import limit, the month peak and the new setting **Main Breaker Limit** (5,200 W) always
  count, also for watts typed in a service call. Typed 0 W now really means 0 W.
- The buttons for two hours that charge are gone. "Battery waits", "Car waits" and "Back to
  automatic" stay.
- The old service calls keep working. Charging the battery with them also stops when it is
  full and after 12 hours; typed watts without a duration end after 24 hours.
- The planner only gives permission to the car. An automation must switch the charger on:
  `binary_sensor.electricity_planner_car_force_charge`. More: `docs/force-charge.md`.

## Repairs of the rules

These change decisions compared with 6.9.1, also without a forced charge.

### Car

- **Restart while the car charges.** The planner now stores the running charge and the
  price limit it started with. After a restart the charge goes on, if the car drew power
  in the last 30 minutes and is still plugged in. A charge on sun only does not come
  back as a charge from the grid.
- **Start without a known average.** Just after a restart the 24-hour average is not
  known yet. The fixed *Price Threshold* then counts only until the average is there,
  normally two updates. It is no longer kept for the whole charge.

### Battery

- **Reserve for load peaks.** *Smart Charge Reserve SOC* now also counts when smart
  charging is off or has no plan, and while *Disable Battery Charging* is on. At the
  reserve the grid feeds the house, and the battery only supplies what goes above the
  import limit. A manual charge and buying at negative prices go first. Without any
  price the reserve is not kept, as before.
- **Fewer setpoint changes at the reserve.** The Victron stores every setpoint in its
  flash. While the grid feeds the house, a new value stays for two minutes, a small
  difference for at most 15 minutes; a jump of 1,000 W counts at once.
- **Emergency charge.** It goes on until three points above its limit, so it no longer
  switches on and off every few minutes.

### Import limit

- **A fresh peak does not raise the limit.** The limit follows the month peak. A peak
  that has just risen may come from an overload that still goes on, so it raises the
  limit only after 12 hours. A new month counts at once. Within a month a lower or
  zero reading of the peak sensor is ignored. While the reading is missing the base
  limit counts, as before.
- The peak brake never waits for more than the connection power (*Max Grid Power*).
- This does not switch the car off. When the house alone goes over the limit, the car
  still gets the least the charger can do.

### Data

- **Price list of today missing.** The price sensor is used, but only when it was
  written during the present quarter of an hour.
- **Sun forecast just after midnight.** Yesterday's total is no longer used for today.
  The forecast stored the evening before counts until the sensor is updated.

## New

- **Page Now:** what the battery does, why, and what comes next: from when until when, from
  which level to which level, how much energy, what it costs and the expected benefit.
- "Charges" is only said when power is measured. When charging is allowed but no power
  flows, the page says so and promises no level or amount. After 15 minutes it warns.
- **Sun:** when extra sun is sold, not sold, or the solar panels are held back, the page
  says why. Holding back is normal and not an alarm.
- **Pages Settings and Technical:** every setting still has a place. The settings that only
  count without a plan stand apart. The page Prices stays and also shows the planned charging.
- New sensor `sensor.electricity_planner_plan` with all these texts. Its details are not
  kept in the history.

## Corrected

- Descriptions of four battery limits promised things that are not true with a smart plan.
- The sensors for charging from the grid are now called "May Charge from Grid": they give
  permission, not a measurement. Their entity ids did not change.
- The maximum grid power can be set in steps of 100 W, for example 5,200 W.

## Good to know

- The dashboard is replaced by itself at the first start. Changes made by hand in it are lost.
- Gauge Card Pro and Button Card are no longer needed for the dashboard of the planner.
- The battery power is calculated from the meter, the sun, the house and the car.

## Rollback

HACS > Electricity Planner > Redownload > `v6.9.1`, then restart Home Assistant. The old
dashboard comes back by itself. A running forced charge ends, "Never charge from the grid"
stays as it was. The new entities stay behind as "unavailable"; delete them by hand.
