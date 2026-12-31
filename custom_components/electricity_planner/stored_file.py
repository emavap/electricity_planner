"""A stored file: read with a time limit, and never written over when it was not read."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

_LIMIT_SECONDS = 10
# What it held is wrong. It was kept aside; a new file takes its place.
DAMAGED = "damaged"
# It could not be read (now). It stays where it is, for the next start.
UNREAD = "unread"


class StoredFile:
    """Home Assistant's Store, for a file that may be damaged or slow."""

    def __init__(self, hass: HomeAssistant, store: Any, name: str) -> None:
        self._hass = hass
        self._store = store
        self.name = name
        self.problem: str | None = None
        self.missing = False

    @property
    def _path(self) -> str | None:
        return getattr(self._store, "path", None)

    async def async_load(self) -> Any:
        """Return what is stored; None when there is nothing usable."""
        if self.problem:
            return None
        try:
            async with asyncio.timeout(_LIMIT_SECONDS):
                there = self._path and await self._hass.async_add_executor_job(
                    os.path.exists, self._path
                )
                stored = await self._store.async_load()
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            await self.async_keep_aside(repr(err))
            return None
        except Exception as err:
            self.problem = UNREAD
            _LOGGER.error(
                "The file with %s could not be read (%r). It is not changed, and "
                "read again at the next start",
                self.name,
                err,
            )
            return None
        if stored is None and there:
            # Home Assistant found no JSON in it and may have moved it already.
            await self.async_keep_aside("no usable content")
        elif stored is not None and not isinstance(stored, (bool, dict)):
            await self.async_keep_aside("not the expected content")
            return None
        self.missing = stored is None and not self.problem
        return stored

    async def async_keep_aside(self, why: str) -> None:
        """Move a damaged file away, so that nothing writes over it."""
        self.problem = DAMAGED if await self._move() else UNREAD
        _LOGGER.error(
            "The file with %s is damaged (%s). %s",
            self.name,
            why,
            (
                "It was kept next to it, with .corrupt in its name"
                if self.problem == DAMAGED
                else "It could not be moved, so nothing is written there"
            ),
        )

    async def _move(self) -> bool:
        def move() -> None:
            if self._path and os.path.exists(self._path):
                os.rename(
                    self._path, f"{self._path}.corrupt.{dt_util.utcnow().isoformat()}"
                )

        try:
            async with asyncio.timeout(_LIMIT_SECONDS):
                await self._hass.async_add_executor_job(move)
        except OSError:
            return False
        return True

    async def async_save(self, data: Any) -> None:
        """Write, unless the file there was not read."""
        if self.problem != UNREAD:
            await self._store.async_save(data)

    def async_delay_save(self, data_func: Callable[[], Any], delay: float = 0) -> None:
        """Write later, unless the file there was not read."""
        if self.problem != UNREAD:
            self._store.async_delay_save(data_func, delay)


class ChoiceFile(StoredFile):
    """A file with choices of the owner. Only a new choice is written to it."""

    async def async_save(self, data: Any) -> None:
        """Write a choice; a file that was not read is moved away first."""
        if self.problem == UNREAD:
            if not await self._move():
                _LOGGER.error(
                    "The new choice about %s is not stored: it counts until the "
                    "next start",
                    self.name,
                )
                return
            self.problem = DAMAGED
        await super().async_save(data)
