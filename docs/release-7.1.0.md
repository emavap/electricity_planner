# Electricity Planner 7.1.0

**Two houses can share one battery.** The planner publishes targets for both houses. It decides only: your own automation applies the targets and checks them, and the protection of the battery stays separate.

This part is experimental and off until you switch it on. It was tested in calculation and simulation, not with two real houses. Begin with the position **Trial**: it calculates everything and controls nothing.

## New, with a second house

- **Both houses are planned together.** Energy can be bought in one house and used or sold later in the other, in both directions.
- **Buying in one house while selling from the battery in the other** happens only when that pays better than each alone, after losses and wear, and when both prices were there for 2 minutes without a gap.
- **Each house has its own settings**: contract, import limit, breaker, month peak (also per phase), selling, name, and the range in which a price is believable. The second house may have any mix of sun, car, private battery and three phases. Its price can come from a sensor. It can also be only a meter.
- **By hand**: charge the shared battery or sell from it until a level or an end time, from either house. No limit is passed, and the choice ends by itself. Selling works only where selling is switched on.
- **Lending** (off at first): a house that rests gives its part of the battery limits to the other.
- **Battery limits from a sensor** (optional): a lower limit counts at once in the next set, a higher one after 190 s. A silent sensor counts as 0.
- **A page "Two houses"** in the managed dashboard: what each house does and why, the cost of today, the measured round trip of the battery beside the setting, and the buttons by hand.
- **Balance between the houses**: who owes whom, now, today and this month. Energy of unknown cost and wear are shown apart. It is an estimate since the last start, not an invoice. Day and month need the Recorder of Home Assistant.

After every start and every change of these settings both houses wait 190 s before the first real targets. All details: [Two houses](two-houses.md) and the [contract of the targets](two-houses-contract.md).

## With one house

- The decisions, entities and dashboard stay as in 7.0.0. The first settings page has one more switch.
- **One repair:** the cost account of the energy in the battery is now written at every unload. Until now a reload could lose it. Only with selling from the battery on can this change a decision: after a reload the planner then knows what the stored energy really cost.

## Not in it

- No protection. A house can use more than its limit, and then no target prevents it.
- A battery limit that falls counts at once in the next set, but older sets stay valid for up to 3 minutes.
- No more than two houses on one battery.

## Update and way back

- **Home Assistant 2024.12.0 or newer is needed.** On older versions the settings pages do not open, because they use something that Home Assistant has only since then. This was already so in 7.0.0, which promised 2024.4.
- No configuration migration is required. The format of the settings stays 24.
- Back to 7.0.0: install that version and restart. The settings of the second house stay stored; 7.0.0 does not use them.
- Old history of a removed second house stays until you delete it: Developer tools, Statistics, search the entity IDs of that house (they are in [Two houses](two-houses.md)), and delete only those rows.
- Make a backup before the update, as always.
