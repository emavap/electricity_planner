# Contract: the targets that Planner 7.1.0 publishes

The planner decides and publishes. It writes to no device, and it does not know whether anyone follows it. An automation of the user applies the targets and adds its own checks. Hardware protects.

Applies to a **first house** and a **second house**, each with its own meter, on one shared battery. The second house may have its own name; the keys below never change. In both houses sun, car, private battery and three phases are optional.

## 1. One set

| | |
|---|---|
| Entity | `sensor.<planner>_shared_targets`. Exists only when the setting **Shared battery targets** is **on** |
| State | the **number** of the set, a whole number that only rises |
| Attributes | the complete set, for both houses. All come from one calculation and change together |
| Published | at every change, and at least every 60 s. Not more often than every 10 s |
| Valid | **180 s** from `valid_from`. A set is never changed or extended; there is only a newer one |

The setting has three positions: **off** (default), **trial**, **on**.
**Trial** has another entity, `sensor.<planner>_shared_targets_trial`. Its state is the word `trial`, and the whole set is **one text** in the attribute `trial_set`. None of the keys below exist there. The inverter of the second house is then calculated, not real.

### General keys
| Key | Type | Meaning |
|---|---|---|
| `contract` | 1 | version of this contract |
| `number` | whole number | same as the state |
| `valid_from`, `valid_until` | time with zone | start and end of this set |
| `missing` | list of texts | every input that is missing or too old; empty when all is well |

### Keys per house: `first_…` and `second_…`
| Key | Unit, sign | Meaning |
|---|---|---|
| `_name` | text | name for people |
| `_mode` | word | `charge`, `serve`, `hold`, `sell` or `safe`, see 2 |
| `_grid_target_w` | W. **Above zero = from the grid, below zero = to the grid** | what the meter of the house should show = use of the house + charge - discharge, cut to the import aim. Rounded to 50 W, never above a limit |
| `_max_charge_w` | W, 0 or more, AC side of the inverter | the inverter may put no more into the shared battery |
| `_max_discharge_w` | W, 0 or more, AC side of the inverter | the inverter may take no more out of it |
| `_short_w` | W, 0 or more | use above the import aim that nothing can take over now |
| `_reason` | text | why, in one sentence. After a start: "starting, until <time>". After a clock that was set back: "clock was set back, waiting until <time>" |
| `_car_allowed`, `_car_limit_w` | true/false; W, 0 or more | **second house only**, when it has a car. The car of the first house keeps its present entities. Limit = import aim minus the other use of the house. Without a "ready by" plan: allowed as long as the limit is above 0 |
| `_private_rest` | true/false | only with a private battery that can be told to rest, also when that is done by a discharge limit of 0: true = it should rest |

### Keys per phase, only for a house with three phases whose inverter can be controlled per phase (a setting)
`first_phase_1_grid_target_w`, `first_phase_1_max_charge_w`, `first_phase_1_max_discharge_w`, the same for phase 2 and 3 and for `second_`.
- Same units and signs. The table in 2 counts for each phase by itself, with the limits of that phase. **The value of the house is the sum of its three phases**, for the grid target and for both limits.
- A phase without inverter has both limits at 0, and its grid target is its own present use, cut to the limits of that phase and never below zero. So in `serve` the grid target of the house can be above zero.
- The limits of each phase **and** those of the whole house count.
- Without control per phase there are no phase keys. The planner then assumes equal parts, and charges at most three times what fits in the fullest phase.

All powers are whole watts. Limits are rounded **down** to 50 W. A key that does not apply is absent, never zero or empty.

## 2. The modes

| Mode | `grid_target_w` | `max_charge_w` | `max_discharge_w` |
|---|---|---|---|
| `charge`: buy for the battery | use + planned charge from the grid, at most the import aim | the planned charge, grid and sun together | 0 |
| `serve`: the battery feeds the house | 0, or what is left when the use is above the share | 0 | the share, or less: see the notes |
| `hold`: the battery rests, or stores own sun | the use of the house; 0 when there is more sun than use | the share when there is more sun than use and storing it is worth it, else 0 | 0, or the load peak |
| `sell`: the battery feeds the grid; only when selling is on for this house | below zero, at most the export limit | 0 | the use + the planned sale, at most the share |
| `safe`: something needed is missing | 0 | 0 | 0 |

