"""Charging strategies for decision making."""

from __future__ import annotations

import logging
import math
import time
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Any

from .const import (
    DEFAULT_EMERGENCY_SOC,
    DEFAULT_MAX_SOC,
    DEFAULT_PREDICTIVE_CHARGING_MIN_SOC,
    DEFAULT_SIGNIFICANT_SOLAR_THRESHOLD,
    DEFAULT_SOC_BUFFER_TARGET,
    DEFAULT_SOC_PRICE_MULTIPLIER_MAX,
    FORECAST_DEFERRAL_MAX_WAIT_HOURS,
    FORECAST_DEFERRAL_MIN_ABSOLUTE_DROP,
    FORECAST_DEFERRAL_MIN_CHEAP_HOURS,
    FORECAST_DEFERRAL_MIN_RELATIVE_DROP,
)
from .defaults import (
    DEFAULT_ALGORITHM_THRESHOLDS,
    calculate_soc_price_multiplier,
    relax_price_threshold,
    soc_for_price_limit,
)

_LOGGER = logging.getLogger(__name__)


class ChargingStrategy(ABC):
    """Abstract base class for charging strategies."""

    @abstractmethod
    def should_charge(self, context: dict[str, Any]) -> tuple[bool, str]:
        """Determine if charging should occur."""

    @abstractmethod
    def get_priority(self) -> int:
        """Get strategy priority (lower = higher priority)."""


# NOTE: EmergencyChargingStrategy was removed - emergency logic is handled
# by the PriceThresholdGuard in StrategyManager.evaluate() which can override
# the price threshold when SOC is critically low.


