"""How much power the car may take.

From the sun, the grid and the battery, below the import limit, and lower after a
high import.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import DEFAULT_MAX_SOC
from .defaults import DEFAULT_SYSTEM_LIMITS
from .grid_setpoint import reserve_hold_load_w
from .grid_signs import sensor_grid_to_planner_power

if TYPE_CHECKING:
    from .decision_engine import CycleContext, EngineSettings
    from .grid_setpoint import GridSetpointCalculator

_LOGGER = logging.getLogger(__name__)

_GRID_TRACKING_DEADBAND_W = 500
_GRID_TRACKING_RELEASE_STEP_W = 250
_GRID_TRACKING_SETTLE_WINDOW = 180
_GRID_TRACKING_APPLICATION_TOLERANCE_W = 250
# Per phase: a charger cannot give less than 6 A.
_LEAST_CHARGER_W = 1400
# Without room the car starts again only with this much more, for this long: the house
# load jumps all the time, and a charger must not follow that.
_START_AGAIN_W = 500
_START_AGAIN_AFTER = timedelta(minutes=5)
# Room that was not looked at for longer proves nothing.
_LONGEST_GAP = timedelta(minutes=2)
_SHARING_MARGIN_SOC = 3.0


def _nothing(reason: str) -> dict[str, Any]:
    return {"charger_limit": 0, "charger_limit_reason": reason}


class ChargerLimitCalculator:
    """Compute advertised EV charger power limit for the cycle."""

    def __init__(
        self,
        settings: "EngineSettings",
        grid_setpoint: "GridSetpointCalculator",
    ) -> None:
        self._settings = settings
        self._grid_setpoint = grid_setpoint
        self._sharing = False
        # After a restart it is not known whether the car was stopped.
        self._no_room = True
        self._room_since: datetime | None = None
        self._room_seen: datetime | None = None
        # Where the five minutes stood before the last "no", see allow_after_all().
        self._room_before: datetime | None = None

    def refresh(self, settings: "EngineSettings") -> None:
        self._settings = settings

    def _get_grid_allowance(self, monthly_peak: float | None) -> int:
        """Return the import budget: the peak cap, never above the connection."""
        return min(
            self._grid_setpoint.get_safe_setpoint(monthly_peak),
            self._grid_setpoint.get_max_grid_power(),
        )

    def _car_allowance(self, ctx: "CycleContext") -> int:
        """Return the import budget for the car.

        Without its main battery the grid also supplies the house, so the car gets
        what is left. When the house load is not known, nothing is.
        """
        allowance = self._get_grid_allowance(ctx.monthly_grid_peak)
        if not ctx.main_battery_missing:
            return allowance
        if not ctx.house_known:
            return 0
        house = max(0.0, ctx.house_consumption - ctx.solar_production)
        return max(0, allowance - int(house))

    @staticmethod
    def format_power_sources(sources: list[tuple[float, str]]) -> str:
        parts = [f"{int(amount)}W {label}" for amount, label in sources if amount > 0]
        if not parts:
            parts.append("0W available")
        return " + ".join(parts)

    def get_car_arbitrage_power(self, ctx: "CycleContext") -> int:
        return ctx.car_arbitrage_power

    def get_arbitrage_reserve_soc(self, ctx: "CycleContext") -> float:
        return ctx.arbitrage_mode_reserve_soc

    def apply_peak_import_limit(
        self,
        result: dict[str, Any],
        ctx: "CycleContext",
        *,
        non_grid_floor: float = 0.0,
    ) -> dict[str, Any]:
        if not ctx.car_peak_limited:
            return result

        limit = result.get("charger_limit", 0)
        if limit <= 0:
            return result

        preserved = max(0, min(int(non_grid_floor), limit))
        grid_portion = limit - preserved
        reduced_limit = preserved + grid_portion // 2

        if reduced_limit >= limit:
            return result

        existing_reason = result.get("charger_limit_reason", "")
        peak_reason = f"Peak import exceeded - reduced to {reduced_limit}W for 15min"

        result["charger_limit"] = reduced_limit
        result["charger_limit_reason"] = (
            f"{existing_reason} | {peak_reason}" if existing_reason else peak_reason
        )

        _LOGGER.info(
            "Peak import protection: reducing charger limit from %dW to %dW (preserved non-grid %dW)",
            limit,
            reduced_limit,
            preserved,
        )
        return result

    def _limited(
        self, ctx: "CycleContext", limit: float, reason: str, non_grid: float
    ) -> dict[str, Any]:
        """Return a limit, lower while the import is above the month peak."""
        return self.apply_peak_import_limit(
            {"charger_limit": int(limit), "charger_limit_reason": reason},
            ctx,
            non_grid_floor=non_grid,
        )

    def apply_negative_import_feedback(
        self, result: dict[str, Any], ctx: "CycleContext"
    ) -> dict[str, Any]:
        """Reduce the EV cap when a negative-is-import P1 exceeds its target."""
        limit = int(result.get("charger_limit", 0))
        base_limit = limit
        target = int(result.get("grid_setpoint", 0))
        previous_cap = ctx.grid_tracking_charger_limit
        if (
            not self._settings.grid_import_negative_feedback
            or not ctx.car_grid_charging
            or limit <= 0
        ):
            result["grid_tracking_charger_limit"] = None
            result["grid_tracking_last_adjustment"] = None
            return result

        # Hold an existing correction during temporary EV power-sensor gaps.
        if previous_cap is not None:
            limit = min(limit, previous_cap)
            result["charger_limit"] = limit
        if (
            ctx.grid_tracking_average_power is None
            or ctx.car_charging_power <= self._settings.min_car_charging_threshold
        ):
            result["grid_tracking_charger_limit"] = previous_cap
            result["grid_tracking_last_adjustment"] = ctx.grid_tracking_last_adjustment
            result["grid_tracking_waiting_for_application"] = (
                ctx.grid_tracking_waiting_for_application
            )
            return result

        # Charger limits are applied asynchronously by Home Assistant.  Hold
        # this cap until measured EV power confirms it took effect.
        if ctx.grid_tracking_waiting_for_application and previous_cap is not None:
            waiting = (
                ctx.car_charging_power
                > previous_cap + _GRID_TRACKING_APPLICATION_TOLERANCE_W
            )
            result["grid_tracking_charger_limit"] = previous_cap
            result["grid_tracking_last_adjustment"] = ctx.grid_tracking_last_adjustment
            if not waiting:
                result["grid_tracking_limit_acknowledged"] = True
            result["grid_tracking_waiting_for_application"] = waiting
            return result

        now = dt_util.utcnow()
        if (
            ctx.grid_tracking_last_adjustment is not None
            and (now - ctx.grid_tracking_last_adjustment).total_seconds()
            < _GRID_TRACKING_SETTLE_WINDOW
        ):
            result["grid_tracking_charger_limit"] = previous_cap
            result["grid_tracking_last_adjustment"] = ctx.grid_tracking_last_adjustment
            return result

        # Convert the averaged raw P1 reading to the Planner target convention
        # before comparing it with the target.  The sign boundary is defined
        # once in grid_signs.py.
        average_grid_power = ctx.grid_tracking_average_power
        excess_import = max(
            0,
            int(
                sensor_grid_to_planner_power(average_grid_power)
                - target
                - _GRID_TRACKING_DEADBAND_W
            ),
        )
        if excess_import:
            # The 500W deadband is the permitted residual import, not an
            # action cap. Remove the measured excess, then wait for the full
            # settle window before taking another measurement.
            tracked_cap = max(0, limit - excess_import)
            result["charger_limit"] = tracked_cap
            result["charger_limit_reason"] = (
                f"{result.get('charger_limit_reason', '')} | Live P1 import "
                f"average {int(abs(average_grid_power))}W exceeds "
                f"{target}W Planner target by {excess_import}W; "
                f"limiting EV to {tracked_cap}W"
            )
        elif previous_cap is not None:
            # The full settle window already passed, so this is a recovered
            # average; release only one small step.
            tracked_cap = min(base_limit, previous_cap + _GRID_TRACKING_RELEASE_STEP_W)
            result["charger_limit"] = tracked_cap
            result["charger_limit_reason"] = (
                f"{result.get('charger_limit_reason', '')} | Live grid target recovered; "
                f"raising EV limit gradually to {tracked_cap}W"
            )
        else:
            tracked_cap = limit

        # Keep a just-released base cap long enough to verify that the
        # physical charger accepted the increase; clear it after that ack.
        result["grid_tracking_charger_limit"] = (
            tracked_cap
            if tracked_cap < base_limit
            or (previous_cap is not None and tracked_cap != previous_cap)
            else None
        )
        result["grid_tracking_last_adjustment"] = now
        result["grid_tracking_waiting_for_application"] = tracked_cap != previous_cap
        return result

    def calculate(
        self,
        battery_analysis: dict[str, Any],
        ctx: "CycleContext",
    ) -> dict[str, Any]:
        """Return the limit; zero when it is less than a charger can do.

        Only while the main battery is missing: otherwise it covers the difference.
        """
        result = self._calculate(battery_analysis, ctx)
        if not ctx.main_battery_missing:
            self._no_room = False
        elif ctx.car_grid_charging and ctx.car_grid_import_allowed:
            self._room_before = None
            limit = result["charger_limit"]
            if self._still_no_room(limit):
                result = _nothing(
                    f"Main battery level missing - {limit}W is free for the car, "
                    f"it needs {self._least}W to go on and "
                    f"{self._enough_to_start}W for 5 minutes to start"
                )
                result["car_room_is_back"] = self._room_since is not None
        elif not getattr(ctx, "car_no_room", False):
            self.refuse()
        return result

    def refuse(self) -> None:
        """The car may not charge now: the five minutes of room start again."""
        self._room_before, self._room_since = self._room_since, None

    def allow_after_all(self) -> None:
        """The owner allows what the automatic decision refused in this update."""
        self._room_since = self._room_since or self._room_before

    @property
    def _least(self) -> int:
        """Return the least power this charger can give."""
        return _LEAST_CHARGER_W * self._settings.car_phases

    @property
    def _enough_to_start(self) -> int:
        """Return the room to start again; the car's own maximum is always enough."""
        least = self._least
        return min(least + _START_AGAIN_W, max(least, self._settings.max_car_power))

    def stop_below_minimum(self, result: dict[str, Any], ctx: "CycleContext") -> None:
        """Stop the car when the meter leaves less than the charger can do."""
        limit = result.get("charger_limit", 0)
        stopped_before = self._no_room and limit == 0
        if ctx.main_battery_missing and limit < self._least and not stopped_before:
            self._no_room, self._room_since = True, None
            result.update(
                _nothing(
                    f"Main battery level missing - the meter leaves {limit}W for the "
                    f"car, it needs {self._least}W"
                )
            )

    def _still_no_room(self, limit: int) -> bool:
        """Stop the car at once, but start it again only when there is room to stay."""
        now = dt_util.utcnow()
        if self._room_seen is None or now - self._room_seen > _LONGEST_GAP:
            self._room_since = None
        self._room_seen = now
        if not self._no_room:
            self._no_room, self._room_since = limit < self._least, None
        elif limit < self._enough_to_start:
            self._room_since = None
        else:
            self._room_since = self._room_since or now
            self._no_room = now - self._room_since < _START_AGAIN_AFTER
        return self._no_room

    def _calculate(
        self,
        battery_analysis: dict[str, Any],
        ctx: "CycleContext",
    ) -> dict[str, Any]:
        car_charging_power = ctx.car_charging_power
        min_threshold = self._settings.min_car_charging_threshold
        car_limit_cap = min(
            self._settings.max_car_power, DEFAULT_SYSTEM_LIMITS.max_car_charger_power
        )
        car_charging_allowed = ctx.car_grid_charging
        car_grid_import_allowed = ctx.car_grid_import_allowed
        car_solar_only = ctx.car_solar_only
        car_arbitrage_power = (
            self.get_car_arbitrage_power(ctx)
            if car_charging_allowed and not car_solar_only
            else 0
        )
        allocated_solar = ctx.allocated_car_solar
        solar_headroom = allocated_solar + ctx.remaining_solar

        if car_charging_power <= min_threshold and not (
            car_charging_allowed or car_solar_only or car_arbitrage_power > 0
        ):
            return _nothing("Car not currently charging")

        if car_solar_only:
            if allocated_solar > 0:
                limit = min(allocated_solar, car_limit_cap)
                return self._limited(
                    ctx,
                    limit,
                    f"Solar-only car charging - limited to allocated solar power ({int(limit)}W), no grid usage",
                    allocated_solar,
                )
            return _nothing("Solar-only mode but no solar available")

        average_soc = battery_analysis.get("average_soc")
        max_soc_threshold = battery_analysis.get("max_soc_threshold", DEFAULT_MAX_SOC)
        arbitrage_reserve_soc = self.get_arbitrage_reserve_soc(ctx)

        if not car_grid_import_allowed and car_arbitrage_power <= 0:
            if (
                ctx.arbitrage_mode_active
                and average_soc is not None
                and average_soc < arbitrage_reserve_soc
            ):
                return _nothing(
                    (
                        f"Battery {average_soc:.0f}% < arbitrage reserve {arbitrage_reserve_soc:.0f}% - "
                        "keeping arbitrage energy in the battery"
                    )
                )
            return _nothing("Car grid charging not allowed")

        if average_soc is None:
            grid_allowance = self._car_allowance(ctx) if car_grid_import_allowed else 0
            limit = min(solar_headroom + grid_allowance, car_limit_cap)
            sources = self.format_power_sources(
                [
                    (solar_headroom, "allocated solar"),
                    (grid_allowance, "grid"),
                ]
            )
            return self._limited(
                ctx,
                limit,
                (
                    "Battery data unavailable - conservative limit using "
                    f"{sources} ({int(limit)}W total)"
                ),
                solar_headroom,
            )

        extra = getattr(ctx, "forced_share_extra_w", None)
        if extra is not None and car_grid_import_allowed:
            # Battery forced and the car charges too: half each of what the house leaves, and
            # what the battery does not take goes to the car (chosen by the owner).
            house = max(0.0, ctx.house_consumption - ctx.solar_production)
            free = max(0.0, self._get_grid_allowance(ctx.monthly_grid_peak) - house)
            share = min(free, free / 2 + extra)
            limit = min(solar_headroom + share, car_limit_cap)
            return self._limited(
                ctx,
                limit,
                (
                    f"Battery forced, car charges too - half each of {int(free)}W "
                    f"grid power left by the house ({int(limit)}W for the car)"
                ),
                solar_headroom,
            )

        max_setpoint = self._car_allowance(ctx)
        # While the battery keeps its peak reserve, the grid also has to supply the
        # house. Without this the car takes the whole allowance and drains it.
        # A battery that only rests gives way: the car keeps all its room.
        held = int(reserve_hold_load_w(ctx))
        if held and not ctx.smart_charge_plan.get("rest"):
            max_setpoint = max(0, max_setpoint - held)
        grid_allowance = max_setpoint if car_grid_import_allowed else 0

        # Power the house battery adds for the car plan; never extra import.
        battery_help = ctx.car_ready_help_w if car_grid_import_allowed else 0

        battery_grid_charging = ctx.battery_grid_charging
        predictive_min_soc = self._settings.predictive_min_soc

        # Once car and battery share, they go on until a little above the level: at
        # the level itself the charger would jump between half and full power.
        share_below = predictive_min_soc + (
            _SHARING_MARGIN_SOC if self._sharing else 0.0
        )
        self._sharing = bool(
            average_soc < share_below
            and battery_grid_charging
            and car_grid_import_allowed
            # A car with a deadline goes first; the battery takes the rest.
            and not ctx.car_ready_charge
        )
        if self._sharing:
            shared_grid_allowance = grid_allowance / 2
            limit = min(solar_headroom + shared_grid_allowance, car_limit_cap)
            _LOGGER.info(
                "Low SOC power sharing: battery %.0f%% < %.0f%%, limiting car to 50%% of grid (%dW)",
                average_soc,
                share_below,
                int(limit),
            )
            sources = self.format_power_sources(
                [
                    (solar_headroom, "allocated solar"),
                    (shared_grid_allowance, "shared grid"),
                ]
            )
            return self._limited(
                ctx,
                limit,
                (
                    f"Low battery SOC ({average_soc:.0f}% < {share_below}%) - "
                    f"sharing grid power with batteries using {sources} "
                    f"({int(limit)}W total)"
                ),
                solar_headroom,
            )

        if average_soc < max_soc_threshold and car_arbitrage_power <= 0:
            limit = min(solar_headroom + grid_allowance + battery_help, car_limit_cap)
            sources = self.format_power_sources(
                [
                    (solar_headroom, "allocated solar"),
                    (grid_allowance, "grid"),
                    (battery_help, "house battery"),
                ]
            )
            return self._limited(
                ctx,
                limit,
                (
                    f"Battery {average_soc:.0f}% < {max_soc_threshold}% - "
                    f"car can use {sources} ({int(limit)}W total), "
                    "surplus for batteries"
                ),
                solar_headroom,
            )

        available_power = (
            solar_headroom + car_arbitrage_power + grid_allowance + battery_help
        )
        limit = min(available_power, car_limit_cap)
        sources = self.format_power_sources(
            [
                (solar_headroom, "allocated solar"),
                (car_arbitrage_power, "battery arbitrage"),
                (grid_allowance, "grid"),
                (battery_help, "house battery"),
            ]
        )

        threshold_context = (
            f"Battery {average_soc:.0f}% ≥ arbitrage reserve {arbitrage_reserve_soc:.0f}%"
            if car_arbitrage_power > 0 and average_soc < max_soc_threshold
            else f"Battery {average_soc:.0f}% ≥ {max_soc_threshold}%"
        )

        return self._limited(
            ctx,
            limit,
            (f"{threshold_context} - " f"car can use {sources} ({int(limit)}W total)"),
            solar_headroom + car_arbitrage_power,
        )
