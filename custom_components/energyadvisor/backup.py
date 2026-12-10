"""Keep Energy Advisor's SQLite files stable while Home Assistant backs up."""

from __future__ import annotations

import sqlite3

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, LOGGER
from .grid_resale import pause_for_backup, resume_after_backup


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


async def async_pre_backup(hass: HomeAssistant) -> None:
    """Pause grid resale ledger writes and flush forecast WAL files."""
    if not await hass.async_add_executor_job(pause_for_backup):
        raise HomeAssistantError(
            "Energy Advisor grid resale ledger stayed busy; try the backup again"
        )
    try:
        for conn in _forecast_connections(hass):
            await hass.async_add_executor_job(_checkpoint, conn)
    except BaseException:
        resume_after_backup()
        raise


async def async_post_backup(hass: HomeAssistant) -> None:
    """Resume grid resale ledger writes."""
    resume_after_backup()
