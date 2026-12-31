# Release 6.11.1

The graphs say what they show. The planner decides exactly as in 6.11.0.

- **Price per hour, page *Now*.** The price stands above the bars, in whole cents. With many
  bars it stands above about every second one, and always above the cheapest and the
  dearest. The present hour is large, with its unit. The scale starts just below the
  cheapest hour, so that differences are visible; the axis shows its values and is marked as
  broken. With prices below zero the scale contains zero.
- **Units.** Every graph on *Prices* has ct/kWh or on/off in its title and its legend. The
  simple chart for installations without the HACS cards has them too.
- **Arrows.** An arrow head shows where the power goes, also when nothing moves.
- **Which battery.** With more than one battery each has its name: the one you gave the
  device in Home Assistant, else its brand. All batteries have the same picture. The ring says whose level it is, and the title
  names the battery that charges when it is another one. Up to three batteries are drawn.
- "No charging today" is now "No grid charging today": the sun may still charge.

All settings, entities and stored files stay the same.
