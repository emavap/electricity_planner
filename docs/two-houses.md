# Two houses on one shared battery

`<planner>` is the name of your planner, `<key>` the key of the second connection.

The planner decides and publishes targets. It writes to no device. Your own automation applies them, and the protection of the battery stays separate. What an automation may rely on is in the [contract of the targets](two-houses-contract.md).

## Settings

On the first settings page, switch on **Go to the two houses on one battery**. There: first the position (off, trial, on), then a page for the battery and for each house. Each page saves at once. In the **trial** nothing can be applied: the result is one text.

- Each house has its own contract, import limit, breaker limit, allowed month peak, selling and name.
- **Lowest and highest believable price** (normally -0.60 and 1.50 EUR per kWh), per house: a price outside counts as missing. A wrong price inside is not noticed. It can cost money; it never raises a limit.
- **Lending** (normally off): a house that rests gives its part of the battery limits to the other. It gets it back after about three minutes. Lending relies on an automation that lets an old set end.
- **Battery limit from a sensor** (optional): a lower value counts at once in the next set, a higher one after 190 s. When the sensor is silent for 180 s the limit counts as 0, never as the setting. A source that only sends changes needs an "alive signal": another entity of the same source that reports regularly.

After a large fall of a battery limit both houses can stand still for a little over three minutes, and for at most 190 s the plan for later hours also counts with the low limit. That is no danger; the next set chooses again.

With the shared targets on, "Let the battery rest" has no effect: the targets decide what the battery gives.

## After a start

After every start, every change of these settings and every jump of the clock both houses wait 190 s. After a clock that was set back the planner waits until the last set it gave has ended, or until Home Assistant restarts; the reason then says "clock was set back, waiting until ...".

**Known limit:** when the clock is set back, Home Assistant restarts in that time, and your automation uses an old set again, old and new limits can add up. An automation must never use a set again that was once outside its time.

## By hand

With **Shared battery targets** on, each house has buttons to charge the shared battery or to sell from it (selling only when it is on for that house), a level for each, one time limit (0.5 to 12 hours) and one **Stop**.

- The present force charge and a typed grid setpoint below zero of the first house also start a choice. The present force looks at the battery of the first house, not at the shared one.
- A choice ends at its level on the shared battery, at its end time, with Stop, when selling is switched off, with every change of these settings and at every start. It does not begin again by itself: press again.
- Opposite choices in the two houses: the later one wins; at the same moment charging wins.
- A choice does not look at money. Missing readings, limits and load peaks go first.
- After switching the targets off, wait 3 minutes before another automation takes over.

## On the dashboard

With a second house and the card button-card, the first page shows both houses in one picture: on one line, or stacked on a phone. An arrow shows where the power goes. A missing or old value is "--", never 0. When the count of the meter did not begin at midnight, its use and cost say "Since" with the time; from the next midnight "Today". The line from the battery to the second house is dashed, with "Not connected", until the targets are on and the second house has an inverter. While a house with only a meter gives to the grid, its own use is not known and shows "--".

On every page the name of its house stands at each card. Names come only from the settings: those of the shared targets, else the name of the meter and, on the page of that meter, **Name of the first house (optional)**. Empty is "First house". A changed name writes the dashboard again at once: no restart, and the planner is not loaded again. It is in no entity: the sensor of the page "Two houses" knows only the names of the shared targets.

A second house that is only a meter has no page of its own any more: its values are on Now, Prices and Technical. If the picture cannot be made, the pages of before are saved.

## The page "Two houses"

With shared targets the dashboard has one extra page at the end. Its sentences are the attributes of `sensor.<planner>_two_houses`.

The balance between the houses is an estimate, not an invoice. After a start the money in the battery is no longer settled. It never influences a decision.

**Cost today** is what the grid costs a house, from its meter and its own prices. A second house with its own meter connection shows the cost of that connection, which counts import only. Any other house is counted for this page, with what it earns by selling taken off; that count is not stored, so after a start it begins again and says since when. Energy without a price is named beside it.

**Round trip** shows what really came out of the shared battery per kWh that went in, at the AC side, beside the losses in the settings. It is an estimate and only information: nothing decides with it. It counts since the start, and begins again when the power of an inverter was missing. It needs at least one full capacity charged, and a change of the level of at most 10 % of that. It is as good as the sensors and the capacity that was filled in.

A second house that is only a meter keeps its day in a file. Only a file that is right in everything goes on as if nothing happened. Its **status** says for the rest of the day what is wrong when:

- the last part of the day was not saved, because the disk refused it or the program was cut off;
- nothing was measured for more than 15 minutes, or the day began later than 15 minutes after midnight (an energy meter catches up what was missed, so then this is not named);
- the file is damaged, impossible or of another planner: then the day counts from that moment;
- the file could not be read: then it is kept beside the new one, with `.unread` at the end of its name.

An ordinary reload or restart is not named, and neither is the very first start.

## The cost account of the first battery

The planner writes the cost account of the energy in the first battery at every unload: a reload, switching it off, removing it. So a reload no longer loses what that energy cost. With selling from the battery on, the plan for selling can therefore differ after a reload. An unload waits at most 10 s for the disk; a write that hangs longer cannot be stopped and may still land later.

## A removed second house

Old history of a removed second house stays until you delete it: Developer tools, Statistics, search the entity IDs of that house (listed in the documentation), and delete only those rows. The planner deletes nothing.

The entity IDs of a second house:

| Made for | Entity IDs |
|---|---|
| Its meter | `sensor.<planner>_<key>_price`, `_import_w`, `_status`, `_use_today`, `_cost_today` |
| The shared battery plan | `sensor.<planner>_<key>_plan_bought_kwh`, `_plan_sold_kwh`, `_plan_into_battery_kwh`, `_plan_from_battery_kwh`, `_plan_house_unknown_kwh`, `_plan_house_eur`, `_plan_measured_eur` |
| The balance | `sensor.<planner>_shared_second_paid_in`, `_taken_out`, `_wear`, `_in_unknown`, `_out_unknown`, `_gap` |

`sensor.<planner>_shared_balance` is of both houses together.
