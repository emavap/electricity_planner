# Electricity Planner

**Version 7.2.0** | **Config Schema Version 24** | **Home Assistant 2024.12+**

Electricity Planner is a Home Assistant custom integration that transforms Nord Pool market data and your home telemetry into actionable automation signals. It never controls hardware directly—instead, it delivers boolean charging decisions, recommended power limits, and comprehensive diagnostics that you wire into your battery inverter, EV charger, and home automation workflows.

> Release note for v7.2.0: The battery can rest: while power is cheap the grid feeds the house and the battery waits for dearer hours. New switch "Let the battery rest", off by default; off, every decision is as in 7.1.2. Details: [7.2.0 release notes](docs/release-7.2.0.md).
>
> Release note for v7.1.2: Small repairs of the dashboard: since when the meter of a second house counts, its power straight from the meter, "Battery rests", "Waiting for prices" after a start, and the price history in steps. No decision, entity or setting changes. Details: [7.1.2 release notes](docs/release-7.1.2.md). No config migration is required.
>
> Release note for v7.1.1: With a second house the first page shows both houses in one picture, and every page says at each card which house it is about. Clearer words, units and prices on all pages, also with one house. No decision, entity or stored setting changes. Details: [7.1.1 release notes](docs/release-7.1.1.md). No config migration is required.
>
> Release note for v7.1.0: Two houses can share one battery: the planner publishes targets for both, with a page, choices by hand and a balance between the houses. Experimental, off until you switch it on, and tested in simulation only. With one house the decisions stay as in 7.0.0; the cost account of the battery now survives a reload. Details: [7.1.0 release notes](docs/release-7.1.0.md). No config migration is required.
>
> Release note for v7.0.0: With one grid connection the planner decides as in 6.11.3. It names readings that are too old, the breaker guard for the car is now a setting, and two planners can run side by side. Includes the restart repair of 6.11.3. Details: [7.0.0 release notes](docs/release-7.0.0.md). No config migration is required.
>
> Release note for v6.11.3: After a restart, Car Ready waits up to five minutes for the prices before it starts charging without them, and it judges such a start again as soon as the prices are there. Details: [6.11.3 release notes](docs/release-6.11.3.md). No config migration is required.
>
> Release note for v6.11.2: Car Ready rejects readings over 30 minutes old at plug-in and keeps a usable arrival reading while the car stays plugged in. Entity Status names missing car readings, and the car plan explains what it does not know. Details: [6.11.2 release notes](docs/release-6.11.2.md). No config migration is required.
>
> Release note for v6.11.0: The first page of the dashboard is now a picture: one tile with what the battery does and the next step, the power flow, the price per hour with the planned charging, and three buttons. The reasons are one tap away. *Prices* and *Settings* say the same with fewer words. No decision changes. Details: `docs/release-6.11.0.md`. No config migration is required.
>
> Release note for v6.10.3: Repairs. No decision before the stored choices are read, no minimum for the car when the connection has no room, no old month peak in a new month, and clearer reasons on the page *Now*. **Power sensors must have the unit W, kW or MW**; one without a unit is no longer used. Details: `docs/release-6.10.3.md`. No config migration is required.
>
> Release note for v6.10.2: The page *Now* only says that the battery is full when it is. Behind that, a large clean-up of the code that changes no decision. Details: `docs/release-6.10.2.md`. No config migration is required.
>
> Release note for v6.10.1: The planner can compare the main battery's level with a second sensor, and stops buying and warns when it is clearly wrong. A car that must be ready in time also charges without any price. Lost sensor readings are bridged better, and a wait of some hours no longer ends *Never charge from the grid*. The rules for the bottom part of the day and for confidence are gone. Details: `docs/release-6.10.1.md`. No config migration is required.
>
> Release note for v6.10.0: New dashboard pages that say in plain words what the planner does, why, and what comes next. Force charge of the battery to a percentage you choose, or of the car to its own limit. Repairs: a restart no longer ends a running car charge, the reserve for load peaks always counts, a fresh month peak raises the import limit only after 12 hours. Details: `docs/release-6.10.0.md`.
>
> Release note for v6.9.1: One repair. Without the main battery's level the planner no longer charges the house battery from the grid. Details: `docs/release-6.9.1.md`. No config migration is required.
>
> Release note for v6.9.0: New switch *Car Ready By*: charges the car at the cheapest hours before a chosen time, for one charging session, within the import limit and if wanted with help of the house battery. Short dropouts of the price sensor no longer stop charging, and corrected price lists are used at once. Details: `docs/release-6.9.0.md`. No config migration is required.
>
> Release note for v6.7.15: small solar allocations no longer interrupt otherwise allowed battery grid/buffer charging. Solar-only takeover requires 60 seconds at the configured significant-solar threshold; grid charging resumes after 30 seconds below 80% of that threshold. Near-full leftovers follow the same meaningful-solar rule. Immediate safety, SOC and price guards and emergency charging remain intact. No config migration is required.
>
> Release note for v6.7.13: fixes inverted price relaxation when thresholds are negative: low-SOC battery charging and EV permissive mode now raise the accepted price ceiling instead of tightening it. Positive thresholds retain their existing behavior and zero stays zero. Overnight solar forecasts now reject caches that do not describe today, preventing stale sunny-day SOC limits after extended sensor outages. Emergency SOC behavior and existing safety limits are unchanged. No config migration is required.
>
> Release note for v6.7.12: fixes expiry of held battery SOC after a sensor dropout (publication no longer makes stale readings fresh), respects explicit percentage units at 0–1% SOC, includes buy VAT on fallback prices when interval data is missing, and refreshes the forecast cache when tariffs or pricing adjustments change. Diagnostics now expose the effective battery threshold and held-SOC status. Existing safety holds and forecast deferral bounds are unchanged. No config migration is required.
>
> Release note for v6.7.11: the battery threshold snapshot now refreshes when the threshold source switches from the configured fallback to the rolling average; previously a post-restart fallback could stay pinned for a whole interval and allow grid charging near a price peak. A conservative forecast deferral heuristic (not a reserve guarantee) may also postpone non-emergency battery charging when fresh, validated Nord Pool data shows a contiguous ≥1h run of slots ≥15% (and 0.01€/kWh) cheaper and under the battery threshold starting within 6h, and every battery on its own holds enough energy above the emergency SOC to carry twice the live house load until then. Any missing, stale, malformed or non-finite input means no deferral; a 20% drop is needed to interrupt a running charge. The dashboard price timeline now includes buy VAT so it matches the current price. Car decisions are unchanged. No config migration is required.
>
> Release note for v6.7.10: a battery whose SOC sensor briefly goes unavailable now keeps contributing its last valid reading for up to three minutes instead of being dropped from the fleet. Previously a transient dropout silently re-weighted the capacity-weighted average onto the remaining batteries, which could cross `max_soc_threshold` and flip charging decisions even though no charge had moved. Decision diagnostics report `soc_hold_active` and `soc_held_entity_ids` while a reading is held. No config migration is required.
>
> Release note for v6.7.7: adds an opt-in live P1 feedback guard for installations whose meter reports grid import as a negative value. When the rolling three-minute import average exceeds the Planner grid target, the EV limit is reduced and then released gradually after recovery. Restored limits are never applied until a new post-restart average exists. The option is off by default; no config migration is required.
>
> Release note for v6.7.9: adds fail-closed, cost-aware battery export arbitrage. Grid-charged energy is exported only when the adjusted purchase cost, round-trip losses, degradation cost, and configured profit margin are covered; ambiguous energy is never exported. No config migration is required.
>
> Release note for v6.7.6: derating now uses a rolling three-minute average of grid export instead of allowing a single current P1-meter reading to override the smoothing. This prevents brief readings just above the export deadband from curtailing solar or raising a low-SOC derating alarm. No config migration required.
>
> Release note for v6.7.5: fixes the inverter derating calculator's grid power sign convention. The `sensor.grid` template (based on P1 meter) uses negative=import, positive=export, but the derating calculator expected the opposite. When feed-in was blocked and the site was importing from the grid, the calculator interpreted the import as export and wrongly curtailed solar production to zero. The fix inverts the grid power sign at the calculator entry point to match the actual sensor convention.
>
> Release note for v6.7.4: fixes the battery ON-hold logic to use the current effective price threshold (base × SOC multiplier) instead of a stale locked threshold captured at hold-entry. Previously, when a `battery_stable_threshold` relaxation deactivated mid-hold, the hold could keep charging ON at prices well above the real ceiling — wasting money. The hold now evaluates the live effective threshold every cycle, correctly releasing when the floor drops. SOC drift during the 5-minute hold window is negligible in practice, so the former locked-threshold guard is removed in favour of correctness under changing floors.
>
> Release note for v6.7.1: blocks grid import during battery-arbitrage EV charging, preventing combined battery-discharge + grid draw from tripping the breaker. When the EV is charging via scheduled arbitrage discharge, the grid is no longer pulled for the car — battery and solar cover the car's needs. This is a safety fix with no config migration required.
>
> Release note for v6.7.0: lets the EV consume scheduled battery-arbitrage discharge during *pending* arbitrage slots, not only during active export. When slots are planned but not yet active, the EV can already draw from battery headroom reserved for the upcoming export window. Gated on `car_use_battery_arbitrage` (default on). No config migration required.

