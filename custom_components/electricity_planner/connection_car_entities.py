"""The entities of a car behind an extra grid connection."""

from __future__ import annotations

from datetime import datetime, time
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.time import TimeEntity
from homeassistant.helpers.restore_state import (
    ExtraStoredData,
    RestoredExtraData,
    RestoreEntity,
)
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .connection_car import car_settings_of
from .entity_base import PlannerEntity

if TYPE_CHECKING:
    from .car_ready import CarReadyPlanner
    from .coordinator import ElectricityPlannerCoordinator


class _CarEntity(PlannerEntity):
    """An entity of the car behind another connection."""

    _kind: str
    _label: str

    def __init__(
        self, coordinator: ElectricityPlannerCoordinator, entry: Any, item: Any
    ) -> None:
        """Set the ids from the key, which never changes."""
        self._key = str(item["key"])
        self._suffix = f"connection_{self._key}_{self._kind}"
        self._slug = f"{slugify(self._key)}_{self._kind}"
        super().__init__(coordinator, entry)
        self._attr_name = f"{entry.title} {item.get('name') or self._key} {self._label}"

    @property
    def _planner(self) -> CarReadyPlanner:
        return self.coordinator.connection_cars.planners[self._key]


class ConnectionCarPlan(_CarEntity, SensorEntity):
    """What the plan would do."""

    _domain, _kind = "sensor", "car_plan"
    _label = "car plan (only watching)"
    _attr_icon = "mdi:car-clock"
    _shown = (
        "reason",
        "ready_at",
        "target_soc",
        "battery_soc",
        "battery_warning",
        "needed_kwh",
        "planned_windows",
        "next_start",
        "expected_soc_at_ready",
        "estimated_cost_eur",
        "estimated_cost_now_eur",
    )
    _unrecorded_attributes = frozenset(_shown) - {"reason", "battery_warning"}

    @property
    def _plan(self) -> dict[str, Any]:
        return self.coordinator.connection_cars.plans.get(self._key) or {}

    @property
    def native_value(self) -> str | None:
        """Return the state of the plan."""
        return self._plan.get("state")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the plan."""
        plan = {key: self._plan.get(key) for key in self._shown}
        if isinstance(plan["ready_at"], datetime):
            plan["ready_at"] = dt_util.as_local(plan["ready_at"]).isoformat()
        return plan


class ConnectionCarSwitch(_CarEntity, SwitchEntity, RestoreEntity):
    """Plan this charge."""

    _domain, _kind, _label = "switch", "car_ready_by", "car ready by"
    _attr_icon = "mdi:car-clock"

    @property
    def is_on(self) -> bool:
        """Return whether the plan is on for this session."""
        return self._planner.enabled

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Keep for which moment the owner asked it."""
        at = self._planner.ready_at
        return RestoredExtraData({"ready_at": at.isoformat() if at else None})

    async def async_added_to_hass(self) -> None:
        """Go on with the choice of before the start."""
        await super().async_added_to_hass()
        state = await self.async_get_last_state()
        extra = await self.async_get_last_extra_data()
        at = (extra.as_dict() if extra else {}).get("ready_at")
        moment = dt_util.parse_datetime(at) if isinstance(at, str) else None
        if state is not None and state.state == "on" and moment is not None:
            self._planner.ready_at, self._planner.enabled = moment, True

    async def _async_set(self, enabled: bool) -> None:
        await self._planner.async_set_enabled(enabled)
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Plan this charge."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop planning."""
        await self._async_set(False)


class ConnectionCarTime(_CarEntity, TimeEntity, RestoreEntity):
    """When that car must be ready."""

    _domain, _kind, _label = "time", "car_ready_time", "car ready time"
    _attr_icon = "mdi:clock-end"

    @property
    def native_value(self) -> time | None:
        """Return the chosen time."""
        return dt_util.parse_time(self._planner.ready_time)

    async def async_added_to_hass(self) -> None:
        """Go on with the time of before the start."""
        await super().async_added_to_hass()
        state = await self.async_get_last_state()
        value = dt_util.parse_time(state.state) if state is not None else None
        if value is not None:
            self._planner.ready_time = value.strftime("%H:%M")

    async def async_set_value(self, value: time) -> None:
        """Remember the time."""
        await self._planner.async_set_ready_time(value)
        self.async_write_ha_state()


def car_entities(
    coordinator: ElectricityPlannerCoordinator, entry: Any, kind: type[_CarEntity]
) -> list[Any]:
    """Return one entity per car behind an extra connection."""
    cars = coordinator.connection_cars
    return [
        kind(coordinator, entry, item)
        for item in car_settings_of(coordinator.config)
        if str(item["key"]) in cars.planners
    ]
