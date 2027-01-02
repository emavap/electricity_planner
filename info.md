# Electricity Planner – Project Summary

**Version 7.2.0** | **Config Schema Version 24** | **Home Assistant 2024.12+**

A Home Assistant custom integration that analyses live Nord Pool prices, battery SOC, and solar production to recommend when you should charge from the grid. It never controls hardware directly—instead it exposes boolean decisions, grid power limits, and human-readable reasons that you wire into your own automations.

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
> Release note for v6.7.10: a battery whose SOC sensor briefly goes unavailable keeps contributing its last valid reading for up to three minutes instead of being dropped from the fleet average. This prevents a transient dropout from re-weighting the capacity-weighted average onto the remaining batteries and flipping charging decisions without any physical charge change. No config migration is required.
>
> Release note for v6.7.7: adds an opt-in live P1 feedback guard for installations whose meter reports grid import as a negative value. When the rolling three-minute import average exceeds the Planner grid target, the EV limit is reduced and then released gradually after recovery. Restored limits are never applied until a new post-restart average exists. The option is off by default; no config migration is required.
>
> Release note for v6.7.9: adds fail-closed, cost-aware battery export arbitrage. Grid-charged energy is exported only when the adjusted purchase cost, round-trip losses, degradation cost, and configured profit margin are covered; ambiguous energy is never exported. No config migration is required.
>
> Release note for v6.7.6: inverter derating uses a rolling three-minute average of grid export. Brief P1-meter readings above the export deadband no longer curtail solar or raise a low-SOC derating alarm. No config migration required.
>
> Release note for v6.7.5: fixes the inverter derating calculator's grid power sign convention. When `sensor.grid` reported grid import (negative value), the derating calculator interpreted it as export and wrongly curtailed solar production. The fix inverts the sign at the calculator entry point. No config migration required.
>
> Release note for v6.7.4: fixes the battery ON-hold logic to use the current effective price threshold instead of a stale locked threshold captured at hold-entry. The hold now correctly releases when `battery_stable_threshold` deactivates mid-hold, preventing wasteful charging above the real price ceiling. No config migration required.
>
> Release note for v6.7.1: blocks grid import during battery-arbitrage EV charging, preventing combined battery-discharge + grid draw from tripping the breaker. When the EV is charging via scheduled arbitrage discharge, the grid is no longer pulled for the car — battery and solar cover the car's needs. This is a safety fix with no config migration required.
>
> Release note for v6.7.0: extends EV battery-arbitrage charging to *pending* arbitrage slots, not just active export. When arbitrage slots have been scheduled but the active slot hasn't started yet, the planner now lets the EV draw from scheduled battery discharge headroom instead of waiting for the slot to flip live. This smooths EV charging during the run-up to a planned export window and improves utilization of battery capacity already earmarked for arbitrage. Gated on `car_use_battery_arbitrage` (default on).

## Key Features

- **Multi-battery support** with capacity-weighted SOC averaging and per-battery configuration
- **Separate decisions** for home batteries and electric vehicles with distinct logic
- **Four charging strategies** in priority order: Solar Priority, Predictive, SOC Buffer, SOC-Based
- **Three-phase support** for installations with phase-specific batteries or inverters
- **24-hour average threshold** using rolling Nord Pool price data
- **SOC-based price relaxation** that accepts higher prices when battery is critically low
- **Car charging hysteresis** with minimum window validation and threshold floor pattern
- **Sunny-day dual SOC limits** with forecast-based kWh trigger and today/tomorrow forecast handling
- **Permissive mode switch** for temporarily relaxed car charging thresholds
- **Manual override services** to force or block charging for configurable durations
- **Contract-specific pricing** with multiplier/offset adjustments for consumption and feed-in
- **Arbitrage mode** (sell + Negative Arbitrage Buy) with shared deadline hour, threshold-based activation, and dashboard threshold visibility
- **Comprehensive diagnostics** with 20 sensors and 7 binary sensors

## Entities Overview

| Category | Count | Examples |
|----------|-------|----------|
| Binary Sensors (Automation) | 4 | Battery/Car Grid Charging, Feed-in Solar, Derating Alarm |
| Binary Sensors (Diagnostic) | 3 | Low Price, Solar Production, Data Availability |
| Sensors (Automation) | 3 | Car Charger Limit, Grid Setpoint, Inverter Derating Target |
| Sensors (Diagnostic) | 17 | Decision Diagnostics, Price/Threshold sensors, SOC Average |
| Switch | 4 | Car Permissive Mode, Arbitrage Mode, Negative Arbitrage Buy Mode, Disable Battery Charging |
| Services | 2 | Set/Clear Manual Override |

## Documentation

- [README](README.md) – Complete documentation with installation, configuration, decision pipeline, all entities, automation examples, and troubleshooting
- [DASHBOARD](DASHBOARD.md) – Lovelace visualisation examples (ApexCharts, Gauge Card Pro, Button Card)
- [CLAUDE](CLAUDE.md) – Developer guide for AI coding assistants
- [Releases](https://github.com/emavap/electricity_planner/releases) – Published versions and upgrade notes

## Quick Installation

1. **HACS**: Add custom repository `https://github.com/emavap/electricity_planner` (Integration) → Install → Restart
2. **Manual**: Copy `custom_components/electricity_planner/` to `<config>/custom_components/` → Restart
3. **Configure**: Settings → Devices & Services → Add Integration → Electricity Planner

## Testing

```bash
# Docker-based pytest (no local Python deps required)
docker build -f Dockerfile.tests -t electricity-planner-tests .
docker run --rm -v "$PWD":/app -w /app -e PYTHONPATH=/app electricity-planner-tests pytest
```

## Debug Logging

```yaml
logger:
  logs:
    custom_components.electricity_planner: debug
```
