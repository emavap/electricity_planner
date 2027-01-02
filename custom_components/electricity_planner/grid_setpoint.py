"""How much the site takes from the grid, or sells.

Below the month peak and the connection, and never without permission.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN,
    MONTH_PEAK_TRANSITION_LEAD_MINUTES,
)
from .convert import optional_float
from .helpers import is_in_month_peak_transition_window

if TYPE_CHECKING:
    from .decision_engine import CycleContext, EngineSettings

_LOGGER = logging.getLogger(__name__)

# Steps of the reserve-hold setpoint, so it is not rewritten for every few watts.
_HOLD_STEP_W = 50
# The Victron stores every setpoint in its flash. A new value therefore stays for two
# minutes, unless the house load jumps. A small difference may stay longer, but not so
# long that it slowly empties or fills the battery, which covers it.
_HOLD_JUMP_W = 1000
_HOLD_KEEP_FOR = timedelta(minutes=2)
_HOLD_SMALL_W = 200
_HOLD_KEEP_SMALL_FOR = timedelta(minutes=15)


@dataclass(frozen=True)
class GridSetpointContext:
    """Resolved context for grid setpoint limits."""

    monthly_peak: int
    applied_monthly_peak: int
    base_setpoint: int
    controlling_peak: int
    effective_max_setpoint: int
    uses_monthly_peak: bool
    month_peak_transition_active: bool


def reserve_hold_load_w(ctx: "CycleContext") -> float:
    """Return the house load the grid supplies while the battery reserve is held."""
    if not getattr(ctx, "battery_reserve_hold", False):
        return 0.0
    load = optional_float(ctx.smart_charge_plan.get("hold_load_w")) or 0.0
    return max(0.0, load - ctx.solar_production)


class GridSetpointCalculator:
    """Calculate grid setpoint and its monthly-peak context."""

    def __init__(
        self,
        settings: "EngineSettings",
        car_arbitrage_power_provider: Callable[["CycleContext"], int],
    ) -> None:
        self._settings = settings
        self._car_arbitrage_power_provider = car_arbitrage_power_provider
        # Extra ceiling while a decision made by hand is calculated.
        self.breaker_limit: int | None = None
        # Setpoint of the reserve hold and the moment it was chosen. Kept outside the
        # hold too: one update can calculate twice, first without the hold.
        self._hold_kept: tuple[int, datetime] | None = None

    def refresh(self, settings: "EngineSettings") -> None:
        self._settings = settings

    def _steady_hold(self, load: float) -> int:
        """Return the house load in steps, without following every small change."""
        now = dt_util.utcnow()
        if self._hold_kept is not None:
            kept, chosen_at = self._hold_kept
            age, change = now - chosen_at, abs(load - kept)
            # The sun covers the house: do not go on buying the small rest.
            small = change < _HOLD_SMALL_W and (load > 0 or kept == 0)
            if timedelta(0) <= age and (
                (change < _HOLD_JUMP_W and age < _HOLD_KEEP_FOR)
                or (small and age < _HOLD_KEEP_SMALL_FOR)
            ):
                return kept
        value = round(load / _HOLD_STEP_W) * _HOLD_STEP_W
        self._hold_kept = (value, now)
        return value

    def get_max_grid_power(self) -> int:
        if self.breaker_limit is None:
            return self._settings.max_grid_power
        return min(self._settings.max_grid_power, self.breaker_limit)

    def get_context(self, monthly_peak: float | None) -> GridSetpointContext:
        base_setpoint = self._settings.base_grid_setpoint
        monthly_peak_value = max(0, int(optional_float(monthly_peak) or 0))
        month_peak_transition_active = is_in_month_peak_transition_window(
            now=dt_util.utcnow()
        )
        applied_monthly_peak = 0 if month_peak_transition_active else monthly_peak_value
        uses_monthly_peak = applied_monthly_peak > base_setpoint
        controlling_peak = max(applied_monthly_peak, base_setpoint)
        effective_max_setpoint = int(
            controlling_peak * DEFAULT_MONTHLY_PEAK_SAFETY_MARGIN
        )
        return GridSetpointContext(
            monthly_peak=monthly_peak_value,
            applied_monthly_peak=applied_monthly_peak,
            base_setpoint=base_setpoint,
            controlling_peak=controlling_peak,
            effective_max_setpoint=effective_max_setpoint,
            uses_monthly_peak=uses_monthly_peak,
            month_peak_transition_active=month_peak_transition_active,
        )

    def get_safe_setpoint(self, monthly_peak: float | None) -> int:
        return self.get_context(monthly_peak).effective_max_setpoint

    def format_context_reason(self, context: GridSetpointContext) -> str:
        if (
            context.month_peak_transition_active
            and context.monthly_peak > context.base_setpoint
        ):
            return (
                f"Month changes in under {MONTH_PEAK_TRANSITION_LEAD_MINUTES}min, "
                "using next month baseline "
                f"{context.base_setpoint}W instead of current month peak "
                f"{context.monthly_peak}W, using {context.effective_max_setpoint}W "
                f"(90% of {context.controlling_peak}W)"
            )

        if context.monthly_peak <= 0:
            return (
                f"No current month peak available, max allowed peak is "
                f"{context.base_setpoint}W, using {context.effective_max_setpoint}W "
                f"(90% of {context.controlling_peak}W)"
            )

        return (
            f"Peak this month is {context.monthly_peak}W, max allowed peak is "
            f"{context.base_setpoint}W, using {context.effective_max_setpoint}W "
            f"(90% of {context.controlling_peak}W)"
        )

    def calculate(
        self,
        price_analysis: dict[str, Any],
        battery_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        charger_limit: int,
        ctx: "CycleContext",
    ) -> dict[str, Any]:
        car_charging_power = ctx.car_charging_power
        battery_grid_charging = ctx.battery_grid_charging
        car_charging_allowed = ctx.car_grid_charging
        car_grid_import_allowed = ctx.car_grid_import_allowed
        car_solar_only = ctx.car_solar_only
        average_soc = battery_analysis.get("average_soc")
        monthly_peak = ctx.monthly_grid_peak
        peak_context = self.get_context(monthly_peak)
        peak_context_reason = self.format_context_reason(peak_context)
        car_arbitrage_power = (
            self._car_arbitrage_power_provider(ctx)
            if car_charging_allowed and not car_solar_only
            else 0
        )

        min_threshold = self._settings.min_car_charging_threshold
        planned_car_session = car_charging_allowed and charger_limit > 0
        significant_car_charging = car_charging_power > min_threshold
        active_or_planned_car_charging = significant_car_charging or planned_car_session
        arbitrage_mode_export_active = ctx.arbitrage_mode_export_active
        car_draws_from_grid = significant_car_charging and car_grid_import_allowed
        solar_only_note = (
            "Solar-only car charging detected - car grid import blocked"
            if active_or_planned_car_charging and car_solar_only
            else None
        )
        # The peak cap follows the measured monthly peak and may exceed what the
        # connection is configured for, so the connection limit always wins.
        max_setpoint = min(
            peak_context.effective_max_setpoint, self.get_max_grid_power()
        )

        # What the car may take: never more than the charger is allowed.
        car_power = (
            min(car_charging_power, charger_limit)
            if charger_limit > 0
            else car_charging_power
        )
        if average_soc is None:
            return self._without_battery_level(
                ctx,
                car_power if car_draws_from_grid else 0,
                max_setpoint,
                peak_context_reason,
                solar_only_note,
            )

        grid_setpoint_parts: list[str] = []
        car_grid_need = 0
        car_battery_need = 0
        arbitrage_mode_export_power = ctx.arbitrage_mode_export_power

        if significant_car_charging and car_charging_allowed:
            car_available_solar = ctx.allocated_car_solar
            residual_car_need = max(0.0, car_power - car_available_solar)
            car_battery_need = min(residual_car_need, car_arbitrage_power)
            residual_car_need = max(0.0, residual_car_need - car_battery_need)
            if car_solar_only:
                car_battery_need = 0
            if car_grid_import_allowed and not car_solar_only:
                car_grid_need = max(0, min(residual_car_need, max_setpoint))
            if car_grid_need > 0:
                grid_setpoint_parts.append(f"car pulling {int(car_grid_need)}W")
            if car_battery_need > 0:
                grid_setpoint_parts.append(
                    f"battery supplying car {int(car_battery_need)}W"
                )

        battery_grid_need = 0
        if arbitrage_mode_export_active and arbitrage_mode_export_power > 0:
            remaining_export_power = max(
                0, arbitrage_mode_export_power - int(car_battery_need)
            )
            if remaining_export_power > 0:
                battery_grid_need = -min(
                    remaining_export_power,
                    self._settings.max_battery_power,
                    self.get_max_grid_power(),
                )
                grid_setpoint_parts.append(
                    f"battery exporting {int(abs(battery_grid_need))}W"
                )
        elif battery_grid_charging:
            remaining_capacity = max(0, max_setpoint - car_grid_need)
            if ctx.negative_buy_mode_active:
                requested_import = ctx.negative_buy_import_power or max_setpoint
                battery_grid_need = min(
                    remaining_capacity,
                    requested_import,
                    self.get_max_grid_power(),
                )
                if battery_grid_need > 0:
                    grid_setpoint_parts.append(
                        f"negative-buy import budget {int(battery_grid_need)}W"
                    )
            else:
                max_battery_power = self._settings.max_battery_power
                battery_grid_need = min(remaining_capacity, max_battery_power)
                if battery_grid_need > 0:
                    grid_setpoint_parts.append(
                        f"battery charging {int(battery_grid_need)}W"
                    )

        reserve_hold = (
            getattr(ctx, "battery_reserve_hold", False)
            and not battery_grid_charging
            and not arbitrage_mode_export_active
        )
        if reserve_hold:
            # Import what the house uses, up to the limit. The battery then rests
            # and only supplies what exceeds the limit: the peak.
            house_need = self._steady_hold(reserve_hold_load_w(ctx))
            battery_grid_need = int(
                min(house_need, max(0, max_setpoint - car_grid_need))
            )
            if battery_grid_need > 0:
                grid_setpoint_parts.append(
                    f"house {battery_grid_need}W while the battery rests"
                    if ctx.smart_charge_plan.get("rest")
                    else f"house {battery_grid_need}W to keep the battery reserve"
                )

        grid_setpoint = car_grid_need + battery_grid_need
        if grid_setpoint > 0:
            max_grid_power = self.get_max_grid_power()
            grid_setpoint = min(grid_setpoint, max_setpoint, max_grid_power)

        import_permitted = car_draws_from_grid or battery_grid_charging or reserve_hold
        export_permitted = arbitrage_mode_export_active
        gate_reason: str | None = None
        if grid_setpoint > 0 and not import_permitted:
            gate_reason = (
                "Grid import blocked - neither car nor battery charging authorised"
            )
            _LOGGER.info(
                "Grid setpoint safety net clamped %dW import to 0 "
                "(car_grid_need=%d, battery_grid_need=%d, "
                "significant_car_charging=%s, car_grid_import_allowed=%s, "
                "battery_grid_charging=%s)",
                int(grid_setpoint),
                int(car_grid_need),
                int(battery_grid_need),
                significant_car_charging,
                car_grid_import_allowed,
                battery_grid_charging,
            )
            grid_setpoint = 0
            car_grid_need = 0
            battery_grid_need = 0
            grid_setpoint_parts = []
        elif grid_setpoint < 0 and not export_permitted:
            gate_reason = "Grid export blocked - arbitrage mode not active"
            _LOGGER.info(
                "Grid setpoint safety net clamped %dW export to 0 "
                "(battery_grid_need=%d, arbitrage_mode_active=%s, "
                "arbitrage_mode_export_power=%d)",
                int(grid_setpoint),
                int(battery_grid_need),
                ctx.arbitrage_mode_active,
                arbitrage_mode_export_power,
            )
            grid_setpoint = 0
            car_grid_need = 0
            battery_grid_need = 0
            grid_setpoint_parts = []

        components_text = " + ".join(grid_setpoint_parts)
        selling = ctx.arbitrage_mode_reason or "Arbitrage mode active"
        if gate_reason is not None:
            reason = f"{gate_reason} | {peak_context_reason}"
        elif not grid_setpoint_parts:
            reason = f"No grid charging needed | {peak_context_reason}"
        elif arbitrage_mode_export_active and battery_grid_need < 0:
            if grid_setpoint < 0:
                reason = (
                    f"Grid export scheduled for {components_text} = "
                    f"{int(abs(grid_setpoint))}W export | {selling}"
                )
            elif grid_setpoint == 0:
                reason = (
                    "Battery export fully offset by local EV load "
                    f"({components_text}) | {selling}"
                )
            else:
                reason = (
                    f"Battery export netted against local EV load ({components_text}) = "
                    f"{int(grid_setpoint)}W import | {peak_context_reason}"
                )
        else:
            total = f" = {int(grid_setpoint)}W" if len(grid_setpoint_parts) > 1 else ""
            reason = (
                f"Grid import reserved for {components_text}{total}"
                f" | {peak_context_reason}"
            )
        if solar_only_note:
            reason = f"{reason} | {solar_only_note}"

        return {
            "grid_setpoint": int(grid_setpoint),
            "grid_setpoint_reason": reason,
            "grid_components": {
                "battery": int(battery_grid_need),
                "car": int(car_grid_need),
            },
        }

    def _without_battery_level(
        self,
        ctx: "CycleContext",
        car_power: float,
        max_setpoint: int,
        peak_reason: str,
        solar_only_note: str | None,
    ) -> dict[str, Any]:
        """Feed the car, and use power that is paid for; buy nothing else."""
        # A choice by hand clears battery_grid_charging and must also win here.
        paid = ctx.negative_buy_mode_active and ctx.battery_grid_charging
        car = int(min(car_power, max_setpoint))
        battery = 0
        if paid:
            budget = ctx.negative_buy_import_power or max_setpoint
            battery = int(min(max(0, max_setpoint - car), budget))

        parts = [f"car pulling {car}W"] if car > 0 or (car_power and not paid) else []
        if battery > 0:
            parts.append(f"negative-buy import budget {battery}W")
        reason = "Battery data unavailable - "
        if parts:
            reason += f"grid import reserved for {' + '.join(parts)}"
            reason += f" = {car + battery}W" if paid else ""
        else:
            reason += "no grid power allocated"
        reason += f" | {peak_reason}"
        if paid and solar_only_note:
            reason += f" | {solar_only_note}"
        return {
            "grid_setpoint": car + battery,
            "grid_setpoint_reason": reason,
            "grid_components": {"battery": battery, "car": car},
        }
