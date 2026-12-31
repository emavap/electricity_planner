# Release 6.11.0

A new first page: pictures instead of sentences. The planner decides exactly as in 6.10.3.

## Check this before you update

**The first page is drawn with [button-card](https://github.com/custom-cards/button-card), the
charts with [apexcharts-card](https://github.com/RomRider/apexcharts-card).** Both come from
HACS. Without them the dashboard also works, with the standard cards of Home Assistant. When
you install one of them later, reload the integration.

The managed dashboard is written again after the update. Changes made by hand in it are lost,
as always: copy it to another dashboard first if you want to keep them.

## The page *Now*

- **What the battery does**, in at most four words on one coloured tile, with its level and
  the next step. A warning makes the tile red. One tap opens the new page *Why*, with the
  reasons and their numbers.
- **Where the power goes**: sun, grid, house, car and up to two batteries. The power of each
  battery comes from the power sensor on the same device as its level. When that is not
  clear, the page shows an estimate for all batteries together, with ≈, but not while the
  car charges. A reading that is missing is shown as "?", not as zero.
- **The price per hour**, green to red compared with the average of the hours shown, with the
  planned charging in blue. The number at the present hour is the average of that hour.
- **The car**, only when it is connected or charges.
- **Three buttons**: *Charge now*, *Never charge* and *Stop*. Each one asks first.

## The other pages

- *Prices*: the same charts and numbers, in cents and with shorter names. A line now stops
  where the known prices stop.
- *Settings*: the same settings in clearer groups, with less text. *Car ready by* moved here
  from the page *Now*. *Back to automatic*, *Never charge from the grid* and *Stop* also ask
  first, and work with more than one planner in the same Home Assistant.
- *Prices* now stands before *Settings*. The old addresses still work.

## Safer

- The planner only writes to a dashboard that it made. Another one at the same address stays
  as it is; the log says so.
- A page that is empty or broken is never saved. When button-card is missing, or its file is
  gone, the standard cards are used.

## For your own cards

`sensor.electricity_planner_plan` has two new attributes: `short`, what the battery does, and
`next_short`, the next step.

All settings, entities and stored files stay the same. Going back to 6.10.3 is possible at any
time: it writes its own dashboard again.
