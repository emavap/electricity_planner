"""A stored file: read with a time limit, and never written over when it was not read."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable
from contextlib import suppress
from itertools import count
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import write_utf8_file, write_utf8_file_atomic

_LOGGER = logging.getLogger(__name__)

_LIMIT_SECONDS = 10
# What it held is wrong. It was kept aside; a new file takes its place.
DAMAGED = "damaged"
# It could not be read (now). It stays where it is, for the next start.
UNREAD = "unread"


# Of every file in this process: who may write it, and the last write that counted.
_LOCK = threading.Lock()
_NUMBERS = count(1)
_OWNERS: dict[str, int] = {}
_WRITTEN: dict[str, int] = {}


def write_side_file(path: str, write: Callable[[str], None]) -> None:
    """Write beside the real file. This may hang: nobody waits behind it."""
    write(path)


class OneWriterStore(Store):
    """A Store of which only the newest object, and its newest write, reach the file.

    A write that hangs cannot be stopped; its thread goes on when the disk does. So it
    goes to a file beside the real one. Only then, under a lock of the whole process, it
    takes the place of the real one, if nothing newer came meanwhile.
    """

    def __init__(self, *args: Any, **options: Any) -> None:
        """Take the file over from every older object."""
        super().__init__(*args, **options)
        # The next write gives the file that is there this end, and does not lose it.
        self.keep_aside: str | None = None
        self._number: int | None = None
        with _LOCK:
            self._number = _OWNERS[self.key] = next(_NUMBERS)

    def let_go(self) -> None:
        """Write nothing any more."""
        with _LOCK:
            self._number = None

    def _replace(self, write: Callable[[str], None]) -> None:
        number = next(_NUMBERS)
        beside = f"{self.path}.{number}.new"
        try:
            write_side_file(beside, write)
            with _LOCK:
                mine = self._number is not None and self._number == _OWNERS[self.key]
                if mine and number > _WRITTEN.get(self.key, 0):
                    if self.keep_aside:
                        with suppress(FileNotFoundError):
                            os.replace(self.path, self.path + self.keep_aside)
                        self.keep_aside = None
                    os.replace(beside, self.path)
                    _WRITTEN[self.key] = number
                    return
            _LOGGER.info("An old write of %s is dropped", self.key)
        finally:
            with suppress(OSError):
                os.unlink(beside)

    # Home Assistant's own last step; the first form is that of 2024.12.
    def _write_data(self, *args: Any) -> None:
        if len(args) == 1:
            super()._write_data(*args)
            return
        write = super()._write_data
        self._replace(lambda path: write(path, args[1]))

    def _write_prepared_data(self, mode: str, json_data: str | bytes) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        write = write_utf8_file_atomic if self._atomic_writes else write_utf8_file
        self._replace(lambda path: write(path, json_data, self._private, mode=mode))

    async def async_remove(self) -> None:
        """Remove the file; a write that is still on its way does not bring it back."""
        self.let_go()
        await super().async_remove()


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

    def forget_waiting(self) -> None:
        """Drop a write that still waits. Home Assistant only does this after a write."""
        for name in (
            "_async_cleanup_delay_listener",
            "_async_cleanup_final_write_listener",
        ):
            if (drop := getattr(self._store, name, None)) is not None:
                drop()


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
