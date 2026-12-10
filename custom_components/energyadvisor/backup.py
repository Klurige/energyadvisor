"""Keep Energy Advisor's SQLite files stable while Home Assistant backs up."""

from __future__ import annotations

import asyncio
import sqlite3

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, LOGGER
from .grid_resale import BACKUP_GATE

# How long a backup waits for running ledger operations to finish.
PAUSE_TIMEOUT_SECONDS = 300
# Where the token of the backup that paused the ledger is kept. Home Assistant
# calls async_post_backup even when async_pre_backup failed, so only a backup
# that holds the token may resume the ledger.
_PAUSE_TOKEN = f"{DOMAIN}_backup_pause_token"


def _checkpoint(conn: sqlite3.Connection | None) -> None:
    """Move forecast WAL contents into the main file before it is copied."""
    if conn is None:
        return
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as err:
        LOGGER.debug("Forecast database checkpoint before backup failed: %s", err)


def _forecast_connections(hass: HomeAssistant) -> list[sqlite3.Connection | None]:
    connections: list[sqlite3.Connection | None] = []
    for runtime_data in hass.data.get(DOMAIN, {}).values():
        for name in ("solar_coordinator", "household_coordinator"):
            coordinator = getattr(runtime_data, name, None)
            connections.append(getattr(coordinator, "_db", None))
    return connections


def _resume_if_paused(pausing: asyncio.Future[object | None]) -> None:
    """Undo a pause that completed after its backup was cancelled."""
    if not pausing.cancelled() and pausing.exception() is None:
        BACKUP_GATE.resume(pausing.result())


async def async_pre_backup(hass: HomeAssistant) -> None:
    """Pause grid resale ledger writes and flush forecast WAL files."""
    pausing = hass.async_add_executor_job(BACKUP_GATE.pause, PAUSE_TIMEOUT_SECONDS)
    try:
        # The worker thread cannot be stopped, so a cancelled backup must not
        # lose track of a pause that it completes afterwards.
        token = await asyncio.shield(pausing)
    except asyncio.CancelledError:
        pausing.add_done_callback(_resume_if_paused)
        raise
    if token is None:
        raise HomeAssistantError(
            "Energy Advisor grid resale ledger stayed busy; try the backup again"
        )
    hass.data[_PAUSE_TOKEN] = token
    try:
        for conn in _forecast_connections(hass):
            await hass.async_add_executor_job(_checkpoint, conn)
    except BaseException:
        BACKUP_GATE.resume(hass.data.pop(_PAUSE_TOKEN, None))
        raise


async def async_post_backup(hass: HomeAssistant) -> None:
    """Resume grid resale ledger writes if this backup paused them."""
    BACKUP_GATE.resume(hass.data.pop(_PAUSE_TOKEN, None))
