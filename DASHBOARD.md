# Electricity Planner Dashboards

This repository ships these dashboard assets:

1. `custom_components/electricity_planner/dashboard_template.yaml`
   The canonical shared managed dashboard template used by the integration.
2. `custom_components/electricity_planner/dashboard_template_visual.yaml` and
   `dashboard_template_standard.yaml`
   The first page as pictures, and the same page with standard cards only.
3. `custom_components/electricity_planner/dashboard_template_3phase_appendix.yaml`
   The managed three-phase appendix that is appended automatically for three-phase entries.
4. `electricity_planner_dashboard.yaml`
   A bundled static single-phase example for manual dashboards.
5. `electricity_planner_3phase_dashboard.yaml`
   A bundled static three-phase example with the shared single-phase sections plus per-phase status.

## Card Requirements

The managed dashboard is at its best with two cards from HACS:

- [Button Card](https://github.com/custom-cards/button-card) draws the first page.
- [ApexCharts Card](https://github.com/RomRider/apexcharts-card) draws the page Prices.

It works without them: the first page then uses standard cards, and the page Prices shows
one simple chart. After installing a card, reload the integration to use it.

The static examples also need [Gauge Card Pro](https://github.com/benjamin-dcs/gauge-card-pro)
and both cards above.

## Pages of the managed dashboard

| Page | Path | Content |
|---|---|---|
| Now | `electricity-planner` | In pictures: what the battery does and the next step, where the power goes, the price per hour with the planned charging, the car when it is connected, three buttons |
| Prices | `prices` | Buy and sell prices, the last 24 hours, and how the price is calculated |
| Settings | `controls` | Settings that act, choices by hand, and apart from them the settings for when there is no plan |
| Technical | `technical` | Reasons, permissions, values sent, fine tuning, selling |
| Why | `why` | Opens with a tap on the decision: the reasons in words and numbers |

All words about the plan are attributes of `sensor.electricity_planner_plan`
(`explanation.py`): `short` and `next_short` for the first page, the sentences for the page Why.
The pages only draw them. Each button of the first page asks for a confirmation.

The power per battery comes from the power sensor on the same device as its level, when there is
exactly one. The moving dots need a known direction. Without any such sensor the page shows an
estimate for all batteries together, with ≈. While the car charges there is no estimate, because no
setting says whether the house sensor contains the car (it should not). A reading that is missing is shown as "?", not as zero.

The templates hold markers, `type: electricity_planner:...`, that `dashboard.py` replaces by the
cards for the configured batteries, the car and the installed cards.
Replace them yourself when you copy the template by hand.

The names of the batteries are those you gave the devices in Home Assistant, else their brand, in at
most 10 characters.

The planner only writes to a dashboard with its own mark (`electricity_planner_managed`), or one it
made itself since the start. That one is written again at every start of the integration: changes
made by hand in it are lost. Copy it to a new dashboard first if you want to change it.

## Recommended Usage

- Use the managed dashboard if you want the layout that stays in sync with the current integration release in either topology.
- Use `electricity_planner_dashboard.yaml` if you want a static single-phase dashboard you can edit manually.
- Use `electricity_planner_3phase_dashboard.yaml` if you need the per-phase operational view for three-phase systems.

## Current Dashboard Controls

The current arbitrage-related dashboard surface is:

- `switch.electricity_planner_arbitrage_mode` as `Arbitrage Mode`
- `switch.electricity_planner_negative_arbitrage_buy_mode` as `Negative Arbitrage Buy Mode`
- `number.electricity_planner_arbitrage_mode_reserve_soc` as `Arbitrage Reserve SOC`
- `number.electricity_planner_arbitrage_mode_deadline_hour` as `Arbitrage Deadline Hour`
- `number.electricity_planner_negative_buy_threshold` as `Negative Arbitrage Buy Threshold`
- `Arbitrage Threshold` line on the price chart when arbitrage mode is active

The dashboards also keep the normal battery controls visible:

- `number.electricity_planner_max_soc_threshold`
- `number.electricity_planner_max_soc_threshold_sunny`
- `number.electricity_planner_max_soc_threshold_solar`
- `number.electricity_planner_sunny_forecast_threshold_kwh`
- `switch.electricity_planner_disable_battery_charging`

The `arbitrage_mode_max_export_power` cap remains an options-flow setting (Safety Limits step) and is not exposed as a dashboard entity.

## Main Entities Used By Current YAML

These are the primary entity IDs referenced by the shipped dashboard YAML:

- `sensor.electricity_planner_current_electricity_price`
- `sensor.electricity_planner_diagnostics_monitoring_current_feed_in_price`
- `binary_sensor.electricity_planner_battery_charge_from_grid`
- `binary_sensor.electricity_planner_car_charge_from_grid`
- `binary_sensor.electricity_planner_data_nord_pool_available`
- `sensor.electricity_planner_battery_soc_average`
- `sensor.electricity_planner_grid_setpoint`
- `sensor.electricity_planner_grid_setpoint_phase_1`
- `sensor.electricity_planner_grid_setpoint_phase_2`
- `sensor.electricity_planner_grid_setpoint_phase_3`
- `sensor.electricity_planner_decision_diagnostics`
- `sensor.electricity_planner_diagnostics_monitoring_nord_pool_prices`
- `number.electricity_planner_arbitrage_mode_reserve_soc`
- `number.electricity_planner_arbitrage_mode_deadline_hour`
- `number.electricity_planner_negative_buy_threshold`
- `number.electricity_planner_max_soc_threshold`
- `number.electricity_planner_max_soc_threshold_sunny`
- `number.electricity_planner_max_soc_threshold_solar`
- `number.electricity_planner_sunny_forecast_threshold_kwh`
- `switch.electricity_planner_arbitrage_mode`
- `switch.electricity_planner_negative_arbitrage_buy_mode`
- `switch.electricity_planner_car_permissive_mode`
- `switch.electricity_planner_disable_battery_charging`

Managed dashboards also include richer diagnostic cards for:

- `binary_sensor.electricity_planner_solar_feed_in_grid`
- `binary_sensor.electricity_planner_solar_derating_alarm`
- `sensor.electricity_planner_inverter_derating_target`
- `sensor.electricity_planner_diagnostics_monitoring_entity_status`

## Single-Phase Vs Three-Phase

Both managed topologies now share the same pricing, threshold, forecast, and manual-override surface.

Three-phase managed and bundled dashboards additionally include:

- detailed L1/L2/L3 status with native markdown tables
- per-phase actual grid power, setpoint, and component summaries
- a power-distribution table for current grid setpoints across phases

## Manual Dashboard Setup

If you want to create your own dashboard manually:

1. Install the required frontend cards.
2. Start from `custom_components/electricity_planner/dashboard_template.yaml` for the shared layout.
3. If you need a manual three-phase dashboard, append or reference the phase-specific blocks from `electricity_planner_3phase_dashboard.yaml`.
4. Replace any entity IDs if your installation uses custom entity names.
5. For multiple planner instances, ensure manual override buttons send the correct `entry_id`.

## Notes

- The integration-generated managed dashboard is the reference layout for both single-phase and three-phase installs.
- The bundled YAML files are examples shipped with the release and may be customized independently after import.