- **Use of the house** = everything behind the meter without the shared battery: house, car, private battery and own use of the inverter, minus sun.
- **Load peak** = the part of the use above the import aim, without the car, as far as the share allows. The grid target is then the import aim. What is not covered stands in `_short_w`; no target can take that away. While there is a peak the mode is never `charge`.
- **Car:** the battery does not feed it. While a car charges, `max_discharge_w` in `serve` is the use without the car, and the grid target is the power of the car. No `sell` while it charges. The car goes first: the battery buys only with what the car leaves.
- **Private battery:** while it gives power, `max_discharge_w` in `serve` is only the use that it leaves.
- The two limits are upper limits. In `serve` the inverter follows the house by itself up to the limit; the planner need not send a set for every change of the load.
- **Only `charge` buys from the grid.** In `hold` only own sun goes into the battery.
- Own sun that is not stored goes to the grid. The grid target stays 0 then: the battery must not add to it.

### Both at once: one house puts energy in, the other takes it out
Allowed in every combination, also `charge` in one house and `sell` in the other. What counts is the planned flow, not only the name of the mode: taking over a load peak in `hold` is also "out". One house never does both: it never charges from the grid and sells from the battery at the same moment.
- **Money:** it must be better than each single choice by at least the margin (promise 6). And the price where the energy goes out must be at least the margin above the price where it goes in; so never at equal prices. The real prices count, not the rounded ones on the page. For energy that is used, "the price where it goes out" is the buying price of that house; for sold energy it is the sale price. For own sun "the price where it goes in" is what selling it would bring.
- **Prices:** the two prices the pair needs must both be fresh, believable and there without a gap for at least 2 min, also when they appear for the first time. Any gap starts the 2 min again.
- **Start and end:** it is tested again for every set. It starts by the normal rest between changes for money. It ends in the next set, without waiting, when the test fails, a price or a meter of one of the two is missing, or a limit is reached. A house whose own choice is still good alone may go on with it.
- **Exactly full, or exactly at the reserve:** what is planned in and out together, with the losses of the settings, may not raise a battery that is at its highest level and not lower one that is at its reserve.
- **Measured above the highest level:** no charging in either house, whatever the other house does. **Measured below the reserve:** no use or sale by choice; only load peaks, where that is allowed. **At the lowest level:** nothing out of the battery in either house.

### By hand
With the targets **on**, a choice by hand works on the shared battery through the house where it is pressed.

| Choice | First house | Second house |
|---|---|---|
| Charge until a level | `button.<planner>_shared_first_charge_start`, `number.<planner>_shared_first_charge_level`; or the present force charge of the battery | `button.<planner>_shared_second_charge_start`, `number.<planner>_shared_second_charge_level` |
| Sell until a level; only when selling is on for that house | `button.<planner>_shared_first_sell_start`, `number.<planner>_shared_first_sell_level`; or the present typed grid setpoint below zero | `button.<planner>_shared_second_sell_start`, `number.<planner>_shared_second_sell_level` |
| At most this long | the present end time for the present force; `number.<planner>_shared_hours` for the `shared_` buttons | `number.<planner>_shared_hours`: 0.5 to 12, normally 12 |
| Stop | `button.<planner>_shared_stop`, or the present Stop for its own charge | `button.<planner>_shared_stop` |

The `shared_` buttons and numbers are made by the planner, and exist only with the targets on. Nothing of them is stored: after a start the levels are the highest level (charge) and the reserve (sell). `shared_stop` ends the choices of both houses.

