"""Constants and record types of the household load forecast."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math
import re

STORE_VERSION = 1
STORE_MODE = "static"
DB_SCHEMA_VERSION = 3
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
# Raw samples are written in one transaction this often instead of one
# commit per reading; anything that reads them writes the pending ones first.
RAW_SAMPLE_FLUSH_SECONDS = 60
RAW_SAMPLE_RETENTION_DAYS = 21
# After the first full rebuild, only this many closed slots before the last
# finalized slot are rebuilt, so late samples are still picked up.
INCREMENTAL_REBUILD_MARGIN_SLOTS = 8
SLOT_ROW_RETENTION_DAYS = 180
FORECAST_RUN_RETENTION_DAYS = 14
# Older runs are thinned to the first run of each hour; only the latest is read.
FORECAST_RUN_FULL_RETENTION = timedelta(hours=48)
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
