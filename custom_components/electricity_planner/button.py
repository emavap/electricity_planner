"""Button platform for Electricity Planner."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .force_entities import force_buttons


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the buttons."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(force_buttons(coordinator, entry))
    # Two houses add their buttons by hand later, when the targets are on.
    if (meters := getattr(coordinator, "meters", None)) is not None:
        meters.shared.adders["button"] = async_add_entities
