"""Capture of the household meter and appliance readings into SQLite."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
import logging
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import State, callback
from homeassistant.helpers.event import (
    async_call_later,
)
from homeassistant.util import dt as dt_util

from ..config_flow_helpers import (
    ALL_OPTIMIZER_ENTITY_KEYS,
    HOUSEHOLD_BINARY_ENTITY_KEYS,
)
from ..const import (
    CONF_POWER_METER_CONSUMPTION,
)
from .household_model import (
    _ACTIVE_EVENT_STATES,
    _ENERGY_UNITS,
    _INACTIVE_EVENT_STATES,
    _NUMERIC_STATE_PATTERN,
    _POWER_UNITS,
    FORECAST_RUN_FULL_RETENTION,
    FORECAST_RUN_RETENTION_DAYS,
    METER_ENTITY_META_KEY,
    QUALITY_WARNING_INVALID_SAMPLE_DROPPED,
    QUALITY_WARNING_META_KEY,
    RAW_HEARTBEAT_SECONDS,
    RAW_OPTIONAL_POLL_INTERVAL,
    RAW_REQUIRED_POLL_INTERVAL,
    RAW_SAMPLE_FLUSH_SECONDS,
    RAW_SAMPLE_RETENTION_DAYS,
    SLOT_ROW_RETENTION_DAYS,
    STATIC_LOAD_FORECAST_KW,
    _CaptureTarget,
    _ForecastSummary,
    _LatestEventSample,
    _LatestNumericSample,
)

_LOGGER = logging.getLogger(__name__)


class HouseholdCaptureMixin:
    """Raw sample capture for HouseholdForecastCoordinator."""

    def _parse_utc_timestamp(self, timestamp: str) -> datetime:
        """Parse a stored UTC timestamp string."""
        parsed = datetime.fromisoformat(timestamp)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def _format_utc_timestamp(self, timestamp: datetime) -> str:
        """Format a UTC timestamp for storage."""
        utc_timestamp = timestamp.astimezone(UTC)
        return utc_timestamp.isoformat(timespec="seconds")

    def _normalize_utc_timestamp(self, timestamp: datetime | None) -> datetime:
        """Return a timezone-aware UTC timestamp."""
        if timestamp is None:
            return dt_util.utcnow()
        if timestamp.tzinfo is None:
            return timestamp.replace(tzinfo=UTC)
        return timestamp.astimezone(UTC)

    def _state_timestamp_utc(
        self, state: State, fallback: datetime | None = None
    ) -> datetime:
        """Return a UTC timestamp for a Home Assistant state."""
        timestamp = getattr(state, "last_updated", None) or getattr(
            state, "last_changed", None
        )
        if timestamp is None:
            timestamp = fallback or dt_util.utcnow()
        return self._normalize_utc_timestamp(timestamp)

    def _extract_unit(self, state: State) -> str | None:
        """Return the reported unit of measurement, if any."""
        attributes = getattr(state, "attributes", {})
        if not isinstance(attributes, Mapping):
            return None
        unit = attributes.get("unit_of_measurement")
        if unit is None:
            unit = attributes.get("unit")
        if unit is None:
            return None
        unit_text = str(unit).strip()
        return unit_text or None

    def _coerce_numeric_state(self, state_value: object) -> float | None:
        """Parse a numeric Home Assistant state string."""
        if state_value is None:
            return None
        text = str(state_value).strip()
        if not text or text in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
            return None
        match = _NUMERIC_STATE_PATTERN.search(text.replace("\xa0", " "))
        if match is None:
            return None
        try:
            return float(match.group(0).replace(",", "."))
        except ValueError:
            return None

    def _coerce_event_state_num(self, state_text: str) -> float | None:
        """Map a binary/on-off style state string to a numeric flag."""
        normalized = state_text.strip().lower()
        if normalized in _ACTIVE_EVENT_STATES:
            return 1.0
        if normalized in _INACTIVE_EVENT_STATES:
            return 0.0
        return None

    def _build_capture_targets(self) -> dict[str, _CaptureTarget]:
        """Collect all configured entities that should be raw-captured."""
        targets: dict[str, _CaptureTarget] = {}
        for key in ALL_OPTIMIZER_ENTITY_KEYS:
            entity_id = self.entry.options.get(key)
            if not isinstance(entity_id, str) or not entity_id:
                continue
            poll_interval = (
                RAW_REQUIRED_POLL_INTERVAL
                if key == CONF_POWER_METER_CONSUMPTION
                else RAW_OPTIONAL_POLL_INTERVAL
            )
            targets[entity_id] = _CaptureTarget(
                key=key,
                entity_id=entity_id,
                is_event=key in HOUSEHOLD_BINARY_ENTITY_KEYS,
                poll_interval=poll_interval,
            )
        return targets

    @callback
    def _schedule_raw_flush(self) -> None:
        if self._unsub_raw_flush is None:
            self._unsub_raw_flush = async_call_later(
                self.hass, RAW_SAMPLE_FLUSH_SECONDS, self._async_flush_raw_timer
            )

    async def _async_flush_raw_timer(self, _now: datetime) -> None:
        self._unsub_raw_flush = None
        async with self._db_write_lock:
            await self._async_write_pending_raw_locked()

    async def _async_write_pending_raw_locked(self) -> None:
        """Write buffered raw samples; the caller holds the write lock."""
        samples, self._pending_raw_samples = self._pending_raw_samples, []
        events, self._pending_raw_events = self._pending_raw_events, []
        if (samples or events) and self._db is not None:
            await self.hass.async_add_executor_job(
                self._write_raw_rows_sync, samples, events
            )

    def _write_raw_rows_sync(
        self,
        samples: list[tuple[str, str, float, str | None, str]],
        events: list[tuple[str, str, float, str, str]],
    ) -> None:
        """Store buffered raw numeric and event samples in one transaction."""
        db = self._ensure_db()
        db.executemany(
            "INSERT OR REPLACE INTO raw_samples "
            "(ts_utc, sensor_key, value, unit, quality) VALUES (?, ?, ?, ?, ?)",
            samples,
        )
        db.executemany(
            "INSERT OR REPLACE INTO raw_events "
            "(ts_utc, event_key, state_num, state_text, quality) VALUES (?, ?, ?, ?, ?)",
            events,
        )
        db.commit()

    def _purge_old_data_sync(self, now_utc: datetime) -> None:
        """Prune aged rows from all persistence tables."""
        db = self._ensure_db()
        raw_cutoff = self._format_utc_timestamp(
            now_utc - timedelta(days=RAW_SAMPLE_RETENTION_DAYS)
        )
        slot_cutoff = self._format_utc_timestamp(
            now_utc - timedelta(days=SLOT_ROW_RETENTION_DAYS)
        )
        forecast_cutoff = self._format_utc_timestamp(
            now_utc - timedelta(days=FORECAST_RUN_RETENTION_DAYS)
        )
        db.execute("DELETE FROM raw_samples WHERE ts_utc < ?", (raw_cutoff,))
        db.execute("DELETE FROM raw_events WHERE ts_utc < ?", (raw_cutoff,))
        db.execute("DELETE FROM slot_rows WHERE slot_start_utc < ?", (slot_cutoff,))
        db.execute(
            "DELETE FROM forecast_runs WHERE generated_at_utc < ?",
            (forecast_cutoff,),
        )
        # Only the latest run is read back; older ones are kept hourly.
        db.execute(
            "DELETE FROM forecast_runs WHERE generated_at_utc < ? "
            "AND generated_at_utc NOT IN ("
            "SELECT MIN(generated_at_utc) FROM forecast_runs "
            "GROUP BY substr(generated_at_utc, 1, 13))",
            (self._format_utc_timestamp(now_utc - FORECAST_RUN_FULL_RETENTION),),
        )
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            ("last_raw_prune_utc", self._format_utc_timestamp(now_utc)),
        )
        db.commit()
        # Give the pages of pruned rows back to the file system. The pragma
        # frees one page per step, so it must be read to the end.
        db.execute("PRAGMA incremental_vacuum").fetchall()

    def _reset_history_if_meter_changed_sync(self) -> None:
        """Drop meter-derived history when the configured meter entity changed.

        A new meter entity has its own counter, so mixing its samples with the
        old ones creates jumps and rows that belong to a different source.
        Appliance samples and events are independent of the meter and are kept.
        """
        db = self._ensure_db()
        current_entity = self._meter_entity
        row = db.execute(
            "SELECT value FROM meta WHERE key = ?", (METER_ENTITY_META_KEY,)
        ).fetchone()
        stored_entity = str(row[0]) if row and row[0] else None
        if stored_entity == current_entity:
            return

        if stored_entity is not None:
            _LOGGER.warning(
                "Household meter changed from %s to %s; discarding meter history",
                stored_entity,
                current_entity,
            )
            db.execute(
                "DELETE FROM raw_samples WHERE sensor_key = ?",
                (CONF_POWER_METER_CONSUMPTION,),
            )
            db.execute("DELETE FROM slot_rows")
            db.execute("DELETE FROM forecast_runs")
            db.execute(
                "DELETE FROM meta WHERE key IN (?, ?, ?)",
                (
                    "last_finalized_slot_utc",
                    "last_generation_utc",
                    QUALITY_WARNING_META_KEY,
                ),
            )
            self._last_finalized_slot_utc = None
            self._last_generation_utc = None
            self._history_rebuilt_in_full = False
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (METER_ENTITY_META_KEY, current_entity),
        )
        db.commit()

    def _load_capture_cache_sync(self) -> None:
        """Load the most recent persisted raw rows into memory."""
        self._reset_history_if_meter_changed_sync()
        db = self._ensure_db()
        self._latest_numeric_samples.clear()
        self._latest_event_samples.clear()
        self._quality_warning_state.clear()
        self._last_polled_utc_by_key.clear()
        self._forecast_slots = []
        self._base_forecast_slots = []
        self._forecast_summary = _ForecastSummary()

        for target in self._capture_targets.values():
            if target.is_event:
                row = db.execute(
                    "SELECT ts_utc, state_num, state_text, quality FROM raw_events "
                    "WHERE event_key = ? ORDER BY ts_utc DESC LIMIT 1",
                    (target.key,),
                ).fetchone()
                if row is None:
                    continue
                self._latest_event_samples[target.key] = _LatestEventSample(
                    ts_utc=self._parse_utc_timestamp(str(row[0])),
                    state_num=float(row[1]) if row[1] is not None else 0.0,
                    state_text=str(row[2] or ""),
                )
                continue

            row = db.execute(
                "SELECT ts_utc, value, unit, quality FROM raw_samples "
                "WHERE sensor_key = ? ORDER BY ts_utc DESC LIMIT 1",
                (target.key,),
            ).fetchone()
            if row is None:
                continue
            self._latest_numeric_samples[target.key] = _LatestNumericSample(
                ts_utc=self._parse_utc_timestamp(str(row[0])),
                value=float(row[1]),
                unit=str(row[2]).strip() if row[2] is not None else None,
            )
        generation_row = db.execute(
            "SELECT value FROM meta WHERE key = ?",
            ("last_generation_utc",),
        ).fetchone()
        if generation_row and generation_row[0]:
            self._last_generation_utc = self._parse_utc_timestamp(
                str(generation_row[0])
            )
            self._last_forecast_generation = dt_util.as_local(
                self._last_generation_utc
            ).strftime("%Y-%m-%dT%H:%M")

        finalized_row = db.execute(
            "SELECT value FROM meta WHERE key = ?",
            ("last_finalized_slot_utc",),
        ).fetchone()
        if finalized_row and finalized_row[0]:
            self._last_finalized_slot_utc = self._parse_utc_timestamp(
                str(finalized_row[0])
            )

        prune_row = db.execute(
            "SELECT value FROM meta WHERE key = ?",
            ("last_raw_prune_utc",),
        ).fetchone()
        if prune_row and prune_row[0]:
            self._last_raw_prune_utc = self._parse_utc_timestamp(str(prune_row[0]))

        self._load_quality_warning_state_sync()

        latest_forecast_row = db.execute(
            "SELECT generated_at_utc FROM forecast_runs "
            "ORDER BY generated_at_utc DESC LIMIT 1"
        ).fetchone()
        if latest_forecast_row and latest_forecast_row[0]:
            latest_generation_utc = self._parse_utc_timestamp(
                str(latest_forecast_row[0])
            )
            self._last_generation_utc = latest_generation_utc
            self._last_forecast_generation = dt_util.as_local(
                latest_generation_utc
            ).strftime("%Y-%m-%dT%H:%M")
            forecast_rows = db.execute(
                "SELECT slot_start_utc, load_kw, water_heater_kw, "
                "central_heating_kw, total_kw FROM forecast_runs "
                "WHERE generated_at_utc = ? ORDER BY slot_start_utc ASC",
                (self._format_utc_timestamp(latest_generation_utc),),
            ).fetchall()
            self._forecast_slots = [
                {
                    "from": dt_util.as_local(
                        self._parse_utc_timestamp(str(row[0]))
                    ).strftime("%Y-%m-%dT%H:%M"),
                    "household_only": round(float(row[1]), 3),
                    "water_heater": round(float(row[2]), 3),
                    "central_heating": round(float(row[3]), 3),
                    "total": round(float(row[4]), 3),
                }
                for row in forecast_rows
            ]
            if self._forecast_slots:
                current_load_kw = self._current_slot_load_kw(self._forecast_slots)
                if current_load_kw is None:
                    current_load_kw = STATIC_LOAD_FORECAST_KW
                self._load_forecast_kw = current_load_kw

        history_rows = self._load_historical_slot_rows_sync()
        if history_rows:
            self._forecast_summary = self._build_forecast_summary(
                history_rows,
                dt_util.now(),
            )

    async def _async_initialize_capture_db(self) -> None:
        """Open the SQLite history file and prime in-memory caches."""
        self._db = await self.hass.async_add_executor_job(self._open_db)
        await self.hass.async_add_executor_job(self._load_capture_cache_sync)

    async def _async_prune_raw_history(self, now_utc: datetime | None = None) -> None:
        """Prune old raw rows when the daily retention window has elapsed."""
        prune_now = self._normalize_utc_timestamp(now_utc)
        if (
            self._last_raw_prune_utc is not None
            and (prune_now - self._last_raw_prune_utc).total_seconds() < 86400
        ):
            return
        async with self._db_write_lock:
            await self._async_write_pending_raw_locked()
            await self.hass.async_add_executor_job(self._purge_old_data_sync, prune_now)
        self._last_raw_prune_utc = prune_now

    async def _async_store_numeric_sample(
        self,
        target: _CaptureTarget,
        state: State,
        *,
        source: str,
        captured_at: datetime | None = None,
    ) -> None:
        """Persist a numeric sample when it is new or due for a heartbeat."""
        value = self._coerce_numeric_state(getattr(state, "state", None))
        if value is None:
            await self._async_record_quality_warning(
                QUALITY_WARNING_INVALID_SAMPLE_DROPPED,
                captured_at or self._state_timestamp_utc(state),
            )
            return
        unit = self._extract_unit(state)
        ts_utc = self._normalize_utc_timestamp(
            captured_at or self._state_timestamp_utc(state)
        )

        last_sample = self._latest_numeric_samples.get(target.key)
        quality = "ok"
        if source == "poll" and last_sample is not None:
            same_value = last_sample.value == value and last_sample.unit == unit
            age_seconds = (ts_utc - last_sample.ts_utc).total_seconds()
            if same_value and age_seconds < RAW_HEARTBEAT_SECONDS:
                return
            if same_value:
                quality = "heartbeat"

        self._pending_raw_samples.append(
            (self._format_utc_timestamp(ts_utc), target.key, value, unit, quality)
        )
        self._schedule_raw_flush()
        self._latest_numeric_samples[target.key] = _LatestNumericSample(
            ts_utc=ts_utc,
            value=value,
            unit=unit,
        )

    async def _async_store_event_sample(
        self,
        target: _CaptureTarget,
        state: State,
        *,
        source: str,
        captured_at: datetime | None = None,
    ) -> None:
        """Persist a binary/event sample when it is new or due for a heartbeat."""
        state_text = str(getattr(state, "state", "")).strip()
        if not state_text or state_text in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
            await self._async_record_quality_warning(
                QUALITY_WARNING_INVALID_SAMPLE_DROPPED,
                captured_at or self._state_timestamp_utc(state),
            )
            return
        state_num = self._coerce_event_state_num(state_text)
        if state_num is None:
            await self._async_record_quality_warning(
                QUALITY_WARNING_INVALID_SAMPLE_DROPPED,
                captured_at or self._state_timestamp_utc(state),
            )
            return
        ts_utc = self._normalize_utc_timestamp(
            captured_at or self._state_timestamp_utc(state)
        )

        last_sample = self._latest_event_samples.get(target.key)
        quality = "ok"
        if source == "poll" and last_sample is not None:
            same_value = (
                last_sample.state_num == state_num
                and last_sample.state_text == state_text
            )
            age_seconds = (ts_utc - last_sample.ts_utc).total_seconds()
            if same_value and age_seconds < RAW_HEARTBEAT_SECONDS:
                return
            if same_value:
                quality = "heartbeat"

        self._pending_raw_events.append(
            (
                self._format_utc_timestamp(ts_utc),
                target.key,
                state_num,
                state_text,
                quality,
            )
        )
        self._schedule_raw_flush()
        self._latest_event_samples[target.key] = _LatestEventSample(
            ts_utc=ts_utc,
            state_num=state_num,
            state_text=state_text,
        )

    async def _async_capture_target(
        self,
        target: _CaptureTarget,
        state: State,
        *,
        source: str,
        captured_at: datetime | None = None,
    ) -> None:
        """Persist a state snapshot for one configured raw-capture target."""
        if target.is_event:
            await self._async_store_event_sample(
                target,
                state,
                source=source,
                captured_at=captured_at,
            )
            return
        await self._async_store_numeric_sample(
            target,
            state,
            source=source,
            captured_at=captured_at,
        )

    def _schedule_async_task(self, coro: Any) -> None:
        """Schedule a coroutine and close it if test doubles do not run tasks."""
        if self._stopping:
            coro.close()
            return
        task = self.hass.async_create_task(coro)
        if isinstance(task, asyncio.Task):
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)
        if task is None and hasattr(coro, "close"):
            coro.close()

    @callback
    def _handle_raw_state_change(self, event) -> None:
        """Persist state changes for the configured raw-capture entities."""
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        entity_id = getattr(new_state, "entity_id", None)
        if not entity_id:
            return
        target = self._capture_targets.get(entity_id)
        if target is None:
            return
        self._schedule_async_task(
            self._async_capture_target(target, new_state, source="event")
        )

    @callback
    def _handle_raw_poll(self, now: datetime | None = None) -> None:
        """Poll configured raw-capture targets to backfill heartbeat samples."""
        self._schedule_async_task(self._async_poll_targets(now))

    async def _async_poll_targets(self, now: datetime | None = None) -> None:
        """Poll tracked entities when their configured interval has elapsed."""
        poll_now = self._normalize_utc_timestamp(now)
        for target in self._capture_targets.values():
            last_polled = self._last_polled_utc_by_key.get(target.key)
            if last_polled is not None:
                elapsed = (poll_now - last_polled).total_seconds()
                if elapsed < target.poll_interval.total_seconds():
                    continue
            self._last_polled_utc_by_key[target.key] = poll_now

            state = self.hass.states.get(target.entity_id)
            if state is None or getattr(state, "state", None) in {
                STATE_UNKNOWN,
                STATE_UNAVAILABLE,
            }:
                continue
            await self._async_capture_target(
                target,
                state,
                source="poll",
                captured_at=poll_now,
            )

        await self._async_prune_raw_history(poll_now)

    def _unit_family(self, unit: str | None) -> str | None:
        """Classify a unit as power or energy."""
        if unit is None:
            return None
        normalized = unit.strip().lower()
        if normalized in _POWER_UNITS:
            return "power"
        if normalized in _ENERGY_UNITS:
            return "energy"
        return None

    def _unit_scale(self, unit: str | None) -> float | None:
        """Return the scale needed to convert a unit to kW or kWh."""
        if unit is None:
            return None
        stripped = unit.strip()
        # Unit symbols are case sensitive: "mW" is milliwatt, "MW" megawatt.
        if stripped in {"mW", "mWh"}:
            return 1e-6
        normalized = stripped.lower()
        return {
            "w": 0.001,
            "kw": 1.0,
            "mw": 1000.0,
            "wh": 0.001,
            "kwh": 1.0,
            "mwh": 1000.0,
        }.get(normalized)

    def _value_to_kw(self, value: float, unit: str | None) -> float | None:
        """Convert a power value to kW."""
        if self._unit_family(unit) != "power":
            return None
        scale = self._unit_scale(unit)
        if scale is None:
            return None
        return value * scale

    def _value_to_kwh(self, value: float, unit: str | None) -> float | None:
        """Convert an energy counter value to kWh."""
        if self._unit_family(unit) != "energy":
            return None
        scale = self._unit_scale(unit)
        if scale is None:
            return None
        return value * scale