class SolarPriorityStrategy(ChargingStrategy):
    """Prefer solar charging over grid."""

    ENTER_SECONDS = 60.0
    EXIT_SECONDS = 30.0
    EXIT_RATIO = 0.8
    MAX_SAMPLE_GAP_SECONDS = 90.0

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Discard takeover history after guards or interrupted observations."""
        self._active = False
        self._candidate_since = None
        self._last_sample = None
        self._signature = None

    def should_charge(self, context: dict[str, Any]) -> tuple[bool, str]:
        """Veto grid only after sustained, meaningful battery-available solar."""
        allocation = context.get("power_allocation", {})
        battery = context.get("battery_analysis", {})
        settings = context.get("settings")
        config = context.get("config", {}) or {}
        threshold = _finite(getattr(settings, "significant_solar_threshold", None))
        if threshold is None:
            threshold = _finite(config.get("significant_solar_threshold"))
        if threshold is None or threshold <= 0:
            threshold = DEFAULT_SIGNIFICANT_SOLAR_THRESHOLD
        soc = _finite_soc(battery.get("average_soc"))
        # The configured limit: the effective one moves with the charging state,
        # which would restart the timing on every change.
        max_soc = _finite(getattr(settings, "max_soc_threshold", None))
        if max_soc is None:
            max_soc = battery.get("max_soc_threshold", DEFAULT_MAX_SOC)
        sunny_soc = _finite(getattr(settings, "max_soc_threshold_sunny", None))
        if battery.get("sunny_day_grid_limit_active") and sunny_soc is not None:
            max_soc = min(max_soc, sunny_soc)
        near_full = (
            soc is not None and soc >= max_soc - DEFAULT_ALGORITHM_THRESHOLDS.soc_buffer
        )
        allocated = max(0.0, _finite(allocation.get("solar_for_batteries")) or 0.0)
        remaining = max(0.0, _finite(allocation.get("remaining_solar")) or 0.0)
        # Count exportable surplus only near full; tiny leftovers cannot veto.
        available = allocated + (remaining if near_full else 0.0)
        now = time.monotonic()
        signature = (threshold, max_soc, near_full)
        if (
            soc is None
            or self._signature != signature
            or (
                self._last_sample is not None
                and not 0 <= now - self._last_sample <= self.MAX_SAMPLE_GAP_SECONDS
            )
        ):
            self.reset()
        if soc is None:
            return False, ""
        self._signature = signature
        self._last_sample = now
        transition = (
            available < threshold * self.EXIT_RATIO
            if self._active
            else available >= threshold
        )
        if transition:
            if self._candidate_since is None:
                self._candidate_since = now
            duration = self.EXIT_SECONDS if self._active else self.ENTER_SECONDS
            if now - self._candidate_since >= duration:
                self._active = not self._active
                self._candidate_since = None
        else:
            self._candidate_since = None
        if self._active:
            return (
                False,
                f"Using sustained solar power ({available:.0f}W) for batteries instead of grid",
            )
        return False, ""

    def get_priority(self) -> int:
        return 1  # Highest priority (after guard)


class PredictiveChargingStrategy(ChargingStrategy):
    """Skip charging if significant price drop is expected.

    This strategy runs early (priority 2) to potentially delay charging
    when a better price is coming soon. It only provides advisory "wait"
    signals - it never forces charging.

    The advisory reason is only surfaced to the user when no later
    strategy produces a reason of its own. In practice that means the
    "waiting for price drop" text is visible only when nothing charges.
    """

    def should_charge(self, context: dict[str, Any]) -> tuple[bool, str]:
        """Check if we should wait for better prices."""
        price = context.get("price_analysis", {})
        battery = context.get("battery_analysis", {})
        config = context.get("config", {}) or {}
        settings = context.get("settings")

        # Only consider waiting if current price is already acceptable for
        # battery decisions. The StrategyManager may supply a stable threshold
        # snapshot here without mutating shared price-analysis state used by
        # car decisions and diagnostic sensors.
        battery_is_low_price = context.get(
            "battery_is_low_price",
            price.get("is_low_price", False),
        )
        if not battery_is_low_price:
            return False, ""

        # Only wait if there's a significant price drop coming
        if not price.get("significant_price_drop", False):
            return False, ""

        average_soc = battery.get("average_soc")
        predictive_min = (
            getattr(settings, "predictive_min_soc", None)
            if settings is not None
            else None
        )
        if predictive_min is None:
            predictive_min = config.get(
                "predictive_charging_min_soc", DEFAULT_PREDICTIVE_CHARGING_MIN_SOC
            )

        # If battery data unavailable, cannot predict - let other strategies decide
        if average_soc is None:
            return False, ""

        # Too low to wait - let other strategies handle it
        if average_soc <= predictive_min:
            return False, ""

        # Wait for the price drop (advisory - continues evaluation)
        next_price = price.get("next_price", 0)
        return False, (
            f"SOC {average_soc:.0f}% sufficient - waiting for significant price drop "
            f"next hour ({next_price:.3f}€/kWh)"
        )

    def get_priority(self) -> int:
        return 2  # Early - can delay charging for better prices


class SOCBufferChargingStrategy(ChargingStrategy):
    """Charge at acceptable prices when battery SOC is low to prevent peak issues.

    This strategy triggers when the price threshold has been relaxed due to low SOC.
    It recommends charging to build a buffer and prevent peak demand spikes.
    """

    def should_charge(self, context: dict[str, Any]) -> tuple[bool, str]:
        """Check if buffer charging should occur due to low SOC."""
        # Only triggers if threshold was relaxed (SOC multiplier > 1.0)
        if not context.get("threshold_relaxed", False):
            return False, ""

        price = context.get("price_analysis", {})
        battery = context.get("battery_analysis", {})

        current_price = price.get("current_price")
        if current_price is None:
            return False, ""

        # Get threshold info from context (set by StrategyManager.evaluate)
        effective_threshold = context.get("effective_threshold", 0.15)
        soc_multiplier = context.get("soc_price_multiplier", 1.0)
        base_threshold = context.get("battery_stable_threshold")
        if base_threshold is None:
            base_threshold = price.get("price_threshold", 0.15)

        # Only trigger when price is BETWEEN base and effective threshold
        # If price is already below base threshold, let normal strategies handle it
        if current_price <= base_threshold:
            return False, ""  # Normal strategies can handle this better

        average_soc = battery.get("average_soc")
        if average_soc is None:
            return False, ""

        max_soc = battery.get("max_soc_threshold", DEFAULT_MAX_SOC)
        if average_soc >= max_soc:
            return False, ""  # Battery full, no need to charge

        # Charge because price is acceptable due to low SOC relaxation
        # This only runs when: base_threshold < current_price <= effective_threshold
        return True, (
            f"Buffer charging - SOC {average_soc:.0f}% is low, "
            f"accepting price {current_price:.3f}€/kWh "
            f"(threshold relaxed from {base_threshold:.3f} to {effective_threshold:.3f}€/kWh, "
            f"×{soc_multiplier:.2f} multiplier) to prevent peak demand"
        )

    def get_priority(self) -> int:
        return 3  # Before the ordinary rule


class SOCBasedChargingStrategy(ChargingStrategy):
    """Charging based on SOC levels and live solar availability."""

    def should_charge(self, context: dict[str, Any]) -> tuple[bool, str]:
        """Check SOC-based charging conditions."""
        price = context.get("price_analysis", {})
        battery = context.get("battery_analysis", {})
        power = context.get("power_analysis", {})
        context.get("config", {})

        battery_is_low_price = context.get(
            "battery_is_low_price",
            price.get("is_low_price", False),
        )
        if not battery_is_low_price:
            return False, ""

        average_soc = battery.get("average_soc")
        has_significant_solar = power.get("significant_solar_surplus", False)
        solar_surplus = power.get("solar_surplus", 0)

        # If battery data unavailable, cannot make SOC-based decision
        if average_soc is None:
            return False, ""

        # Low SOC + no solar → charge
        if (
            average_soc < DEFAULT_ALGORITHM_THRESHOLDS.low_soc_threshold
            and not has_significant_solar
        ):
            return True, (
                f"Low SOC {average_soc:.0f}% + no significant solar "
                f"(surplus: {solar_surplus}W) - charge while price low"
            )

        # Medium SOC + significant solar → skip and wait for solar
        if (
            average_soc >= DEFAULT_ALGORITHM_THRESHOLDS.low_soc_threshold
            and average_soc <= DEFAULT_ALGORITHM_THRESHOLDS.high_soc_threshold
            and has_significant_solar
        ):
            return False, (
                f"SOC {average_soc:.0f}% sufficient + significant solar "
                f"(surplus: {solar_surplus}W) - waiting for solar instead of grid"
            )

        # Below the price limit → charge, up to the maximum. From half full on it can
        # wait for a price that drops a lot next hour.
        max_soc = battery.get("max_soc_threshold", DEFAULT_MAX_SOC)
        half_full = average_soc >= DEFAULT_ALGORITHM_THRESHOLDS.medium_soc_threshold
        if average_soc < max_soc and not (
            half_full and price.get("significant_price_drop", False)
        ):
            return True, f"Low price, SOC {average_soc:.0f}% < {max_soc:.0f}% maximum"

        return False, ""

    def get_priority(self) -> int:
        return 4  # Last


# Extra relative drop required to *stop* a charge that is already running, so
# the deferral cannot flap at the boundary (enter at 15%, interrupt at 20%).
_FORECAST_DEFERRAL_INTERRUPT_EXTRA_DROP = 0.05
# Headroom on the instantaneous load used to size the stored-energy bridge.
_FORECAST_DEFERRAL_LOAD_SAFETY_FACTOR = 2.0


def _finite(value: Any) -> float | None:
    """Return ``value`` as a finite float, or ``None`` (NaN/inf/non-numeric)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _finite_soc(value: Any) -> float | None:
    soc = _finite(value)
    return soc if soc is not None and 0.0 <= soc <= 100.0 else None


