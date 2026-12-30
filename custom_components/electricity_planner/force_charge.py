"""Force charge: charge the battery to a chosen percentage, or the car, now.

A force charge is stored in the manual override slot of its target ("value" is
True), with a few extra fields:

``target_soc``  the battery stops at this level of the main battery
``suspended``   the "never charge"/"wait" choice that waits and comes back
``paused``      why the force does nothing for the moment
``seen_connected``, ``drew_power``  what the car did during this force

This module decides when a force pauses and ends, and says so in words. How much
power is used stays with the ordinary calculations, so the import limit, the
month peak and the hardware limits always apply.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BATTERY_CAPACITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_CAR_READY_CHARGER_ENTITY,
    CONF_CAR_READY_CONNECTED_ENTITY,
    CONF_CAR_READY_LIMIT_ENTITY,
    CONF_CAR_READY_SOC_ENTITY,
    CONF_MAX_SOC_THRESHOLD,
    CONF_MIN_CAR_CHARGING_THRESHOLD,
    CONF_SMART_CHARGE_ENABLED,
    CONF_SMART_CHARGE_MAX_SOC,
    DEFAULT_MAX_SOC,
    DEFAULT_MIN_CAR_CHARGING_THRESHOLD,
)

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

BATTERY = "battery_grid_charging"
CAR = "car_grid_charging"
SLOTS = {"battery": BATTERY, "car": CAR}
NUMBERS = ("charger_limit", "grid_setpoint")

# A forced battery charge ends after this time at the latest (chosen by the owner).
MAX_BATTERY_FORCE = timedelta(hours=12)
# A typed number without an end time ends after this time.
MAX_NUMBER_OVERRIDE = timedelta(hours=24)
FULL_SOC = 100.0

_UNPLUGGED_FOR = timedelta(seconds=60)
# A car that charged and then took no power for this long stopped by itself. The
# margin is for its reported level, which may be some percent off (car_ready.py).
_CAR_IDLE_FOR = timedelta(minutes=10)
_CAR_IDLE_LEVEL_UNKNOWN_FOR = timedelta(minutes=30)
_LEVEL_MARGIN = 5.0
# A forced car that never came ends after this time, counted from the start.
_MAX_WAIT_FOR_CAR = timedelta(hours=12)
# Set by an optional breaker guard outside the planner: -1 is open, 0 or more takes
# power away from the car. Without this entity there is no guard.
_BREAKER_GUARD = "input_number.car_guard_limit_w"
_MIN_MEASURED_W = 300.0
# Both forced: import this far below the limit for this long means that the
# battery does not take its half. The margin stays free, so that the battery
# shows it when it can take more again.
_UNUSED_MARGIN_W = 300.0
_UNUSED_FOR = timedelta(minutes=3)

LEVEL_MISSING = "The level of the main battery is missing"
LEVEL_WRONG = "The level of the main battery is clearly wrong"


def is_force(record: dict[str, Any] | None) -> bool:
    """Return whether this override record is a force charge."""
    return bool(record) and record.get("value") is True


def living(record: dict[str, Any] | None, now: datetime) -> dict[str, Any] | None:
    """Return the first choice in the chain that has not ended yet.

    A choice may wait behind another: "never charge" behind a wait of two hours,
    and both behind a force.
    """
    while record:
        expires_at = record.get("expires_at")
        if expires_at is None or expires_at > now:
            return record
        record = record.get("suspended")
    return None


def number(value: Any) -> float | None:
    """Return a finite number, or None."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _clock(moment: datetime) -> str:
    return dt_util.as_local(moment).strftime("%H:%M")