1. **What it does.** Mode `charge` or `sell`, as much as share, inverter, import aim or export limit, and level allow. A grid setpoint typed with it is the most it asks. It does not look at money, so it also works without a price.
2. **What goes first**, in this order: missing data (`safe`, or `hold` for sun, car or private battery), limits, load peak, a charging car, a private battery that is not at rest when charging. The choice then pauses, with the reason. Its end time goes on.
3. **Start.** In the next set, without the 5 minutes of rest. After the opposite direction in either house it waits until 190 s have passed. The same choice, stopped and pressed again between two sets, starts one set later.
4. **End.** At its level on the shared battery, at its end time (12 hours at most), with Stop, when selling is switched off for that house, and at every start of the planner. Charging never goes above the highest level, selling never below the reserve. It does not begin again by itself.
5. **First house.** A shared choice that came from the present force or typed setpoint also ends when that one ends, for whatever reason; the present force looks at the battery of the first house, not at the shared one. When the present button refuses, nothing starts. The `shared_` buttons look only at the shared battery and do not touch the present force.
6. **The other house** keeps its own choice in its own share. It does the opposite only when its own choice says so and: price where the energy goes out >= price where it goes in / round trip + wear + margin. Both prices must be believable and there for 2 minutes without a gap; else it does not. Without the 190 s between `charge` and `sell` only when this test passes. Its load peaks are always covered.
7. **Two presses.** A new one in the same house replaces the old one. An opposite one in the other house ends the first; two of the same kind go on together. At exactly the same moment charging wins, and the page names the one that ended.
8. **Switching.** A force or typed setpoint from before the targets were on, or from before a start, is not followed: press again. Switching the targets off ends the shared choices and leaves the present ones as they are; the page then says to wait 3 minutes before another automation takes over. The trial follows no choice by hand, and says so.
9. **The present entities of the first house show and do what they do today.** They do not know the shared choice. Only `shared_stop` also ends the present force or typed setpoint that the choice came from.

`_reason` begins with "By hand:", or "By hand, paused:". A car force, "never charge" and all other present switches do not act on the set.

## 3. Limits

**Settings per house**, each house its own, nothing copied from the other, also its own contract and its own name. With three phases also per phase: import limit, breaker limit and allowed month peak.

| Setting | Use |
|---|---|
| Import limit | never a grid target above it |
| Breaker limit | the same; the lowest counts |
| Allowed month peak, and the sensor of the peak so far | aim = 90 % of the higher of these two |
| Export limit; **selling from the battery, default off** | see `sell` |
| Largest charge and discharge power of the inverter | never a limit above it |
| Lowest and highest believable price (default -0.60 and 1.50 EUR per kWh) | a buying or selling price outside counts as missing; the two bounds themselves are allowed |

**Import aim** = the lowest of import limit, breaker limit and peak aim.

**Settings of the battery:** capacity, lowest level, reserve, highest level, margin for both at once (default 0.02 EUR per kWh), **charge limit and discharge limit in W at the battery** (each may also come from a sensor, with an optional alive signal; the setting stays the highest value), lending (default off), part of the first house (default 50 %), losses, and the lowest discharge efficiency (default 0.85).

**Shares.** Each house has a part of both battery limits:
- largest `max_charge_w` = part x charge limit (no loss subtracted: the safe side)
- largest `max_discharge_w` = part x discharge limit x lowest discharge efficiency

These parts are fixed, unless lending is on (default off) or a battery limit comes from a sensor. Then the limits change only by the rule: new limit of a house = the lowest of what is wanted for it, and the battery limit minus the highest limit the other house had in the last 190 s; never below 0. So **the limits of the two houses together fit the battery limit that counted when the newer of their two sets was made. Only exception: after that limit fell, an older set can be above it by itself; the newer one is then 0.**

**Lending.** When one house rests in a direction and the other wants more than its part, the resting one keeps what it uses now and the other gets the rest. It starts only after the lender was measured at rest for 190 s, and at most once in 10 min per direction. Ending it never waits. The lender gets its part back after up to 190 s plus one set; a load peak there is not fully covered in that time, and `_short_w` shows it. Lending relies on receivers that let an old set end; with fixed parts a stuck inverter stays inside its own part, with lending it may not.

**Battery limit from a sensor.** A lower value counts in the next set. A higher value counts when no lower value counted in the last 190 s. Its age counts from the last report. A source that only sends changes needs the "alive signal": another entity of the same source that reports regularly.

**What this cannot promise.** When the battery limit falls, sets issued before that are valid for up to 180 s more, and the planner cannot take a set back.

| | How long above the new limit, at most | How much, at most |
|---|---|---|
| Sensor reports the fall | 180 s, plus at most 10 s until the next set: **190 s** | old limit minus new limit |
| Sensor goes silent and the fall is hidden | 180 s until it counts as silent, plus 180 s validity: **about 6 min** | the same |

