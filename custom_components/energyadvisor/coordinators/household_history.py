"""Interval energy and slot history of the household load forecast."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import logging
import math

from homeassistant.util import dt as dt_util

from ..const import (
    CONF_CENTRAL_HEATING_ACTIVE_ENTITY,
    CONF_CENTRAL_HEATING_POWER_ENTITY,
    CONF_DEHUMIDIFIER_POWER_ENTITY,
    CONF_POOL_PUMP_POWER_ENTITY,
    CONF_POWER_METER_CONSUMPTION,
    CONF_WATER_HEATER_ACTIVE_ENTITY,
    CONF_WATER_HEATER_POWER_ENTITY,
)
from .household_model import (
    INCREMENTAL_REBUILD_MARGIN_SLOTS,
    MAX_INTERVAL_FOR_TRAINING_SEC,
    MAX_PLAUSIBLE_LOAD_KW,
    NEGATIVE_DELTA_WARNING_KWH,
    QUALITY_WARNING_INVALID_SAMPLE_DROPPED,
    SLOT_MINUTES,
    _IntervalEnergyRow,
    _RawEventSample,
    _RawMeterSample,
    _SlotAccumulator,
)

_LOGGER = logging.getLogger(__name__)


class HouseholdHistoryMixin:
    """Slot history rebuild and persistence for HouseholdForecastCoordinator."""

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