class ForceCharge:
    """Start, pause, end and describe the force charges."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        # Percentage chosen for the next force; None is the normal maximum.
        self.choice: float | None = None
        # How the last force of each target ended.
        self.last: dict[str, dict[str, Any]] = {}
        # Moments that need not survive a restart.
        self._unplugged_since: datetime | None = None
        self._idle_since: datetime | None = None
        self._unused_since: datetime | None = None
        self._share_extra: float = 0.0
        self._status_failed = False

    # -- inputs -----------------------------------------------------------
    @property
    def _slots(self) -> dict[str, dict[str, Any] | None]:
        return self._coordinator._manual_overrides

    def record(self, target: str) -> dict[str, Any] | None:
        """Return the running force of "battery" or "car", or None."""
        record = self._slots.get(SLOTS[target])
        return record if is_force(record) else None

    @property
    def normal_maximum(self) -> float:
        """Return the level at which ordinary grid charging stops."""
        config = self._coordinator.config
        if config.get(CONF_SMART_CHARGE_ENABLED):
            return self._coordinator.smart_charge_setting(CONF_SMART_CHARGE_MAX_SOC)
        return float(config.get(CONF_MAX_SOC_THRESHOLD, DEFAULT_MAX_SOC))

    @property
    def target(self) -> float:
        """Return the percentage the next force will use."""
        return self.normal_maximum if self.choice is None else self.choice

    def _main_battery(self) -> str | None:
        """Return the largest battery: the one the grid setpoint charges."""
        config = self._coordinator.config
        batteries = config.get(CONF_BATTERY_SOC_ENTITIES) or []
        capacities = config.get(CONF_BATTERY_CAPACITIES) or {}
        if not batteries:
            return None
        return max(
            batteries, key=lambda entity_id: number(capacities.get(entity_id)) or 0
        )

    def main_level(self, data: dict[str, Any] | None) -> float | None:
        """Return the level of the main battery (short dropouts are bridged)."""
        main = self._main_battery()
        for item in (data or {}).get("battery_details") or []:
            if item.get("entity_id") == main:
                soc = number(item.get("soc"))
                return soc if soc is not None and 0 <= soc <= 100 else None
        return None

    def _state(self, key: str) -> str | None:
        """Return the state of a configured car entity, None when unusable."""
        entity_id = self._coordinator.config.get(key)
        state = self._coordinator.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        return state.state

    # -- start and end ----------------------------------------------------
    def check_start(self, target_soc: float) -> None:
        """Refuse a battery force that has nothing to do."""
        level = self.main_level(self._coordinator.data)
        if level is not None and level >= target_soc:
            raise HomeAssistantError(
                f"The battery is already at {level:.0f} %: "
                f"charging to {target_soc:.0f} % is not needed."
            )

    def make_record(
        self,
        target: str,
        target_soc: float | None,
        duration: timedelta | None,
        reason: str,
        now: datetime,
    ) -> dict[str, Any]:
        """Return the stored record of a new force."""
        self.last.pop(target, None)
        record: dict[str, Any] = {
            "value": True,
            "reason": reason,
            "set_at": now,
            "expires_at": now + duration if duration is not None else None,
        }
        previous = self._slots.get(SLOTS[target])
        suspended = previous.get("suspended") if is_force(previous) else previous
        if suspended := living(suspended, now):
            record["suspended"] = suspended
        if target == "battery":
            limited = min(duration or MAX_BATTERY_FORCE, MAX_BATTERY_FORCE)
            record["expires_at"] = now + limited
            record["target_soc"] = FULL_SOC if target_soc is None else float(target_soc)
        else:
            self._unplugged_since = self._idle_since = None
        return record

    @staticmethod
    def _alive(record: dict[str, Any] | None, now: datetime) -> bool:
        if not record:
            return False
        expires_at = record.get("expires_at")
        return expires_at is None or expires_at > now

    def end(self, target: str, result: str, now: datetime) -> None:
        """End a force; a suspended "never charge" comes back."""
        slot = SLOTS[target]
        record = self.record(target)
        if record is None:
            return
        self._slots[slot] = living(record.get("suspended"), now)
        for key in NUMBERS:
            # Numbers typed together with this force end with it.
            typed = self._slots.get(key)
            if not typed or typed.get("with") not in (target, "both"):
                continue
            if typed["with"] == "both" and any(self.record(name) for name in SLOTS):
                continue
            self._slots[key] = None
        self.last[target] = {
            "result": result,
            "at": now,
            "target_soc": record.get("target_soc"),
        }
        if target == "battery":
            self.choice = None
        _LOGGER.info("Force charge of the %s ended: %s", target, result)

    # -- every update -----------------------------------------------------
    def update(self, data: dict[str, Any]) -> None:
        """Pause, continue or end the forces, from this update's readings."""
        now = dt_util.utcnow()
        before = [self._slots.get(slot) for slot in SLOTS.values()]
        changed = False
        for target in SLOTS:
            record = self.record(target)
            if record and not self._alive(record, now):
                self.end(target, "time", now)

        battery = self.record("battery")
        if battery:
            level = self.main_level(data)
            paused = LEVEL_MISSING if level is None else None
            if data.get("main_battery_wrong"):
                paused, level = LEVEL_WRONG, None
            if battery.get("paused") != paused:
                battery["paused"] = paused
                _LOGGER.info("Force charge of the battery: %s", paused or "continues")
            if level is not None and level >= battery.get("target_soc", FULL_SOC):
                self.end("battery", "reached", now)
        if self.record("car"):
            changed = self._update_car(data, now)
        self._update_share(data, now)
        after = [self._slots.get(slot) for slot in SLOTS.values()]
        if changed or any(a is not b for a, b in zip(before, after)):
            self._coordinator._manual_override_manager.schedule_persist()

    def _update_share(self, data: dict[str, Any], now: datetime) -> None:
        """Share the grid power between a forced battery and a charging car.

        Also when the car charges by itself. Only a car that must be ready in time
        goes first, unless it is forced as well.
        """
        battery = self.record("battery")
        deadline = bool((data.get("car_ready_plan") or {}).get("charge"))
        if (
            not battery
            or battery.get("paused")
            or (deadline and not self.record("car"))
        ):
            self._unused_since, self._share_extra = None, 0.0
            return
        previous = self._coordinator.data or {}
        asked = number(previous.get("grid_setpoint")) or 0.0
        grid = number(data.get("grid_power"))
        car = number(data.get("car_charging_power")) or 0.0
        both_before = bool(
            (previous.get("force_charge") or {}).get("battery_active")
            and previous.get("car_grid_import_allowed")
        )
        # The Victron holds the import at the setpoint as long as the battery can
        # take the rest. The grid sensor counts import as negative.
        unused = asked + grid if both_before and grid is not None else 0.0
        if unused < _UNUSED_MARGIN_W * 2 / 3:
            self._unused_since, self._share_extra = None, 0.0
        else:
            self._unused_since = self._unused_since or now
            if now - self._unused_since >= _UNUSED_FOR:
                half = (
                    number(previous.get("charger_limit")) or 0.0
                ) - self._share_extra
                more = car + unused - _UNUSED_MARGIN_W - half
                self._share_extra = max(0.0, self._share_extra, more)
        data["forced_share_extra_w"] = self._share_extra

    def _update_car(self, data: dict[str, Any], now: datetime) -> bool:
        """End the car force when it is unplugged or at its own limit."""
        record = self.record("car")
        changed = False
        # First of all, so that a car plugged in too late, or while Home Assistant
        # was off, does not start.
        if (
            not record.get("seen_connected")
            and not record.get("drew_power")
            and record.get("set_at")
            and now - record["set_at"] >= _MAX_WAIT_FOR_CAR
        ):
            self.end("car", "no_car", now)
            return True
        connected = self._state(CONF_CAR_READY_CONNECTED_ENTITY)
        if connected == "on" and not record.get("seen_connected"):
            record["seen_connected"] = changed = True
        if connected == "off" and record.get("seen_connected"):
            self._unplugged_since = self._unplugged_since or now
            if now - self._unplugged_since >= _UNPLUGGED_FOR:
                self.end("car", "unplugged", now)
                return True
        else:
            self._unplugged_since = None

        power = number(data.get("car_charging_power"))
        if power is None:
            self._idle_since = None
            return changed
        least = float(
            self._coordinator.config.get(
                CONF_MIN_CAR_CHARGING_THRESHOLD, DEFAULT_MIN_CAR_CHARGING_THRESHOLD
            )
        )
        if power > least:
            self._idle_since = None
            if not record.get("drew_power"):
                record["drew_power"] = changed = True
            return changed
        # Only a car that no longer draws power comes here: one that still charges
        # just below its limit goes on. Without power from the planner, with the
        # charger switched off or while the breaker guard holds the car back,
        # standing still proves nothing.
        guard = self._coordinator.hass.states.get(_BREAKER_GUARD)
        guard_w = number(guard.state) if guard else None
        guarded = guard_w is not None and guard_w >= 0
        soc = number(self._state(CONF_CAR_READY_SOC_ENTITY))
        limit = number(self._state(CONF_CAR_READY_LIMIT_ENTITY))
        known = soc is not None and limit is not None
        allowed = number((self._coordinator.data or {}).get("charger_limit")) or 0.0
        if (
            record.get("drew_power")
            and allowed > 0
            and not guarded
            and self._state(CONF_CAR_READY_CHARGER_ENTITY) != "off"
            and (not known or soc >= limit - _LEVEL_MARGIN)
        ):
            self._idle_since = self._idle_since or now
            enough = _CAR_IDLE_FOR if known else _CAR_IDLE_LEVEL_UNKNOWN_FOR
            if now - self._idle_since >= enough:
                self.end("car", "reached", now)
                return True
        else:
            self._idle_since = None
        return changed

    def effective(self, key: str) -> dict[str, Any] | None:
        """Return the override that counts now for this slot."""
        record = self._slots.get(key)
        if key == "grid_setpoint" and record and record["value"] > 0:
            # A typed import would charge the battery without knowing its level.
            battery = self.record("battery")
            if (
                record.get("with") in ("battery", "both")
                and battery
                and battery.get("paused")
                and not self.record("car")
            ):
                return None
        if is_force(record) and record.get("paused"):
            return living(record.get("suspended"), dt_util.utcnow())
        return record

    # -- words ------------------------------------------------------------
    def safe_status(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return the status; an error in the words never stops the planner."""
        try:
            result = self.status(data)
            self._status_failed = False
            return result
        except Exception:
            if not self._status_failed:
                _LOGGER.exception("The words about the forced charge failed")
            self._status_failed = True
        battery, car = self.record("battery"), self.record("car")
        state = "battery" if battery else "car" if car else "off"
        # The next update shares the power by "battery_active".
        return {
            "state": "both" if battery and car else state,
            "battery_active": battery is not None,
            "battery_paused": bool(battery and battery.get("paused")),
            "battery_target": battery.get("target_soc") if battery else None,
            "battery_until": battery.get("expires_at") if battery else None,
            "car_active": car is not None,
            "car_until": car.get("expires_at") if car else None,
        }

    def status(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return what the pages show."""
        now = dt_util.utcnow()
        battery, car = self.record("battery"), self.record("car")
        batteries = [
            {"entity_id": item.get("entity_id"), "soc": item.get("soc")}
            for item in data.get("battery_details") or []
        ]
        paused = bool(battery and battery.get("paused"))
        if battery and car:
            state = "both"
        elif battery:
            state = "paused" if paused else "battery"
        else:
            state = "car" if car else "off"
        result: dict[str, Any] = {
            "state": state,
            "battery_active": battery is not None,
            "battery_paused": paused,
            "battery_target": battery.get("target_soc") if battery else None,
            "battery_level": self.main_level(data),
            "batteries": batteries,
            "battery_until": battery.get("expires_at") if battery else None,
            "car_active": car is not None,
            "car_until": car.get("expires_at") if car else None,
            "never_charge_waits": bool(
                battery
                and battery.get("suspended")
                and battery["suspended"].get("value") is False
            ),
        }
        result["battery_text"], result["battery_detail"] = (
            self._battery_words(battery, car, data, now)
            if battery
            else (None, self._last_words("battery", now))
        )
        result["car_text"], result["car_detail"] = (
            self._car_words(car, data) if car else (None, self._last_words("car", now))
        )
        parts = [t for t in (result["battery_text"], result["car_text"]) if t]
        result["text"] = f"Forced by you: {'; '.join(parts)}" if parts else None
        result["detail"] = (
            " ".join(t for t in (result["battery_detail"], result["car_detail"]) if t)
            or None
        )
        return result

    def _battery_words(
        self,
        record: dict[str, Any],
        car: dict[str, Any] | None,
        data: dict[str, Any],
        now: datetime,
    ) -> tuple[str, str]:
        target, end = record.get("target_soc", FULL_SOC), record["expires_at"]
        text = f"battery to {target:.0f} %, until {_clock(end)} at the latest"
        parts = []
        level = self.main_level(data)
        if record.get("paused"):
            why = str(record["paused"])
            parts.append(f"Paused: {why[0].lower()}{why[1:]}.")
        elif level is not None:
            parts.append(self._progress(level, target, end, data, now))
            # Only when a car really takes power.
            if (number(data.get("car_charging_power")) or 0.0) >= _MIN_MEASURED_W:
                if car:
                    parts.append("Battery and car get half of the power each.")
                elif (data.get("car_ready_plan") or {}).get("charge"):
                    parts.append(
                        "The car goes first, it must be ready in time: "
                        "until then the battery does not rise, it can even fall."
                    )
                elif data.get("car_grid_import_allowed"):
                    parts.append("The car charges too: half of the power each.")
        if (record.get("suspended") or {}).get("value") is False:
            parts.append("'Never charge from the grid' waits until this ends.")
        return text, " ".join(parts)

    def _progress(
        self,
        level: float,
        target: float,
        end: datetime,
        data: dict[str, Any],
        now: datetime,
    ) -> str:
        """Say the level and, from measured power, when it is ready."""
        now_text = f"The main battery is at {level:.0f} %"
        flows = [
            number(data.get(key))
            for key in ("grid_power", "solar_production", "house_consumption")
        ]
        asked = number((data.get("grid_components") or {}).get("battery")) or 0.0
        if any(value is None for value in flows):
            return f"{now_text}."
        grid, sun, house = flows
        # The grid sensor counts import as negative.
        power = -grid + sun - house - (number(data.get("car_charging_power")) or 0.0)
        if power < _MIN_MEASURED_W:
            if asked < _MIN_MEASURED_W:
                return f"{now_text}. No grid power is free for it now."
            return (
                f"{now_text}. It takes almost no power now: the house uses it, "
                "or the battery protection holds it back."
                if not (data.get("car_ready_plan") or {}).get("charge")
                else f"{now_text}."
            )
        capacities = self._coordinator.config.get(CONF_BATTERY_CAPACITIES) or {}
        capacity = number(capacities.get(self._main_battery()))
        if not capacity:
            return f"{now_text}."
        ready = now + timedelta(hours=(target - level) / 100 * capacity * 1000 / power)
        if ready >= end:
            return f"{now_text}. At this speed it stops before {target:.0f} %."
        minutes = 5 * math.ceil((ready.minute + 1) / 5)
        ready = ready.replace(minute=0, second=0) + timedelta(minutes=minutes)
        return f"{now_text}, ready about {_clock(ready)}."

    def _car_words(
        self, record: dict[str, Any], data: dict[str, Any]
    ) -> tuple[str, str]:
        end = record.get("expires_at")
        text = "car, until its own limit"
        if end is not None:
            text = f"{text} or {_clock(end)}"
        power = number(data.get("car_charging_power")) or 0.0
        if power >= _MIN_MEASURED_W:
            return text, f"The car takes {power / 1000:.1f} kW."
        if self._state(CONF_CAR_READY_CONNECTED_ENTITY) == "off":
            words = "No car is connected to the charger."
            if not record.get("seen_connected") and record.get("set_at"):
                ends = record["set_at"] + _MAX_WAIT_FOR_CAR
                if end is None or ends < end:
                    words += f" Without a car this ends at {_clock(ends)}."
            return text, words
        if self._state(CONF_CAR_READY_CHARGER_ENTITY) == "off":
            return text, "The car does not charge: the charger itself is switched off."
        if not data.get("charger_limit"):
            return text, "The car waits: no grid power is free for it now."
        return text, "The car does not take power yet."

    def _last_words(self, target: str, now: datetime) -> str | None:
        """Say how the last force ended, for half a day."""
        last = self.last.get(target)
        if not last or now - last["at"] > MAX_BATTERY_FORCE:
            return None
        at, soc = _clock(last["at"]), last.get("target_soc")
        name = "Battery" if target == "battery" else "Car"
        if last["result"] == "reached":
            what = f"{soc:.0f} %" if soc is not None else "its own limit"
            return f"{name} done: {what} reached at {at}."
        if last["result"] == "unplugged":
            return f"{name}: the forced charge ended, unplugged at {at}."
        if last["result"] == "no_car":
            return f"{name}: the forced charge ended at {at}, no car was plugged in."
        if last["result"] == "time":
            if soc is not None:
                return f"{name}: stopped at the end time, {at}, before {soc:.0f} %."
            return f"{name}: the forced charge stopped at the end time, {at}."
        return f"{name}: the forced charge was stopped at {at}."