Small clock steps back that are not a start can add up to 5 s to both. A step back that is a start adds its own size, at most 180 s; the planner itself gives 0 / 0 in that time. The automation reads the same sensor itself and lowers at once. The battery protection is the only protection for the first seconds, and while a silent sensor hides the fall. The sensor is read every 10 s; a dip between two readings is not seen.

For at most 190 s after a large fall the limit of now also counts in the plan for later hours. That is no danger: the sets keep every limit, and the next set chooses again.

## 4. When data is missing

| Missing or too old | That house | Other house |
|---|---|---|
| Level of the battery (5 min) | `safe` | `safe` |
| Meter (60 s), power of the inverter (180 s), or inverter reports off | `safe`; car not allowed, 0 W | goes on alone, in its own share. Its reason names the silent house |
| Price of the house | `hold`, with the use of the house as grid target. Load peaks are still taken over; the battery takes no sun; never `charge`, `serve` or `sell`, except a choice by hand in that house | goes on |
| Sale price only | no `sell` and no own sun into the battery; the rest goes on | goes on |
| Price that comes back | as missing, until it was there for 2 min without a gap | goes on |
| Month peak (26 h) | the allowed month peak counts | goes on |
| Sun, car or private battery (5 min) | `hold`, `max_charge_w` 0. Load peaks are still taken over | goes on |
| Charge or discharge limit of the battery, when it comes from a sensor (180 s) | that limit counts as 0: no charging, or no giving, also not for a load peak. Never the setting | same |
| The calculation fails | no new set; the last one ends by its own time | same |

- More than one thing missing: `safe` comes before `hold`, `hold` before all others.
- "Goes on alone" = with the plan it has by itself: no buying for the silent house, and no choice that needs to know what it does.
- **Age counts from the last report, never from the last change.** A steady value is not old: 0 W for an hour stays good as long as the sensor reports it. A sensor that only reports changes is not suited; the settings page shows the age of each input.
- No age: an on/off sensor, a price or index filled in by hand, and a price list (its own times count). These are missing when they have no value.
- An impossible value (not a number, level outside 0-100 %, a price outside the believable range, wrong unit) counts as missing.
- **After every start** of the planner, also after a change of settings: both houses `safe` for at least **190 s**, and until the clock has passed the last `valid_until` it issued before, as far as it still knows that, and until all needed data is there. So every set from before the start has ended, also one with other shares. The 190 s are counted by a clock that nobody can set.
- **The clock of the computer jumps** by more than 5 s: the same as a start. Small steps back that together are more than 5 s within 190 s are also the same as a start. After a clock that was set back a long time the planner stays `safe` until the last `valid_until` has passed, or until a restart of Home Assistant; the reason says "clock was set back, waiting until <time>".
- **Known limit:** the clock is set back, Home Assistant restarts in that time, and a receiver uses an old set again although chapter 6 forbids it. Then old and new limits can add up. An old set that first arrives after the step back, later than its issue by more than the step, is the same case.
- Nothing of a set is stored. After a start there is no set until the first new one.
- **Switched off, or the integration unloaded:** the entity becomes unavailable or disappears. No set is valid any more than until its own end.

## 5. What the planner side promises

The automation **may rely on** this, without checking it again:
1. The keys, units and signs above, and that all values of one set belong together.
2. The number rises with every set, also after a restart. It is the time in seconds, or one more than the last number. Only after a restart with the clock set back it can be lower; the receiver then uses nothing until the old number is passed. That is safe, and meant.
3. No `max_charge_w` or `max_discharge_w` above the part of that house that counts at that moment (chapter 3) or the limit of its inverter, in any set.
4. No grid target above the import limit, the breaker limit or the import aim, and none below zero unless selling is on and the mode is `sell`.
5. `charge` in one house and `sell` in the other in one set only as in "Both at once" or, with a choice by hand, rule 6 of "By hand". When they follow each other without passing that test, there are at least **190 s** between them.
6. Energy into the battery in one house and out of it in the other, in whatever mode, only when that is better than nothing, only in, and only out, each by at least the margin per kWh given. With a choice by hand rule 6 of "By hand" counts instead, and load peaks are always covered.
7. `charge` behind a meter with a private battery only when that battery is measured at rest, is empty, or is off.
8. Missing data gives exactly the table in 4.
9. The present entities of the first house keep their names and values. They do not know the second house. With the targets on, a force charge or typed sale also starts a choice on this set, see "By hand".

