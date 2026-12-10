"""Keep Energy Advisor's SQLite files stable while Home Assistant backs up."""

from __future__ import annotations

import asyncio

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .grid_resale import BACKUP_GATE
from .sqlite_db import SQLiteDatabase

# How long a backup waits for running ledger and forecast database jobs.
PAUSE_TIMEOUT_SECONDS = 300
# Where the token of the backup that paused the ledger is kept. Home Assistant
# calls async_post_backup even when async_pre_backup failed, so only a backup
# that holds the token may resume the ledger.
_PAUSE_TOKEN = f"{DOMAIN}_backup_pause_token"
_PAUSED_DATABASES = f"{DOMAIN}_backup_paused_databases"


def _forecast_databases(hass: HomeAssistant) -> list[SQLiteDatabase]:
    databases = []
    for runtime_data in hass.data.get(DOMAIN, {}).values():
        for name in ("solar_coordinator", "household_coordinator"):
            database = getattr(getattr(runtime_data, name, None), "database", None)
            if isinstance(database, SQLiteDatabase) and not database.closed:
                databases.append(database)
    return databases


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
    paused: list[SQLiteDatabase] = []
    hass.data[_PAUSED_DATABASES] = paused
    try:
        async with asyncio.timeout(PAUSE_TIMEOUT_SECONDS):
            for database in _forecast_databases(hass):
                # Wait for the coordinator's running job, then keep it out
                # until the backup is done, with its WAL in the main file.
                await database.async_pause_for_backup()
                paused.append(database)
    except TimeoutError as err:
        _resume(hass)
        raise HomeAssistantError(
            "An Energy Advisor forecast database stayed busy; try the backup again"
        ) from err
    except BaseException:
        _resume(hass)
        raise


async def async_post_backup(hass: HomeAssistant) -> None:
    """Resume the ledger and forecast databases if this backup paused them."""
    _resume(hass)


def _resume(hass: HomeAssistant) -> None:
    for database in hass.data.pop(_PAUSED_DATABASES, []):
        database.resume_after_backup()
    BACKUP_GATE.resume(hass.data.pop(_PAUSE_TOKEN, None))