---

## Table of Contents

1. [Quick Start](#1-quick-start)
2. [Decision Pipeline](#2-decision-pipeline)
3. [Pricing Models](#3-pricing-models)
4. [Solar & Battery Behaviour](#4-solar--battery-behaviour)
5. [Three-Phase Support](#5-three-phase-support)
6. [Car Charging Logic](#6-car-charging-logic)
7. [Manual Overrides & Services](#7-manual-overrides--services)
8. [Entities Reference](#8-entities-reference)
9. [Configuration Options](#9-configuration-options)
10. [Automation Examples](#10-automation-examples)
11. [Dashboard Setup](#11-dashboard-setup)
12. [Troubleshooting](#12-troubleshooting)
13. [Testing & Development](#13-testing--development)
14. [FAQ](#14-faq)
15. [Contributing](#15-contributing)

---

## 1. Quick Start

### Requirements

- **Home Assistant 2024.12+**
- **Nord Pool integration** providing:
  - `current_price`
  - `highest_price_today`
  - `lowest_price_today`
  - `next_hour_price`
- **At least one battery SOC sensor** (percentage, optional capacity in kWh)
- **Solar production** (W) and **house consumption** (W) sensors
- **Optional but recommended:**
  - EV charging power sensor (W)
  - Monthly grid peak entity (W)
  - P1 tariff sensor for live day/night switching
  - Grid power sensor (W, for real-time import/export tracking)

### Installation

| Method | Steps |
|--------|-------|
| **HACS** | 1. HACS → Integrations → `+` → Custom repository `https://github.com/emavap/electricity_planner` (Integration)<br>2. Install the integration<br>3. Restart Home Assistant |
| **Manual** | 1. Download the latest release archive<br>2. Copy `custom_components/electricity_planner/` into `<config>/custom_components/`<br>3. Restart Home Assistant |

### First-Time Configuration

1. **Settings → Devices & Services → `+ Add Integration`** → search for **Electricity Planner**
2. Complete the multi-step wizard:
   - **Topology** – Single-phase or three-phase (L1/L2/L3) operation
   - **Entities** – Nord Pool, battery SOC sensors, solar/consumption, EV, tariff, grid, and forecast sensors
   - **Battery Capacities** – Per-battery nominal kWh values
   - **Battery Phase Assignment** – Three-phase only; select which phases each battery can control
   - **Settings & Thresholds** – SOC targets, price logic, forecast behavior, EV charging rules, and inverter export tuning
   - **Safety Limits** – Max battery/car/grid power, predictive charging floor, and base grid setpoint
3. Each field includes inline help text in Home Assistant explaining what it does and when it matters
4. Save and wait for the coordinator to populate sensors (~10–30 seconds)

### Updating Configuration

- **Settings → Devices & Services → Electricity Planner → Configure** reopens the options flow
- Reconfiguration follows the same step-by-step flow as first-time setup
- Forms merge your saved `options` with original data, so defaults always reflect current values
- Submit only the steps you need to modify; unchanged values persist automatically, including dynamic battery and three-phase fields

---

## 2. Decision Pipeline

The integration processes data through a multi-stage pipeline every 30 seconds (or on entity state changes):

1. **Data Validation** – Ensures every configured entity is available and convertible to numbers; falls back to safe defaults where possible

2. **Price Analysis** – Computes:
   - Price position within daily range (0–100%)
   - Volatility detection (high/medium/low)
   - Next-hour price trend

3. **Battery Analysis** – Calculates:
   - Capacity-weighted average SOC across multiple batteries
   - Min/max SOC thresholds
   - Remaining headroom
   - Emergency SOC detection

4. **Power Analysis** – Measures:
   - Real-time solar production
   - House consumption (with and without EV)
   - Solar surplus available for batteries/EV/export
   - "Significant surplus" flag when exceeding configured threshold

5. **Solar Allocation** – Distributes surplus:
   - Reserve for current EV draw
   - Then batteries
   - Bonus EV power once batteries near target SOC
   - Never exceeds measured surplus

6. **Strategy Evaluation** – Ordered strategy stack returns "charge" or "wait" with human-readable reason:
   - **SolarPriorityStrategy** (Priority 1) – Prefer solar over grid
   - **PredictiveChargingStrategy** (Priority 2) – Delay for better prices (advisory)
   - **SOCBufferChargingStrategy** (Priority 3) – Buffer charging at acceptable prices when SOC low
   - **SOCBasedChargingStrategy** (Priority 4) – Charge below the price limit, up to the maximum level

7. **Car Decision Logic** – Applies hysteresis for OFF→ON transitions (see [Car Charging Logic](#6-car-charging-logic))

8. **Feed-in & Safety Outputs** – Computes charger limit, grid setpoint, and feed-in solar decision

9. **Diagnostics** – Publishes every step and reason through `sensor.electricity_planner_decision_diagnostics`

### PriceThresholdGuard

Before strategies run, the **PriceThresholdGuard** enforces:

- **Price ceiling**: Blocks charging when price exceeds threshold (with SOC-based relaxation)
- **Emergency override**: Forces charging when SOC ≤ emergency threshold regardless of price
- **SOC price multiplier**: Relaxes threshold when battery is low (configurable 1.0–1.3×)

---

## 3. Pricing Models

### Static Threshold

Set `price_threshold` to your maximum acceptable price (e.g., €0.15/kWh). Batteries and EVs only consider grid charging beneath this ceiling.

### Average Threshold (Optional)

Enable `use_average_threshold` to calculate a 24-hour rolling average price as your threshold:

- Uses future Nord Pool prices when available (preferred)
- Backfills with recent past prices when future data < 24 hours
- Requires minimum 24-hour window for stable threshold
- Hysteresis protection (3 consecutive valid calculations)
- Graceful fallback to static threshold when insufficient data

### Price Adjustments

Configure price adjustments to account for taxes, fees, or currency conversion:

- **`price_adjustment_multiplier`** (default: 1.04) – Multiplies raw market prices
- **`price_adjustment_offset`** (default: 0.005) – Adds fixed amount after multiplication
- **`feedin_adjustment_multiplier`** (default: 1.0) – Multiplies feed-in prices
- **`feedin_adjustment_offset`** (default: -0.0098) – Adds fixed amount to feed-in prices
- **Built-in transport costs** – Day/night transport rates plus taxes/certificates, with an optional P1 tariff sensor for live switching

**Formula:** `adjusted_price = (raw_price × multiplier) + offset + transport_cost`

---

## 4. Solar & Battery Behaviour

### Solar Priority

When solar surplus exceeds house consumption:

1. **Batteries first** – Solar charges batteries before considering grid
2. **EV bonus** – Once batteries approach target SOC, excess solar goes to EV
3. **Grid charging blocked** – No grid charging while significant solar available

### SOC-Based Price Relaxation

When battery SOC is low, the integration relaxes price requirements to prevent peak demand issues:

| SOC Level | Price Multiplier | Effect |
|-----------|------------------|--------|
| ≥ Buffer Target (default 50%) | 1.0× | No relaxation |
| At Emergency SOC (default 15%) | Up to 1.3× | Accept 30% higher prices |
| Between | Linear interpolation | Gradual relaxation |

Configure via:

- **`soc_price_multiplier_max`** (default: 1.3) – Maximum multiplier at emergency SOC
- **`soc_buffer_target`** (default: 50%) – SOC above which no relaxation applies

### Multi-Battery Support

The integration supports multiple batteries with:

- **Capacity-weighted average SOC** – Larger batteries have more influence
- **Per-battery capacity configuration** – Set kWh for each battery sensor
- **Phase assignments** (three-phase mode) – Assign batteries to L1/L2/L3

### Sunny-Day Grid SOC Limit

You can configure a second grid SOC limit for high-solar days:

- **`max_soc_threshold_sunny`** – lower grid charging SOC target used in sunny mode
- **`sunny_forecast_threshold_kwh`** – forecast threshold that activates sunny mode
- **`solar_forecast_entity` (tomorrow)** – used from `solar_forecast_start_hour` onward
- **`solar_forecast_today_entity` (today)** – used after midnight until `solar_forecast_start_hour`

This allows overnight charging to stop earlier on days with strong expected production,
leaving battery headroom for free solar.

### Arbitrage Mode

Enable the **Arbitrage Mode** switch when you want the planner to optimize for
solar monetization during periods of low and stable home consumption.

When enabled:

- Solar can still charge the battery normally
- The planner does **not** force discharge outside profitable export moments
- The planner calculates how many 15-minute export slots are needed from the exportable battery energy and configured export power
- The planner selects the highest-priced eligible feed-in slots before the next occurrence of the configured local cutoff hour
- It derives a single arbitrage threshold from those selected slots and exports whenever the current feed-in price is at or above that threshold
- The planner only considers eligible slots that finish before that next cutoff, so after the cutoff it automatically targets the following day
- Export only uses energy above the configured Reserve SOC
- Grid charging remains available while the mode is armed, but is suppressed during active arbitrage export slots
- If there are not enough eligible slots to complete the full export, the planner still uses the best available slots and monetizes what it can

The export recommendation appears as a **negative** `sensor.electricity_planner_grid_setpoint`.
For example, `-4500 W` means “target roughly 4.5 kW export to grid”.

The managed dashboard draws an **Arbitrage Threshold** line on the price graph whenever
arbitrage mode is enabled, so you can see the current feed-in price against the threshold that activates export.

The arbitrage export cap is configured in **Settings → Devices & Services → Electricity Planner → Configure → Safety Limits**.
It is not exposed as a live dashboard number. The dashboards keep the arbitrage-specific controls
(`Arbitrage Mode`, `Arbitrage Reserve SOC`, `Arbitrage Deadline Hour`, and the `Arbitrage Threshold` line)
alongside the normal battery controls (`Grid Max SOC`, `Grid Max SOC (high solar)`,
`Sunny Forecast Trigger`, and `Disable Battery Charging`).

### Negative Arbitrage Buy Mode

Enable the **Negative Arbitrage Buy Mode** switch to monetize negative-price periods by
requesting peak-limited grid import while the net buy price
sits at or below the configured `negative_buy_threshold` (default `-0.05 €/kWh`, configurable live
via `number.electricity_planner_negative_buy_threshold`).

When enabled:

- The planner detects upcoming negative-price slots that finish before the same cutoff hour shared with arbitrage mode (`arbitrage_mode_deadline_hour`)
- During an active negative-price slot, the grid setpoint reserves the safe import budget up to the current peak-limited cap and `max_grid_power`
- While importing during paid-to-consume slots, inverter output is not artificially capped; export-control derating remains reserved for normal feed-in suppression
- Outside negative-price slots the mode is dormant; the planner falls back to its normal strategies

The dashboards expose the `Negative Arbitrage Buy Mode` switch and `Negative Arbitrage Buy Threshold`
number alongside the arbitrage controls.

---

## 5. Three-Phase Support

Enable three-phase mode for installations with phase-specific batteries or inverters:

### Configuration

1. Select **"Three-phase"** in the Topology step
2. Configure per-phase entities:
   - Solar production per phase
   - House consumption per phase
   - Optional EV charger power per phase
   - Optional grid import/export power per phase
   - Optional battery power sensors per phase
3. Select shared battery SOC entities in the Entities step
4. Assign batteries to phases in the Battery Phase Assignment step

### How It Works

1. **Aggregation** – Telemetry from all phases is aggregated into a single "virtual phase"
2. **Decision** – The decision engine evaluates the aggregated data
3. **Distribution** – Results are distributed back to phases based on capacity shares

### Phase Attributes

Binary sensors expose `phase_results` attribute containing:

- Per-phase grid setpoints
- Component breakdowns
- Reasons per phase
- Capacity shares

---

## 6. Car Charging Logic

### Hysteresis Protection

Car charging implements strict hysteresis to prevent short charging cycles:

**OFF → ON Transition:**

1. Current price must be below threshold
2. Minimum charging window validation:
   - Checks next N hours (configurable via `min_car_charging_duration`, default 2h)
   - Detects interval resolution automatically (15-min or 1-hour)
   - Builds timeline with explicit start/end times
   - Accumulates continuous low-price duration from NOW
   - Any gap >30 seconds breaks the window
   - Returns true only if accumulated duration ≥ configured minimum

**ON → OFF Transition:**

- Immediately when current price exceeds threshold
- No window check needed

### Threshold Floor Pattern

When car charging starts (OFF→ON):

1. **Lock** – Current price threshold is locked
2. **During charging** – Uses `max(locked_threshold, current_threshold)` as effective threshold
3. **Effect** – Prevents threshold decreases from stopping mid-session
4. **Allows increases** – Threshold increases take effect immediately
5. **Clear** – Lock clears when charging stops (ON→OFF)

This is critical for charging continuity when using the average threshold.

### Permissive Mode

Enable the **Car Permissive Mode** switch to temporarily relax car charging requirements:

- Increases effective threshold by configurable multiplier (default: 1.2 = 20% higher)
- Useful when you need to charge regardless of optimal pricing
- Configure via `car_permissive_threshold_multiplier`

### Peak Import Limiting

When configured with a grid power sensor and monthly peak entity:

- Monitors real-time grid import
- Reduces car charging power to stay below peak threshold
- Exposes `car_peak_limited` and `car_peak_limit_threshold_w` in power analysis

---

## 7. Manual Overrides & Services

### Available Services

#### `electricity_planner.set_manual_override`

Force a specific charging decision for a duration:

```yaml
service: electricity_planner.set_manual_override
data:
  target: battery
  action: force_charge
  duration: 60
```

| Parameter | Values | Description |
|-----------|--------|-------------|
| `target` | `battery`, `car`, `both`, `charger_limit`, `grid_setpoint` | Which manual override to apply |
| `action` | `force_charge`, `force_wait` | Boolean override action for `battery`, `car`, or `both` |
| `duration` | 1–1440 | Override duration in minutes |
| `charger_limit` | 0–50000 | Manual EV charger limit override used with `target: charger_limit`, or bundled with a `car` override |
| `grid_setpoint` | -50000–50000 | Manual import/export setpoint override used with `target: grid_setpoint`, or bundled with a `car` override |

Arbitrage Mode and Negative Arbitrage Buy Mode are planner runtime settings, not manual overrides. Control them through `switch.electricity_planner_arbitrage_mode` and `switch.electricity_planner_negative_arbitrage_buy_mode`.

#### `electricity_planner.clear_manual_override`

Remove an active override:

```yaml
service: electricity_planner.clear_manual_override
data:
  target: all
```

### Override Behaviour

- Overrides take precedence over all strategy decisions
- Automatically expire after configured duration
- Visible in `decision_diagnostics` sensor attributes
- Can be cleared manually at any time
- `target: all` clears only manual overrides: battery, car, charger limit, and grid setpoint
- Arbitrage Mode and Negative Arbitrage Buy Mode persist independently as switch-controlled planner settings

---

## 8. Entities Reference

### Binary Sensors (Automation)

| Entity | Purpose | Key Attributes |
|--------|---------|----------------|
| `binary_sensor.electricity_planner_battery_charge_from_grid` | Should batteries charge from grid? | `reason`, `phase_results` |
| `binary_sensor.electricity_planner_car_charge_from_grid` | Should EV charge from grid? | `reason`, `phase_results` |
| `binary_sensor.electricity_planner_solar_feed_in_grid` | Should solar be exported to grid? | `feedin_threshold`, `current_price` |

### Binary Sensors (Diagnostic)

| Entity | Purpose | Key Attributes |
|--------|---------|----------------|
| `binary_sensor.electricity_planner_low_price` | Is current price below threshold? | `price_threshold`, `current_price` |
| `binary_sensor.electricity_planner_solar_production` | Is solar currently producing? | `solar_production_w` |
| `binary_sensor.electricity_planner_data_nord_pool_available` | Is all required data available? | `last_successful_update`, `data_unavailable_since` |

### Sensors (Automation)

| Entity | Purpose | Unit |
|--------|---------|------|
| `sensor.electricity_planner_car_charger_limit` | Recommended EVSE power limit | W |
| `sensor.electricity_planner_grid_setpoint` | Suggested grid import/export setpoint (negative = export) | W |
| `sensor.electricity_planner_grid_setpoint_phase_1` / `_phase_2` / `_phase_3` | Three-phase only: suggested setpoint per phase while keeping the aggregate setpoint available | W |

### Sensors (Diagnostic)

| Entity | Purpose | Unit |
|--------|---------|------|
| `sensor.electricity_planner_decision_diagnostics` | Full decision context | - |
| `sensor.electricity_planner_current_electricity_price` | Current adjusted price | €/kWh |
| `sensor.electricity_planner_solar_surplus_power` | Available solar surplus | W |
| `sensor.electricity_planner_battery_soc_average` | Capacity-weighted average SOC | % |
| `sensor.electricity_planner_data_unavailable_duration` | Time since data became unavailable | s |
| `sensor.electricity_planner_entity_status` | Entity availability summary | - |
| `sensor.electricity_planner_nord_pool_prices` | All Nord Pool price data | €/kWh |
| `sensor.electricity_planner_price_threshold` | Configured buy threshold | €/kWh |
| `sensor.electricity_planner_feed_in_price_threshold` | Configured feed-in threshold | €/kWh |
| `sensor.electricity_planner_current_feed_in_price` | Effective feed-in price used for decisions | €/kWh |
| `sensor.electricity_planner_buy_price_margin` | Current buy-price vs threshold status | - |
| `sensor.electricity_planner_feed_in_price_margin` | Current feed-in price vs threshold status | - |
| `sensor.electricity_planner_significant_solar_threshold` | Significant solar cutoff | W |
| `sensor.electricity_planner_emergency_soc_threshold` | Emergency SOC cutoff | % |
| `sensor.electricity_planner_car_charging_window` | Remaining low-price window | min |
| `sensor.electricity_planner_next_low_price_window` | Time until next charging window | min |

### Switches

| Entity | Purpose |
|--------|---------|
| `switch.electricity_planner_car_permissive_mode` | Toggle permissive car charging mode |
| `switch.electricity_planner_disable_battery_charging` | Persistently block battery charging from grid |
| `switch.electricity_planner_arbitrage_mode` | Enable arbitrage mode for battery export |
| `switch.electricity_planner_negative_arbitrage_buy_mode` | Enable peak-limited grid import during negative-price slots |

### Numbers

| Entity | Purpose | Unit |
|--------|---------|------|
| `number.electricity_planner_max_soc_threshold` | Normal grid-charging battery SOC ceiling | % |
| `number.electricity_planner_max_soc_threshold_sunny` | High-solar-day grid-charging SOC ceiling | % |
| `number.electricity_planner_max_soc_threshold_solar` | Battery SOC ceiling for solar absorption | % |
| `number.electricity_planner_sunny_forecast_threshold_kwh` | Solar forecast trigger for sunny mode | kWh |
| `number.electricity_planner_arbitrage_mode_reserve_soc` | Minimum reserve SOC used by arbitrage mode | % |
| `number.electricity_planner_arbitrage_mode_reserve_soc_sunny` | Reserve SOC override on sunny-day forecast | % |
| `number.electricity_planner_arbitrage_mode_deadline_hour` | Local cutoff hour shared by arbitrage sell and negative buy planning | h |
| `number.electricity_planner_negative_buy_threshold` | Net buy price at or below which Negative Arbitrage Buy mode activates | €/kWh |

### Decision Diagnostics Attributes

The `decision_diagnostics` sensor exposes comprehensive data:

```yaml
# Price Analysis
current_price: 0.12
highest_price: 0.35
lowest_price: 0.08
price_position: 0.25
price_threshold: 0.15
is_low_price: true

# Battery Analysis
average_soc: 45.5
batteries_count: 2
min_soc_threshold: 15
max_soc_threshold: 70
max_soc_threshold_sunny: 35
remaining_capacity_percent: 49.5

# Power Analysis
solar_production: 3500
house_consumption: 1200
solar_surplus: 2300
has_solar_surplus: true
significant_solar_surplus: true

# Decision Results
battery_should_charge: true
battery_reason: "Low price, SOC 46% < 70% maximum"
battery_strategy: "SOCBasedChargingStrategy"
car_should_charge: true
car_reason: "Price below threshold with valid charging window"

# Three-Phase (when enabled)
phase_results:
  L1: { grid_setpoint: 2000, reason: "..." }
  L2: { grid_setpoint: 1500, reason: "..." }
  L3: { grid_setpoint: 1000, reason: "..." }
```

---

## 9. Configuration Options

### Entity Selection

| Option | Description | Required |
|--------|-------------|----------|
| `nordpool_current_price` | Current electricity price sensor | Yes |
| `nordpool_highest_price` | Today's highest price sensor | Yes |
| `nordpool_lowest_price` | Today's lowest price sensor | Yes |
| `nordpool_next_hour_price` | Next hour price sensor | Yes |
| `nordpool_config_entry` | Nord Pool integration entry (for forecast data) | No |
| `battery_soc_entities` | List of battery SOC sensors | Yes |
| `solar_production_entity` | Solar production power sensor | Yes |
| `house_consumption_entity` | House consumption power sensor | Yes |
| `car_charging_power_entity` | EV charging power sensor | No |
| `grid_power_entity` | Grid import/export power sensor | No |
| `monthly_peak_entity` | Monthly peak demand sensor | No |
| `p1_tariff_entity` | Optional P1 tariff sensor (`1`=day, `2`=night) | No |
| `transport_cost_day` | Day transport tariff (`€/kWh`, excl. VAT) | No |
| `transport_cost_night` | Night/weekend transport tariff (`€/kWh`, excl. VAT) | No |
| `energy_tax_accijns` | Energy excise component (`€/kWh`) | No |
| `energy_tax_bijdrage` | Energy contribution component (`€/kWh`) | No |
| `energy_cost_gsc` | Green certificate component (`€/kWh`) | No |
| `energy_cost_wkk` | CHP certificate component (`€/kWh`) | No |

### SOC Thresholds

| Option | Default | Range | Description |
|--------|---------|-------|-------------|
| `min_soc_threshold` | 20% | 5–50% | Minimum battery SOC |
| `max_soc_threshold` | 70% | 50–100% | Maximum battery SOC |
| `max_soc_threshold_sunny` | 35% | 0–100% | Grid-charging max SOC on high-solar days |
| `max_soc_threshold_solar` | 50% | 0–100% | Battery SOC ceiling for solar absorption |
| `arbitrage_mode_reserve_soc` | 40% | 0–100% | Reserve floor for arbitrage mode |
| `arbitrage_mode_reserve_soc_sunny` | 30% | 0–100% | Reserve SOC on sunny-day forecast |
| `arbitrage_mode_deadline_hour` | 12 | 0–23 | Local cutoff hour shared by arbitrage sell and Negative Arbitrage Buy planning; before it the planner targets today, after it the planner targets tomorrow |
| `emergency_soc_threshold` | 15% | 5–30% | Force charging below this |
| `predictive_charging_soc` | 30% | 10–50% | SOC for predictive logic |
| `soc_buffer_target` | 50% | 20–80% | SOC above which no price relaxation |
| `soc_price_multiplier_max` | 1.3 | 1.0–2.0 | Max price multiplier at emergency SOC |

### Price Thresholds

| Option | Default | Range | Description |
|--------|---------|-------|-------------|
| `price_threshold` | 0.15 €/kWh | 0.01–1.0 | Maximum acceptable price |
| `feedin_threshold` | 0.10 €/kWh | 0.01–1.0 | Minimum price for solar export |
| `use_average_threshold` | false | - | Enable 24h average threshold |
| `price_adjustment_multiplier` | 1.04 | 0.5–2.0 | Price multiplier |
| `price_adjustment_offset` | 0.005 | -0.5–0.5 | Price offset (€/kWh) |
| `feedin_adjustment_multiplier` | 1.0 | 0.5–2.0 | Feed-in price multiplier |
| `feedin_adjustment_offset` | -0.0098 | -0.5–0.5 | Feed-in price offset |
| `negative_buy_threshold` | -0.05 €/kWh | -1.0–1.0 | Net buy price at or below which Negative Arbitrage Buy mode requests peak-limited grid import |

### Power Limits

| Option | Default | Range | Description |
|--------|---------|-------|-------------|
| `max_battery_power` | 5000 W | 500–50000 | Max battery charging power |
| `max_car_power` | 11000 W | 1000–22000 | Max EV charging power |
| `max_grid_power` | 10000 W | 1000–50000 | Max grid import power |
| `arbitrage_mode_max_export_power` | 0 W | 0–50000 | Arbitrage export cap (`0` = automatic min of battery/grid limits); configured via the options flow Safety Limits step |
| `base_grid_setpoint` | 5000 W | 1000–15000 | Base grid setpoint |
| `min_car_charging_threshold` | 100 W | 50–500 | Min power to consider the EV "charging" (above EVSE standby) |
| `min_car_charging_duration` | 2 h | 0.5–8 | Min charging window for hysteresis |
| `car_permissive_threshold_multiplier` | 1.2 | 1.0–2.0 | Permissive mode multiplier |
| `grid_import_negative_feedback` | false | - | For negative-is-import P1 meters, reduce the EV limit when rolling live import exceeds the planned grid target |

### Solar Parameters

| Option | Default | Range | Description |
|--------|---------|-------|-------------|
| `significant_solar_surplus` | 500 W | 100–5000 | Threshold for "significant" surplus |

### Three-Phase Configuration

| Option | Description |
|--------|-------------|
| `phase_mode` | `single` or `three_phase` |
| `phases` | Per-phase entity configuration (L1/L2/L3) |
| `battery_phase_assignments` | Map of battery entity → phase |
| `battery_capacities` | Map of battery entity → kWh capacity |

---

## 10. Automation Examples

### Basic Battery Charging Automation

```yaml
automation:
  - alias: "Battery Grid Charging Control"
    trigger:
      - platform: state
        entity_id: binary_sensor.electricity_planner_battery_charge_from_grid
    action:
      - choose:
          - conditions:
              - condition: state
                entity_id: binary_sensor.electricity_planner_battery_charge_from_grid
                state: "on"
            sequence:
              - service: number.set_value
                target:
                  entity_id: number.inverter_grid_charging_power
                data:
                  value: "{{ states('sensor.electricity_planner_grid_setpoint') | int }}"
          - conditions:
              - condition: state
                entity_id: binary_sensor.electricity_planner_battery_charge_from_grid
                state: "off"
            sequence:
              - service: number.set_value
                target:
                  entity_id: number.inverter_grid_charging_power
                data:
                  value: 0
```

### EV Charger Control

```yaml
automation:
  - alias: "EV Charging Control"
    trigger:
      - platform: state
        entity_id: binary_sensor.electricity_planner_car_charge_from_grid
    action:
      - choose:
          - conditions:
              - condition: state
                entity_id: binary_sensor.electricity_planner_car_charge_from_grid
                state: "on"
            sequence:
              - service: switch.turn_on
                target:
                  entity_id: switch.ev_charger
              - service: number.set_value
                target:
                  entity_id: number.ev_charger_current_limit
                data:
                  value: "{{ (states('sensor.electricity_planner_car_charger_limit') | int / 230) | round(0) }}"
          - conditions:
              - condition: state
                entity_id: binary_sensor.electricity_planner_car_charge_from_grid
                state: "off"
            sequence:
              - service: switch.turn_off
                target:
                  entity_id: switch.ev_charger
```

### Manual Override Button

```yaml
script:
  force_battery_charge:
    alias: "Force Battery Charge 1 Hour"
    sequence:
      - service: electricity_planner.set_manual_override
        data:
          target: battery
          action: charge
          duration: 60

  cancel_override:
    alias: "Cancel Override"
    sequence:
      - service: electricity_planner.clear_manual_override
        data:
          target: battery
```

### Permissive Mode Toggle

```yaml
automation:
  - alias: "Enable Permissive Mode When Car Plugged In"
    trigger:
      - platform: state
        entity_id: binary_sensor.ev_cable_connected
        to: "on"
    condition:
      - condition: numeric_state
        entity_id: sensor.ev_battery_soc
        below: 30
    action:
      - service: switch.turn_on
        target:
          entity_id: switch.electricity_planner_car_permissive_mode
```

### Arbitrage Mode Automation

```yaml
automation:
  - alias: "Enable Arbitrage Mode"
    trigger:
      - platform: state
        entity_id: input_boolean.arbitrage_mode
        to: "on"
    action:
      - service: switch.turn_on
        target:
          entity_id: switch.electricity_planner_arbitrage_mode
      - service: number.set_value
        target:
          entity_id: number.electricity_planner_arbitrage_mode_reserve_soc
        data:
          value: 20
```

---

## 11. Dashboard Setup

### Prerequisites

Install these HACS frontend cards. The managed dashboard also works without them, with standard cards:

| Card | Purpose | Installation |
|------|---------|--------------|
| [**Gauge Card Pro**](https://github.com/benjamin-dcs/gauge-card-pro) | Price gauges of the static examples | HACS → Frontend → Search "Gauge Card Pro" |
| [**Button Card**](https://github.com/custom-cards/button-card) | First page as pictures, buttons of the static examples | HACS → Frontend → Search "button-card", then reload this integration |
| [**ApexCharts Card**](https://github.com/RomRider/apexcharts-card) | Historical price charts | HACS → Frontend → Search "ApexCharts Card" |

### Dashboard Template

The integration creates a managed dashboard automatically for both single-phase and three-phase
installations. The managed dashboard is the canonical layout and uses the shared template in
`custom_components/electricity_planner/dashboard_template.yaml`, with extra managed three-phase
detail cards appended automatically when the entry topology is three-phase.

The bundled YAML files in the repository are release snapshots:

- `electricity_planner_dashboard.yaml`: static single-phase example
- `electricity_planner_3phase_dashboard.yaml`: static three-phase example with the same shared sections plus per-phase details

If you want to maintain your own manual dashboard:

1. Download `dashboard_template.yaml` from the [latest release](https://github.com/emavap/electricity_planner/releases/latest)
2. Settings → Dashboards → Add Dashboard
3. Type: "Panel (1 card)"
4. Paste the template YAML
5. Replace placeholder entity IDs with your actual sensor names

See [DASHBOARD.md](DASHBOARD.md) for the current dashboard structure and card requirements.

---

## 12. Troubleshooting

### Common Issues

#### "Data unavailable" warnings

**Symptoms:** `binary_sensor.electricity_planner_data_nord_pool_available` is `off`

**Solutions:**

1. Check `sensor.electricity_planner_entity_status` for missing entities
2. Verify Nord Pool integration is working
3. Ensure all configured sensors are available
4. Check Home Assistant logs for entity errors

#### Charging not starting despite low prices

**Check:**

1. Is `binary_sensor.electricity_planner_battery_charge_from_grid` actually `on`?
2. Check the `reason` attribute for explanation
3. Verify SOC is below `max_soc_threshold`
4. Check if solar surplus is blocking grid charging
5. Review `sensor.electricity_planner_decision_diagnostics` attributes

#### Car charging stops unexpectedly

**Possible causes:**

1. Price exceeded threshold (check `reason` attribute)
2. Minimum charging window not met (hysteresis protection)
3. Peak import limiting activated (check `car_peak_limited` attribute)

**Solutions:**

1. Enable permissive mode for less strict thresholds
2. Increase `min_car_charging_duration` for longer windows
3. Adjust `price_threshold`

#### Three-phase imbalance

**Symptoms:** Uneven power distribution across phases

**Solutions:**

1. Verify battery phase assignments are correct
2. Check per-phase entity configuration
3. Review `phase_results` attribute for per-phase decisions

### Debug Logging

Enable debug logging in `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.electricity_planner: debug
```

---

## 13. Testing & Development

### Running Tests

Tests run via Docker (no local Python dependencies required):

```bash
# Build test image
docker build -f Dockerfile.tests -t electricity-planner-tests .

# Run all tests
docker run --rm -v "$PWD":/app -w /app -e PYTHONPATH=/app electricity-planner-tests pytest

# Run specific test file
docker run --rm -v "$PWD":/app -w /app -e PYTHONPATH=/app electricity-planner-tests pytest tests/test_decision_engine.py

# Run with coverage
docker run --rm -v "$PWD":/app -w /app -e PYTHONPATH=/app electricity-planner-tests pytest --cov=custom_components/electricity_planner
```

### Development Workflow

1. Make code changes
2. Run tests to verify
3. Copy `custom_components/electricity_planner/` to Home Assistant config
4. Restart Home Assistant
5. Check logs for errors

### Code Structure

```text
custom_components/electricity_planner/
├── __init__.py           # Integration setup, service registration
├── const.py              # Constants, configuration keys (65+ CONF_ constants)
├── coordinator.py        # Runs one update
├── decision_engine.py    # Runs the rules in order
├── strategies.py         # 4 strategy classes + StrategyManager
├── defaults.py           # Default values, SOC price multiplier calculation
├── config_flow.py        # Multi-step configuration wizard
├── sensor.py             # 19 sensor entities
├── binary_sensor.py      # 6 binary sensor entities
├── switch.py             # Planner control switches
├── migrations.py         # Config version migrations
├── manifest.json         # Integration metadata
└── strings.json          # UI translations
```

The other files: `docs/architecture.md`.

---

## 14. FAQ

### Q: Does this integration control my inverter/charger directly?

**A:** No. Electricity Planner only provides boolean decisions and recommended power values. You must create automations to act on these signals.

### Q: Can I use this without solar panels?

**A:** Yes. Configure `solar_production_entity` to a helper that always returns 0, or leave solar-related decisions to default behaviour.

### Q: How does the integration handle negative prices?

**A:** Negative prices are below every normal price limit and will trigger charging recommendations. The price position calculation handles negative values correctly.

### Q: What happens if Nord Pool data is unavailable?

**A:** The integration falls back to safe defaults (no charging) and sets `binary_sensor.electricity_planner_data_nord_pool_available` to `off`. Check `sensor.electricity_planner_data_unavailable_duration` for how long data has been missing.

### Q: Can I use multiple instances for different systems?

**A:** Yes. Multiple config entries are supported. When you call manual-override services and more than one entry is loaded, specify the target `entry_id`.

### Q: How do I migrate from an older version?

**A:** Migrations are automatic. The integration detects your config version and upgrades through each required schema step up to the current config schema version. Check logs for migration messages.

### Q: Why does car charging have stricter hysteresis than battery charging?

**A:** EV chargers often have minimum session requirements and frequent on/off cycling can damage equipment or confuse the vehicle. Batteries typically handle rapid state changes better, so battery charging only uses a short anti-flapping hold: after an automatic ON decision, it may stay ON briefly while price remains acceptable. Hard stops such as missing data, full battery, active arbitrage export, solar-priority stops, and manual overrides still take effect immediately.

---

## 15. Contributing

Contributions are welcome! Please:

1. Fork the repository
2. Create a feature branch
3. Write tests for new functionality
4. Ensure all tests pass
5. Submit a pull request

### Reporting Issues

When reporting issues, please include:

- Home Assistant version
- Integration version (check `manifest.json`)
- Relevant log entries (with debug logging enabled)
- Configuration (anonymized)
- Steps to reproduce

---

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.

---

## Acknowledgements

- [Nord Pool](https://www.nordpoolgroup.com/) for electricity market data
- [Home Assistant](https://www.home-assistant.io/) community
- All contributors and testers