The automation **may not rely on** this:
1. That the planner sees whether a target was applied. It does not ask and does not repeat.
2. That a target protects anything. A house can use more than its limit; then no target can prevent it.
3. That the next set comes. Silence is not an order.
4. That the battery limits are right for the state of the battery now. They are settings, or what a sensor reported. After a fall, sets made before it stay valid for up to 180 s. A lower limit of this moment is up to the automation.
5. That the real power follows the target at once, or that export is exactly zero.
6. That a wrong price inside the believable range is noticed. It can cost money; it never raises a limit.
7. That the other house follows too. When only one inverter follows, the battery fills or empties with at most the limit of that house, until a new measured level stops it. With a level up to 5 min old and a set of 3 min the planner can ask for that during at most 8 min: 0.27 kWh at 2,000 W, on the side of the house. This is what the sets ask, not a promise about the battery; its own protection stays separate.

## 6. What the automation side must do

The minimum for every installation. What an installation adds is its own matter.

1. **Take the set as a whole.** Read all keys from one state, not one by one from the entity while it may change.
2. **Use it only when** `contract` is 1, the number is higher than the last one used, and the time is between `valid_from` and `valid_until`. After its own start it uses only a set that it **saw arrive**, not the one it finds. A set that was once outside its time, before `valid_from` or after `valid_until`, is never used again, also not when the clock is set back and the set seems valid once more.
3. **Apply all three targets of a house.** The grid target alone is not enough: with a target of 0 the inverter would feed the house up to its own limit, and with a target above the use it would buy more when a load stops.
4. **Never go above** the two limits. Lower is always allowed, and so is more rest than the set asks: for one house, for both, or for a private battery.
5. **When the set ends** and no newer one is there, or a key it needs is missing: go to the safe state of the installation. The planner's own safe set (0, 0, 0) is always good. Never go on with the last set.
6. **One writer per inverter.** In the first house the old automation on the present grid setpoint must be off; the two contradict each other.
7. **Ignore the trial entity.**

**Example**, battery limits 6,000 W charge and 8,000 W discharge, equal parts. Largest limits per house: 3,000 W and 3,400 W.

```
state: 1798830000
contract: 1
number: 1798830000
valid_from: 2027-01-01T20:00:00+01:00
valid_until: 2027-01-01T20:03:00+01:00
missing: []
first_name: Main house
first_mode: serve
first_grid_target_w: 0
first_max_charge_w: 0
first_max_discharge_w: 3400
first_short_w: 0
first_reason: The battery is cheaper than the grid until 22:00.
second_name: Annex
second_mode: charge
second_grid_target_w: 2600
second_max_charge_w: 2000
second_max_discharge_w: 0
second_short_w: 0
second_reason: Buying here now and using it in the other house pays.
```
The second house uses 600 W itself and buys 2,000 W for the battery. Its import aim is 3,150 W.

## 7. Not in this contract

More than two houses on one battery; an answer from the automation to the planner; a promise about the time until a device follows.

## 8. The page "Two houses"
- With a second house the managed dashboard gets **one extra page at the end, "Two houses"**. The other pages do not change. Without a second house the whole dashboard is byte-identical, its version stamp included.
- Per house: name, mode in words, target in words, reason, a choice by hand with its end, cost of today. Below: level of the battery, the balance now, of today and of this month, with the line "above zero: <second> owes <first>; below zero: the reverse"; per house its money still in the battery and its money in corrections; the kWh of unknown cost in the battery; the hours without measurement; the measured round trip beside that of the settings; and "counted since <time of the start>"; the buttons by hand.
- The words come ready-made from `sensor.<planner>_two_houses`, state `off`, `starting`, `trial` or `on`; its attributes are sentences, never targets, and are not recorded. It exists only when the second house has an inverter on the shared battery, or in a trial.
- **Cost of today** is what the grid costs: import x buying price - export x selling price. It names the kWh without a price beside it. A second house with its own meter connection shows the cost of that connection, which counts import only. Any other house is counted for this page from its own meter and prices; that count is not stored, so after a start it begins again and says "counted since". "Not counted" means: no time yet with both a meter reading and a price.
- **Measured round trip** = (kWh out + the change of the level x discharge efficiency) / kWh in, both at the AC side of the inverters, since the start. An estimate and information only: nothing decides with it. It begins again when the power of an inverter was missing. "Not enough measured yet" until one full capacity went in and the change of the level is at most 10 % of what went in. A result above 100 % is called not believable and never shown.
- **A set that has ended** is shown as "no valid target", never as the present one; during a start the page says "starting, until <time>".
- **Trial:** the title and every card begin with "TRIAL, controls nothing", and there are no buttons.
- **Meter only:** use, price, status and cost of today of the second house; no mode, target or balance. A cost that is not counted is called "not counted", never 0.
- Only cards of Home Assistant itself. If this page cannot be made, it is left out and the other pages are saved as always.

