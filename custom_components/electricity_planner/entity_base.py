"""What the entities of the planner have in common: device, ids and reading."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import DOMAIN, INTEGRATION_VERSION
from .coordinator import ElectricityPlannerCoordinator

_DEVICE_NAMES = {
    "_automation": "Electricity Planner - Automation Controls",
    "_diagnostic": "Electricity Planner - Diagnostics & Monitoring",
}


def pick(source: dict[str, Any], *keys: str, **defaults: Any) -> dict[str, Any]:
    """Return some values of ``source``, with a default for a missing one."""
    return {key: source.get(key) for key in keys} | {
        key: source.get(key, default) for key, default in defaults.items()
    }


class PlannerEntity(CoordinatorEntity):
    """An entity with a fixed unique id."""

    coordinator: ElectricityPlannerCoordinator
    # "sensor", "switch" and so on.
    _domain: str
    # The end of the unique id, and of the entity id where that is fixed.
    _suffix: str
    _slug: str | None = None

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry
    ) -> None:
        """Set the ids."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{self._suffix}"
        if self._slug:
            title = slugify(entry.title or DOMAIN)
            self.entity_id = f"{self._domain}.{title}_{self._slug}"

    @property
    def _data(self) -> dict[str, Any]:
        """Return the last update; empty before the first one."""
        return self.coordinator.data or {}

    def _part(self, key: str) -> dict[str, Any]:
        """Return a part of the last update."""
        return self._data.get(key, {})


class ReportEntity(PlannerEntity):
    """An entity that shows something."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ElectricityPlannerCoordinator,
        entry: ConfigEntry,
        device_suffix: str = "",
    ) -> None:
        """Put the entity in its group."""
        super().__init__(coordinator, entry)
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{entry.entry_id}{device_suffix}")},
            "name": _DEVICE_NAMES.get(device_suffix, "Electricity Planner"),
            "manufacturer": "Electricity Planner",
            "model": "Electricity Planner",
            "sw_version": INTEGRATION_VERSION,
        }


class ControlEntity(PlannerEntity):
    """An entity that the user sets."""

    _label: str

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: ConfigEntry
    ) -> None:
        """Name the entity after the planner."""
        super().__init__(coordinator, entry)
        self._attr_name = f"{entry.title} {self._label}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": entry.title,
            "manufacturer": "Electricity Planner",
            "model": "Smart Charging Controller",
        }
