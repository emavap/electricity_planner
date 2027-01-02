# Electricity Planner 7.2.0

The smart plan can let the battery rest: the grid feeds the house while power is cheap, and the battery waits for dearer hours. Before, it could only charge or use the battery.

- **Switch:** "Let the battery rest" on the page Settings, under House battery (`switch.electricity_planner_battery_rest`). Off by default, and it keeps its position over a restart. Off, every decision is as in 7.1.2. It needs "Smart charging". It is the only new entity.
- **When:** if resting saves at least 1 cent per kWh that stays in the battery, after losses. It goes on until it costs more than half a cent. It lasts at least the shortest charging time (30 minutes). New prices or one of the reasons below can end it sooner; then no new rest for 30 minutes.
- **Never asks more from the grid than the limit:** the battery still takes what is above it. A car that charges keeps all its room. What the battery cannot give still comes from the grid, as always. A rest may use the grid up to that limit, as a charge does; who wants a lower month peak lowers "Month peak that is always allowed".
- **No rest:** at the level kept for peaks, while the battery helps the car, while selling, after a choice by hand for the battery, and when the prices, the grid meter, the house use or the battery level are missing or no number. After a rest that ended for that, the next one waits 30 minutes, so a sensor that comes and goes does not move the grid power each time. The grid meter and the house use also count as missing when they were not reported for 5 minutes. The battery level has no highest age, because many batteries only report a change.
- **New prices:** when prices change or are added during a quarter, the plan is made again at once. Without rest that happens at the next quarter, as before.
- **Grid failure:** the planner has no reading for it. A Victron without grid feeds the house by itself and does not use the grid power the planner asks for.
- **Two houses:** with the shared targets on, the battery does not rest; they decide themselves.

Back to 7.1.2: install that version and restart. The position of the switch is then ignored.
