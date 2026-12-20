"""Coordinator for the household Load forecast sensor.

The coordinator stores raw meter history in SQLite and rebuilds a seasonal
baseline forecast from retained slot rows once enough history is available.
Until then it keeps a cold-start fallback profile so the sensor always
publishes a slot for every quarter hour of today and tomorrow.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import datetime
import json
import logging
import os
import sqlite3
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_CENTRAL_HEATING_ACTIVE_ENTITY,
    CONF_CENTRAL_HEATING_POWER_ENTITY,
    CONF_CENTRAL_HEATING_POWER_W,
    CONF_DEHUMIDIFIER_POWER_ENTITY,
    CONF_DEHUMIDIFIER_POWER_W,
    CONF_POOL_PUMP_POWER_ENTITY,
    CONF_POOL_PUMP_POWER_W,
    CONF_POWER_METER_CONSUMPTION,
    CONF_WATER_HEATER_ACTIVE_ENTITY,
    CONF_WATER_HEATER_POWER_ENTITY,
    CONF_WATER_HEATER_POWER_W,
)
from ..sqlite_db import SQLiteDatabase
from ..util import slot_index_at
from .household_capture import HouseholdCaptureMixin
from .household_forecast_build import HouseholdForecastBuildMixin
from .household_history import HouseholdHistoryMixin

# Imported from here by the sensors and the tests.
from .household_model import (
    DB_SCHEMA_VERSION,
    QUALITY_STATUS_FALLBACK,
    QUALITY_WARNING_META_KEY,
    QUALITY_WARNING_REQUIRED_METER_MISSING,
    QUALITY_WARNING_RETENTION,
    RAW_REQUIRED_POLL_INTERVAL,
    SLOT_MINUTES,
    STATIC_LOAD_FORECAST_KW,
    STATIC_REASON,
    STORE_MODE,
    STORE_VERSION,
    _CaptureTarget,
    _ForecastSummary,
    _LatestEventSample,
    _LatestNumericSample,
)

_LOGGER = logging.getLogger(__name__)

RAW_SAMPLES_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS {name} (
        ts_utc TEXT NOT NULL,
        sensor_key TEXT NOT NULL,
        value REAL NOT NULL,
        unit TEXT,
        quality TEXT NOT NULL,
        PRIMARY KEY (sensor_key, ts_utc)
    ) WITHOUT ROWID
    """
