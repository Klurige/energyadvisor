"""One SQLite connection shared by a coordinator's executor jobs.

The forecast coordinators keep a connection open and use it from executor
threads. This class owns that connection and the asyncio lock that keeps their
jobs, a backup's checkpoint and the final close from overlapping, so the
connection is never used by two threads at once or after it is closed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging
import sqlite3
from typing import Any, TypeVar

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")


class SQLiteDatabase:
    """A lazily opened connection whose users take ``lock`` around each job."""

    def __init__(
        self, hass: HomeAssistant, name: str, opener: Callable[[], sqlite3.Connection]
    ) -> None:
        self.hass = hass
        self.name = name
        self._opener = opener
        self.lock = asyncio.Lock()
        self.conn: sqlite3.Connection | None = None
        self.closed = False
        self._paused_for_backup = False

    @property
    def connection(self) -> sqlite3.Connection:
        """Return the connection, opening it on first use (executor only)."""
        if self.conn is None:
            if self.closed:
                raise RuntimeError(f"The {self.name} database is closed")
            self.conn = self._opener()
        return self.conn

    async def async_run(self, func: Callable[..., _T], *args: Any) -> _T:
        """Run func(*args) in the executor while holding the lock."""
        async with self.lock:
            return await self.hass.async_add_executor_job(func, *args)

    def close_sync(self) -> None:
        """Checkpoint the WAL into the main file and close (lock held)."""
        if self.conn is not None:
            with contextlib.suppress(sqlite3.Error):
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.conn.close()
            self.conn = None

    async def async_close(self) -> None:
        """Close for good, after the job that holds the lock finishes."""
        async with self.lock:
            self.closed = True
            if self.conn is not None:
                await self.hass.async_add_executor_job(self.close_sync)

    async def async_pause_for_backup(self) -> None:
        """Hold the lock until resumed, with the WAL moved into the main file.

        A backup then copies a file that no job is changing.
        """
        await self.lock.acquire()
        self._paused_for_backup = True
        if self.conn is None:
            return
        try:
            await self.hass.async_add_executor_job(
                self.conn.execute, "PRAGMA wal_checkpoint(TRUNCATE)"
            )
        except sqlite3.Error as err:
            _LOGGER.debug("%s checkpoint before backup failed: %s", self.name, err)

    def resume_after_backup(self) -> None:
        """Release the lock taken by async_pause_for_backup, if it was."""
        if self._paused_for_backup:
            self._paused_for_backup = False
            self.lock.release()
