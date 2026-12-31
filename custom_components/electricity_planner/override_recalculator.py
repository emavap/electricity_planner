"""Calculate again after a choice by hand.

What is forced or typed changes the charger limit and the grid power as well.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from .const import (
    CONF_MAIN_BREAKER_LIMIT,
    DEFAULT_MAIN_BREAKER_LIMIT,
    PHASE_MODE_THREE,
)
from .convert import optional_float
from .phase_distributor import PhaseDistributor

if TYPE_CHECKING:
    from .decision_engine import ChargingDecisionEngine, CycleContext

_LOGGER = logging.getLogger(__name__)


def _part(decision: dict[str, Any], key: str) -> dict[str, Any]:
    value = decision.get(key)
    return value if isinstance(value, dict) else {}


class OverrideRecalculator:
    """Refresh dependent fields after manual overrides are applied."""

    def __init__(self, engine: "ChargingDecisionEngine") -> None:
        self._engine = engine

    @property
    def _settings(self):
        return self._engine._settings

    def _context(self, decision: dict[str, Any], data: dict[str, Any]) -> CycleContext:
        """Return a snapshot of ``data`` with the analysis of this decision."""
        from .decision_engine import CycleContext

        return CycleContext.from_data(
            data,
            self._settings,
            _part(decision, "battery_analysis"),
            _part(decision, "price_analysis"),
            _part(decision, "power_analysis"),
            _part(decision, "power_allocation"),
        )

    def normalize_car_override_state(self, data: dict[str, Any]) -> None:
        """Reset derived car charging flags after a manual ON/OFF override."""
        data["car_solar_only"] = False
        data["car_grid_import_allowed"] = bool(data.get("car_grid_charging", False))

    def normalize_grid_components(
        self,
        decision: dict[str, Any],
        ctx: "CycleContext | None" = None,
    ) -> dict[str, int]:
        """Return a battery/car split consistent with the current grid setpoint."""
        if ctx is None:
            ctx = self._context(decision, decision)

        total_grid_setpoint = int(optional_float(decision.get("grid_setpoint")) or 0)
        if total_grid_setpoint == 0:
            return {"battery": 0, "car": 0}

        grid_components = decision.get("grid_components")
        raw_battery = None
        raw_car = None
        if isinstance(grid_components, dict):
            raw_battery = optional_float(grid_components.get("battery"))
            raw_car = optional_float(grid_components.get("car"))

        if total_grid_setpoint > 0:
            weights: dict[str, float] = {}
            if raw_battery is not None and raw_battery > 0:
                weights["battery"] = raw_battery
            if raw_car is not None and raw_car > 0:
                weights["car"] = raw_car

            if weights:
                allocations = PhaseDistributor.distribute_quantity(
                    total_grid_setpoint,
                    list(weights),
                    weights,
                )
                return {
                    "battery": int(allocations.get("battery", 0)),
                    "car": int(allocations.get("car", 0)),
                }

            if ctx.car_grid_charging:
                car = total_grid_setpoint
                if ctx.battery_grid_charging:
                    car = min(ctx.charger_limit, total_grid_setpoint)
                return {"battery": total_grid_setpoint - car, "car": car}

        return {"battery": total_grid_setpoint, "car": 0}

    @staticmethod
    def format_manual_grid_setpoint_reason(
        decision: dict[str, Any],
        grid_components: dict[str, int],
    ) -> str:
        """Describe the effective split of a manual grid-setpoint override."""
        manual_reason = (
            decision.get("manual_overrides", {})
            .get("grid_setpoint", {})
            .get("reason", "Manual grid setpoint override")
        )
        total_setpoint = int(optional_float(decision.get("grid_setpoint")) or 0)
        battery_component = int(grid_components.get("battery", 0))
        car_component = int(grid_components.get("car", 0))

        if total_setpoint < 0:
            direction = f"{abs(total_setpoint)}W export"
        elif total_setpoint > 0:
            direction = f"{total_setpoint}W import"
        else:
            direction = "0W neutral flow"

        info = decision.get("manual_overrides", {}).get("grid_setpoint", {})
        limited = (
            f" | typed {info['value']}W limited to {info['limited_to']}W"
            if "limited_to" in info
            else ""
        )

        return (
            f"Manual override: {manual_reason} "
            f"({direction}; battery {battery_component}W, car {car_component}W)"
            f"{limited}"
        )

    def _limit_typed_car_power(
        self,
        decision: dict[str, Any],
        combined_data: dict[str, Any],
        price_analysis: dict[str, Any],
        battery_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        ctx: "CycleContext",
    ) -> None:
        """Keep typed car watts inside the limits that always apply."""
        typed = int(optional_float(decision.get("charger_limit")) or 0)
        if ctx.car_grid_charging:
            limit = self._engine._calculate_charger_limit(
                price_analysis,
                battery_analysis,
                power_allocation,
                combined_data,
                ctx=ctx,
            )["charger_limit"]
        else:
            limit = self._engine.grid_charge_limit(ctx.monthly_grid_peak) + int(
                max(0.0, ctx.solar_production)
            )
        if typed <= 0:
            self._engine._charger_limit.refuse()
        limit = max(0, min(int(limit), int(self._settings.max_car_power)))
        self._apply_limit("charger_limit", typed, min(typed, limit), decision)
        combined_data["charger_limit"] = decision["charger_limit"]

    def _limit_typed_grid_power(
        self, decision: dict[str, Any], combined_data: dict[str, Any]
    ) -> None:
        """Keep typed grid watts inside the import limit and the connection."""
        typed = int(optional_float(decision.get("grid_setpoint")) or 0)
        highest = self._engine.grid_charge_limit(combined_data.get("monthly_grid_peak"))
        lowest = -self._engine._grid_setpoint.get_max_grid_power()
        self._apply_limit(
            "grid_setpoint", typed, max(lowest, min(typed, highest)), decision
        )
        combined_data["grid_setpoint"] = decision["grid_setpoint"]

    @staticmethod
    def _apply_limit(
        key: str, typed: int, allowed: int, decision: dict[str, Any]
    ) -> None:
        if allowed == typed:
            return
        decision[key] = allowed
        note = f"typed {typed}W limited to {allowed}W"
        reason_key = f"{key}_reason"
        decision[reason_key] = f"{decision.get(reason_key) or ''} | {note}".lstrip(" |")
        info = (decision.get("manual_overrides") or {}).get(key)
        if info is not None:
            info["limited_to"] = allowed

    def recalculate_after_override(
        self,
        baseline_data: dict[str, Any],
        decision: dict[str, Any],
        override_targets: set[str],
    ) -> dict[str, Any]:
        """Refresh the power limits; what is forced stays below the main breaker."""
        if override_targets.intersection({"battery_grid_charging", "grid_setpoint"}):
            self._engine.strategy_manager.reset_solar_priority()

        by_hand = override_targets & {"charger_limit", "grid_setpoint"} or any(
            decision.get(key) for key in override_targets
        )
        grid = self._engine._grid_setpoint
        if by_hand:
            grid.breaker_limit = int(
                self._engine.config.get(
                    CONF_MAIN_BREAKER_LIMIT, DEFAULT_MAIN_BREAKER_LIMIT
                )
            )
        try:
            return self._recalculate(baseline_data, decision, override_targets)
        finally:
            grid.breaker_limit = None

    def _recalculate(
        self,
        baseline_data: dict[str, Any],
        decision: dict[str, Any],
        override_targets: set[str],
    ) -> dict[str, Any]:
        """Refresh dependent power limits after manual overrides adjust charging flags."""
        if not override_targets:
            return decision

        price_analysis = _part(decision, "price_analysis")
        battery_analysis = _part(decision, "battery_analysis")
        power_allocation = _part(decision, "power_allocation")

        combined_data = {**(baseline_data or {}), **decision}

        if "car_grid_charging" in override_targets:
            self.normalize_car_override_state(decision)
            self.normalize_car_override_state(combined_data)

        # When the user force-enables battery grid charging the arbitrage export
        # window must not dominate.  Clear the arbitrage flags so that
        # _calculate_grid_setpoint follows the charging path instead of the
        # export path.
        if "battery_grid_charging" in override_targets and decision.get(
            "battery_grid_charging"
        ):
            combined_data["arbitrage_mode_active"] = False
            combined_data["arbitrage_mode_export_power"] = 0

        if decision.get("forced_during_reserve_hold"):
            combined_data["battery_reserve_hold"] = True
        plan = combined_data.get("smart_charge_plan") or {}
        if (
            "battery_grid_charging" in override_targets
            and not decision.get("battery_grid_charging")
            and not combined_data.get("arbitrage_mode_active")
            and plan.get("hold")
        ):
            # "Do not charge" is about buying for the battery. The reserve for load
            # peaks still counts: the grid then feeds the house.
            decision["battery_reserve_hold"] = True
            combined_data["battery_reserve_hold"] = True
            decision["battery_grid_charging_reason"] = (
                f"{decision.get('battery_grid_charging_reason')}; {plan['hold_reason']}"
            )

        ctx = self._context(decision, combined_data)

        # An EV force-ON override must not defeat the arbitrage breaker guard:
        # battery-arbitrage power already supplies the car, so reserving extra
        # grid power would combine battery discharge with grid draw.
        if (
            "car_grid_charging" in override_targets
            and decision.get("car_grid_charging")
            and ctx.car_arbitrage_power > 0
        ):
            decision["car_grid_import_allowed"] = False
            combined_data["car_grid_import_allowed"] = False
            ctx = self._context(decision, combined_data)

        # The last word about the car counts for its five minutes of room.
        if ctx.car_grid_charging and ctx.car_grid_import_allowed:
            self._engine._charger_limit.allow_after_all()
        elif "car_grid_charging" in override_targets:
            self._engine._charger_limit.refuse()

        if "charger_limit" in override_targets:
            self._limit_typed_car_power(
                decision,
                combined_data,
                price_analysis,
                battery_analysis,
                power_allocation,
                ctx,
            )
            ctx = self._context(decision, combined_data)
        if "grid_setpoint" in override_targets:
            self._limit_typed_grid_power(decision, combined_data)

        if "charger_limit" not in override_targets and override_targets.intersection(
            {"battery_grid_charging", "car_grid_charging"}
        ):
            charger_limit_decision = self._engine._calculate_charger_limit(
                price_analysis,
                battery_analysis,
                power_allocation,
                combined_data,
                ctx=ctx,
            )
            decision.update(charger_limit_decision)
            combined_data.update(charger_limit_decision)
            ctx = self._context(decision, combined_data)

        if (
            override_targets & {"car_grid_charging", "charger_limit"}
            and decision.get("car_grid_charging")
            and not decision.get("charger_limit")
        ):
            # The charger reads "allowed, 0 W" as "keep the present power".
            for values in (decision, combined_data):
                values["car_grid_charging"] = False
                values["car_grid_import_allowed"] = False
            decision["car_grid_charging_reason"] = (
                f"{decision.get('car_grid_charging_reason') or ''} | "
                "no power for the car: stopped"
            ).lstrip(" |")
            ctx = self._context(decision, combined_data)

        if "grid_setpoint" in override_targets:
            normalized_grid_components = self.normalize_grid_components(decision, ctx)
            decision["grid_components"] = normalized_grid_components
            combined_data["grid_components"] = normalized_grid_components
            grid_setpoint_value = optional_float(decision.get("grid_setpoint"))
            if grid_setpoint_value is not None and grid_setpoint_value < 0:
                # Manual export overrides cannot coexist with a charging binary;
                # use a true float comparison so values in (-1, 0) still suppress
                # the charge flag (int() truncates toward zero).
                decision["battery_grid_charging"] = False
                combined_data["battery_grid_charging"] = False
            decision["grid_setpoint_reason"] = self.format_manual_grid_setpoint_reason(
                decision,
                normalized_grid_components,
            )
            combined_data["grid_setpoint_reason"] = decision["grid_setpoint_reason"]

        if "grid_setpoint" not in override_targets and override_targets.intersection(
            {"battery_grid_charging", "car_grid_charging", "charger_limit"}
        ):
            charger_limit = decision.get("charger_limit", 0)
            grid_setpoint_decision = self._engine._calculate_grid_setpoint(
                price_analysis,
                battery_analysis,
                power_allocation,
                combined_data,
                charger_limit,
                ctx=ctx,
            )
            decision.update(grid_setpoint_decision)
            combined_data.update(grid_setpoint_decision)

        # Boolean car overrides still use the calculated charger cap, so they
        # must pass through the same opt-in live P1 feedback as automatic car
        # charging. A numeric charger-limit override is intentionally excluded:
        # that value is an explicit user cap and must remain authoritative.
        if (
            "car_grid_charging" in override_targets
            and "charger_limit" not in override_targets
        ):
            # The cap of the previous update, not the one the automatic decision
            # (perhaps "no car") just reset. Otherwise the limit jumps up and down.
            previous_cap = {
                key: baseline_data.get(key)
                for key in (
                    "grid_tracking_charger_limit",
                    "grid_tracking_last_adjustment",
                    "grid_tracking_waiting_for_application",
                )
            }
            feedback_ctx = self._context(decision, {**combined_data, **previous_cap})
            feedback_decision = (
                self._engine._charger_limit.apply_negative_import_feedback(
                    decision, feedback_ctx
                )
            )
            decision.update(feedback_decision)
            if (
                self._engine.stop_car_without_room(decision, feedback_ctx)
                and "grid_setpoint" not in override_targets
            ):
                combined_data.update(decision)
                decision.update(
                    self._engine._calculate_grid_setpoint(
                        price_analysis,
                        battery_analysis,
                        power_allocation,
                        combined_data,
                        0,
                        ctx=self._context(decision, combined_data),
                    )
                )
            combined_data.update(decision)

        if combined_data.get("phase_mode") == PHASE_MODE_THREE and combined_data.get(
            "phase_details"
        ):
            decision["phase_results"] = self._engine._distribute_phase_decisions(
                decision, combined_data
            )

        return decision
