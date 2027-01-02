"""Decide whether the battery charges from the grid.

First what always stops or starts it, then the smart plan, then the strategies. A
charge that has just started goes on for some minutes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .const import DEFAULT_MAX_SOC

if TYPE_CHECKING:
    from .decision_engine import CycleContext, EngineSettings
    from .strategies import StrategyManager

_MIN_BATTERY_ON_HOLD_SECONDS = 5 * 60
# An emergency charge goes on until this far above its limit, so it does not switch
# on and off with every step of the battery level.
_EMERGENCY_MARGIN_SOC = 3.0


class BatteryChargingDecisionCalculator:
    """Decide battery grid-charging using strategy pattern with hysteresis."""

    def __init__(
        self,
        settings: "EngineSettings",
        strategy_manager: "StrategyManager",
        config: dict[str, Any],
    ) -> None:
        self._settings = settings
        self._strategy_manager = strategy_manager
        self._config = config
        self._emergency = False

    def refresh(self, settings: "EngineSettings", config: dict[str, Any]) -> None:
        self._settings = settings
        self._config = config

    def decide(
        self,
        price_analysis: dict[str, Any],
        battery_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        power_analysis: dict[str, Any],
        time_context: dict[str, Any],
        ctx: "CycleContext",
    ) -> dict[str, Any]:
        """Decide on grid charging and on keeping the reserve for load peaks."""
        decision = self._decide_charging(
            price_analysis,
            battery_analysis,
            power_allocation,
            power_analysis,
            time_context,
            ctx,
        )
        plan = getattr(ctx, "smart_charge_plan", None) or {}
        if (
            "battery_reserve_hold" not in decision
            and not decision["battery_grid_charging"]
            and not ctx.arbitrage_mode_export_active
            and plan.get("hold")
        ):
            # Without a smart plan the reserve counts just the same.
            decision["battery_reserve_hold"] = True
            decision["battery_grid_charging_reason"] = (
                f"{decision['battery_grid_charging_reason']}; {plan['hold_reason']}"
            )
        return decision

    def _no_charging(self, reason: str) -> dict[str, Any]:
        """Decide before the strategies; they do not see this moment."""
        self._strategy_manager.reset_solar_priority()
        return {
            "battery_grid_charging": False,
            "battery_grid_charging_reason": reason,
            "strategy_trace": [],
        }

    def _emergency_limit(self, average_soc: float | None, ctx: "CycleContext") -> float:
        """Return the emergency limit, with a margin while such a charge runs."""
        limit = self._settings.emergency_soc_threshold
        if average_soc is None:
            return limit
        going_on = self._emergency and ctx.previous_battery_grid_charging
        if going_on:
            limit += _EMERGENCY_MARGIN_SOC
        self._emergency = average_soc <= limit
        return limit

    def _decide_charging(
        self,
        price_analysis: dict[str, Any],
        battery_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        power_analysis: dict[str, Any],
        time_context: dict[str, Any],
        ctx: "CycleContext",
    ) -> dict[str, Any]:
        # Active arbitrage export is a hard automatic stop for the battery
        # automation binary. It must run before Negative Arbitrage Buy because
        # the grid-setpoint path also gives active export priority when both
        # runtime plans overlap.
        if ctx.arbitrage_mode_export_active:
            reason = (
                f"Arbitrage export active ({ctx.arbitrage_mode_export_power}W) - "
                "battery grid charging suppressed"
            )
            guard = {
                "strategy": "ArbitrageExportGuard",
                "priority": 0,
                "should_charge": False,
                "reason": reason,
            }
            return {**self._no_charging(reason), "strategy_trace": [guard]}

        # Negative Arbitrage Buy is price-triggered by the planner. Once active,
        # request grid import even if the battery is already at a normal SOC
        # ceiling; the downstream inverter/battery system decides where that
        # imported power can go.
        if ctx.negative_buy_mode_active:
            price = ctx.current_price
            price_text = f"{price:.3f}€/kWh" if price is not None else "n/a"
            return {
                **self._no_charging(
                    f"Negative Arbitrage Buy active at {price_text} - "
                    "requesting grid import"
                ),
                "battery_grid_charging": True,
            }

        # The grid setpoint charges the main battery. When its level is unknown
        # (longer than the hold of the last reading), another battery's level says
        # nothing about it, so nothing is charged: not cheaply, not as an emergency.
        if self._settings.battery_capacities and ctx.main_battery_missing:
            return self._no_charging(
                "Main battery level unavailable - no grid charging"
            )

        # A level that is clearly wrong is as bad as none.
        if wrong := getattr(ctx, "main_battery_wrong", None):
            level = "unknown" if wrong["level"] is None else f"{wrong['level']:.0f}%"
            if wrong["second"] is not None:
                level += f" against {wrong['second']:.0f}% of the second reading"
            return self._no_charging(
                f"Main battery level is clearly wrong ({level}) - no grid charging"
            )

        if battery_analysis.get("batteries_count", 0) == 0:
            return self._no_charging("No battery entities configured")

        if not battery_analysis.get("batteries_available", True):
            return self._no_charging(
                battery_analysis.get(
                    "validation_status",
                    "Battery data unavailable",
                )
            )

        emergency = self._emergency_limit(battery_analysis.get("average_soc"), ctx)
        smart = self._decide_smart(battery_analysis, power_allocation, ctx, emergency)
        if smart is not None:
            return smart

        if battery_analysis.get("batteries_full"):
            max_threshold = battery_analysis.get("max_soc_threshold", DEFAULT_MAX_SOC)
            average_soc = battery_analysis.get("average_soc", 0)
            return self._no_charging(
                f"Battery average SOC {average_soc:.0f}% ≥ {max_threshold}% threshold"
            )

        if not ctx.has_price_data:
            return self._no_charging("No price data available")

        significant_solar = power_analysis.get("significant_solar_surplus", False)
        solar_surplus = power_analysis.get("solar_surplus", 0)
        average_soc = battery_analysis.get("average_soc")
        surplus_block_soc = self._settings.max_soc_threshold_solar

        if (
            significant_solar
            and average_soc is not None
            and average_soc >= surplus_block_soc
        ):
            return self._no_charging(
                f"Significant solar surplus ({solar_surplus:.0f}W) available - "
                f"SOC {average_soc:.0f}% ≥ {surplus_block_soc}% so waiting for free solar "
                f"(also at a low price)"
            )

        context = {
            "price_analysis": price_analysis,
            "battery_analysis": battery_analysis,
            "power_allocation": power_allocation,
            "power_analysis": power_analysis,
            "time_context": time_context,
            "config": self._config,
            "settings": self._settings,
            "battery_stable_threshold": ctx.battery_stable_threshold,
            "battery_forecast_prices": ctx.battery_forecast_prices,
            "battery_soc_readings": ctx.battery_soc,
            "battery_capacities": dict(self._settings.battery_capacities or {}),
            "previous_battery_grid_charging": ctx.previous_battery_grid_charging,
            "effective_threshold": ctx.effective_battery_price_threshold,
            "soc_price_multiplier": ctx.soc_price_multiplier,
            "threshold_relaxed": ctx.threshold_relaxed,
            "emergency_limit": emergency,
        }

        should_charge, reason = self._strategy_manager.evaluate(context)
        trace = self._strategy_manager.get_last_trace()

        return self._apply_on_hold(
            {
                "battery_grid_charging": should_charge,
                "battery_grid_charging_reason": reason,
                "strategy_trace": trace,
            },
            ctx,
        )

    def _decide_smart(
        self,
        battery_analysis: dict[str, Any],
        power_allocation: dict[str, Any],
        ctx: "CycleContext",
        emergency_limit: float,
    ) -> dict[str, Any] | None:
        """Return the smart plan's decision, or None to use the strategies.

        The plan replaces the price threshold, the SOC ceilings and the
        strategies. It has its own ceiling for the battery it charges. A
        critically low battery is still handled by the emergency rule.
        """
        plan = getattr(ctx, "smart_charge_plan", None) or {}
        if not plan.get("available") or not ctx.has_price_data:
            return None
        average_soc = battery_analysis.get("average_soc")
        if average_soc is None or average_soc <= emergency_limit:
            return None

        # The solar check needs an unbroken series of samples to tell sustained sun
        # from passing clouds, so it runs every cycle.
        solar_reason = self._strategy_manager.solar_takeover(
            {
                "power_allocation": power_allocation,
                # The smart plan has its own ceiling; the sunny limit does not apply.
                "battery_analysis": {
                    **battery_analysis,
                    "sunny_day_grid_limit_active": False,
                },
                "config": self._config,
                "settings": self._settings,
            }
        )
        charge = bool(plan.get("charge"))
        reason = plan.get("reason") or "Smart grid charging"
        if charge and solar_reason:
            charge = False
            reason = f"Smart: {solar_reason}"
        hold = bool(plan.get("hold")) and not charge
        if hold:
            reason = f"{reason}; {plan['hold_reason']}"
        rest = bool(plan.get("rest")) and not charge and not hold
        return {
            "battery_grid_charging": charge,
            "battery_grid_charging_reason": reason,
            # A rest is carried out as the reserve hold.
            "battery_reserve_hold": hold or rest,
            **({"battery_rest": True} if rest else {}),
            "strategy_trace": [
                {
                    "strategy": "SmartGridCharging",
                    "priority": 0,
                    "should_charge": charge,
                    "reason": reason,
                }
            ],
        }

    @staticmethod
    def _apply_on_hold(
        decision: dict[str, Any],
        ctx: "CycleContext",
    ) -> dict[str, Any]:
        """Avoid rapid ON->OFF cycling while the price remains acceptable.

        When an ON state was entered at a given price threshold, hold ON for
        up to ``_MIN_BATTERY_ON_HOLD_SECONDS`` while ``current_price`` stays
        at or below the **current** effective battery price threshold
        (base × SOC multiplier).

        The threshold is the present one, not the one of the start: the hold must
        end when the limit under it changes.
        """
        if decision.get("battery_grid_charging"):
            return decision

        if not ctx.previous_battery_grid_charging:
            return decision

        trace = list(decision.get("strategy_trace") or [])
        # SolarPriorityStrategy is wired at priority 1 with a non-empty reason
        # only when solar has actually taken over; that is a legitimate
        # OFF transition and must not be held.
        if any(entry.get("priority") == 1 and entry.get("reason") for entry in trace):
            return decision

        state_age = ctx.battery_grid_charging_state_age_seconds
        if state_age is None or state_age >= _MIN_BATTERY_ON_HOLD_SECONDS:
            return decision

        current_price = ctx.current_price
        if current_price is None:
            return decision

        hold_threshold = ctx.effective_battery_price_threshold

        if current_price > hold_threshold:
            return decision

        remaining_seconds = max(0, int(_MIN_BATTERY_ON_HOLD_SECONDS - state_age))
        reason = (
            decision.get("battery_grid_charging_reason") or "automatic decision changed"
        )
        held = dict(decision)
        held["battery_grid_charging"] = True
        held["battery_grid_charging_reason"] = (
            "Continuing battery grid charging briefly to avoid rapid cycling "
            f"({remaining_seconds}s hold remaining, effective threshold "
            f"{hold_threshold:.3f}€/kWh); next automatic result: {reason}"
        )
        trace.append(
            {
                "strategy": "BatteryOnHold",
                "priority": 997,
                "should_charge": True,
                "reason": held["battery_grid_charging_reason"],
            }
        )
        held["strategy_trace"] = trace
        return held