RAW_EVENTS_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS {name} (
        ts_utc TEXT NOT NULL,
        event_key TEXT NOT NULL,
        state_num REAL,
        state_text TEXT,
        quality TEXT NOT NULL,
        PRIMARY KEY (event_key, ts_utc)
    ) WITHOUT ROWID
    """


class HouseholdForecastCoordinator(
    HouseholdCaptureMixin, HouseholdHistoryMixin, HouseholdForecastBuildMixin
):
    """Expose a learned household load forecast profile and keep housekeeping."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
    ) -> None:
        self.hass = hass
        self.entry = entry

        self._listeners: list[Callable[[], None]] = []
        self._capture_listeners: list[Callable[[], None]] = []
        self._update_callbacks: list[Callable[[], None]] = []
        self._load_forecast_kw = STATIC_LOAD_FORECAST_KW
        self._status_message: str = STATIC_REASON
        self._last_forecast_generation = dt_util.now().strftime("%Y-%m-%dT%H:%M")
        self._forecast_slots: list[dict[str, object]] = []
        # Seasonal forecast before the residual correction. Residuals are
        # measured against it so a correction never feeds back into itself.
        self._base_forecast_slots: list[dict[str, object]] = []
        self._forecast_summary = _ForecastSummary()
        self._store = Store(
            hass,
            STORE_VERSION,
            f"energyadvisor_household_forecast_{entry.entry_id}",
        )

        # Every use of the connection holds its lock, a backup included.
        self.database = SQLiteDatabase(hass, "household forecast", self._open_db)
        self._db_write_lock = self.database.lock
        self._pending_raw_samples: list[tuple[str, str, float, str | None, str]] = []
        self._pending_raw_events: list[tuple[str, str, float, str, str]] = []
        self._unsub_raw_flush: Callable[[], None] | None = None
        # True while a history rebuild runs as one transaction, so helpers
        # that normally commit their own writes leave the commit to it.
        self._rebuilding = False
        self._capture_targets: dict[str, _CaptureTarget] = {}
        self._latest_numeric_samples: dict[str, _LatestNumericSample] = {}
        self._latest_event_samples: dict[str, _LatestEventSample] = {}
        self._quality_warning_state: dict[str, datetime] = {}
        self._last_polled_utc_by_key: dict[str, datetime] = {}
        self._last_raw_prune_utc: datetime | None = None
        self._last_finalized_slot_utc: datetime | None = None
        self._last_generation_utc: datetime | None = None
        self._history_rebuilt_in_full = False
        self._initial_rebuild_task: asyncio.Task[None] | None = None
        self._pending_tasks: set[asyncio.Task[None]] = set()
        self._stopping = False

    # -- Config helpers --------------------------------------------------

    @property
    def _meter_entity(self) -> str:
        return self.entry.options.get(CONF_POWER_METER_CONSUMPTION, "")

    @property
    def _water_heater_entity(self) -> str:
        return self.entry.options.get(CONF_WATER_HEATER_ACTIVE_ENTITY, "")

    @property
    def _central_heating_entity(self) -> str:
        return self.entry.options.get(CONF_CENTRAL_HEATING_ACTIVE_ENTITY, "")

    def _option_float(self, key: str) -> float | None:
        """Return a numeric config option when it is present and valid."""
        value = self.entry.options.get(key)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @property
    def _water_heater_power_entity(self) -> str:
        return self.entry.options.get(CONF_WATER_HEATER_POWER_ENTITY, "")

    @property
    def _water_heater_power_w(self) -> float | None:
        return self._option_float(CONF_WATER_HEATER_POWER_W)

    @property
    def _central_heating_power_entity(self) -> str:
        return self.entry.options.get(CONF_CENTRAL_HEATING_POWER_ENTITY, "")

    @property
    def _central_heating_power_w(self) -> float | None:
        return self._option_float(CONF_CENTRAL_HEATING_POWER_W)

    @property
    def _pool_pump_power_entity(self) -> str:
        return self.entry.options.get(CONF_POOL_PUMP_POWER_ENTITY, "")

    @property
    def _pool_pump_power_w(self) -> float | None:
        return self._option_float(CONF_POOL_PUMP_POWER_W)

    @property
    def _dehumidifier_power_entity(self) -> str:
        return self.entry.options.get(CONF_DEHUMIDIFIER_POWER_ENTITY, "")

    @property
    def _dehumidifier_power_w(self) -> float | None:
        return self._option_float(CONF_DEHUMIDIFIER_POWER_W)

    # -- Public forecast values ------------------------------------------

    @property
    def load_forecast_kw(self) -> float:
        """Return the household load forecast for the current slot."""
        return self.current_load_kw

    @property
    def base_load_kw(self) -> float:
        """Backward-compatible alias for load forecast in kW."""
        return self.load_forecast_kw

    @property
    def household_load_forecast_w(self) -> float:
        """Return the current-slot household-only forecast in watts."""
        return self.current_household_only_kw * 1000.0

    @property
    def household_base_load_w(self) -> float:
        """Backward-compatible alias for load forecast in watts."""
        return self.household_load_forecast_w

    @property
    def forecast_slots(self) -> list[dict[str, object]]:
        """Return 15-minute component and total forecasts for the 48-hour horizon."""
        if self._forecast_slots:
            return [dict(slot) for slot in self._forecast_slots]
        return self._build_constant_forecast_slots(self._load_forecast_kw)

    @property
    def current_load_kw(self) -> float:
        """Return the household-only load for the current local-time slot."""
        value = self._current_slot_load_kw(self.forecast_slots)
        if value is not None:
            return value
        return round(self._load_forecast_kw, 3)

    @property
    def current_household_only_kw(self) -> float:
        """Return the household-only load for the slot covering now."""
        return self.current_load_kw

    @property
    def current_total_kw(self) -> float:
        """Return total forecast consumption for the slot covering now."""
        value = self._current_slot_value(self.forecast_slots, "total")
        if value is not None:
            return value
        return self.current_load_kw

    def _current_slot_value(
        self, slots: list[dict[str, object]], key: str
    ) -> float | None:
        """Return a forecast field for the slot covering the current local time.

        The ``forecasts`` array is anchored to local midnight (slot 0), so the
        current in-progress slot is not always index 0. This looks up the
        slot that actually covers "now" rather than assuming index 0.
        """
        index = self._current_slot_index_local()
        if index is not None and slots and 0 <= index < len(slots):
            try:
                return round(float(slots[index][key]), 3)
            except (KeyError, TypeError, ValueError):
                pass
        return None

    def _current_slot_load_kw(self, slots: list[dict[str, object]]) -> float | None:
        """Return the household-only load of the slot covering the current time."""
        index = self._current_slot_index_local()
        if index is not None and slots and 0 <= index < len(slots):
            try:
                slot = slots[index]
                return round(float(slot["household_only"]), 3)
            except (KeyError, TypeError, ValueError):
                pass
        return None

    def _current_slot_index_local(self, now: datetime | None = None) -> int | None:
        """Return the index of the slot covering now in today's slot grid.

        The grid steps in UTC from local midnight, so on DST days the index is
        not the wall-clock minutes since midnight divided by the slot length.
        """
        now_utc = dt_util.as_utc(now if now is not None else dt_util.now())
        return slot_index_at(
            self._forecast_slot_starts_utc(now_utc),
            now_utc,
            slot_minutes=SLOT_MINUTES,
        )

    @property
    def learning_nights(self) -> int:
        """Return the number of retained learning days."""
        return self._forecast_summary.learning_nights

    @property
    def data_since(self) -> str | None:
        """Return the oldest retained learning date."""
        return self._forecast_summary.data_since

    @property
    def last_sample_date(self) -> str | None:
        """Return the most recent learned sample date."""
        return self._forecast_summary.last_sample_date

    @property
    def last_sample_kw(self) -> float | None:
        """Return the most recent learned sample in kW."""
        return self._forecast_summary.last_sample_kw

    @property
    def last_valid_required_sample(self) -> str | None:
        """Return the most recent valid required meter sample timestamp."""
        return self._forecast_summary.last_valid_required_sample

    @property
    def reason(self) -> str:
        """Return a human-readable status message."""
        if self._status_message != STATIC_REASON:
            return self._status_message
        return self._forecast_summary.reason or self._status_message

    @property
    def quality_status(self) -> str:
        """Return the current diagnostic quality status."""
        return self._forecast_summary.quality_status

    @property
    def quality_warnings(self) -> list[str]:
        """Return machine-readable diagnostic warnings."""
        return list(self._forecast_summary.quality_warnings)

    @property
    def last_forecast_generation(self) -> str:
        """Return the timestamp of the last forecast shell generation."""
        return self._last_forecast_generation

    # -- Lifecycle -------------------------------------------------------

    async def async_setup(self, *, defer_initial_rebuild: bool = False) -> None:
        """Load cached forecasts, optionally rebuilding history in the background."""
        await self._async_load_state()
        if not self._meter_entity:
            _LOGGER.warning(
                "Household forecast cannot start because the household meter is missing"
            )
            self._set_status(
                "Household forecast is waiting for the required household meter."
            )
            self._forecast_summary = _ForecastSummary(
                reason=self._status_message,
                quality_status=QUALITY_STATUS_FALLBACK,
                quality_warnings=[QUALITY_WARNING_REQUIRED_METER_MISSING],
            )
            return

        self._capture_targets = self._build_capture_targets()
        await self._async_initialize_capture_db()

        self._listeners.append(
            async_track_time_change(
                self.hass,
                self._handle_forecast_refresh,
                minute=[0, 15, 30, 45],
                second=0,
            )
        )

        self._capture_listeners.append(
            async_track_state_change_event(
                self.hass,
                list(self._capture_targets),
                self._handle_raw_state_change,
            )
        )
        self._capture_listeners.append(
            async_track_time_interval(
                self.hass,
                self._handle_raw_poll,
                RAW_REQUIRED_POLL_INTERVAL,
            )
        )
        _LOGGER.info(
            "Household forecast refresh cadence set to quarter-hour for validation; "
            "the 15-minute slot grid remains day-anchored."
        )
        rebuild_now = dt_util.utcnow()
        if defer_initial_rebuild:
            self._initial_rebuild_task = self.hass.async_create_background_task(
                self._async_refresh_forecast(rebuild_now),
                "energyadvisor initial household history rebuild",
            )
            return
        if await self._async_finalize_history(rebuild_now):
            self._last_forecast_generation = dt_util.as_local(rebuild_now).strftime(
                "%Y-%m-%dT%H:%M"
            )

    async def async_shutdown(self) -> None:
        """Remove listeners and stop scheduling updates."""
        self._stopping = True
        for remove in self._capture_listeners:
            remove()
        self._capture_listeners.clear()
        for remove in self._listeners:
            remove()
        self._listeners.clear()
        tasks = set(self._pending_tasks)
        if self._initial_rebuild_task is not None:
            tasks.add(self._initial_rebuild_task)
        try:
            # Cancelling an executor await does not stop its SQLite work.
            if tasks:
                await asyncio.wait(tasks)
                for task in tasks:
                    if not task.cancelled() and task.exception() is not None:
                        _LOGGER.error(
                            "Household forecast task failed before shutdown",
                            exc_info=task.exception(),
                        )
        finally:
            self._initial_rebuild_task = None
            if self._unsub_raw_flush is not None:
                self._unsub_raw_flush()
                self._unsub_raw_flush = None
            if self._db is not None:
                async with self._db_write_lock:
                    await self._async_write_pending_raw_locked()
                    self.database.closed = True
                    await self.hass.async_add_executor_job(self._close_db_sync)

    def register_update_callback(self, cb: Callable[[], None]) -> None:
        """Register a callback for state changes."""
        self._update_callbacks.append(cb)

    def unregister_update_callback(self, cb: Callable[[], None]) -> None:
        """Remove a previously registered callback."""
        try:
            self._update_callbacks.remove(cb)
        except ValueError:
            pass

    # -- Internal helpers ------------------------------------------------

    def _notify_update(self) -> None:
        """Notify listeners that public values changed."""
        if self._stopping:
            return
        for cb in tuple(self._update_callbacks):
            try:
                cb()
            except Exception:
                _LOGGER.exception("Error notifying household forecast listeners")

    def _set_status(self, message: str) -> None:
        """Update the status message and notify listeners when changed."""
        if message == self._status_message:
            return
        self._status_message = message
        self._notify_update()

    def _prune_quality_warning_state(self, now_utc: datetime) -> None:
        """Keep only recent warning codes in memory."""
        cutoff_utc = self._normalize_utc_timestamp(now_utc) - QUALITY_WARNING_RETENTION
        self._quality_warning_state = {
            code: ts
            for code, ts in self._quality_warning_state.items()
            if ts >= cutoff_utc
        }

    def _load_quality_warning_state_sync(self) -> None:
        """Load the persisted quality-warning state from SQLite."""
        db = self._ensure_db()
        row = db.execute(
            "SELECT value FROM meta WHERE key = ?",
            (QUALITY_WARNING_META_KEY,),
        ).fetchone()
        self._quality_warning_state.clear()
        if not row or not row[0]:
            return

        try:
            payload = json.loads(str(row[0]))
        except json.JSONDecodeError:
            _LOGGER.warning("Household forecast stored quality warnings were invalid")
            return
        if not isinstance(payload, Mapping):
            return

        now_utc = self._normalize_utc_timestamp(dt_util.now())
        cutoff_utc = now_utc - QUALITY_WARNING_RETENTION
        for code, timestamp_text in payload.items():
            try:
                timestamp = self._parse_utc_timestamp(str(timestamp_text))
            except (TypeError, ValueError):
                continue
            if timestamp >= cutoff_utc:
                self._quality_warning_state[str(code)] = timestamp

    def _store_quality_warning_state_sync(self) -> None:
        """Persist the in-memory quality-warning state to SQLite."""
        db = self._ensure_db()
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (
                QUALITY_WARNING_META_KEY,
                json.dumps(
                    {
                        code: self._format_utc_timestamp(ts)
                        for code, ts in self._quality_warning_state.items()
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            ),
        )
        if not self._rebuilding:
            db.commit()

    def _record_quality_warning_sync(
        self, warning_code: str, timestamp_utc: datetime | None = None
    ) -> None:
        """Remember a recent quality warning for diagnostics."""
        warning_timestamp = self._normalize_utc_timestamp(timestamp_utc)
        self._quality_warning_state[warning_code] = warning_timestamp
        self._prune_quality_warning_state(warning_timestamp)
        self._store_quality_warning_state_sync()

    async def _async_record_quality_warning(
        self, warning_code: str, timestamp_utc: datetime | None = None
    ) -> None:
        """Record a quality warning from an async capture path."""
        warning_timestamp = self._normalize_utc_timestamp(timestamp_utc)
        async with self._db_write_lock:
            await self.hass.async_add_executor_job(
                self._record_quality_warning_sync,
                warning_code,
                warning_timestamp,
            )

    def _active_quality_warning_codes(self, now_utc: datetime) -> set[str]:
        """Return warning codes that are still recent enough to show."""
        self._prune_quality_warning_state(now_utc)
        return set(self._quality_warning_state)

    def _serialize_state(self) -> dict[str, Any]:
        """Serialize static housekeeping state."""
        return {
            "mode": STORE_MODE,
            "load_forecast_kw": self.load_forecast_kw,
        }

    def _restore_state(self, data: Mapping[str, Any]) -> bool:
        """Restore static housekeeping state from storage.

        Returns True when the payload should be normalized and persisted.
        """
        legacy_payload = "samples" in data or "window" in data
        if legacy_payload or "base_load_kw" in data:
            self._load_forecast_kw = STATIC_LOAD_FORECAST_KW
            return True

        restored_load_forecast = data.get("load_forecast_kw")
        if restored_load_forecast is None:
            self._load_forecast_kw = STATIC_LOAD_FORECAST_KW
            return True

        try:
            self._load_forecast_kw = float(restored_load_forecast)
        except (TypeError, ValueError):
            self._load_forecast_kw = STATIC_LOAD_FORECAST_KW
            return True

        return data.get("mode") != STORE_MODE

    async def _async_load_state(self) -> None:
        """Load persisted housekeeping state from storage."""
        data = await self._store.async_load()
        if not data:
            return
        if not isinstance(data, Mapping):
            _LOGGER.warning("Household forecast storage contained unexpected data")
            return
        changed = self._restore_state(data)
        if changed:
            await self._async_save_state()

    async def _async_save_state(self) -> None:
        """Persist static housekeeping state."""
        await self._store.async_save(self._serialize_state())

    @callback
    def _handle_forecast_refresh(self, _now=None) -> None:
        """Refresh the forecast shell on the validation heartbeat."""
        refresh_now = dt_util.now()
        self._last_forecast_generation = refresh_now.strftime("%Y-%m-%dT%H:%M")
        _LOGGER.info(
            "Household forecast refresh tick at %s: republishing the day-anchored shell",
            self._last_forecast_generation,
        )
        self._notify_update()
        self._schedule_async_task(self._async_refresh_forecast(refresh_now))

    # -- SQLite persistence ----------------------------------------------

    def _db_path(self) -> str:
        storage_dir = os.path.join(self.hass.config.config_dir, ".storage")
        os.makedirs(storage_dir, exist_ok=True)
        return os.path.join(
            storage_dir, f"energyadvisor_household_forecast_{self.entry.entry_id}.db"
        )

    def _open_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path(), check_same_thread=False)
        # Only takes effect on a new, empty file; older files get it in
        # _migrate_raw_tables_to_key_order.
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        self._migrate_raw_tables_to_key_order(conn)
        # Rows are keyed and stored by sensor and time, the order every read
        # uses, so no second index copies the table.
        conn.execute(RAW_SAMPLES_TABLE_SQL.format(name="raw_samples"))
        # Interval energy was stored here but never read; the rebuild derives
        # it from raw_samples each time. Dropping it halves sample writes.
        conn.execute("DROP TABLE IF EXISTS interval_energy")
        conn.execute(RAW_EVENTS_TABLE_SQL.format(name="raw_events"))
        conn.execute("""
            CREATE TABLE IF NOT EXISTS slot_rows (
                slot_start_utc TEXT NOT NULL PRIMARY KEY,
                slot_energy_kwh REAL NOT NULL,
                load_kw REAL NOT NULL,
                sample_count INTEGER NOT NULL,
                quality_score REAL NOT NULL,
                features_json TEXT NOT NULL
            )
            """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS forecast_runs (
                generated_at_utc TEXT NOT NULL,
                slot_start_utc TEXT NOT NULL,
                load_kw REAL NOT NULL,
                water_heater_kw REAL NOT NULL DEFAULT 0,
                central_heating_kw REAL NOT NULL DEFAULT 0,
                total_kw REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (generated_at_utc, slot_start_utc)
            )
            """)
        forecast_columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(forecast_runs)")
        }
        for column in ("water_heater_kw", "central_heating_kw", "total_kw"):
            if column not in forecast_columns:
                conn.execute(
                    f"ALTER TABLE forecast_runs ADD COLUMN {column} "
                    "REAL NOT NULL DEFAULT 0"
                )
        conn.execute("UPDATE forecast_runs SET total_kw = load_kw WHERE total_kw = 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_forecast_runs_generated "
            "ON forecast_runs(generated_at_utc DESC)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT NOT NULL PRIMARY KEY,
                value TEXT NOT NULL
            )
            """)

        version_row = conn.execute("PRAGMA user_version").fetchone()
        version = int(version_row[0] if version_row else 0)
        if version < DB_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {DB_SCHEMA_VERSION}")
        conn.commit()
        return conn

    @staticmethod
    def _migrate_raw_tables_to_key_order(conn: sqlite3.Connection) -> None:
        """Rebuild schema-2 raw tables keyed by sensor and time, then vacuum.

        Schema 2 stored each sample three times: in the rowid table, in the
        (ts_utc, key) primary-key index and in a (key, ts_utc) index. Rows are
        copied unchanged, so no history is lost.
        """
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if (
            version >= 3
            or not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_samples'"
            ).fetchone()
        ):
            return
        _LOGGER.info("Rebuilding the household forecast database (schema 3)")
        conn.execute("BEGIN")
        try:
            for table, create_sql, columns in (
                (
                    "raw_samples",
                    RAW_SAMPLES_TABLE_SQL,
                    "ts_utc, sensor_key, value, unit, quality",
                ),
                (
                    "raw_events",
                    RAW_EVENTS_TABLE_SQL,
                    "ts_utc, event_key, state_num, state_text, quality",
                ),
            ):
                if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone():
                    continue
                conn.execute(f"DROP TABLE IF EXISTS {table}_v3")
                conn.execute(create_sql.format(name=f"{table}_v3"))
                conn.execute(
                    f"INSERT INTO {table}_v3 ({columns}) "
                    f"SELECT {columns} FROM {table}"
                )
                conn.execute(f"DROP TABLE {table}")
                conn.execute(f"ALTER TABLE {table}_v3 RENAME TO {table}")
            conn.execute("PRAGMA user_version = 3")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        # A changed auto_vacuum mode needs a full VACUUM to take effect.
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("VACUUM")

    @property
    def _db(self) -> sqlite3.Connection | None:
        return self.database.conn

    @_db.setter
    def _db(self, conn: sqlite3.Connection | None) -> None:
        self.database.conn = conn

    def _ensure_db(self) -> sqlite3.Connection:
        return self.database.connection

    def _close_db_sync(self) -> None:
        """Checkpoint WAL then close the database connection."""
        self.database.close_sync()

    # -- Energy aggregation ----------------------------------------------

    async def _async_finalize_history(self, now_utc: datetime | None = None) -> bool:
        """Rebuild the interval, slot, and forecast history for the meter."""
        finalize_now = self._normalize_utc_timestamp(now_utc)
        async with self._db_write_lock:
            await self._async_write_pending_raw_locked()
            return await self.hass.async_add_executor_job(
                self._rebuild_history_sync,
                finalize_now,
            )

    async def _async_refresh_forecast(self, now_utc: datetime | None = None) -> None:
        """Refresh the learned forecast and notify listeners when it changes."""
        try:
            updated = await self._async_finalize_history(now_utc)
        except Exception:
            # The rebuild rolled back; the next quarter hour tries again.
            _LOGGER.exception("Household forecast history rebuild failed")
            return
        if updated:
            if self._last_generation_utc is not None:
                self._last_forecast_generation = dt_util.as_local(
                    self._last_generation_utc
                ).strftime("%Y-%m-%dT%H:%M")
            self._notify_update()
