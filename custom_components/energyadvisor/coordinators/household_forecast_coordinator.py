"""Coordinator for the household Load forecast sensor.

The coordinator stores raw meter history in SQLite and rebuilds a seasonal
baseline forecast from retained slot rows once enough history is available.
Until then it keeps a cold-start fallback profile so the sensor always
publishes a slot for every quarter hour of today and tomorrow.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import json
import logging
import math
import os
import re
import sqlite3
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..config_flow_helpers import (
    ALL_OPTIMIZER_ENTITY_KEYS,
    HOUSEHOLD_BINARY_ENTITY_KEYS,
)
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
from ..util import local_day_slot_starts_utc, slot_index_at

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
STORE_MODE = "static"
DB_SCHEMA_VERSION = 2
SLOT_MINUTES = 15
FORECAST_HOURS = 48
# Slots on a day without a DST change; DST days have 4 fewer or more.
FORECAST_SLOT_COUNT = int((FORECAST_HOURS * 60) / SLOT_MINUTES)
FORECAST_COLD_START_MIN_FINALIZED_SLOTS = 24
FORECAST_MIN_HISTORY_DAYS = 7
SLOTS_PER_DAY = int((24 * 60) / SLOT_MINUTES)
FORECAST_TRAINING_WINDOW_DAYS = 56
FORECAST_HISTORY_WINDOW_DAYS = 180
FORECAST_TREND_WINDOW_SLOTS = 8
FORECAST_TREND_BLEND = 0.35
FORECAST_TREND_DECAY_SLOTS = 24.0
FORECAST_TREND_MAX_STALE_MINUTES = 60
FORECAST_RECENCY_HALF_LIFE_DAYS = 21.0
# Hard physical ceiling for a household meter. Anything above it is a counter
# jump or unit glitch, never real consumption.
MAX_PLAUSIBLE_LOAD_KW = 50.0
# Training rows far above the bulk of the history are dropped as glitches.
OUTLIER_PERCENTILE = 0.99
OUTLIER_PERCENTILE_MULTIPLE = 3.0
OUTLIER_MIN_CUTOFF_KW = 5.0
OUTLIER_MIN_ROWS = 100
# Share of the weight trimmed from each end of a seasonal bucket's values.
TRIMMED_MEAN_FRACTION = 0.1
TRIMMED_MEAN_MIN_SAMPLES = 5
# A fully observed slot with (almost) no metered energy means the meter source
# was not counting, not that the household used nothing.
STALLED_SLOT_MAX_GROSS_KWH = 0.001
STALLED_SLOT_MIN_QUALITY = 0.35
STALLED_DAY_MAX_SHARE = 0.5
STALLED_DAY_MIN_SLOTS = 24
# Counter noise below this is dropped silently, larger drops are resets.
NEGATIVE_DELTA_WARNING_KWH = 0.5
SPARSE_SAMPLING_MIN_QUALITY = 0.9
RESIDUAL_ALPHA = 0.35
RESIDUAL_ACTIVATION_THRESHOLD_KW = 0.25
RESIDUAL_MAX_CORRECTION_KW = 1.5
RESIDUAL_APPLY_HORIZON_SLOTS = 8
RESIDUAL_DECAY_FACTOR = 0.82
RESIDUAL_MIN_CONSECUTIVE_SLOTS = 2
RESIDUAL_MAX_STALE_MINUTES = 30
QUALITY_WARNING_RETENTION = timedelta(days=1)
STATIC_LOAD_FORECAST_W = 600.0
STATIC_LOAD_FORECAST_KW = STATIC_LOAD_FORECAST_W / 1000.0
STATIC_REASON = "Household forecast is in cold-start mode; using a fixed 600 W profile."
MAX_INTERVAL_FOR_SPIKES_SEC = 120
MAX_INTERVAL_FOR_TRAINING_SEC = 300
HARD_GAP_SEC = 1800
RAW_REQUIRED_POLL_INTERVAL = timedelta(seconds=60)
RAW_OPTIONAL_POLL_INTERVAL = timedelta(seconds=120)
RAW_HEARTBEAT_SECONDS = float(MAX_INTERVAL_FOR_SPIKES_SEC)
RAW_SAMPLE_RETENTION_DAYS = 21
# After the first full rebuild, only this many closed slots before the last
# finalized slot are rebuilt, so late samples are still picked up.
INCREMENTAL_REBUILD_MARGIN_SLOTS = 8
SLOT_ROW_RETENTION_DAYS = 180
FORECAST_RUN_RETENTION_DAYS = 14
_NUMERIC_STATE_PATTERN = re.compile(r"[-+]?(?:\d+(?:[.,]\d*)?|[.,]\d+)")
_ACTIVE_EVENT_STATES = {"on", "true", "active", "heating", "home"}
_INACTIVE_EVENT_STATES = {"off", "false", "inactive", "idle", "standby"}
_POWER_UNITS = {"w", "kw", "mw"}
_ENERGY_UNITS = {"wh", "kwh", "mwh"}
QUALITY_STATUS_OK = "ok"
QUALITY_STATUS_DEGRADED = "degraded"
QUALITY_STATUS_STALE = "stale"
QUALITY_STATUS_FALLBACK = "fallback"
QUALITY_WARNING_INSUFFICIENT_HISTORY = "insufficient_history"
QUALITY_WARNING_REQUIRED_METER_MISSING = "required_meter_missing"
QUALITY_WARNING_REQUIRED_METER_STALE = "required_meter_stale"
QUALITY_WARNING_REQUIRED_METER_OUTAGE = "required_meter_outage"
QUALITY_WARNING_SPARSE_SAMPLING = "sparse_sampling"
QUALITY_WARNING_INVALID_SAMPLE_DROPPED = "invalid_sample_dropped"
QUALITY_WARNING_WARMING_UP = "warming_up"
QUALITY_WARNING_META_KEY = "quality_warning_state"
METER_ENTITY_META_KEY = "meter_entity_id"


@dataclass(slots=True)
class _CaptureTarget:
    """Describe one configured raw-capture target."""

    key: str
    entity_id: str
    is_event: bool
    poll_interval: timedelta


@dataclass(slots=True)
class _LatestNumericSample:
    """Track the most recent numeric sample for a sensor key."""

    ts_utc: datetime
    value: float
    unit: str | None


@dataclass(slots=True)
class _LatestEventSample:
    """Track the most recent event sample for a binary key."""

    ts_utc: datetime
    state_num: float
    state_text: str


@dataclass(slots=True)
class _RawMeterSample:
    """Track one raw meter sample loaded from SQLite."""

    ts_utc: datetime
    value: float
    unit: str | None
    quality: str


@dataclass(slots=True)
class _RawEventSample:
    """Track one raw event sample loaded from SQLite."""

    ts_utc: datetime
    state_num: float
    state_text: str
    quality: str


@dataclass(slots=True)
class _IntervalEnergyRow:
    """Track one interval-energy row derived from consecutive meter samples."""

    ts_from_utc: datetime
    ts_to_utc: datetime
    delta_kwh: float
    interval_sec: int
    interval_kw: float
    quality: str


@dataclass(slots=True)
class _SlotAccumulator:
    """Accumulate interval energy into one 15-minute slot."""

    slot_start_utc: datetime
    slot_energy_kwh: float = 0.0
    subtracted_energy_kwh: float = 0.0
    water_heater_energy_kwh: float = 0.0
    central_heating_energy_kwh: float = 0.0
    other_appliance_energy_kwh: float = 0.0
    observed_seconds: float = 0.0
    sample_count: int = 0
    sparse_interval_count: int = 0


@dataclass(slots=True)
class _WeightedStats:
    """Track weighted samples for the seasonal profile."""

    samples: list[tuple[float, float]] = field(default_factory=list)

    @property
    def count(self) -> int:
        """Return the number of accumulated samples."""
        return len(self.samples)

    def add(self, value: float, weight: float) -> None:
        """Accumulate one weighted sample."""
        if weight <= 0.0 or not math.isfinite(value):
            return
        self.samples.append((value, weight))

    def mean(self) -> float | None:
        """Return the weighted mean, trimmed at both ends once there is enough data.

        Trimming removes a fixed share of the total weight from the lowest and
        the highest values, so a single glitch cannot dominate a seasonal bucket.
        """
        total_weight = sum(weight for _value, weight in self.samples)
        if total_weight <= 0.0:
            return None

        ordered = sorted(self.samples)
        values = [value for value, _weight in ordered]
        weights = [weight for _value, weight in ordered]
        if len(values) >= TRIMMED_MEAN_MIN_SAMPLES:
            trim_weight = TRIMMED_MEAN_FRACTION * total_weight
            for order in (range(len(weights)), range(len(weights) - 1, -1, -1)):
                remaining = trim_weight
                for index in order:
                    cut = min(weights[index], remaining)
                    weights[index] -= cut
                    remaining -= cut
                    if remaining <= 0.0:
                        break

        kept_weight = sum(weights)
        if kept_weight <= 0.0:
            return sum(v * w for v, w in self.samples) / total_weight
        return sum(v * w for v, w in zip(values, weights)) / kept_weight


@dataclass(slots=True)
class _HistoricalSlotRow:
    """Track one persisted slot row used to fit the seasonal profile."""

    slot_start_utc: datetime
    load_kw: float
    quality_score: float
    sample_count: int
    slot_index: int
    day_type: str
    is_holiday: bool
    water_heater_kw: float = 0.0
    central_heating_kw: float = 0.0
    has_component_history: bool = False
    # The meter reported no energy while the slot was observed, so it was not
    # counting and the slot says nothing about the household.
    stalled: bool = False


@dataclass(slots=True)
class _ForecastSummary:
    """Track the visible learning summary for the sensor attributes."""

    learning_nights: int = 0
    data_since: str | None = None
    last_sample_date: str | None = None
    last_sample_kw: float | None = None
    reason: str = STATIC_REASON
    quality_status: str = QUALITY_STATUS_FALLBACK
    quality_warnings: list[str] = field(default_factory=list)
    last_valid_required_sample: str | None = None


class HouseholdForecastCoordinator:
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

        self._db: sqlite3.Connection | None = None
        self._db_write_lock = asyncio.Lock()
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
            if self._db is not None:
                async with self._db_write_lock:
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
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS raw_samples (
                ts_utc TEXT NOT NULL,
                sensor_key TEXT NOT NULL,
                value REAL NOT NULL,
                unit TEXT,
                quality TEXT NOT NULL,
                PRIMARY KEY (ts_utc, sensor_key)
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_samples_sensor_ts "
            "ON raw_samples(sensor_key, ts_utc DESC)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS interval_energy (
                ts_from_utc TEXT NOT NULL,
                ts_to_utc TEXT NOT NULL,
                sensor_key TEXT NOT NULL,
                delta_kwh REAL NOT NULL,
                interval_sec INTEGER NOT NULL,
                interval_kw REAL NOT NULL,
                quality TEXT NOT NULL,
                PRIMARY KEY (ts_from_utc, sensor_key)
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_interval_energy_sensor_to "
            "ON interval_energy(sensor_key, ts_to_utc DESC)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS raw_events (
                ts_utc TEXT NOT NULL,
                event_key TEXT NOT NULL,
                state_num REAL,
                state_text TEXT,
                quality TEXT NOT NULL,
                PRIMARY KEY (ts_utc, event_key)
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_events_key_ts "
            "ON raw_events(event_key, ts_utc DESC)"
        )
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

    def _ensure_db(self) -> sqlite3.Connection:
        if self._db is None:
            self._db = self._open_db()
        return self._db

    def _close_db_sync(self) -> None:
        """Checkpoint WAL then close the database connection."""
        if self._db is not None:
            with contextlib.suppress(Exception):
                self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._db.close()
            self._db = None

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

    def _upsert_raw_sample_sync(
        self,
        sensor_key: str,
        ts_utc: datetime,
        value: float,
        unit: str | None,
        quality: str,
    ) -> None:
        """Store one raw numeric sample."""
        db = self._ensure_db()
        db.execute(
            "INSERT OR REPLACE INTO raw_samples "
            "(ts_utc, sensor_key, value, unit, quality) VALUES (?, ?, ?, ?, ?)",
            (
                self._format_utc_timestamp(ts_utc),
                sensor_key,
                value,
                unit,
                quality,
            ),
        )
        db.commit()

    def _upsert_raw_event_sync(
        self,
        event_key: str,
        ts_utc: datetime,
        state_num: float,
        state_text: str,
        quality: str,
    ) -> None:
        """Store one raw event sample."""
        db = self._ensure_db()
        db.execute(
            "INSERT OR REPLACE INTO raw_events "
            "(ts_utc, event_key, state_num, state_text, quality) VALUES (?, ?, ?, ?, ?)",
            (
                self._format_utc_timestamp(ts_utc),
                event_key,
                state_num,
                state_text,
                quality,
            ),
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
        db.execute("DELETE FROM interval_energy WHERE ts_to_utc < ?", (raw_cutoff,))
        db.execute("DELETE FROM raw_events WHERE ts_utc < ?", (raw_cutoff,))
        db.execute("DELETE FROM slot_rows WHERE slot_start_utc < ?", (slot_cutoff,))
        db.execute(
            "DELETE FROM forecast_runs WHERE generated_at_utc < ?",
            (forecast_cutoff,),
        )
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            ("last_raw_prune_utc", self._format_utc_timestamp(now_utc)),
        )
        db.commit()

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
            db.execute(
                "DELETE FROM interval_energy WHERE sensor_key = ?",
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

        async with self._db_write_lock:
            await self.hass.async_add_executor_job(
                self._upsert_raw_sample_sync,
                target.key,
                ts_utc,
                value,
                unit,
                quality,
            )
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

        async with self._db_write_lock:
            await self.hass.async_add_executor_job(
                self._upsert_raw_event_sync,
                target.key,
                ts_utc,
                state_num,
                state_text,
                quality,
            )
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

    # -- Energy aggregation ----------------------------------------------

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

    def _floor_to_slot_start_utc(self, timestamp: datetime) -> datetime:
        """Floor a timestamp to the start of its 15-minute slot."""
        normalized = self._normalize_utc_timestamp(timestamp)
        slot_minute = (normalized.minute // SLOT_MINUTES) * SLOT_MINUTES
        return normalized.replace(minute=slot_minute, second=0, microsecond=0)

    def _slot_day_type(self, slot_start_utc: datetime) -> str:
        """Map a slot start to the default day-type bucket."""
        local_slot_start = dt_util.as_local(slot_start_utc)
        weekday = local_slot_start.weekday()
        if weekday < 5:
            return "workday"
        if weekday == 5:
            return "saturday"
        return "sunday"

    def _slot_index(self, slot_start_utc: datetime) -> int:
        """Return the local 15-minute slot index within the day."""
        local_slot_start = dt_util.as_local(slot_start_utc)
        return (local_slot_start.hour * 60 + local_slot_start.minute) // SLOT_MINUTES

    def _event_flag_value(self, key: str) -> int:
        """Return 1 when the latest cached event sample is active."""
        sample = self._latest_event_samples.get(key)
        if sample is None:
            return 0
        return 1 if sample.state_num > 0.0 else 0

    def _build_interval_energy_row(
        self,
        previous: _RawMeterSample,
        current: _RawMeterSample,
    ) -> _IntervalEnergyRow | None:
        """Convert two meter samples into one interval-energy row."""
        interval_sec = int((current.ts_utc - previous.ts_utc).total_seconds())
        if interval_sec <= 0:
            return None

        previous_family = self._unit_family(previous.unit)
        current_family = self._unit_family(current.unit)
        if previous_family is None or current_family is None:
            self._record_quality_warning_sync(
                QUALITY_WARNING_INVALID_SAMPLE_DROPPED, current.ts_utc
            )
            return None
        if previous_family != current_family:
            self._record_quality_warning_sync(
                QUALITY_WARNING_INVALID_SAMPLE_DROPPED, current.ts_utc
            )
            return None

        quality = "ok"
        if interval_sec > MAX_INTERVAL_FOR_TRAINING_SEC:
            quality = "sparse_gap"
        elif previous.quality == "heartbeat" or current.quality == "heartbeat":
            quality = "heartbeat"

        if previous_family == "power":
            previous_kw = self._value_to_kw(previous.value, previous.unit)
            current_kw = self._value_to_kw(current.value, current.unit)
            if previous_kw is None or current_kw is None:
                self._record_quality_warning_sync(
                    QUALITY_WARNING_INVALID_SAMPLE_DROPPED, current.ts_utc
                )
                return None
            delta_kwh = ((previous_kw + current_kw) / 2.0) * (interval_sec / 3600.0)
        else:
            previous_kwh = self._value_to_kwh(previous.value, previous.unit)
            current_kwh = self._value_to_kwh(current.value, current.unit)
            if previous_kwh is None or current_kwh is None:
                self._record_quality_warning_sync(
                    QUALITY_WARNING_INVALID_SAMPLE_DROPPED, current.ts_utc
                )
                return None
            delta_kwh = current_kwh - previous_kwh
            if delta_kwh < 0:
                # Meters report slightly decreasing values now and then. Only a
                # real drop, like a counter reset, is worth a quality warning.
                if delta_kwh <= -NEGATIVE_DELTA_WARNING_KWH:
                    self._record_quality_warning_sync(
                        QUALITY_WARNING_INVALID_SAMPLE_DROPPED, current.ts_utc
                    )
                return None

        interval_hours = interval_sec / 3600.0
        interval_kw = delta_kwh / interval_hours if interval_hours > 0 else 0.0
        if (
            not math.isfinite(delta_kwh)
            or not math.isfinite(interval_kw)
            or delta_kwh < 0
            or interval_kw > MAX_PLAUSIBLE_LOAD_KW
        ):
            # Includes counter jumps, for example after the meter entity was
            # swapped for one with a different counter.
            self._record_quality_warning_sync(
                QUALITY_WARNING_INVALID_SAMPLE_DROPPED, current.ts_utc
            )
            return None

        return _IntervalEnergyRow(
            ts_from_utc=previous.ts_utc,
            ts_to_utc=current.ts_utc,
            delta_kwh=delta_kwh,
            interval_sec=interval_sec,
            interval_kw=interval_kw,
            quality=quality,
        )

    def _build_slot_features_json(
        self,
        slot_start_utc: datetime,
        accumulator: _SlotAccumulator,
    ) -> str:
        """Serialize the slot feature contract for persistence."""
        slot_duration_seconds = SLOT_MINUTES * 60
        features = {
            "slot_index": self._slot_index(slot_start_utc),
            "day_type": self._slot_day_type(slot_start_utc),
            "is_holiday": False,
            "gross_load_kwh": round(accumulator.slot_energy_kwh, 6),
            "known_load_kwh": round(
                accumulator.water_heater_energy_kwh
                + accumulator.central_heating_energy_kwh
                + accumulator.other_appliance_energy_kwh,
                6,
            ),
            "water_heater_kwh": round(accumulator.water_heater_energy_kwh, 6),
            "central_heating_kwh": round(accumulator.central_heating_energy_kwh, 6),
            "known_load_kw": round(
                (
                    accumulator.water_heater_energy_kwh
                    + accumulator.central_heating_energy_kwh
                    + accumulator.other_appliance_energy_kwh
                )
                / (SLOT_MINUTES / 60.0),
                3,
            ),
            "interval_count": accumulator.sample_count,
            "sparse_interval_count": accumulator.sparse_interval_count,
            "required_missing": (
                accumulator.sample_count == 0
                or accumulator.observed_seconds + 1e-6 < slot_duration_seconds
            ),
            "outdoor_temp_c": None,
            "event_flags": {
                "water_heater_active": self._event_flag_value(
                    CONF_WATER_HEATER_ACTIVE_ENTITY
                ),
                "central_heating_active": self._event_flag_value(
                    CONF_CENTRAL_HEATING_ACTIVE_ENTITY
                ),
            },
        }
        return json.dumps(features, separators=(",", ":"), sort_keys=True)

    def _build_slot_row(
        self,
        slot_start_utc: datetime,
        accumulator: _SlotAccumulator,
    ) -> tuple[str, float, float, int, float, str]:
        """Convert one slot accumulator into a database row.

        The load is the average power over the time the slot was actually
        observed, so a partly observed slot is not biased towards zero.
        ``slot_energy_kwh`` stays the measured net energy.
        """
        slot_duration_seconds = SLOT_MINUTES * 60
        gross_slot_energy_kwh = accumulator.slot_energy_kwh
        household_only_energy_kwh = max(
            0.0,
            gross_slot_energy_kwh
            - accumulator.water_heater_energy_kwh
            - accumulator.central_heating_energy_kwh,
        )
        load_kw = 0.0
        if accumulator.observed_seconds > 0:
            # Keep water heating and central heating out of household-only,
            # while leaving other household appliances in that component.
            full_slot_gross_kwh = gross_slot_energy_kwh * (
                slot_duration_seconds / accumulator.observed_seconds
            )
            load_kw = max(
                0.0,
                full_slot_gross_kwh
                - accumulator.water_heater_energy_kwh
                - accumulator.central_heating_energy_kwh,
            ) / (SLOT_MINUTES / 60.0)
        coverage_fraction = min(
            1.0, accumulator.observed_seconds / slot_duration_seconds
        )
        quality_score = 0.0
        if accumulator.sample_count > 0:
            quality_score = coverage_fraction
            if accumulator.sparse_interval_count:
                sparse_fraction = (
                    accumulator.sparse_interval_count / accumulator.sample_count
                )
                quality_score *= max(0.0, 1.0 - (0.5 * sparse_fraction))
        return (
            self._format_utc_timestamp(slot_start_utc),
            household_only_energy_kwh,
            load_kw,
            accumulator.sample_count,
            quality_score,
            self._build_slot_features_json(slot_start_utc, accumulator),
        )

    def _load_numeric_samples_sync(
        self, sensor_key: str, since_utc: datetime | None = None
    ) -> list[_RawMeterSample]:
        """Load retained numeric samples for one configured sensor.

        With ``since_utc`` only samples at or after it are loaded, plus the one
        sample just before it, so the interval spanning ``since_utc`` is kept.
        """
        db = self._ensure_db()
        if since_utc is None:
            rows = db.execute(
                "SELECT ts_utc, value, unit, quality FROM raw_samples "
                "WHERE sensor_key = ? ORDER BY ts_utc ASC",
                (sensor_key,),
            ).fetchall()
        else:
            since_text = self._format_utc_timestamp(since_utc)
            rows = db.execute(
                "SELECT ts_utc, value, unit, quality FROM raw_samples "
                "WHERE sensor_key = ? AND ts_utc >= ? ORDER BY ts_utc ASC",
                (sensor_key, since_text),
            ).fetchall()
            anchor = db.execute(
                "SELECT ts_utc, value, unit, quality FROM raw_samples "
                "WHERE sensor_key = ? AND ts_utc < ? ORDER BY ts_utc DESC LIMIT 1",
                (sensor_key, since_text),
            ).fetchall()
            rows = [*anchor, *rows]
        return [
            _RawMeterSample(
                ts_utc=self._parse_utc_timestamp(str(row[0])),
                value=float(row[1]),
                unit=str(row[2]).strip() if row[2] is not None else None,
                quality=str(row[3] or "ok"),
            )
            for row in rows
        ]

    def _load_meter_samples_sync(
        self, since_utc: datetime | None = None
    ) -> list[_RawMeterSample]:
        """Load retained raw meter samples ordered by timestamp."""
        return self._load_numeric_samples_sync(CONF_POWER_METER_CONSUMPTION, since_utc)

    def _load_event_samples_sync(
        self, event_key: str, since_utc: datetime | None = None
    ) -> list[_RawEventSample]:
        """Load retained event samples for one configured binary sensor.

        ``since_utc`` limits the load like ``_load_numeric_samples_sync``.
        """
        db = self._ensure_db()
        if since_utc is None:
            rows = db.execute(
                "SELECT ts_utc, state_num, state_text, quality FROM raw_events "
                "WHERE event_key = ? ORDER BY ts_utc ASC",
                (event_key,),
            ).fetchall()
        else:
            since_text = self._format_utc_timestamp(since_utc)
            rows = db.execute(
                "SELECT ts_utc, state_num, state_text, quality FROM raw_events "
                "WHERE event_key = ? AND ts_utc >= ? ORDER BY ts_utc ASC",
                (event_key, since_text),
            ).fetchall()
            anchor = db.execute(
                "SELECT ts_utc, state_num, state_text, quality FROM raw_events "
                "WHERE event_key = ? AND ts_utc < ? ORDER BY ts_utc DESC LIMIT 1",
                (event_key, since_text),
            ).fetchall()
            rows = [*anchor, *rows]
        return [
            _RawEventSample(
                ts_utc=self._parse_utc_timestamp(str(row[0])),
                state_num=float(row[1]) if row[1] is not None else 0.0,
                state_text=str(row[2] or ""),
                quality=str(row[3] or "ok"),
            )
            for row in rows
        ]

    def _build_interval_energy_rows(
        self, samples: list[_RawMeterSample]
    ) -> list[_IntervalEnergyRow]:
        """Derive interval-energy rows from a sequence of meter samples."""
        interval_rows: list[_IntervalEnergyRow] = []
        previous_sample: _RawMeterSample | None = None
        for sample in samples:
            if previous_sample is None:
                previous_sample = sample
                continue
            interval_row = self._build_interval_energy_row(previous_sample, sample)
            previous_sample = sample
            if interval_row is not None:
                interval_rows.append(interval_row)
        return interval_rows

    def _build_active_interval_energy_rows(
        self,
        samples: list[_RawEventSample],
        active_kw: float,
    ) -> list[_IntervalEnergyRow]:
        """Derive interval-energy rows for a binary-active appliance."""
        interval_rows: list[_IntervalEnergyRow] = []
        if active_kw <= 0.0:
            return interval_rows

        previous_sample: _RawEventSample | None = None
        for sample in samples:
            if previous_sample is None:
                previous_sample = sample
                continue

            current_sample = sample
            interval_sec = int(
                (current_sample.ts_utc - previous_sample.ts_utc).total_seconds()
            )
            if interval_sec <= 0:
                previous_sample = current_sample
                continue

            quality = "ok"
            if interval_sec > MAX_INTERVAL_FOR_TRAINING_SEC:
                quality = "sparse_gap"
            elif (
                previous_sample.quality == "heartbeat"
                or current_sample.quality == "heartbeat"
            ):
                quality = "heartbeat"

            if previous_sample.state_num <= 0.0:
                previous_sample = current_sample
                continue

            delta_kwh = active_kw * (interval_sec / 3600.0)
            interval_rows.append(
                _IntervalEnergyRow(
                    ts_from_utc=previous_sample.ts_utc,
                    ts_to_utc=current_sample.ts_utc,
                    delta_kwh=delta_kwh,
                    interval_sec=interval_sec,
                    interval_kw=active_kw,
                    quality=quality,
                )
            )
            previous_sample = current_sample
        return interval_rows

    def _load_appliance_interval_rows_sync(
        self,
        sensor_key: str,
        *,
        active_key: str | None = None,
        fallback_kw: float | None = None,
        since_utc: datetime | None = None,
    ) -> list[_IntervalEnergyRow]:
        """Load interval rows for one subtractive appliance source.

        With ``since_utc`` only the window from that time on is built. The
        active-state fallback applies only to a power sensor that has no
        usable history at all, not to one that is merely quiet in the window.
        """
        if not sensor_key:
            return []

        interval_rows = self._build_interval_energy_rows(
            self._load_numeric_samples_sync(sensor_key, since_utc)
        )
        if interval_rows or active_key is None or fallback_kw is None:
            return interval_rows
        if fallback_kw <= 0.0:
            return interval_rows
        if since_utc is not None and self._has_interval_history_sync(sensor_key):
            return interval_rows

        event_rows = self._load_event_samples_sync(active_key, since_utc)
        if not event_rows:
            return interval_rows
        return self._build_active_interval_energy_rows(event_rows, fallback_kw)

    def _has_interval_history_sync(self, sensor_key: str) -> bool:
        """Return whether a sensor has at least two samples to form an interval."""
        db = self._ensure_db()
        row = db.execute(
            "SELECT COUNT(*) FROM "
            "(SELECT 1 FROM raw_samples WHERE sensor_key = ? LIMIT 2)",
            (sensor_key,),
        ).fetchone()
        return bool(row and row[0] >= 2)

    def _build_appliance_subtraction_rows_sync(
        self, since_utc: datetime | None = None
    ) -> dict[str, list[_IntervalEnergyRow]]:
        """Collect appliance interval rows, separated by forecast component."""
        return {
            "water_heater": self._load_appliance_interval_rows_sync(
                CONF_WATER_HEATER_POWER_ENTITY,
                active_key=CONF_WATER_HEATER_ACTIVE_ENTITY,
                fallback_kw=(
                    self._water_heater_power_w / 1000.0
                    if self._water_heater_power_w is not None
                    else None
                ),
                since_utc=since_utc,
            ),
            "central_heating": self._load_appliance_interval_rows_sync(
                CONF_CENTRAL_HEATING_POWER_ENTITY,
                active_key=CONF_CENTRAL_HEATING_ACTIVE_ENTITY,
                fallback_kw=(
                    self._central_heating_power_w / 1000.0
                    if self._central_heating_power_w is not None
                    else None
                ),
                since_utc=since_utc,
            ),
            "other": [
                *self._load_appliance_interval_rows_sync(
                    CONF_POOL_PUMP_POWER_ENTITY,
                    fallback_kw=(
                        self._pool_pump_power_w / 1000.0
                        if self._pool_pump_power_w is not None
                        else None
                    ),
                    since_utc=since_utc,
                ),
                *self._load_appliance_interval_rows_sync(
                    CONF_DEHUMIDIFIER_POWER_ENTITY,
                    fallback_kw=(
                        self._dehumidifier_power_w / 1000.0
                        if self._dehumidifier_power_w is not None
                        else None
                    ),
                    since_utc=since_utc,
                ),
            ],
        }

    def _build_constant_forecast_slots(
        self,
        load_kw: float,
        now_utc: datetime | None = None,
    ) -> list[dict[str, object]]:
        """Build a constant forecast for today and tomorrow (local days)."""
        slots: list[dict[str, object]] = []
        for slot_start_utc in self._forecast_slot_starts_utc(
            self._normalize_utc_timestamp(now_utc)
        ):
            slot_start = dt_util.as_local(slot_start_utc)
            slots.append(
                {
                    "from": slot_start.strftime("%Y-%m-%dT%H:%M"),
                    "household_only": round(load_kw, 3),
                    "water_heater": 0.0,
                    "central_heating": 0.0,
                    "total": round(load_kw, 3),
                }
            )
        return slots

    def _forecast_slot_starts_utc(self, now_utc: datetime) -> list[datetime]:
        """Return the UTC start of each slot of today and tomorrow (local days).

        There are 188, 192 or 196 slots, depending on DST changes.
        """
        return local_day_slot_starts_utc(
            self._normalize_utc_timestamp(now_utc),
            dt_util.get_default_time_zone(),
            days=FORECAST_HOURS // 24,
            slot_minutes=SLOT_MINUTES,
        )

    def _parse_slot_row(self, row: Any) -> _HistoricalSlotRow:
        """Convert one slot_rows record into a historical row.

        Rows that cannot describe real consumption get a quality score of zero:
        a non-finite or implausible load, or a slot where the meter was observed
        but reported no energy at all. Legacy rows are judged here too, so the
        gate also covers data stored before these checks existed.
        """
        slot_start_utc = self._parse_utc_timestamp(str(row[0]))
        features: Mapping[str, Any] = {}
        features_json = row[4]
        if isinstance(features_json, str) and features_json:
            try:
                parsed_features = json.loads(features_json)
            except json.JSONDecodeError:
                parsed_features = {}
            if isinstance(parsed_features, Mapping):
                features = parsed_features
        slot_index_value = features.get("slot_index")
        try:
            slot_index = int(slot_index_value)
        except (TypeError, ValueError):
            slot_index = self._slot_index(slot_start_utc)
        day_type_value = features.get("day_type")
        day_type = (
            str(day_type_value)
            if isinstance(day_type_value, str) and day_type_value
            else self._slot_day_type(slot_start_utc)
        )
        is_holiday = bool(features.get("is_holiday", False))

        try:
            load_kw = float(row[1])
        except (TypeError, ValueError):
            load_kw = math.nan
        water_heater_kwh = features.get("water_heater_kwh", 0.0)
        central_heating_kwh = features.get("central_heating_kwh", 0.0)
        try:
            water_heater_kw = max(0.0, float(water_heater_kwh)) / (SLOT_MINUTES / 60.0)
        except (TypeError, ValueError):
            water_heater_kw = 0.0
        try:
            central_heating_kw = max(0.0, float(central_heating_kwh)) / (
                SLOT_MINUTES / 60.0
            )
        except (TypeError, ValueError):
            central_heating_kw = 0.0
        quality_score = float(row[3] or 0.0)
        sample_count = int(row[2] or 0)

        gross_value = features.get("gross_load_kwh")
        stalled = (
            sample_count > 0
            and quality_score >= STALLED_SLOT_MIN_QUALITY
            and isinstance(gross_value, (int, float))
            and gross_value <= STALLED_SLOT_MAX_GROSS_KWH
        )
        implausible = (
            not math.isfinite(load_kw)
            or load_kw < 0.0
            or load_kw > MAX_PLAUSIBLE_LOAD_KW
        )
        if stalled or implausible:
            quality_score = 0.0
        if not math.isfinite(load_kw):
            load_kw = 0.0

        return _HistoricalSlotRow(
            slot_start_utc=slot_start_utc,
            load_kw=load_kw,
            quality_score=quality_score,
            sample_count=sample_count,
            slot_index=slot_index,
            day_type=day_type,
            is_holiday=is_holiday,
            water_heater_kw=water_heater_kw,
            central_heating_kw=central_heating_kw,
            has_component_history=(
                "water_heater_kwh" in features and "central_heating_kwh" in features
            ),
            stalled=stalled,
        )

    def _load_historical_slot_rows_sync(
        self, now_utc: datetime | None = None
    ) -> list[_HistoricalSlotRow]:
        """Load the usable retained slot rows used to fit the learned baseline.

        Slots that could not have been measured correctly are left out, and so
        are whole local days where the meter source was mostly not counting,
        such as a backlog of zero slots before a meter entity was swapped.
        """
        db = self._ensure_db()
        cutoff_utc = self._format_utc_timestamp(
            self._normalize_utc_timestamp(now_utc)
            - timedelta(days=FORECAST_HISTORY_WINDOW_DAYS)
        )
        rows = db.execute(
            "SELECT slot_start_utc, load_kw, sample_count, quality_score, features_json "
            "FROM slot_rows WHERE slot_start_utc >= ? ORDER BY slot_start_utc ASC",
            (cutoff_utc,),
        ).fetchall()
        parsed_rows = [self._parse_slot_row(row) for row in rows]

        slots_per_date: dict[Any, int] = {}
        stalled_per_date: dict[Any, int] = {}
        for history_row in parsed_rows:
            local_date = dt_util.as_local(history_row.slot_start_utc).date()
            slots_per_date[local_date] = slots_per_date.get(local_date, 0) + 1
            if history_row.stalled:
                stalled_per_date[local_date] = stalled_per_date.get(local_date, 0) + 1
        stalled_dates = {
            local_date
            for local_date, stalled_count in stalled_per_date.items()
            if slots_per_date[local_date] >= STALLED_DAY_MIN_SLOTS
            and stalled_count / slots_per_date[local_date] >= STALLED_DAY_MAX_SHARE
        }

        return [
            history_row
            for history_row in parsed_rows
            if history_row.quality_score > 0.0
            and dt_util.as_local(history_row.slot_start_utc).date() not in stalled_dates
        ]

    def _build_forecast_summary(
        self,
        history_rows: list[_HistoricalSlotRow],
        now_utc: datetime | None = None,
    ) -> _ForecastSummary:
        """Summarize the retained history for the sensor attributes."""
        normalized_now_utc = self._normalize_utc_timestamp(now_utc)
        required_sample = self._latest_numeric_samples.get(CONF_POWER_METER_CONSUMPTION)
        last_valid_required_sample = (
            dt_util.as_local(required_sample.ts_utc).strftime("%Y-%m-%dT%H:%M")
            if required_sample is not None
            else None
        )

        if len(history_rows) < FORECAST_COLD_START_MIN_FINALIZED_SLOTS:
            return _ForecastSummary(
                quality_status=QUALITY_STATUS_FALLBACK,
                quality_warnings=[QUALITY_WARNING_INSUFFICIENT_HISTORY],
                last_valid_required_sample=last_valid_required_sample,
            )

        local_dates = [
            dt_util.as_local(row.slot_start_utc).date() for row in history_rows
        ]
        unique_dates = sorted(set(local_dates))
        last_sample = history_rows[-1]
        learning_nights = len(unique_dates)
        if learning_nights < FORECAST_MIN_HISTORY_DAYS:
            base_reason = (
                "Household forecast is warming up; using a recency-weighted "
                f"baseline from {learning_nights} learned days of slot history."
            )
            quality_status = QUALITY_STATUS_DEGRADED
            quality_warnings: set[str] = {QUALITY_WARNING_WARMING_UP}
        else:
            base_reason = (
                "Household forecast is using a seasonal baseline learned from "
                f"{learning_nights} days of slot history."
            )
            quality_status = QUALITY_STATUS_OK
            quality_warnings = set()

        recent_rows = self._load_recent_closed_slot_rows_sync(normalized_now_utc)
        if any(
            row.sample_count <= 0 or row.quality_score < SPARSE_SAMPLING_MIN_QUALITY
            for row in recent_rows
        ):
            quality_warnings.add(QUALITY_WARNING_SPARSE_SAMPLING)
            if quality_status == QUALITY_STATUS_OK:
                quality_status = QUALITY_STATUS_DEGRADED

        active_quality_warnings = self._active_quality_warning_codes(normalized_now_utc)
        if active_quality_warnings:
            quality_warnings.update(active_quality_warnings)
            if (
                QUALITY_WARNING_INVALID_SAMPLE_DROPPED in active_quality_warnings
                and quality_status == QUALITY_STATUS_OK
            ):
                quality_status = QUALITY_STATUS_DEGRADED

        required_sample_age_sec: float | None = None
        if required_sample is None:
            if history_rows:
                quality_warnings.add(QUALITY_WARNING_REQUIRED_METER_MISSING)
                if quality_status == QUALITY_STATUS_OK:
                    quality_status = QUALITY_STATUS_DEGRADED
            else:
                quality_warnings.add(QUALITY_WARNING_INSUFFICIENT_HISTORY)
        else:
            required_sample_age_sec = max(
                0.0,
                (normalized_now_utc - required_sample.ts_utc).total_seconds(),
            )
            if required_sample_age_sec >= HARD_GAP_SEC:
                quality_warnings.add(QUALITY_WARNING_REQUIRED_METER_OUTAGE)
                if quality_status != QUALITY_STATUS_FALLBACK:
                    quality_status = QUALITY_STATUS_DEGRADED
            elif required_sample_age_sec > RAW_HEARTBEAT_SECONDS:
                quality_warnings.add(QUALITY_WARNING_REQUIRED_METER_STALE)
                if quality_status != QUALITY_STATUS_FALLBACK:
                    quality_status = QUALITY_STATUS_STALE

        if quality_status == QUALITY_STATUS_OK and quality_warnings:
            quality_status = QUALITY_STATUS_DEGRADED

        reason = base_reason
        if quality_status == QUALITY_STATUS_STALE:
            stale_reference = (
                last_valid_required_sample
                if last_valid_required_sample is not None
                else "the required household meter"
            )
            reason = (
                f"Household forecast is stale; required household meter last "
                f"updated at {stale_reference}. {base_reason}"
            )
        elif quality_status == QUALITY_STATUS_DEGRADED:
            if QUALITY_WARNING_REQUIRED_METER_OUTAGE in quality_warnings:
                lead = (
                    f"the required household meter last updated at "
                    f"{last_valid_required_sample}"
                    if last_valid_required_sample is not None
                    else "the required household meter is unavailable"
                )
            elif QUALITY_WARNING_REQUIRED_METER_MISSING in quality_warnings:
                lead = "the required household meter is unavailable"
            elif QUALITY_WARNING_SPARSE_SAMPLING in quality_warnings:
                lead = "recent meter intervals were sparse"
            elif QUALITY_WARNING_INVALID_SAMPLE_DROPPED in quality_warnings:
                lead = "one or more invalid samples were dropped"
            else:
                lead = None

            if lead is not None:
                reason = f"Household forecast is degraded because {lead}. {base_reason}"
        elif quality_status == QUALITY_STATUS_FALLBACK:
            if (
                QUALITY_WARNING_REQUIRED_METER_MISSING in quality_warnings
                and history_rows
            ):
                reason = f"{STATIC_REASON} The required household meter is unavailable."
            else:
                reason = STATIC_REASON

        return _ForecastSummary(
            learning_nights=learning_nights,
            data_since=unique_dates[0].isoformat(),
            last_sample_date=dt_util.as_local(last_sample.slot_start_utc)
            .date()
            .isoformat(),
            last_sample_kw=last_sample.load_kw,
            reason=reason,
            quality_status=quality_status,
            quality_warnings=sorted(quality_warnings),
            last_valid_required_sample=last_valid_required_sample,
        )

    def _load_recent_closed_slot_rows_sync(
        self, now_utc: datetime
    ) -> list[_HistoricalSlotRow]:
        """Load the most recent closed slots for the current local day."""
        db = self._ensure_db()
        local_now = dt_util.as_local(self._normalize_utc_timestamp(now_utc))
        local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_start_utc = dt_util.as_utc(local_start)
        current_slot_start_utc = self._floor_to_slot_start_utc(now_utc)
        rows = db.execute(
            "SELECT slot_start_utc, load_kw, sample_count, quality_score, features_json "
            "FROM slot_rows WHERE slot_start_utc >= ? AND slot_start_utc < ? "
            "ORDER BY slot_start_utc ASC",
            (
                self._format_utc_timestamp(day_start_utc),
                self._format_utc_timestamp(current_slot_start_utc),
            ),
        ).fetchall()

        recent_rows = [self._parse_slot_row(row) for row in rows]
        return recent_rows[-RESIDUAL_APPLY_HORIZON_SLOTS:]

    def _compute_residual_correction_kw_sync(
        self,
        now_utc: datetime,
        *,
        previous_forecast_slots: list[dict[str, object]] | None = None,
        learning_nights: int = 0,
    ) -> float:
        """Return the additive correction for the next few forecast slots."""
        if learning_nights < FORECAST_MIN_HISTORY_DAYS:
            return 0.0

        recent_rows = self._load_recent_closed_slot_rows_sync(now_utc)
        if len(recent_rows) < RESIDUAL_MIN_CONSECUTIVE_SLOTS:
            return 0.0

        current_slot_start_utc = self._floor_to_slot_start_utc(now_utc)
        latest_closed_end_utc = recent_rows[-1].slot_start_utc + timedelta(
            minutes=SLOT_MINUTES
        )
        if (
            current_slot_start_utc - latest_closed_end_utc
        ).total_seconds() >= RESIDUAL_MAX_STALE_MINUTES * 60:
            return 0.0

        if previous_forecast_slots is None:
            previous_forecast_slots = self._base_forecast_slots
        if not previous_forecast_slots:
            return 0.0

        previous_forecast_by_from: dict[str, float] = {}
        for slot in previous_forecast_slots:
            if not isinstance(slot, Mapping):
                continue
            slot_from = slot.get("from")
            if not isinstance(slot_from, str) or not slot_from:
                continue
            try:
                previous_forecast_by_from[slot_from] = float(
                    slot.get("household_only", 0.0)
                )
            except (TypeError, ValueError):
                continue
        if not previous_forecast_by_from:
            return 0.0

        residual_tail: list[float] = []
        previous_row_start: datetime | None = None
        for row in reversed(recent_rows):
            if row.sample_count <= 0 or row.quality_score < 0.5:
                break
            slot_from_local = dt_util.as_local(row.slot_start_utc).strftime(
                "%Y-%m-%dT%H:%M"
            )
            previous_load = previous_forecast_by_from.get(slot_from_local)
            if previous_load is None:
                break
            if (
                previous_row_start is not None
                and previous_row_start - row.slot_start_utc
                != timedelta(minutes=SLOT_MINUTES)
            ):
                break

            residual_kw = row.load_kw - previous_load
            if abs(residual_kw) < RESIDUAL_ACTIVATION_THRESHOLD_KW:
                break

            residual_tail.append(residual_kw)
            previous_row_start = row.slot_start_utc
            if len(residual_tail) >= RESIDUAL_APPLY_HORIZON_SLOTS:
                break

        if len(residual_tail) < RESIDUAL_MIN_CONSECUTIVE_SLOTS:
            return 0.0

        residual_tail.reverse()
        correction_kw = residual_tail[0]
        for residual_kw in residual_tail[1:]:
            correction_kw = (
                RESIDUAL_ALPHA * residual_kw + (1.0 - RESIDUAL_ALPHA) * correction_kw
            )

        return max(
            -RESIDUAL_MAX_CORRECTION_KW,
            min(RESIDUAL_MAX_CORRECTION_KW, correction_kw),
        )

    def _apply_residual_correction_to_forecast_slots(
        self,
        forecast_slots: list[dict[str, object]],
        slot_starts_utc: list[datetime],
        now_utc: datetime,
        correction_kw: float,
    ) -> list[dict[str, object]]:
        """Apply a short-lived correction to the next few open slots."""
        if not forecast_slots or not slot_starts_utc or correction_kw == 0.0:
            return [dict(slot) for slot in forecast_slots]

        current_slot_start_utc = self._floor_to_slot_start_utc(now_utc)
        corrected_slots: list[dict[str, object]] = []
        for slot, slot_start_utc in zip(forecast_slots, slot_starts_utc):
            try:
                base_load_kw = float(slot["household_only"])
            except (TypeError, ValueError, KeyError):
                corrected_slots.append(dict(slot))
                continue

            if slot_start_utc < current_slot_start_utc:
                corrected_slots.append(dict(slot))
                continue

            slots_ahead = int(
                (slot_start_utc - current_slot_start_utc).total_seconds()
                // (SLOT_MINUTES * 60)
            )
            if slots_ahead >= RESIDUAL_APPLY_HORIZON_SLOTS:
                corrected_load_kw = base_load_kw
            else:
                corrected_load_kw = max(
                    0.0,
                    base_load_kw + correction_kw * (RESIDUAL_DECAY_FACTOR**slots_ahead),
                )
            updated_slot = dict(slot)
            updated_slot["household_only"] = round(corrected_load_kw, 3)
            updated_slot["total"] = round(
                corrected_load_kw
                + float(slot.get("water_heater", 0.0))
                + float(slot.get("central_heating", 0.0)),
                3,
            )
            corrected_slots.append(updated_slot)
        return corrected_slots

    def _build_forecast_slots_from_history_sync(
        self, now_utc: datetime
    ) -> tuple[list[dict[str, object]], _ForecastSummary]:
        """Build the current 192-slot forecast from retained slot history."""
        history_rows = self._load_historical_slot_rows_sync(now_utc)
        summary = self._build_forecast_summary(history_rows, now_utc)
        forecast_slot_starts_utc = self._forecast_slot_starts_utc(now_utc)
        if len(history_rows) < FORECAST_COLD_START_MIN_FINALIZED_SLOTS:
            self._base_forecast_slots = []
            forecast_slots = self._build_constant_forecast_slots(
                STATIC_LOAD_FORECAST_KW,
                now_utc,
            )
            return (
                self._preserve_historical_forecast_slots(
                    forecast_slots,
                    forecast_slot_starts_utc,
                    now_utc,
                ),
                summary,
            )

        training_start_utc = now_utc - timedelta(days=FORECAST_TRAINING_WINDOW_DAYS)
        model_rows = [
            row for row in history_rows if row.slot_start_utc >= training_start_utc
        ]
        if not model_rows:
            # Long outage: fall back to the most recent rows that exist.
            model_rows = history_rows[-FORECAST_TRAINING_WINDOW_DAYS * SLOTS_PER_DAY :]

        if len(model_rows) >= OUTLIER_MIN_ROWS:
            sorted_loads = sorted(row.load_kw for row in model_rows)
            percentile_index = min(
                len(sorted_loads) - 1, int(OUTLIER_PERCENTILE * len(sorted_loads))
            )
            outlier_cutoff_kw = max(
                OUTLIER_MIN_CUTOFF_KW,
                OUTLIER_PERCENTILE_MULTIPLE * sorted_loads[percentile_index],
            )
            model_rows = [row for row in model_rows if row.load_kw <= outlier_cutoff_kw]

        if not model_rows:
            self._base_forecast_slots = []
            forecast_slots = self._build_constant_forecast_slots(
                STATIC_LOAD_FORECAST_KW,
                now_utc,
            )
            return (
                self._preserve_historical_forecast_slots(
                    forecast_slots,
                    forecast_slot_starts_utc,
                    now_utc,
                ),
                summary,
            )

        weighted_stats: dict[tuple[str, int], _WeightedStats] = {}
        slot_stats: dict[int, _WeightedStats] = {}
        day_type_stats: dict[str, _WeightedStats] = {}
        water_heater_stats: dict[tuple[str, int], _WeightedStats] = {}
        water_heater_slot_stats: dict[int, _WeightedStats] = {}
        water_heater_day_stats: dict[str, _WeightedStats] = {}
        central_heating_stats: dict[tuple[str, int], _WeightedStats] = {}
        central_heating_slot_stats: dict[int, _WeightedStats] = {}
        central_heating_day_stats: dict[str, _WeightedStats] = {}
        global_stats = _WeightedStats()
        water_heater_global_stats = _WeightedStats()
        central_heating_global_stats = _WeightedStats()

        for row in model_rows:
            age_days = max(
                0.0,
                (now_utc - row.slot_start_utc).total_seconds() / 86400.0,
            )
            recency_weight = 0.5 ** (age_days / FORECAST_RECENCY_HALF_LIFE_DAYS)
            weight = max(0.0, row.quality_score) * recency_weight
            if weight <= 0.0:
                continue
            weighted_stats.setdefault(
                (row.day_type, row.slot_index), _WeightedStats()
            ).add(
                row.load_kw,
                weight,
            )
            slot_stats.setdefault(row.slot_index, _WeightedStats()).add(
                row.load_kw,
                weight,
            )
            day_type_stats.setdefault(row.day_type, _WeightedStats()).add(
                row.load_kw,
                weight,
            )
            global_stats.add(row.load_kw, weight)
            if not row.has_component_history:
                continue
            for value, exact, by_slot, by_day, overall in (
                (
                    row.water_heater_kw,
                    water_heater_stats,
                    water_heater_slot_stats,
                    water_heater_day_stats,
                    water_heater_global_stats,
                ),
                (
                    row.central_heating_kw,
                    central_heating_stats,
                    central_heating_slot_stats,
                    central_heating_day_stats,
                    central_heating_global_stats,
                ),
            ):
                exact.setdefault((row.day_type, row.slot_index), _WeightedStats()).add(
                    value, weight
                )
                by_slot.setdefault(row.slot_index, _WeightedStats()).add(value, weight)
                by_day.setdefault(row.day_type, _WeightedStats()).add(value, weight)
                overall.add(value, weight)

        global_mean = global_stats.mean()
        if global_mean is None:
            global_mean = STATIC_LOAD_FORECAST_KW

        learned = summary.learning_nights >= FORECAST_MIN_HISTORY_DAYS

        def baseline_for(day_type: str, slot_index: int) -> float:
            """Return the seasonal baseline, falling back to coarser buckets."""
            exact_stats = weighted_stats.get((day_type, slot_index))
            if learned and exact_stats is not None and exact_stats.count >= 2:
                exact_mean = exact_stats.mean()
                if exact_mean is not None:
                    return exact_mean
            for stats in (slot_stats.get(slot_index), day_type_stats.get(day_type)):
                if stats is not None:
                    fallback_mean = stats.mean()
                    if fallback_mean is not None:
                        return fallback_mean
            return global_mean

        def component_baseline(
            exact_stats: dict[tuple[str, int], _WeightedStats],
            component_slot_stats: dict[int, _WeightedStats],
            component_day_stats: dict[str, _WeightedStats],
            component_global_stats: _WeightedStats,
            day_type: str,
            slot_index: int,
        ) -> float:
            exact = exact_stats.get((day_type, slot_index))
            if learned and exact is not None and exact.count >= 2:
                mean = exact.mean()
                if mean is not None:
                    return mean
            for stats in (
                component_slot_stats.get(slot_index),
                component_day_stats.get(day_type),
            ):
                if stats is not None:
                    mean = stats.mean()
                    if mean is not None:
                        return mean
            return component_global_stats.mean() or 0.0

        current_slot_start_utc = self._floor_to_slot_start_utc(now_utc)
        trend_delta = 0.0
        recent_rows = model_rows[-FORECAST_TREND_WINDOW_SLOTS:]
        if learned and len(recent_rows) >= FORECAST_TREND_WINDOW_SLOTS:
            latest_end_utc = recent_rows[-1].slot_start_utc + timedelta(
                minutes=SLOT_MINUTES
            )
            if (
                now_utc - latest_end_utc
            ).total_seconds() <= FORECAST_TREND_MAX_STALE_MINUTES * 60:
                # How far the latest slots sit above or below their own seasonal
                # baseline; the offset fades out over the following hours.
                trend_delta = sum(
                    row.load_kw - baseline_for(row.day_type, row.slot_index)
                    for row in recent_rows
                ) / len(recent_rows)
                trend_delta = max(
                    -RESIDUAL_MAX_CORRECTION_KW,
                    min(RESIDUAL_MAX_CORRECTION_KW, trend_delta),
                )

        forecast_slots: list[dict[str, object]] = []

        for slot_start_utc in forecast_slot_starts_utc:
            slot_start_local = dt_util.as_local(slot_start_utc)
            base_load_kw = baseline_for(
                self._slot_day_type(slot_start_utc), self._slot_index(slot_start_utc)
            )

            if trend_delta != 0.0 and slot_start_utc >= current_slot_start_utc:
                slots_ahead = (
                    slot_start_utc - current_slot_start_utc
                ).total_seconds() / (SLOT_MINUTES * 60)
                base_load_kw += (
                    trend_delta
                    * FORECAST_TREND_BLEND
                    * math.exp(-slots_ahead / FORECAST_TREND_DECAY_SLOTS)
                )

            household_only_kw = round(max(0.0, base_load_kw), 3)
            day_type = self._slot_day_type(slot_start_utc)
            slot_index = self._slot_index(slot_start_utc)
            water_heater_kw = round(
                max(
                    0.0,
                    component_baseline(
                        water_heater_stats,
                        water_heater_slot_stats,
                        water_heater_day_stats,
                        water_heater_global_stats,
                        day_type,
                        slot_index,
                    ),
                ),
                3,
            )
            central_heating_kw = round(
                max(
                    0.0,
                    component_baseline(
                        central_heating_stats,
                        central_heating_slot_stats,
                        central_heating_day_stats,
                        central_heating_global_stats,
                        day_type,
                        slot_index,
                    ),
                ),
                3,
            )
            forecast_slots.append(
                {
                    "from": slot_start_local.strftime("%Y-%m-%dT%H:%M"),
                    "household_only": household_only_kw,
                    "water_heater": water_heater_kw,
                    "central_heating": central_heating_kw,
                    "total": round(
                        household_only_kw + water_heater_kw + central_heating_kw, 3
                    ),
                }
            )

        # The residual correction compares measurements with this uncorrected
        # forecast, so keep it (with its past slots frozen) before correcting.
        base_forecast_slots = self._preserve_historical_forecast_slots(
            forecast_slots,
            forecast_slot_starts_utc,
            now_utc,
            previous_slots=self._base_forecast_slots,
        )
        residual_correction_kw = self._compute_residual_correction_kw_sync(
            now_utc,
            previous_forecast_slots=self._base_forecast_slots,
            learning_nights=summary.learning_nights,
        )
        self._base_forecast_slots = base_forecast_slots
        if residual_correction_kw != 0.0:
            forecast_slots = self._apply_residual_correction_to_forecast_slots(
                forecast_slots,
                forecast_slot_starts_utc,
                now_utc,
                residual_correction_kw,
            )

        return (
            self._preserve_historical_forecast_slots(
                forecast_slots,
                forecast_slot_starts_utc,
                now_utc,
            ),
            summary,
        )

    def _cache_forecast_slots(
        self,
        forecast_slots: list[dict[str, object]],
        summary: _ForecastSummary,
    ) -> None:
        """Store the latest forecast and visible learning summary."""
        self._forecast_slots = [dict(slot) for slot in forecast_slots]
        self._forecast_summary = summary
        current_load_kw = self._current_slot_load_kw(self._forecast_slots)
        self._load_forecast_kw = (
            current_load_kw if current_load_kw is not None else STATIC_LOAD_FORECAST_KW
        )

    def _preserve_historical_forecast_slots(
        self,
        forecast_slots: list[dict[str, object]],
        slot_starts_utc: list[datetime],
        now_utc: datetime,
        *,
        previous_slots: list[dict[str, object]] | None = None,
    ) -> list[dict[str, object]]:
        """Keep already-published historical slots stable across refreshes."""
        if previous_slots is None:
            previous_slots = self._forecast_slots
        if not forecast_slots:
            return []
        if len(forecast_slots) != len(slot_starts_utc):
            return [dict(slot) for slot in forecast_slots]
        if not previous_slots or len(previous_slots) != len(forecast_slots):
            return [dict(slot) for slot in forecast_slots]

        current_anchor_text = (
            dt_util.as_local(self._normalize_utc_timestamp(now_utc))
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .strftime("%Y-%m-%dT%H:%M")
        )
        first_existing = previous_slots[0]
        previous_anchor = (
            str(first_existing.get("from", ""))
            if isinstance(first_existing, Mapping)
            else ""
        )
        if previous_anchor != current_anchor_text:
            return [dict(slot) for slot in forecast_slots]

        current_slot_start_utc = self._floor_to_slot_start_utc(now_utc)
        merged_slots: list[dict[str, object]] = []
        for index, (slot, slot_start_utc) in enumerate(
            zip(forecast_slots, slot_starts_utc)
        ):
            if slot_start_utc < current_slot_start_utc:
                previous_slot = previous_slots[index]
                if isinstance(previous_slot, Mapping):
                    merged_slots.append(dict(previous_slot))
                    continue
            merged_slots.append(dict(slot))
        return merged_slots

    def _persist_interval_energy_rows_sync(
        self, interval_rows: list[_IntervalEnergyRow]
    ) -> None:
        """Store the rebuilt interval-energy rows in SQLite."""
        if not interval_rows:
            return
        db = self._ensure_db()
        db.executemany(
            "INSERT OR REPLACE INTO interval_energy "
            "(ts_from_utc, ts_to_utc, sensor_key, delta_kwh, interval_sec, "
            "interval_kw, quality) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    self._format_utc_timestamp(row.ts_from_utc),
                    self._format_utc_timestamp(row.ts_to_utc),
                    CONF_POWER_METER_CONSUMPTION,
                    row.delta_kwh,
                    row.interval_sec,
                    row.interval_kw,
                    row.quality,
                )
                for row in interval_rows
            ],
        )

    def _create_slot_accumulators(
        self,
        rebuild_start_slot_utc: datetime,
        latest_closed_slot_utc: datetime,
    ) -> tuple[list[_SlotAccumulator], dict[datetime, _SlotAccumulator]]:
        """Create the closed-slot grid used by interval allocation."""
        slot_accumulators: list[_SlotAccumulator] = []
        slot_lookup: dict[datetime, _SlotAccumulator] = {}

        slot_start = rebuild_start_slot_utc
        while slot_start <= latest_closed_slot_utc:
            accumulator = _SlotAccumulator(slot_start_utc=slot_start)
            slot_accumulators.append(accumulator)
            slot_lookup[slot_start] = accumulator
            slot_start += timedelta(minutes=SLOT_MINUTES)

        return slot_accumulators, slot_lookup

    def _allocate_interval_rows_to_slots(
        self,
        interval_rows: list[_IntervalEnergyRow],
        slot_lookup: dict[datetime, _SlotAccumulator],
        rebuild_start_slot_utc: datetime,
        latest_closed_slot_utc: datetime,
        *,
        energy_attr: str,
        track_sample_counts: bool,
    ) -> None:
        """Allocate interval energy rows into the supplied slot grid."""
        if not interval_rows or not slot_lookup:
            return

        slot_duration = timedelta(minutes=SLOT_MINUTES)
        for interval in interval_rows:
            interval_start = interval.ts_from_utc
            interval_end = interval.ts_to_utc
            if interval_end <= interval_start:
                continue

            first_slot = max(
                rebuild_start_slot_utc, self._floor_to_slot_start_utc(interval_start)
            )
            last_slot = min(
                latest_closed_slot_utc,
                self._floor_to_slot_start_utc(interval_end - timedelta(microseconds=1)),
            )
            if last_slot < first_slot:
                continue

            slot_start = first_slot
            while slot_start <= last_slot:
                slot_end = slot_start + slot_duration
                overlap_start = max(interval_start, slot_start)
                overlap_end = min(interval_end, slot_end)
                overlap_seconds = (overlap_end - overlap_start).total_seconds()
                if overlap_seconds > 0:
                    accumulator = slot_lookup[slot_start]
                    allocated_kwh = interval.delta_kwh * (
                        overlap_seconds / interval.interval_sec
                    )
                    setattr(
                        accumulator,
                        energy_attr,
                        getattr(accumulator, energy_attr) + allocated_kwh,
                    )
                    if track_sample_counts:
                        accumulator.observed_seconds += overlap_seconds
                        accumulator.sample_count += 1
                        if interval.quality == "sparse_gap":
                            accumulator.sparse_interval_count += 1
                slot_start += slot_duration

    def _build_slot_accumulators(
        self,
        interval_rows: list[_IntervalEnergyRow],
        rebuild_start_slot_utc: datetime,
        latest_closed_slot_utc: datetime,
    ) -> list[_SlotAccumulator]:
        """Allocate interval energy across closed 15-minute slots."""
        slot_accumulators, slot_lookup = self._create_slot_accumulators(
            rebuild_start_slot_utc,
            latest_closed_slot_utc,
        )
        if not slot_accumulators:
            return slot_accumulators

        self._allocate_interval_rows_to_slots(
            interval_rows,
            slot_lookup,
            rebuild_start_slot_utc,
            latest_closed_slot_utc,
            energy_attr="slot_energy_kwh",
            track_sample_counts=True,
        )
        return slot_accumulators

    def _persist_slot_rows_sync(
        self,
        slot_accumulators: list[_SlotAccumulator],
        rebuild_start_slot_utc: datetime,
    ) -> None:
        """Replace the rebuilt slot rows for the finalized window."""
        if not slot_accumulators:
            return
        db = self._ensure_db()
        latest_closed_slot_utc = slot_accumulators[-1].slot_start_utc
        db.execute(
            "DELETE FROM slot_rows WHERE slot_start_utc >= ? AND slot_start_utc <= ?",
            (
                self._format_utc_timestamp(rebuild_start_slot_utc),
                self._format_utc_timestamp(latest_closed_slot_utc),
            ),
        )
        db.executemany(
            "INSERT OR REPLACE INTO slot_rows "
            "(slot_start_utc, slot_energy_kwh, load_kw, sample_count, "
            "quality_score, features_json) VALUES (?, ?, ?, ?, ?, ?)",
            [
                self._build_slot_row(accumulator.slot_start_utc, accumulator)
                for accumulator in slot_accumulators
            ],
        )

    def _persist_forecast_runs_sync(self, generated_at_utc: datetime) -> None:
        """Store the current shell forecast in the forecast history table."""
        db = self._ensure_db()
        forecast_rows: list[tuple[str, str, float, float, float, float]] = []
        # The slots were built from this grid; a local "from" string alone is
        # ambiguous in the hour repeated when the clocks go back.
        slot_starts_utc = self._forecast_slot_starts_utc(generated_at_utc)
        if len(slot_starts_utc) != len(self._forecast_slots):
            slot_starts_utc = []
        for index, forecast_slot in enumerate(self._forecast_slots):
            slot_from_text = str(forecast_slot.get("from", ""))
            slot_load = float(
                forecast_slot.get("household_only", self.load_forecast_kw)
            )
            water_heater_kw = float(forecast_slot.get("water_heater", 0.0))
            central_heating_kw = float(forecast_slot.get("central_heating", 0.0))
            total_kw = float(
                forecast_slot.get(
                    "total", slot_load + water_heater_kw + central_heating_kw
                )
            )
            if slot_starts_utc:
                slot_start_utc = slot_starts_utc[index]
            else:
                slot_from_local = datetime.fromisoformat(slot_from_text)
                if slot_from_local.tzinfo is None:
                    slot_from_local = slot_from_local.replace(
                        tzinfo=dt_util.get_default_time_zone()
                    )
                slot_start_utc = slot_from_local.astimezone(UTC)
            forecast_rows.append(
                (
                    self._format_utc_timestamp(generated_at_utc),
                    self._format_utc_timestamp(slot_start_utc),
                    slot_load,
                    water_heater_kw,
                    central_heating_kw,
                    total_kw,
                )
            )

        db.executemany(
            "INSERT OR REPLACE INTO forecast_runs "
            "(generated_at_utc, slot_start_utc, load_kw, water_heater_kw, "
            "central_heating_kw, total_kw) VALUES (?, ?, ?, ?, ?, ?)",
            forecast_rows,
        )

    def _set_meta_timestamp_sync(self, key: str, timestamp: datetime) -> None:
        """Store a UTC timestamp in the meta table."""
        db = self._ensure_db()
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, self._format_utc_timestamp(timestamp)),
        )

    def _incremental_rebuild_start_utc(self) -> datetime | None:
        """Return where an incremental rebuild starts, or None for a full one.

        The first rebuild after startup is always full, so changed settings or
        repaired raw data reach the stored history. Later ones only redo the
        recent slots instead of reloading every retained raw sample.
        """
        if not self._history_rebuilt_in_full or self._last_finalized_slot_utc is None:
            return None
        return self._floor_to_slot_start_utc(self._last_finalized_slot_utc) - (
            timedelta(minutes=SLOT_MINUTES * INCREMENTAL_REBUILD_MARGIN_SLOTS)
        )

    def _rebuild_history_sync(self, now_utc: datetime) -> bool:
        """Rebuild interval energy, slot rows, and forecast history atomically.

        A failure rolls back every write of the rebuild. Otherwise the next
        commit on the shared connection, such as a raw sample upsert, would
        save a half-done rebuild, and the finalized-slot marker would skip it.
        """
        db = self._ensure_db()
        previous_markers = (self._last_finalized_slot_utc, self._last_generation_utc)
        self._rebuilding = True
        try:
            updated = self._rebuild_history_writes_sync(now_utc)
            db.commit()
        except BaseException:
            db.rollback()
            self._last_finalized_slot_utc, self._last_generation_utc = previous_markers
            raise
        finally:
            self._rebuilding = False
        self._history_rebuilt_in_full = True
        return updated

    def _rebuild_history_writes_sync(self, now_utc: datetime) -> bool:
        """Write a rebuild without committing; see _rebuild_history_sync."""
        since_utc = self._incremental_rebuild_start_utc()
        samples = self._load_meter_samples_sync(since_utc)
        interval_rows = self._build_interval_energy_rows(samples)
        appliance_rows = self._build_appliance_subtraction_rows_sync(since_utc)

        if interval_rows:
            self._persist_interval_energy_rows_sync(interval_rows)
            latest_closed_slot_utc = self._floor_to_slot_start_utc(now_utc) - timedelta(
                minutes=SLOT_MINUTES
            )

            if since_utc is not None:
                # The window's first interval may start long before it, so
                # never derive the start from the interval rows here.
                rebuild_start_slot_utc = since_utc
            else:
                rebuild_start_slot_utc = self._floor_to_slot_start_utc(
                    interval_rows[0].ts_from_utc
                )
                if self._last_finalized_slot_utc is not None:
                    rebuild_start_slot_utc = min(
                        rebuild_start_slot_utc,
                        self._floor_to_slot_start_utc(self._last_finalized_slot_utc)
                        - timedelta(minutes=SLOT_MINUTES),
                    )

            if rebuild_start_slot_utc <= latest_closed_slot_utc:
                slot_accumulators = self._build_slot_accumulators(
                    interval_rows,
                    rebuild_start_slot_utc,
                    latest_closed_slot_utc,
                )
                if slot_accumulators:
                    slot_lookup = {
                        accumulator.slot_start_utc: accumulator
                        for accumulator in slot_accumulators
                    }
                    for component, rows in appliance_rows.items():
                        if not rows:
                            continue
                        energy_attr = {
                            "water_heater": "water_heater_energy_kwh",
                            "central_heating": "central_heating_energy_kwh",
                            "other": "other_appliance_energy_kwh",
                        }[component]
                        self._allocate_interval_rows_to_slots(
                            rows,
                            slot_lookup,
                            rebuild_start_slot_utc,
                            latest_closed_slot_utc,
                            energy_attr=energy_attr,
                            track_sample_counts=False,
                        )
                    for accumulator in slot_accumulators:
                        accumulator.subtracted_energy_kwh = (
                            accumulator.water_heater_energy_kwh
                            + accumulator.central_heating_energy_kwh
                            + accumulator.other_appliance_energy_kwh
                        )
                    self._persist_slot_rows_sync(
                        slot_accumulators,
                        rebuild_start_slot_utc,
                    )
                    self._last_finalized_slot_utc = latest_closed_slot_utc
                    self._set_meta_timestamp_sync(
                        "last_finalized_slot_utc",
                        latest_closed_slot_utc,
                    )

        forecast_slots, summary = self._build_forecast_slots_from_history_sync(now_utc)
        self._cache_forecast_slots(forecast_slots, summary)
        self._persist_forecast_runs_sync(now_utc)
        self._last_generation_utc = now_utc
        self._set_meta_timestamp_sync("last_generation_utc", now_utc)
        return True

    async def _async_finalize_history(self, now_utc: datetime | None = None) -> bool:
        """Rebuild the interval, slot, and forecast history for the meter."""
        finalize_now = self._normalize_utc_timestamp(now_utc)
        async with self._db_write_lock:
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
