"""Manual-override manager extracted from ``coordinator.py``.

Owns the apply/load/persist logic for user-supplied overrides that force
battery/car charging decisions, charger limits, or grid setpoints. The
underlying ``_manual_overrides`` dict and storage handle remain on the
coordinator so tests and sensors that read those attributes keep
working.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .force_charge import (
    BATTERY,
    CAR,
    FULL_SOC,
    MAX_BATTERY_FORCE,
    MAX_NUMBER_OVERRIDE,
    NUMBERS,
    SLOTS,
    ForceCharge,
    is_force,
    living,
    number,
)

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)

# The reason of the stop that stands in for choices that could not be read.
UNREAD_CHOICE = "The stored choice could not be read"

_TARGET_MAPPING: dict[str, tuple[str, ...]] = {
    "battery": ("battery_grid_charging",),
    "car": ("car_grid_charging",),
    "both": ("battery_grid_charging", "car_grid_charging"),
    "charger_limit": ("charger_limit",),
    "grid_setpoint": ("grid_setpoint",),
    "all": (
        "battery_grid_charging",
        "car_grid_charging",
        "charger_limit",
        "grid_setpoint",
    ),
}


def _is_still(value: Any) -> bool:
    """Return whether the stored count of an old level can be used."""
    return value is None or (
        isinstance(value, dict)
        and number(value.get("level")) is not None
        and number(value.get("kwh")) is not None
        and (value.get("others") is None or number(value["others"]) is not None)
    )


def _is_choice(payload: Any) -> bool:
    """Return whether a stored choice can be used; None is no choice."""
    return payload is None or (
        isinstance(payload, dict)
        and (payload.get("value") is None or isinstance(payload["value"], bool))
    )


class ManualOverrideManager:
    """Manage persisted manual overrides and apply them to decisions."""

    def __init__(self, coordinator: ElectricityPlannerCoordinator) -> None:
        self._coordinator = coordinator
        self.store: Store[dict[str, Any]] | None = None
        self.slots: dict[str, dict[str, Any] | None] = {
            "battery_grid_charging": None,
            "car_grid_charging": None,
            "charger_limit": None,
            "grid_setpoint": None,
        }
        self.force = ForceCharge(coordinator)
        self.choices_read = False
        self._damaged: list[str] = []

    @staticmethod
    def serialize_stored_datetime(value: datetime | None) -> str | None:
        """Convert datetime to an ISO string for storage."""
        return value.isoformat() if value is not None else None

    @staticmethod
    def parse_stored_datetime(value: Any) -> datetime | None:
        """Parse a datetime loaded from storage."""
        if not value:
            return None
        parsed = dt_util.parse_datetime(str(value))
        if parsed is None:
            return None
        return dt_util.as_utc(parsed)

    def resolve_targets(self, target: str) -> tuple[str, ...]:
        """Resolve override target string into coordinator keys."""
        return _TARGET_MAPPING.get(target, ())

    def get(self, key: str) -> dict[str, Any] | None:
        """Get the active manual override for ``key``, or ``None`` if expired/missing."""
        override = self.slots.get(key)
        if not override:
            return None

        expires_at: datetime | None = override.get("expires_at")
        if expires_at and expires_at <= dt_util.utcnow():
            self._expire(key)
            _LOGGER.debug("Removed expired manual override on read: %s", key)
            self.schedule_persist()
            return self.slots.get(key)

        return override

    def _expire(self, key: str) -> None:
        """Remove an expired override; the end of a force restores what waited."""
        if is_force(self.slots.get(key)):
            target = next(name for name, slot in SLOTS.items() if slot == key)
            self.force.end(target, "time", dt_util.utcnow())
        else:
            slots = self.slots
            slots[key] = living(slots[key], dt_util.utcnow())

    async def load(self) -> None:
        """Load persisted manual overrides from storage."""
        coordinator = self._coordinator
        if self.store is None:
            return

        try:
            stored = await self.store.async_load()
        except Exception as err:
            _LOGGER.warning(
                "Unable to load manual overrides for %s: %s",
                coordinator.entry.entry_id,
                err,
            )
            return

        if stored is None:
            return
        if not isinstance(stored, dict):
            raise ValueError("choices")
        serialized_overrides = stored.get("overrides", stored)
        if not isinstance(serialized_overrides, dict):
            raise ValueError("choices")

        overrides_changed = False
        loaded_overrides: dict[str, dict[str, Any] | None] = {
            key: None for key in self.slots
        }

        for key, payload in serialized_overrides.items():
            if key in SLOTS.values() and not _is_choice(payload):
                raise ValueError(f"choice {key}")
            if key not in loaded_overrides or not isinstance(payload, dict):
                overrides_changed = True
                continue

            value = payload.get("value")
            if value is None:
                overrides_changed = True
                continue

            if key in NUMBERS and not isinstance(value, (int, float)):
                value = number(value)
            if key in NUMBERS and number(value) is None:
                self._damaged.append(key)
                overrides_changed = True
                continue

            expires_at = self.parse_stored_datetime(payload.get("expires_at"))
            if expires_at is not None and expires_at <= dt_util.utcnow():
                overrides_changed = True
                continue

            loaded_overrides[key] = {
                "value": value,
                "reason": payload.get("reason", "Manual override"),
                "set_at": self.parse_stored_datetime(payload.get("set_at")),
                "expires_at": expires_at,
            }
            if payload.get("with"):
                loaded_overrides[key]["with"] = payload["with"]
            if key == BATTERY and value is True:
                # Stored by a version without a percentage and an end.
                latest = dt_util.utcnow() + MAX_BATTERY_FORCE
                loaded_overrides[key]["target_soc"] = FULL_SOC
                loaded_overrides[key]["expires_at"] = min(expires_at or latest, latest)

        overrides_changed |= self._load_waits(stored.get("waits"), loaded_overrides)
        before = dict(loaded_overrides)
        try:
            overrides_changed |= self._load_force(stored.get("force"), loaded_overrides)
        except Exception as err:
            # Never stop the start-up: "never charge" stays, the force is dropped.
            self._damaged.append(f"force {err!r}")
            loaded_overrides = before
            self.force.choice, self.force.last = None, {}
            overrides_changed = True
        self.slots.update(loaded_overrides)
        self.choices_read = True
        if self._damaged:
            await self.store.async_keep_aside(", ".join(self._damaged))

        if overrides_changed:
            await self.persist()

    def block(self) -> None:
        """Stop all charging from the grid until the owner chooses again."""
        for slot in SLOTS.values():
            self.slots[slot] = {
                "value": False,
                "reason": UNREAD_CHOICE,
                "set_at": dt_util.utcnow(),
                "expires_at": None,
            }

    def blocked(self) -> bool:
        """Return whether the owner still has to choose again."""
        never = self._never_charge(BATTERY)
        return bool(never) and never.get("reason") == UNREAD_CHOICE

    def _chosen(self) -> None:
        """End the stop of the car once the owner chose for the battery."""
        car = self.slots[CAR]
        if car and car.get("reason") == UNREAD_CHOICE and not self.blocked():
            self.slots[CAR] = None

    def _load_waits(
        self, stored: Any, loaded: dict[str, dict[str, Any] | None]
    ) -> bool:
        """Read the waits that stand before a "never charge"."""
        if not isinstance(stored, dict):
            return False
        ended = False
        for slot in SLOTS.values():
            payload = stored.get(slot)
            if not isinstance(payload, dict):
                continue
            expires_at = self.parse_stored_datetime(payload.get("expires_at"))
            if expires_at is None or expires_at <= dt_util.utcnow():
                ended = True
                continue
            loaded[slot] = {
                "value": False,
                "reason": payload.get("reason", "Manual override"),
                "set_at": self.parse_stored_datetime(payload.get("set_at")),
                "expires_at": expires_at,
                "suspended": loaded.get(slot),
            }
        return ended

    def _load_force(
        self, stored: Any, loaded: dict[str, dict[str, Any] | None]
    ) -> bool:
        """Read the running forces; return whether something ended meanwhile."""
        if stored is None:
            return False
        if not isinstance(stored, dict):
            raise ValueError("force")
        now = dt_util.utcnow()
        damaged = self._damaged
        choice = stored.get("choice")
        self.force.choice = number(choice)
        if choice is not None and self.force.choice is None:
            damaged.append("choice")
        stored_last = stored.get("last") or {}
        if not isinstance(stored_last, dict):
            damaged.append("last")
            stored_last = {}
        for target, last in stored_last.items():
            last = last if isinstance(last, dict) else {}
            at = self.parse_stored_datetime(last.get("at"))
            soc = last.get("target_soc")
            if (
                target not in SLOTS
                or at is None
                or not isinstance(last.get("result"), str)
                or (soc is not None and number(soc) is None)
            ):
                damaged.append(f"last {target}")
                continue
            self.force.last[target] = {**last, "at": at, "target_soc": number(soc)}
        ended = False
        for target, slot in SLOTS.items():
            payload = stored.get(target)
            if not isinstance(payload, dict):
                continue
            record = {
                **payload,
                "value": True,
                "set_at": self.parse_stored_datetime(payload.get("set_at")),
                "expires_at": self.parse_stored_datetime(payload.get("expires_at")),
            }
            expires_at = record["expires_at"]
            if not _is_still(record.get("still")):
                del record["still"]
                damaged.append("still")
            if target == "battery":
                record["target_soc"] = number(payload.get("target_soc"))
                if record["target_soc"] is None or expires_at is None:
                    # Without a percentage and an end it could go on for ever.
                    damaged.append(target)
                    continue
            if expires_at is not None and expires_at <= now:
                self.force.last[target] = {
                    "result": "time",
                    "at": expires_at,
                    "target_soc": record.get("target_soc"),
                }
                ended = True
                continue
            if loaded.get(slot):
                record["suspended"] = loaded[slot]
            loaded[slot] = record
        return ended or bool(damaged)

    def _force_to_save(self) -> dict[str, Any]:
        """Return the part of the file that older versions do not read."""
        force = self.force
        result: dict[str, Any] = {}
        for target in SLOTS:
            if record := force.record(target):
                result[target] = {
                    key: value
                    for key, value in record.items()
                    if key not in ("value", "suspended", "paused")
                }
                for key in ("set_at", "expires_at"):
                    result[target][key] = self.serialize_stored_datetime(
                        record.get(key)
                    )
        if force.last:
            result["last"] = {
                target: {**last, "at": self.serialize_stored_datetime(last["at"])}
                for target, last in force.last.items()
            }
        if force.choice is not None:
            result["choice"] = force.choice
        return result

    async def persist(self) -> None:
        """Persist active manual overrides for restart recovery.

        A running force is stored apart. An older version then only sees the
        choice that waits behind it, such as "never charge".
        """
        if self.store is None:
            return

        overrides_to_save: dict[str, dict[str, Any]] = {}
        waits: dict[str, dict[str, Any]] = {}
        for key, override in self.slots.items():
            if is_force(override):
                override = override.get("suspended")
            if not override:
                continue
            if override.get("suspended"):
                # An older version then sees "never charge", the safe one.
                waits[key] = {
                    "reason": override.get("reason"),
                    "set_at": self.serialize_stored_datetime(override.get("set_at")),
                    "expires_at": self.serialize_stored_datetime(
                        override.get("expires_at")
                    ),
                }
                override = override["suspended"]
            overrides_to_save[key] = {
                "value": override.get("value"),
                "reason": override.get("reason"),
                "set_at": self.serialize_stored_datetime(override.get("set_at")),
                "expires_at": self.serialize_stored_datetime(
                    override.get("expires_at")
                ),
            }
            if override.get("with"):
                overrides_to_save[key]["with"] = override["with"]

        payload: dict[str, Any] = {"overrides": overrides_to_save}
        if waits:
            payload["waits"] = waits
        if force := self._force_to_save():
            payload["force"] = force
        await self.store.async_save(payload)

    def schedule_persist(self) -> None:
        """Persist manual overrides without blocking sync callers."""
        coordinator = self._coordinator
        if self.store is None:
            return
        coordinator.hass.async_create_task(self.persist())

    async def set_override(
        self,
        target: str,
        value: bool | None,
        duration: timedelta | None,
        reason: str | None,
        charger_limit: int | None = None,
        grid_setpoint: int | None = None,
        target_soc: float | None = None,
    ) -> None:
        """Apply a manual override for battery/car decisions, charger limit, or grid setpoint.

        Charging the battery ends at ``target_soc`` (full when not given) and after
        12 hours at the latest. A "never charge" waits behind it and comes back.
        """
        now = dt_util.utcnow()
        expires_at = now + duration if duration is not None else None
        resolved_targets = set(self.resolve_targets(target))

        if value is not None:
            if CAR in resolved_targets and self.blocked():
                self.slots[CAR] = None
            manual_reason = reason or ("force charge" if value else "force wait")
            for coordinator_key in resolved_targets:
                if coordinator_key in ("battery_grid_charging", "car_grid_charging"):
                    kind = "battery" if coordinator_key == BATTERY else "car"
                    if value:
                        record = self.force.make_record(
                            kind, target_soc, duration, manual_reason, now
                        )
                    else:
                        # The last choice wins: it also ends a running force.
                        self.force.end(kind, "stopped", now)
                        record = {
                            "value": value,
                            "reason": manual_reason,
                            "expires_at": expires_at,
                            "set_at": now,
                        }
                        never = self._never_charge(coordinator_key)
                        if expires_at is not None and never:
                            # It counts again when the wait is over.
                            record["suspended"] = never
                    self.slots[coordinator_key] = record
                    _LOGGER.info(
                        "Manual override set for %s → %s (expires %s)",
                        coordinator_key,
                        value,
                        expires_at.isoformat() if expires_at else "never",
                    )

        # Numeric overrides apply whenever the caller passes a value, regardless
        # of which boolean ``target`` was named.  The dashboard "Force Car
        # Charging" prompt bundles ``charger_limit`` and ``grid_setpoint`` into
        # the same ``target='car'`` service call, so gating these on the target
        # string would silently drop user input.
        # A number typed together with a force ends with that force.
        bundle = {"with": target} if value and target in (*SLOTS, "both") else {}
        if duration is None:
            expires_at = now + MAX_NUMBER_OVERRIDE
        if charger_limit is not None:
            self.slots["charger_limit"] = {
                "value": charger_limit,
                "reason": reason or "Manual charger limit override",
                "expires_at": expires_at,
                "set_at": now,
                **bundle,
            }
            _LOGGER.info(
                "Manual override set for charger_limit → %dW (expires %s)",
                charger_limit,
                expires_at.isoformat() if expires_at else "never",
            )

        if grid_setpoint is not None:
            self.slots["grid_setpoint"] = {
                "value": grid_setpoint,
                "reason": reason or "Manual grid setpoint override",
                "expires_at": expires_at,
                "set_at": now,
                **bundle,
            }
            _LOGGER.info(
                "Manual override set for grid_setpoint → %dW (expires %s)",
                grid_setpoint,
                expires_at.isoformat() if expires_at else "never",
            )

        self._chosen()
        await self.persist()

    async def clear(self, target: str | None = None) -> None:
        """Clear manual overrides for the given target (or all)."""
        effective_target = target or "all"
        for coordinator_key in self.resolve_targets(effective_target):
            if self.slots.get(coordinator_key):
                _LOGGER.info("Manual override cleared for %s", coordinator_key)
            self.slots[coordinator_key] = None
        self._chosen()
        await self.persist()

    async def start_force(
        self,
        target: str,
        target_soc: float | None = None,
        duration: timedelta | None = None,
        reason: str | None = None,
    ) -> None:
        """Charge the battery to a percentage, or the car, from now on."""
        if target == "battery":
            target_soc = self.force.target if target_soc is None else target_soc
            self.force.check_start(target_soc)
        for key in NUMBERS:
            # Starting again also replaces the numbers typed with the old force.
            typed = self.slots.get(key)
            if typed and typed.get("with") == target:
                self.slots[key] = None
        await self.set_override(
            target, True, duration, reason or "Forced by you", target_soc=target_soc
        )

    async def stop_force(self, target: str | None = None) -> None:
        """Stop the forces and typed numbers. "Never charge" is not touched."""
        now = dt_util.utcnow()
        for kind in SLOTS:
            if target in (None, "all", kind):
                self.force.end(kind, "stopped", now)
        if target in (None, "all"):
            for key in NUMBERS:
                self.slots[key] = None
        await self.persist()

    async def end_never_charge(self) -> None:
        """Switch "never charge" off; a running force goes on."""
        never = self._never_charge(BATTERY)
        if never is not None:
            slots = self.slots
            if slots[BATTERY] is never:
                slots[BATTERY] = None
            record = slots[BATTERY]
            while record:
                if record.get("suspended") is never:
                    del record["suspended"]
                record = record.get("suspended")
        self._chosen()
        await self.persist()

    def _never_charge(self, slot: str) -> dict[str, Any] | None:
        """Return the choice "never charge" without an end, also while it waits."""
        record = self.slots.get(slot)
        while record:
            if record.get("value") is False and record.get("expires_at") is None:
                return record
            record = record.get("suspended")
        return None

    def get_never_charge(self) -> dict[str, Any] | None:
        """Return "never charge", also while a wait or a force stands before it."""
        self.get(BATTERY)  # drops a choice that has ended
        return self._never_charge(BATTERY)

    async def set_force_target(self, value: float) -> None:
        """Remember the percentage for the next force."""
        self.force.choice = float(value)
        await self.persist()

    def apply(self, decision: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
        """Apply active manual overrides to the decision payload."""
        now = dt_util.utcnow()
        overrides_info: dict[str, Any] = {}
        base_trace = decision.get("strategy_trace") or []
        augmented_trace = list(base_trace)
        changed_targets: set[str] = set()

        expired_keys = [
            key
            for key, override in self.slots.items()
            if override and override.get("expires_at") and override["expires_at"] <= now
        ]
        for key in expired_keys:
            self._expire(key)
            _LOGGER.debug("Removed expired manual override: %s", key)
        if expired_keys:
            self.schedule_persist()

        for coordinator_key in self.slots:
            override = self.force.effective(coordinator_key)
            if not override:
                continue

            expires_at: datetime | None = override.get("expires_at")

            override_value = override["value"]
            manual_reason: str = override.get("reason", "Manual override")

            if coordinator_key in ("charger_limit", "grid_setpoint"):
                # A typed value counts as typed, also when it equals the
                # automatic value.
                decision[coordinator_key] = override_value
                changed_targets.add(coordinator_key)

                reason_key = f"{coordinator_key}_reason"
                existing_reason = decision.get(reason_key)
                if existing_reason:
                    decision[reason_key] = (
                        f"{existing_reason} (override: {manual_reason})"
                    )
                else:
                    decision[reason_key] = f"Manual override: {manual_reason}"

                overrides_info[coordinator_key] = {
                    "value": override_value,
                    "reason": manual_reason,
                    "set_at": (
                        override.get("set_at").isoformat()
                        if override.get("set_at")
                        else None
                    ),
                    "expires_at": expires_at.isoformat() if expires_at else None,
                }

            else:
                if not manual_reason or manual_reason == "Manual override":
                    manual_reason = (
                        "Manual override to charge"
                        if override_value
                        else "Manual override to wait"
                    )

                previous_value = decision.get(coordinator_key)
                decision[coordinator_key] = override_value
                if coordinator_key == "battery_grid_charging":
                    # A manual choice also ends the automatic reserve hold. The
                    # house load still comes before a car that shares the power.
                    # A rest ends like that too, but keeps nothing back.
                    rested = decision.pop("battery_rest", False)
                    if (
                        override_value
                        and decision.get("battery_reserve_hold")
                        and not rested
                    ):
                        decision["forced_during_reserve_hold"] = True
                    decision["battery_reserve_hold"] = False
                if previous_value != override_value or coordinator_key in (
                    "battery_grid_charging",
                    "car_grid_charging",
                ):
                    changed_targets.add(coordinator_key)

                reason_key = f"{coordinator_key}_reason"
                existing_reason = decision.get(reason_key)
                if existing_reason:
                    decision[reason_key] = (
                        f"{existing_reason} (override: {manual_reason})"
                    )
                else:
                    decision[reason_key] = f"Manual override: {manual_reason}"

                overrides_info[coordinator_key] = {
                    "value": override_value,
                    "reason": manual_reason,
                    "set_at": (
                        override.get("set_at").isoformat()
                        if override.get("set_at")
                        else None
                    ),
                    "expires_at": expires_at.isoformat() if expires_at else None,
                }

                augmented_trace.append(
                    {
                        "strategy": "ManualOverride",
                        "priority": -1,
                        "should_charge": override_value,
                        "reason": manual_reason,
                        "target": coordinator_key,
                    }
                )

        if overrides_info:
            decision["manual_overrides"] = overrides_info
            decision["strategy_trace"] = augmented_trace
        else:
            decision["manual_overrides"] = {}

        return decision, changed_targets
