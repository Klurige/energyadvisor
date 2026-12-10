"""Building the household load forecast from its slot history."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
import json
import logging
import math
from typing import Any

from homeassistant.util import dt as dt_util

from ..const import (
    CONF_POWER_METER_CONSUMPTION,
)
from ..util import local_day_slot_starts_utc
from .household_model import (
    FORECAST_COLD_START_MIN_FINALIZED_SLOTS,
    FORECAST_HISTORY_WINDOW_DAYS,
    FORECAST_HOURS,
    FORECAST_MIN_HISTORY_DAYS,
    FORECAST_RECENCY_HALF_LIFE_DAYS,
    FORECAST_TRAINING_WINDOW_DAYS,
    FORECAST_TREND_BLEND,
    FORECAST_TREND_DECAY_SLOTS,
    FORECAST_TREND_MAX_STALE_MINUTES,
    FORECAST_TREND_WINDOW_SLOTS,
    HARD_GAP_SEC,
    MAX_PLAUSIBLE_LOAD_KW,
    OUTLIER_MIN_CUTOFF_KW,
    OUTLIER_MIN_ROWS,
    OUTLIER_PERCENTILE,
    OUTLIER_PERCENTILE_MULTIPLE,
    QUALITY_STATUS_DEGRADED,
    QUALITY_STATUS_FALLBACK,
    QUALITY_STATUS_OK,
    QUALITY_STATUS_STALE,
    QUALITY_WARNING_INSUFFICIENT_HISTORY,
    QUALITY_WARNING_INVALID_SAMPLE_DROPPED,
    QUALITY_WARNING_REQUIRED_METER_MISSING,
    QUALITY_WARNING_REQUIRED_METER_OUTAGE,
    QUALITY_WARNING_REQUIRED_METER_STALE,
    QUALITY_WARNING_SPARSE_SAMPLING,
    QUALITY_WARNING_WARMING_UP,
    RAW_HEARTBEAT_SECONDS,
    RESIDUAL_ACTIVATION_THRESHOLD_KW,
    RESIDUAL_ALPHA,
    RESIDUAL_APPLY_HORIZON_SLOTS,
    RESIDUAL_DECAY_FACTOR,
    RESIDUAL_MAX_CORRECTION_KW,
    RESIDUAL_MAX_STALE_MINUTES,
    RESIDUAL_MIN_CONSECUTIVE_SLOTS,
    SLOT_MINUTES,
    SLOTS_PER_DAY,
    SPARSE_SAMPLING_MIN_QUALITY,
    STALLED_DAY_MAX_SHARE,
    STALLED_DAY_MIN_SLOTS,
    STALLED_SLOT_MAX_GROSS_KWH,
    STALLED_SLOT_MIN_QUALITY,
    STATIC_LOAD_FORECAST_KW,
    STATIC_REASON,
    _ForecastSummary,
    _HistoricalSlotRow,
    _WeightedStats,
)

_LOGGER = logging.getLogger(__name__)


class HouseholdForecastBuildMixin:
    """Forecast building for HouseholdForecastCoordinator."""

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
