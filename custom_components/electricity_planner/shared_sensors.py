"""The sensor of the shared targets, and that of a trial. Never both."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from .const import DOMAIN

_HOUSE_KEYS = (
    "name",
    "mode",
    "grid_target_w",
    "max_charge_w",
    "max_discharge_w",
    "short_w",
    "reason",
    "car_allowed",
    "car_limit_w",
    "private_rest",
    *(
        f"phase_{number}_{key}"
        for number in (1, 2, 3)
        for key in ("grid_target_w", "max_charge_w", "max_discharge_w")
    ),
)


class _Published(SensorEntity):
    """One set at a time; it is not available when it has ended."""

    _attr_should_poll = False
    _attr_icon = "mdi:home-battery-outline"
    _slug: str
    _label: str

    def __init__(self, entry: Any) -> None:
        """Set the ids."""
        self._there = self._gone = False
        self._until: datetime | None = None
        self._attr_available = False
        self._attr_unique_id = self.unique_id_of(entry)
        self.entity_id = f"sensor.{slugify(entry.title or DOMAIN)}_{self._slug}"
        self._attr_name = f"{entry.title} {self._label}"

    @classmethod
    def unique_id_of(cls, entry: Any) -> str:
        """Return the unique id."""
        return f"{entry.entry_id}_{cls._slug}"

    async def async_added_to_hass(self) -> None:
        """From now on it can show something, unless it is not wanted any more."""
        self._there = True
        if self._gone:
            # A moment later: Home Assistant still writes its first state after this.
            self.hass.loop.call_soon(self._remove)

    async def async_will_remove_from_hass(self) -> None:
        """Be quiet."""
        self._there = False

    def _remove(self) -> None:
        registry = er.async_get(self.hass)
        if registry.async_get(self.entity_id):
            registry.async_remove(self.entity_id)

    def _show(self) -> None:
        if self._there:
            self.async_write_ha_state()

    def _value(self, number: int) -> Any:
        raise NotImplementedError

    def publish(self, number: int, values: dict[str, Any], until: datetime) -> None:
        """Show a whole set at once."""
        self._attr_native_value = self._value(number)
        self._attr_extra_state_attributes = values
        self._attr_available, self._until = True, until
        self._show()

    def end_old(self, now: datetime) -> None:
        """Take a set away that has ended; it is never changed or made longer."""
        if self._until is not None and now > self._until:
            self._empty()

    def _empty(self) -> None:
        self._attr_available, self._until = False, None
        self._attr_native_value, self._attr_extra_state_attributes = None, {}
        self._show()

    def withdraw(self, for_good: bool) -> None:
        """Take the set away, and the sensor itself when it is not wanted any more."""
        self._empty()
        self._gone = for_good
        if for_good and self._there:
            self._remove()


class TargetsSensor(_Published):
    """The set for an automation that applies it."""

    _slug, _label = "shared_targets", "shared targets"
    # Three sets per minute: not for the history.
    _unrecorded_attributes = frozenset(
        {"contract", "number", "valid_from", "valid_until", "missing"}
        | {f"{role}_{key}" for role in ("first", "second") for key in _HOUSE_KEYS}
    )

    def _value(self, number: int) -> Any:
        return number


class TrialSensor(_Published):
    """What the set would be: one text, so that nothing can apply it by mistake."""

    _slug, _label = "shared_targets_trial", "shared targets (only a trial)"
    _unrecorded_attributes = frozenset({"trial_set"})

    def _value(self, number: int) -> Any:
        return "trial"