def _sanitize_forecast(
    segments: Any,
) -> list[tuple[datetime, datetime, float]] | None:
    """Validate forecast segments wholesale; any defect rejects the whole set.

    Each segment must be ``(aware start, aware end, finite price)`` with
    ``end > start``; once sorted, segments must not overlap.  Gaps are allowed
    here but break contiguity when looking for a cheap window.
    """
    if not isinstance(segments, (list, tuple)) or not segments:
        return None
    cleaned: list[tuple[datetime, datetime, float]] = []
    for segment in segments:
        if not isinstance(segment, (list, tuple)) or len(segment) != 3:
            return None
        start, end, raw_price = segment
        if not isinstance(start, datetime) or not isinstance(end, datetime):
            return None
        if start.utcoffset() is None or end.utcoffset() is None:
            return None
        price = _finite(raw_price)
        if price is None or end <= start:
            return None
        cleaned.append((start, end, price))
    cleaned.sort(key=lambda item: item[0])
    for previous, current in zip(cleaned, cleaned[1:]):
        if current[0] < previous[1]:
            return None
    return cleaned


def evaluate_forecast_deferral(
    context: dict[str, Any],
    *,
    current_price: float | None,
    effective_threshold: float,
    emergency_threshold: float,
) -> str | None:
    """Return a deferral reason when a clearly cheaper window is coming soon.

    This is a conservative heuristic, not a reserve guarantee.  It returns
    ``None`` (keep the normal decision) whenever any input needed to justify
    waiting is missing, non-finite or out of range:

    * forecast missing, stale or malformed (validated wholesale),
    * no contiguous run of ``FORECAST_DEFERRAL_MIN_CHEAP_HOURS`` of slots at
      or below the target price starting after now and within
      ``FORECAST_DEFERRAL_MAX_WAIT_HOURS`` (gaps break the run),
    * SOC unavailable, or any battery / the average at or below emergency SOC,
      or the average at or below the predictive-charging reserve SOC,
    * non-positive current price,
    * any single battery unable to carry the whole observed house load (×2)
      until the window starts from its own energy above emergency SOC.  Pack
      load sharing is not observable, so energy is never pooled.

    Target slots must also be at or below the effective battery threshold, so
    waiting cannot trade a charge now for no charge later.
    """
    price_now = _finite(current_price)
    threshold = _finite(effective_threshold)
    emergency = _finite(emergency_threshold)
    if price_now is None or threshold is None or emergency is None:
        return None
    if price_now <= 0:
        return None

    battery = context.get("battery_analysis", {}) or {}
    average_soc = _finite_soc(battery.get("average_soc"))
    if average_soc is None or average_soc <= emergency:
        return None
    if battery.get("min_soc") is not None:
        min_soc = _finite_soc(battery.get("min_soc"))
        if min_soc is None or min_soc <= emergency:
            return None

    settings = context.get("settings")
    config = context.get("config", {}) or {}
    reserve_soc = (
        getattr(settings, "predictive_min_soc", None) if settings is not None else None
    )
    if reserve_soc is None:
        reserve_soc = config.get(
            "predictive_charging_min_soc", DEFAULT_PREDICTIVE_CHARGING_MIN_SOC
        )
    reserve_soc = _finite_soc(reserve_soc)
    if reserve_soc is None or average_soc <= max(reserve_soc, emergency):
        return None

    segments = _sanitize_forecast(context.get("battery_forecast_prices"))
    if segments is None:
        return None

    relative_drop = FORECAST_DEFERRAL_MIN_RELATIVE_DROP
    if context.get("previous_battery_grid_charging"):
        relative_drop += _FORECAST_DEFERRAL_INTERRUPT_EXTRA_DROP
    target_price = min(
        price_now * (1 - relative_drop),
        price_now - FORECAST_DEFERRAL_MIN_ABSOLUTE_DROP,
        threshold,
    )

    now = context.get("now") or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return None
    max_wait_end = now + timedelta(hours=FORECAST_DEFERRAL_MAX_WAIT_HOURS)
    min_run = timedelta(hours=FORECAST_DEFERRAL_MIN_CHEAP_HOURS)

    run_start: datetime | None = None
    run_end: datetime | None = None
    run_cheapest = 0.0
    window: tuple[datetime, datetime, float] | None = None
    for start, end, slot_price in segments:
        # Slots covering "now" are the current interval, never a reason to
        # wait; slots starting after the wait bound cannot start a run.
        qualifies = start > now and slot_price <= target_price
        if qualifies and run_end is not None and start == run_end:
            run_end = end
            run_cheapest = min(run_cheapest, slot_price)
        elif qualifies and start <= max_wait_end:
            run_start, run_end, run_cheapest = start, end, slot_price
        else:
            run_start = run_end = None
        if run_start is not None and run_end - run_start >= min_run:
            window = (run_start, run_end, run_cheapest)
            break
    if window is None:
        return None

    first_start, _, cheapest = window
    wait_hours = (first_start - now).total_seconds() / 3600
    bridge = _bridge_energy_check(context, wait_hours, emergency)
    if bridge is None:
        return None
    weakest_kwh, needed_kwh = bridge
    return (
        f"Deferring grid charge - SOC {average_soc:.0f}% above {reserve_soc:.0f}% reserve; "
        f"≥{FORECAST_DEFERRAL_MIN_CHEAP_HOURS:.1f}h at ≤{target_price:.3f}€/kWh starts in "
        f"{wait_hours:.1f}h (cheapest {cheapest:.3f}€/kWh vs now {price_now:.3f}€/kWh); "
        f"weakest battery {weakest_kwh:.1f}kWh above {emergency:.0f}% emergency "
        f"≥ {needed_kwh:.1f}kWh bridge"
    )


