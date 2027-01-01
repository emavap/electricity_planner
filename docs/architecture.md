# Architecture

The integration follows the standard Home Assistant **coordinator + entity platforms** pattern, with a dedicated decision engine producing structured output for each tick.

## Top-level flow

```
HA sensors (prices, PV, SOC, load, forecast)
        │
        ▼
   Coordinator (coordinator.py)
        │  gathers inputs, caches forecasts, validates state
        ▼
  Decision Engine (decision_engine.py)
        │  runs strategy chain, applies overrides, computes
        │  charger limit / grid setpoint / feed-in mode
        ▼
   Entity Platforms (sensor / binary_sensor / number / switch)
        │
        ▼
       HA states / dashboards / automations
```

## File map (selected)

| Area              | File                                 | Responsibility                            |
| ----------------- | ------------------------------------ | ----------------------------------------- |
| Coordinator       | `coordinator.py`                     | Runs one update: read, decide, remember, publish |
| Reading           | `readings.py`, `entity_status.py`, `solar_forecast.py`, `transport_cost.py`, `nordpool_service.py` | Sensors, forecast, prices |
| Prices            | `contracts.py`, `site.py`, `connections.py`, `connection_car.py`, `inputs.py`, `input_ages.py`, `month_index.py`, `shared_plan.py`, `joint_plan.py`, `site_plan.py`, `private_batteries.py`, `bank_account.py`, `bank_limits.py`, `load_forecast.py`, `price_timeline.py`, `price_analysis.py`, `threshold_calculator.py`, `charging_window.py`, `forecast_summary.py` | Contracts, lists of slots, limits |
| Batteries         | `batteries.py`, `battery_analysis.py`, `battery_level_check.py` | Which battery is the main one, levels |
| Between updates   | `battery_session.py`, `car_session.py`, `month_peak.py`, `grid_feedback.py`, `car_peak_limit.py`, `ledger_keeper.py` | What a running charge and the limits remember; stored for a restart |
| Decision engine   | `decision_engine.py`                 | Orchestrates the rules, emits decisions   |
| Smart plans       | `smart_charging.py`, `car_ready.py`, `*_optimizer.py` | Cheapest hours for battery and car |
| Ordinary rules    | `battery_charging.py`, `strategies.py`, `car_charging.py`, `arbitrage_mode.py`, `negative_buy.py` | Individual decision policies |
| Limits            | `charger_limit.py`, `inverter_derating.py`, `grid_setpoint.py`, `phase_distributor.py` | Power allocation math |
| By hand           | `manual_overrides.py`, `force_charge.py`, `runtime_modes.py`, `override_recalculator.py` | Choices, forces and switches |
| Platforms         | `entity_base.py`, `sensor.py`, `binary_sensor.py`, `number.py`, `switch.py`, `button.py`, `time.py` | HA entity definitions |
| Words and pages   | `explanation.py`, `dashboard.py`     | What the planner does, in plain words     |
| Diagnostics       | `diagnostics.py`                     | Full-state dump for support               |
| Config flow       | `config_flow.py`, `migrations.py`    | UI setup + version migration              |

A value that is kept between two updates belongs to the file that uses it, never to
the coordinator. `docs/reference-replay.md` tells how to prove that moving code
changed no decision.

## Data lifecycle

1. **Tick** — Coordinator polls HA states at the configured interval.
2. **Gather** — Validated inputs flow into a typed snapshot.
3. **Decide** — Decision engine runs the strategy chain over the snapshot.
4. **Emit** — Entity platforms read the resulting decision blob and update states.
5. **Trace** — Diagnostics retain the latest decision rationale for support.
