# Release 6.9.0

## Car ready by a time

Switch on **Car Ready By**, choose a time, and the planner charges the car at the
cheapest hours before it. The target is the charge limit set in the car itself.
The switch is for one charge: it goes off when the car is full, unplugged for three
minutes, or was not connected before the chosen time. With the switch off nothing
changes.

| Entity | Purpose |
|---|---|
| `switch.<name>_car_ready_by` | On: the plan decides about the car, not the price limits or permissive mode |
| `switch.<name>_car_ready_use_battery` | The house battery may add power; goes on and off with the first switch |
| `time.<name>_car_ready_time` | Local time, remembered (default 07:00) |
| `sensor.<name>_car_ready_plan` | `off`, `not_connected`, `blocked`, `waiting`, `charging`, `late`, `done`, `unknown_battery`, with the plan in the attributes |

- **Import limit.** The plan never raises it. The car goes first, the house battery
  charges in other hours.
- **House battery.** It helps when the grid alone would miss the time, or when that
  is cheaper after losses and wear. The reserve and the house's own use until the
  next cheap hours stay in it. When it stops, the car slows down at the next update.
- **Late reports.** While the car does not report, the charger meter is counted on
  with the energy per percent from the options (0.80 kWh).
- **Prices not published yet** count like the same hour one day earlier.
- **Costs** in the sensor are for the energy still to charge.

### Set up

Settings > Devices & services > Electricity Planner > Configure, last page. Only the
charger's own "car connected" sensor is required; the battery level, charge limit and
energy meter make the plan exact.

## Fixes

- **Price sensor missing for seconds.** All charging permission was dropped, also
  while the published prices were known. The published price of the slot is now used.
- **Corrected price list.** A corrected list with fewer rows was ignored until the
  end of the day. It is now used when it covers the same hours.
- **House battery not readable.** The car could take the whole import limit while the
  grid also had to supply the house. The house load is now subtracted from the car's
  limit.

## Rollback

HACS > Electricity Planner > Redownload > `v6.8.2`, then restart Home Assistant.
