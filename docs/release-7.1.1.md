# Electricity Planner 7.1.1

**Both houses in the picture of the first page.** With a second house the first page shows grid, first house, battery, second house and grid in one picture, with use, price and direction. Until the second house is really connected to the battery, that line is dashed: "Not connected".

- Every page says at each card which house it is about. The first house can get a name on the page of the second connection: optional, only for the dashboard, in no entity, and used at once.
- A second house that is only a meter has no page of its own any more: its values are on Now, Prices and Technical.

## Also with one house: clearer words

- **Now:** grid, sun, car, house and batteries come straight from their sensors. A zero is a small grey "0 W", a missing value "--", and every flow has its arrow. The price of now stands apart from the bars, which are averages per hour.
- **Buttons:** "Charge now" is "Charge battery now", and "Never charge" is "No grid charging".
- **Prices:** the numbers of now come first, with the sell price. The history has only prices; what was allowed, on or off, is on Technical.
- **Technical:** reasons in cents and local times, units at every value, Yes or No as an answer.
- **Why:** whole percents, "before midnight" and the day at which the car must be ready.

## Update and way back

No decision, entity or stored setting changes. The dashboard writes itself again after the update; your other dashboards are not touched. Back to 7.1.0: install that version and restart. It does not use the name of the first house, and drops it when you save the page of the meter there.