| Mode | In words |
|---|---|
| `charge` | buys for the battery |
| `serve` | uses the battery |
| `hold` | the battery rests, or stores own sun |
| `sell` | sells from the battery |
| `safe` | waits, asks nothing of the battery |

## 9. Balance between the houses
An estimate for settling between two houses, not an invoice. It influences no decision. It is counted from measured power, and only with the targets on.

The battery is **one pool**: nobody knows whose kWh it is. But it is known **whose money** is in it, so each house has its own amount of money in the pool.

| Booked | When | How |
|---|---|---|
| **Paid in** | energy goes in | bought part x own buying price; the rest x own selling price (what it gave up), also when a private battery gave it. Bought part = the lowest of charge and import. Each part needs only its own price; a part without it is of unknown cost. A price of 0 is known |
| **Taken out** | energy goes out, for use or for sale | part f of the energy in the pool takes **part f of the money of each house** |
| **Balance** | at the same moment | the money of the OTHER house that was in it. Second house takes: it owes that to the first. First house takes: the reverse |

- There is **one** balance number, `sensor.<planner>_shared_balance` in EUR: above zero = the second house owes the first. So both houses always add up to zero, in every period.
- **Check, per house, at any moment:** paid in - taken out = what it is owed + its money still in the battery + its money in corrections.
- **Losses** are in the average: less comes out, so each kWh costs more. Whoever uses it pays them.
- **Sale:** the seller keeps what the grid pays and takes the energy out at the average.
- **Negative price:** all signs stay. Who was paid to fill passes that on to who uses it.
- **Unknown cost:** energy in the battery at a start, energy without a price, and energy found by a higher measured level. It is counted in kWh, comes out in the same part f, and is never given a price.
- **A level lower than booked** takes the same part of energy and money of both houses. That is shown as "correction" and nobody owes it. A level corrects only when it differs by more than 1 percentage point of the capacity.
- **Wear** (kWh given x wear cost) is shown per house and is not in the balance.
- **Gap:** while power is not measured nothing is booked; the hours are shown. Hours in which the planner did not run are not in this number; the page shows since when it counts.
- **Midnight and month end:** money counts on the day the energy comes out. The pool goes on; nothing is settled or reset.
- **After a start** the pool begins again with unknown cost: money still in the battery is then no longer settled. The page shows how many kWh that is.
- **Day and month** are the change in Home Assistant's own long-term statistics of these sensors. No own file. One update around midnight may fall on the next day.

Sensors, only with the targets on, `total` with the time of the start as reset: per house (`sensor.<planner>_shared_first_...` and `..._second_...`) `paid_in`, `taken_out`, `wear` (EUR), `in_unknown`, `out_unknown` (kWh), `gap` (h); and the one balance.

## 10. First battery: cost account at an unload
At every unload of the planner (a reload, switching it off, removing it), the cost account of the energy in the first battery is written once, after the last update and before a new start reads it. Nothing old writes to it afterwards. The file format and a restart of Home Assistant stay as in 7.0.0.
**Limit:** the unload waits at most 10 s for the disk. A disk write that truly hangs cannot be stopped; if the disk comes back later, that one write can still land.

## 11. A removed second house
Old history of a removed second house stays until you delete it: Developer tools, Statistics, search the entity IDs of that house (listed in the documentation), and delete only those rows. The planner deletes nothing.
