# Release 6.8.0

New: **Smart Grid Charging**. It is off until you switch it on. With the switch
off, nothing changes. Config schema stays at 24.

## What it does

The ordinary rules compare the present price with the average of the known day
and stop at a fixed battery level. They do not know what the stored energy will
replace, nor what is lost in the battery.

Smart Grid Charging calculates, once per price slot, the cheapest way to supply
the house over all known prices. It buys now only if that lowers the total cost:

- the price now, divided by the battery efficiency, plus wear, must be lower than
  the price of the energy it replaces later;
- energy left after the last known price is worth a share of the *usual price
  level*: the median all-in price of the past days. This is what fills the battery
  on an unusually cheap day;
- the usual house load per hour, the solar forecast, the car and the grid limit
  (90% of the month peak or base setpoint) are included.

## Settings

| Entity | Default | Meaning |
|---|---|---|
| `switch..._smart_grid_charging` | off | Smart plan instead of the ordinary rules |
| `number..._smart_charge_max_soc` | 100% | Highest level reached from the grid |
| `number..._smart_charge_reserve_soc` | 20% | Kept to cover load peaks |
| `number..._smart_charge_efficiency` | 82% | Energy that comes back out |
| `number..._smart_charge_wear_cost` | 0.02 €/kWh | Wear per charged kWh |
| `number..._smart_charge_future_value` | 90% | Value of left-over energy |
| `number..._smart_charge_solar_confidence` | 100% | Share of the forecast to count on |
| `number..._smart_charge_min_run_minutes` | 30 min | Shortest charging period |
| `number..._smart_charge_history_days` | 14 d | Days that define the usual price |

The switch shows the present plan in its attributes.

## Behaviour to know

- Levels refer to the **largest battery**, the one a grid setpoint can charge. The
  *Grid Max SOC* settings are not used for grid charging while the switch is on.
- **The reserve protects the monthly peak.** At the reserve level the grid setpoint
  follows the house load up to the import limit, so the battery rests and only
  supplies what exceeds the limit. `battery_grid_charging` stays off meanwhile.
  *Disable Battery Charging* also ends this.
- While the reserve is held, the car gets the import limit minus the house load.
- With a second battery that also discharges, some of its energy moves into the
  main battery during a hold. The planner has no reading of that power.
- In winter the battery is at its reserve more often, because charging at an
  ordinary price costs more than it saves.
- Unchanged and stronger than the plan: *Disable Battery Charging*, manual
  overrides, Arbitrage export, Negative Arbitrage Buy, the peak limit and
  emergency charging.
- The house consumption sensor should not include the car.
- Needed: Nord Pool prices, hourly statistics of the price and house consumption
  sensors, and solar forecast sensors for today and tomorrow. If one is missing,
  the ordinary rules decide and the reason says so.

## Also fixed

- Dashboards of installations with another title or renamed entities: the three
  arbitrage cost numbers pointed to entities that did not exist.
- The number tests run on Home Assistant 2026.10 and later.

## Rollback

Switch Smart Grid Charging off, or HACS > Electricity Planner > Redownload >
`v6.7.16` and restart Home Assistant. The extra options are ignored by 6.7.16.