def _bridge_energy_check(
    context: dict[str, Any], wait_hours: float, emergency_threshold: float
) -> tuple[float, float] | None:
    """Return (weakest usable, needed) kWh when every pack alone bridges the wait.

    Each battery must be able to supply the whole observed house load
    (including any car draw) × ``_FORECAST_DEFERRAL_LOAD_SAFETY_FACTOR`` until
    the cheap window starts, from its own energy above emergency SOC, using
    explicitly configured capacities.  Any unknown input → ``None``.
    """
    readings = context.get("battery_soc_readings") or ()
    capacities = context.get("battery_capacities") or {}
    load_w = _finite((context.get("power_analysis", {}) or {}).get("house_consumption"))
    # A 0 W reading is indistinguishable from a missing sensor here.
    if not readings or not isinstance(capacities, dict) or load_w is None:
        return None
    if load_w <= 0 or wait_hours < 0:
        return None

    needed_kwh = load_w / 1000.0 * wait_hours * _FORECAST_DEFERRAL_LOAD_SAFETY_FACTOR
    weakest_kwh: float | None = None
    for reading in readings:
        if not isinstance(reading, dict):
            return None
        capacity = _finite(capacities.get(reading.get("entity_id")))
        soc = _finite_soc(reading.get("soc"))
        if capacity is None or capacity <= 0 or soc is None:
            return None
        usable = capacity * max(0.0, soc - emergency_threshold) / 100.0
        if weakest_kwh is None or usable < weakest_kwh:
            weakest_kwh = usable
    if weakest_kwh is None or weakest_kwh < needed_kwh:
        return None
    return weakest_kwh, needed_kwh


