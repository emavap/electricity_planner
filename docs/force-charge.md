# Force charge

Charge now, at any price. The import limit, the month peak, the connection setting and the main breaker limit always apply. The battery protection outside the planner always wins.

## Battery
- Choose a percentage (default: the normal maximum) and press **Charge the battery now**.
- It stops at that percentage of the **largest battery**, after 12 hours at the latest, or with **Stop**.
- "Disable Battery Charging" waits during the force and counts again afterwards. Switching it on during a force ends the force.
- Level of the main battery missing for more than 3 minutes: pause. It goes on when the level is back.
- A restart keeps the percentage and the end time.
- When a tenth of the capacity has gone in and the level of the main battery has not moved, the level is old: the force pauses and goes on by itself with the next other level.

## Car
- Charges until its own limit, until it is unplugged, until a given end time, or until **Stop**.
- Its own limit: the car took no power for 10 minutes and its reported level is at most 5 % below the limit. Level unknown: 30 minutes without power.
  A stop does not count while the **Breaker guard for the car** (an optional entity of something outside the planner, chosen on the settings page of the car) is 0 or higher.
- No car plugged in: the force ends 12 hours after its start.
- When the battery is forced and the car charges, forced or by itself, each gets half of the grid power that the house leaves. What one does not take goes to the other. Only a car that charges for **Ready by** goes first; the page says so.
- The planner only allows it. An automation must also switch the charger on: use `binary_sensor.<name>_car_force_charge`.

### The breaker guard setting
| Setting | What counts |
|---|---|
| An entity is chosen | that entity and no other |
| Cleared | no guard |
| Never stored: an installation of 6.11 or older | `input_number.car_guard_limit_w`, as before, also when it appears after the start |

That entity ID is only a compatibility alias for installations that already used it. It is not a default: a new planner stores the setting empty and never looks for it.

## Entities
| Entity | Meaning |
|---|---|
| `sensor.<name>_force_charge` | `off`, `battery`, `car`, `both` or `paused`; attributes `text`, `detail`, `battery_*`, `car_*`, `batteries` |
| `number.<name>_force_charge_target` | percentage for the next force; back to the normal maximum afterwards |
| `button.<name>_force_battery_start`, `_force_car_start`, `_force_stop` | start and stop |
| `binary_sensor.<name>_car_force_charge` | the car is forced |
| `number.<name>_main_breaker_limit` | most watts from the grid for anything forced or typed; default 5200 |

## Services
`start_force_charge` (`target`, `target_soc`, `duration`), `stop_force_charge` (`target`).
`set_manual_override` and `clear_manual_override` keep working. Charging the battery with them stops when it is full and after 12 hours. Typed watts stay inside the limits, 0 W counts, and a typed number without a duration ends after 24 hours. `clear_manual_override` also ends "Disable Battery Charging".

## On a page
Put one card `type: electricity_planner:force` in `dashboard_template.yaml`. `dashboard.py` replaces it by the cards of `dashboard_template_force.yaml`.