class StrategyManager:
    """Manage and execute charging strategies."""

    def __init__(self) -> None:
        """Initialize strategy manager."""
        self._last_trace: list[dict[str, Any]] = []
        # Core strategies in priority order
        # NOTE: EmergencyChargingStrategy was removed - emergency logic is handled
        # by the PriceThresholdGuard in evaluate() which overrides price threshold
        # when SOC is critically low.
        self.strategies = [
            SolarPriorityStrategy(),  # Priority 1: Prefer solar
            PredictiveChargingStrategy(),  # Priority 2: Delay for better prices
            SOCBufferChargingStrategy(),  # Priority 3: Buffer when the level is low
            SOCBasedChargingStrategy(),  # Priority 4: Below the average, up to the limit
        ]

        # Sort by priority
        self.strategies.sort(key=lambda s: s.get_priority())

    def reset_solar_priority(self) -> None:
        """Clear solar history when an outer safety/override guard bypasses us."""
        for strategy in self.strategies:
            if isinstance(strategy, SolarPriorityStrategy):
                strategy.reset()

    def solar_takeover(self, context: dict[str, Any]) -> str:
        """Return why sustained solar replaces grid charging, or an empty string."""
        for strategy in self.strategies:
            if isinstance(strategy, SolarPriorityStrategy):
                return strategy.should_charge(context)[1]
        return ""

    def evaluate(self, context: dict[str, Any]) -> tuple[bool, str]:
        """Evaluate all strategies and return decision.

        Strategy priority order:
        1. SolarPriorityStrategy - Prefer solar over grid
        2. PredictiveChargingStrategy - Delay for better prices (advisory)
        3. SOCBufferChargingStrategy - Buffer charging at acceptable prices when SOC low
        4. SOCBasedChargingStrategy - Charge below the price limit, up to the maximum

        Evaluation rules:
        - If a strategy returns True (charge), evaluation stops immediately
        - If a strategy returns False with a reason, the reason is saved but evaluation continues
        - This allows lower-priority safety nets (SOCBased) to override advisory decisions

        The PriceThresholdGuard runs BEFORE all strategies and can:
        - Block charging when price exceeds threshold (with SOC-based relaxation)
        - Force emergency charging when SOC is critically low (overrides price)
        """
        # Hard stop: Price too high (unless emergency or SOC-based relaxation applies)
        trace: list[dict[str, Any]] = []
        price = context.get("price_analysis", {})
        current_price = price.get("current_price")
        stable_threshold = context.get("battery_stable_threshold")
        if stable_threshold is not None:
            base_threshold = stable_threshold
            calc_threshold = price.get("price_threshold")
            if (
                calc_threshold is not None
                and abs(calc_threshold - stable_threshold) > 0.001
            ):
                _LOGGER.debug(
                    "PriceThresholdGuard using stable snapshot %.4f€/kWh (current calculated: %.4f€/kWh)",
                    stable_threshold,
                    calc_threshold,
                )
        else:
            base_threshold = price.get("price_threshold", 0.15)

        # Get battery and settings for SOC-based threshold relaxation
        battery = context.get("battery_analysis", {})
        config = context.get("config", {}) or {}
        settings = context.get("settings")
        average_soc = battery.get("average_soc")

        # Get SOC multiplier settings
        emergency_threshold = (
            getattr(settings, "emergency_soc_threshold", None)
            if settings is not None
            else None
        )
        if emergency_threshold is None:
            emergency_threshold = config.get(
                "emergency_soc_threshold", DEFAULT_EMERGENCY_SOC
            )
        # Slightly higher while an emergency charge runs.
        emergency_limit = context.get("emergency_limit", emergency_threshold)

        soc_multiplier_max = (
            getattr(settings, "soc_price_multiplier_max", None)
            if settings is not None
            else None
        )
        if soc_multiplier_max is None:
            soc_multiplier_max = config.get(
                "soc_price_multiplier_max", DEFAULT_SOC_PRICE_MULTIPLIER_MAX
            )

        soc_buffer_target = (
            getattr(settings, "soc_buffer_target", None)
            if settings is not None
            else None
        )
        if soc_buffer_target is None:
            soc_buffer_target = config.get(
                "soc_buffer_target", DEFAULT_SOC_BUFFER_TARGET
            )

        # Calculate effective threshold with SOC-based relaxation
        if average_soc is not None:
            soc_multiplier = calculate_soc_price_multiplier(
                current_soc=soc_for_price_limit(
                    average_soc, bool(context.get("previous_battery_grid_charging"))
                ),
                emergency_soc=emergency_threshold,
                buffer_target_soc=soc_buffer_target,
                max_multiplier=soc_multiplier_max,
            )
            effective_threshold = relax_price_threshold(base_threshold, soc_multiplier)
        else:
            # No SOC data - use base threshold without relaxation
            soc_multiplier = 1.0
            effective_threshold = base_threshold

        if current_price is not None and current_price > effective_threshold:
            self.reset_solar_priority()
            # Price exceeds even the relaxed threshold

            # If battery SOC is unavailable, we cannot evaluate emergency override
            # Use conservative approach: block charging at high prices
            if average_soc is None:
                _LOGGER.debug(
                    "Price threshold guard: cannot evaluate emergency override without battery SOC, "
                    "blocking charge at high price %.3f€/kWh > %.3f€/kWh",
                    current_price,
                    effective_threshold,
                )
                return (
                    False,
                    f"Price {current_price:.3f}€/kWh exceeds threshold {effective_threshold:.3f}€/kWh (battery SOC unavailable)",
                )

            guard_entry = {
                "strategy": "PriceThresholdGuard",
                "priority": 0,
                "should_charge": False,
                "reason": (
                    f"Price {current_price:.3f}€/kWh exceeds maximum threshold "
                    f"{effective_threshold:.3f}€/kWh (base {base_threshold:.3f}, SOC multiplier {soc_multiplier:.2f})"
                ),
            }

            if average_soc <= emergency_limit:
                guard_entry.update(
                    {
                        "should_charge": True,
                        "reason": (
                            f"Emergency charge - SOC {average_soc:.0f}% ≤ {emergency_limit}% threshold, "
                            f"charging regardless of price ({current_price:.3f}€/kWh)"
                        ),
                    }
                )
                trace.append(guard_entry)
                self._last_trace = trace
                return True, guard_entry["reason"]

            trace.append(guard_entry)
            self._last_trace = trace
            return False, guard_entry["reason"]

        if average_soc is not None and average_soc <= emergency_threshold:
            self.reset_solar_priority()

        # Store effective threshold info in context for strategies to use
        context["effective_threshold"] = effective_threshold
        context["soc_price_multiplier"] = soc_multiplier
        context["threshold_relaxed"] = soc_multiplier > 1.0
        context["battery_is_low_price"] = (
            current_price is not None and current_price <= base_threshold
        )

        deferral_reason = evaluate_forecast_deferral(
            context,
            current_price=current_price,
            effective_threshold=effective_threshold,
            emergency_threshold=emergency_threshold,
        )
        if deferral_reason:
            self.reset_solar_priority()
            trace.append(
                {
                    "strategy": "ForecastDeferralGuard",
                    "priority": 0,
                    "should_charge": False,
                    "reason": deferral_reason,
                }
            )
            self._last_trace = trace
            return False, deferral_reason

        last_reason = ""

        for strategy in self.strategies:
            should_charge, reason = strategy.should_charge(context)
            entry = {
                "strategy": strategy.__class__.__name__,
                "priority": strategy.get_priority(),
                "should_charge": bool(should_charge),
                "reason": reason or "",
            }
            trace.append(entry)

            if should_charge:
                _LOGGER.debug(
                    "Strategy %s decided to charge: %s",
                    strategy.__class__.__name__,
                    reason,
                )
                self._last_trace = trace
                return True, reason
            elif isinstance(strategy, SolarPriorityStrategy) and reason:
                # At emergency SOC levels grid supplementation is still needed even
                # when solar is being allocated to the batteries.  Downgrade to an
                # advisory so that SOCBasedChargingStrategy (and other safety-net
                # strategies) can still run and override the solar preference.
                if average_soc is not None and average_soc <= emergency_threshold:
                    _LOGGER.debug(
                        "Strategy %s would block grid charging, but SOC %.0f%% ≤ "
                        "emergency %.0f%% - allowing safety strategies to continue: %s",
                        strategy.__class__.__name__,
                        average_soc,
                        emergency_threshold,
                        reason,
                    )
                    strategy.reset()
                    last_reason = reason
                else:
                    _LOGGER.debug(
                        "Strategy %s blocked grid charging: %s",
                        strategy.__class__.__name__,
                        reason,
                    )
                    self._last_trace = trace
                    return False, reason
            elif (
                reason
            ):  # Strategy made a decision not to charge, but continue checking
                _LOGGER.debug(
                    "Strategy %s suggests not charging: %s (continuing evaluation)",
                    strategy.__class__.__name__,
                    reason,
                )
                last_reason = reason

        # If we got here, no strategy said to charge
        # Use the last reason provided, or generate default
        if last_reason:
            trace.append(
                {
                    "strategy": "AdvisoryReason",
                    "priority": 998,
                    "should_charge": False,
                    "reason": last_reason,
                }
            )
            self._last_trace = trace
            return False, last_reason

        # Default decision if no strategy provided a reason
        battery = context.get("battery_analysis", {})
        position = price.get("price_position")
        average_soc = battery.get("average_soc")

        # Default to 0 for display purposes if None
        if average_soc is None:
            average_soc = 0

        price_fragment = (
            f"{current_price:.3f}€/kWh"
            if current_price is not None
            else "unknown price"
        )
        position_fragment = (
            f"{position:.0%} of daily range"
            if position is not None
            else "unknown price position"
        )

        default_reason = f"Price not favorable ({price_fragment}, {position_fragment}) for SOC {average_soc:.0f}%"
        trace.append(
            {
                "strategy": "DefaultDecision",
                "priority": 999,
                "should_charge": False,
                "reason": default_reason,
            }
        )
        self._last_trace = trace
        return False, default_reason

    def get_last_trace(self) -> list[dict[str, Any]]:
        """Return a copy of the most recent strategy evaluation trace."""
        return list(self._last_trace)
