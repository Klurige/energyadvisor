"""Water-heater planning primitives.

This module is intentionally Home-Assistant agnostic and deterministic.

Threshold detection strategy
----------------------------
We derive heating thresholds from the rolling 30-day power-value distribution
with a deterministic two-cluster split:

1. Build a fixed-width histogram (40 bins) from finite non-negative power
   samples.
2. Use Otsu's method to find the split that maximises between-class variance.
3. Compute weighted means for the low and high clusters.
4. Derive hysteresis thresholds from the class separation:
   - non_heating_threshold = low_mean + 0.35 * separation
   - active_heating_threshold = low_mean + 0.75 * separation

Confidence is "insufficient" unless all checks pass:
- minimum sample count,
- both clusters non-empty and sufficiently large,
- sufficient power separation.

Assumptions/limits
------------------
- The heater draws distinctly higher power while actively heating.
- If loads overlap heavily with heater power or the heater has highly variable
  modulation near standby levels, clusters can merge and confidence drops.
- We never use arbitrary fallback thresholds; low confidence disables learning.

Observation quality rules
-------------------------
- Maximum allowed sample gap: 45 minutes.
- Minimum daily coverage: 90%.
Gaps of at most 45 minutes are known; longer gaps are entirely missing.
Days below thresholds are excluded from learning.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import pairwise
import math
from typing import Literal

from homeassistant.util import dt as dt_util

DEFAULT_RUNTIME_HOURS = 4.0
PLANNING_HOUR = 20
SLOT_MINUTES = 15
SLOT_HOURS = SLOT_MINUTES / 60.0
ROLLING_WINDOW_DAYS = 30
MIN_LEARNED_SAMPLES = 10
FULL_LEARNED_SAMPLES = 20
PERCENTILE = 95
MAX_GAP = timedelta(minutes=45)
MIN_COVERAGE_RATIO = 0.90
THRESHOLD_MIN_SAMPLES = 120
THRESHOLD_MIN_CLUSTER_SHARE = 0.05
THRESHOLD_MIN_SEPARATION_W = 250.0
THRESHOLD_HISTOGRAM_BINS = 40

Category = Literal["no_shower", "shower", "unknown"]
SourceLevel = Literal[
    "same_weekday_same_category",
    "same_category",
    "default",
]


@dataclass(frozen=True)
class ThresholdResult:
    """Derived thresholds and confidence diagnostics."""

    available: bool
    active_heating_w: float | None
    non_heating_w: float | None
    confidence: Literal[
        "ready",
        "insufficient_samples",
        "insufficient_cluster_balance",
        "insufficient_separation",
    ]
    sample_count: int
    low_mean_w: float | None = None
    high_mean_w: float | None = None


@dataclass(frozen=True)
class PowerModel:
    average_w: float
    max_w: float
    status: str
    low_stage_below_threshold: bool


def duration_weighted_percentile(
    intervals: Sequence[tuple[float, float]], fraction: float
) -> float:
    """Return the lower, non-interpolated duration-weighted percentile."""
    target = sum(duration for _, duration in intervals) * fraction
    cumulative = 0.0
    for power, duration in sorted(intervals):
        cumulative += duration
        if cumulative >= target:
            return power
    raise ValueError("A percentile requires positive interval durations")


def heating_power_model(
    samples: Sequence[tuple[datetime, float]],
    now: datetime,
    fallback_w: float,
    on_threshold_w: float,
    otsu_threshold_w: float | None,
) -> PowerModel:
    """Measure sustained heating power, excluding each switch-on transient."""
    intervals: list[tuple[float, float]] = []
    segment_start: float | None = None
    rows = list(samples)
    if rows and rows[-1][0] < now:
        rows.append((now, -1.0))
    for (begin, power), (end, _) in pairwise(rows):
        start, finish = begin.timestamp(), end.timestamp()
        if (
            finish <= start
            or finish - start > MAX_GAP.total_seconds()
            or not math.isfinite(power)
            or power <= on_threshold_w
        ):
            if finish > start:
                segment_start = None
            continue
        if segment_start is None:
            segment_start = start
        duration = max(0.0, finish - max(start, segment_start + 30))
        if duration:
            intervals.append((power, duration))
    total = sum(duration for _, duration in intervals)
    below = (
        sum(duration for power, duration in intervals if power < otsu_threshold_w)
        if otsu_threshold_w is not None
        else 0.0
    )
    low_stage = total > 0 and below / total > 0.1
    if total < 3 * 3600:
        return PowerModel(
            fallback_w, fallback_w, "fallback_insufficient_heating_time", low_stage
        )
    average = sum(power * duration for power, duration in intervals) / total
    maximum = duration_weighted_percentile(intervals, 0.95)
    return PowerModel(average, maximum, "learned", low_stage)


@dataclass(frozen=True)
class DailyObservation:
    """One local-calendar-day learning candidate."""

    day: date
    weekday: int
    category: Category
    runtime_hours: float
    valid: bool
    excluded_reason: str | None
    coverage_ratio: float
    max_gap_minutes: float
    active_segments: int


@dataclass(frozen=True)
class RuntimeEstimate:
    """Estimated runtime and diagnostics."""

    required_hours: float
    percentile_hours: float | None
    sample_count: int
    source_level: SourceLevel


@dataclass(frozen=True)
class PlannedSlot:
    """One ON slot in the output schedule."""

    start: datetime
    end: datetime
    cost: float
    duration_minutes: int = SLOT_MINUTES


@dataclass(frozen=True)
class SchedulePlan:
    """Complete fixed plan for one 20:00->20:00 window."""

    window_start: datetime
    window_end: datetime
    category: Category
    shower_detected_today: bool
    required_runtime_hours: float
    required_slots: int
    selected_slots: tuple[PlannedSlot, ...]
    expected_cost: float
    runtime_capped: bool
    complete: bool
    incomplete_reason: str | None


@dataclass(frozen=True)
class HeatingWindow:
    """A past recommendation, used to distinguish thermostat stops from cutoffs."""

    start: datetime
    end: datetime
    on_slots: tuple[tuple[datetime, datetime], ...]


HUMIDITY_BASELINE_WINDOW = timedelta(hours=1)
HUMIDITY_BASELINE_MIN = timedelta(minutes=30)
SHOWER_RISE_PCT = 10.0
SHOWER_CONFIRMATION = timedelta(minutes=5)
SHOWER_COOLDOWN = timedelta(hours=1)
COMPLETION_CONFIRMATION = timedelta(minutes=5)
MAX_CONFIRMATION_GAP = timedelta(minutes=10)


def planning_window_start(now: datetime) -> datetime:
    """Return the local 20:00 start of the window containing now."""
    day = now.date() if now.hour >= PLANNING_HOUR else now.date() - timedelta(days=1)
    return datetime.combine(day, time(PLANNING_HOUR), now.tzinfo)


def _elapsed(start: datetime, end: datetime) -> float:
    return end.timestamp() - start.timestamp()


def _window_coverage(
    samples: Sequence[tuple[datetime, float]],
    start: datetime,
    end: datetime,
    *,
    maximum: float | None = None,
) -> tuple[float, float]:
    """Return covered fraction and longest unknown gap, without bridging outages."""
    start_ts, end_ts = start.timestamp(), end.timestamp()
    duration = end_ts - start_ts
    if duration <= 0:
        return 0.0, 0.0
    covered = 0.0
    max_gap = 0.0
    unknown_gap = 0.0
    cursor = start_ts
    last: tuple[datetime, float] | None = None
    for sample in samples:
        ts = sample[0].timestamp()
        if ts <= start_ts:
            last = sample
            continue
        if ts > end_ts:
            break
        if last is not None:
            previous_ts = last[0].timestamp()
            value = last[1]
            valid = (
                math.isfinite(value)
                and value >= 0
                and (maximum is None or value <= maximum)
            )
            if valid and ts - previous_ts <= MAX_GAP.total_seconds():
                covered += ts - cursor
                unknown_gap = 0.0
            else:
                unknown_gap += ts - cursor
                max_gap = max(max_gap, unknown_gap)
        else:
            unknown_gap += ts - cursor
            max_gap = max(max_gap, unknown_gap)
        cursor = ts
        last = sample
    if cursor < end_ts:
        if (
            last is not None
            and math.isfinite(last[1])
            and last[1] >= 0
            and (maximum is None or last[1] <= maximum)
            and end_ts - last[0].timestamp() <= MAX_GAP.total_seconds()
        ):
            covered += end_ts - cursor
        else:
            unknown_gap += end_ts - cursor
            max_gap = max(max_gap, unknown_gap)
    return covered / duration, max_gap


def classify_humidity(
    samples: Sequence[tuple[datetime, float]], start: datetime, end: datetime
) -> Category:
    """Detect sustained rises over a rolling baseline, or unknown coverage."""
    coverage, gap = _window_coverage(samples, start, end, maximum=100.0)
    if coverage < MIN_COVERAGE_RATIO or gap > MAX_GAP.total_seconds():
        return "unknown"

    baseline: deque[tuple[datetime, float]] = deque()
    baseline_minima: deque[tuple[datetime, float]] = deque()
    candidate: tuple[datetime, float] | None = None
    cooldown_until = 0.0
    previous_ts: datetime | None = None
    missing_baseline = False
    for ts, value in samples:
        if ts > end:
            break
        if ts < start - HUMIDITY_BASELINE_WINDOW:
            continue
        if previous_ts is not None:
            gap = _elapsed(previous_ts, ts)
            if gap > MAX_CONFIRMATION_GAP.total_seconds():
                candidate = None
            if gap > MAX_GAP.total_seconds():
                baseline.clear()
                baseline_minima.clear()
        previous_ts = ts
        while (
            baseline
            and _elapsed(baseline[0][0], ts) > HUMIDITY_BASELINE_WINDOW.total_seconds()
        ):
            baseline.popleft()
        while (
            baseline_minima
            and _elapsed(baseline_minima[0][0], ts)
            > HUMIDITY_BASELINE_WINDOW.total_seconds()
        ):
            baseline_minima.popleft()
        if not math.isfinite(value) or not 0 <= value <= 100:
            baseline.clear()
            baseline_minima.clear()
            candidate = None
            if ts >= start:
                missing_baseline = True
            continue
        if ts >= start and (
            not baseline
            or _elapsed(baseline[0][0], ts) < HUMIDITY_BASELINE_MIN.total_seconds()
        ):
            missing_baseline = True
        if candidate is not None:
            if value < candidate[1] + SHOWER_RISE_PCT:
                candidate = None
            elif _elapsed(candidate[0], ts) >= SHOWER_CONFIRMATION.total_seconds():
                if ts >= start and ts.timestamp() >= cooldown_until:
                    return "shower"
                cooldown_until = ts.timestamp() + SHOWER_COOLDOWN.total_seconds()
                candidate = None
        if (
            candidate is None
            and baseline
            and _elapsed(baseline[0][0], ts) >= HUMIDITY_BASELINE_MIN.total_seconds()
            and ts.timestamp() >= cooldown_until
        ):
            low = baseline_minima[0][1]
            if value >= low + SHOWER_RISE_PCT:
                candidate = (ts, low)
        baseline.append((ts, value))
        while baseline_minima and baseline_minima[-1][1] >= value:
            baseline_minima.pop()
        baseline_minima.append((ts, value))
    return "unknown" if missing_baseline else "no_shower"


def build_window_observation(
    *,
    window: HeatingWindow,
    power_samples: Sequence[tuple[datetime, float]],
    humidity_samples: Sequence[tuple[datetime, float]],
    thresholds: ThresholdResult,
) -> DailyObservation:
    """Measure a window only when its final heating cycle appears complete."""
    start, end = window.start, window.end
    category = classify_humidity(humidity_samples, start, end)
    coverage, gap = _window_coverage(power_samples, start, end)
    runtime = 0.0
    segments = 0
    active = False
    completed = False
    pending_stop: tuple[datetime, datetime] | None = None
    previous: tuple[datetime, float] | None = None
    slots: list[tuple[datetime, datetime]] = []
    for slot_start, slot_end in sorted(window.on_slots):
        if slots and slot_start <= slots[-1][1]:
            slots[-1] = (slots[-1][0], max(slots[-1][1], slot_end))
        else:
            slots.append((slot_start, slot_end))
    if thresholds.available:
        for ts, value in power_samples:
            if ts > end:
                break
            if previous is not None:
                prev_ts, prev_value = previous
                if _elapsed(prev_ts, ts) > MAX_CONFIRMATION_GAP.total_seconds():
                    pending_stop = None
                interval_start = max(start.timestamp(), prev_ts.timestamp())
                interval_end = min(end.timestamp(), ts.timestamp())
                if (
                    active
                    and prev_value >= 0
                    and _elapsed(prev_ts, ts) <= MAX_GAP.total_seconds()
                    and interval_end > interval_start
                ):
                    runtime += interval_end - interval_start
            if ts < start and math.isfinite(value) and value >= 0:
                active = value >= thresholds.active_heating_w
                segments = int(active)
            elif ts < end and math.isfinite(value) and value >= 0:
                if (
                    pending_stop is not None
                    and value <= thresholds.non_heating_w
                    and ts <= pending_stop[1]
                    and _elapsed(pending_stop[0], ts)
                    >= COMPLETION_CONFIRMATION.total_seconds()
                ):
                    completed = True
                    pending_stop = None
                if not active and value >= thresholds.active_heating_w:
                    active = True
                    segments += 1
                    completed = False
                    pending_stop = None
                elif active and value <= thresholds.non_heating_w:
                    active = False
                    for slot_start, slot_end in slots:
                        if (
                            slot_start <= ts
                            and ts.timestamp() + COMPLETION_CONFIRMATION.total_seconds()
                            <= slot_end.timestamp()
                        ):
                            pending_stop = (ts, slot_end)
                            break
                    completed = False
            elif value < 0:
                active = False
                completed = False
                pending_stop = None
            previous = (ts, value)

    reason = None
    if not thresholds.available:
        reason = f"threshold_{thresholds.confidence}"
    elif coverage < MIN_COVERAGE_RATIO or gap > MAX_GAP.total_seconds():
        reason = "insufficient_power_coverage"
    elif category == "unknown":
        reason = "insufficient_humidity_coverage"
    elif not completed or active:
        reason = "incomplete_heating_cycle"
    return DailyObservation(
        day=start.date(),
        weekday=start.weekday(),
        category=category,
        runtime_hours=runtime / 3600.0,
        valid=reason is None,
        excluded_reason=reason,
        coverage_ratio=coverage,
        max_gap_minutes=gap / 60.0,
        active_segments=segments,
    )


def build_window_observations(
    *,
    now: datetime,
    tz_name: str,
    power_samples: Sequence[tuple[datetime, float]],
    humidity_samples: Sequence[tuple[datetime, float]],
    windows: Sequence[HeatingWindow],
    thresholds: ThresholdResult,
) -> list[DailyObservation]:
    """Build observations for completed local planning windows."""
    current_start = planning_window_start(now)
    first_day = current_start.date() - timedelta(days=ROLLING_WINDOW_DAYS)
    tz = dt_util.get_time_zone(tz_name)
    by_day = {window.start.astimezone(tz).date(): window for window in windows}
    observations = []
    for offset in range(ROLLING_WINDOW_DAYS):
        day = first_day + timedelta(days=offset)
        start = datetime.combine(day, time(PLANNING_HOUR), tz)
        end = datetime.combine(day + timedelta(days=1), time(PLANNING_HOUR), tz)
        window = by_day.get(day, HeatingWindow(start, end, ()))
        pfirst = bisect_left(power_samples, start - MAX_GAP, key=_sample_time)
        plast = bisect_right(power_samples, end, key=_sample_time)
        hfirst = bisect_left(
            humidity_samples, start - HUMIDITY_BASELINE_WINDOW, key=_sample_time
        )
        hlast = bisect_right(humidity_samples, end, key=_sample_time)
        observations.append(
            build_window_observation(
                window=window,
                power_samples=power_samples[pfirst:plast],
                humidity_samples=humidity_samples[hfirst:hlast],
                thresholds=thresholds,
            )
        )
    return observations


def _finite_non_negative(value: float | None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def nearest_rank_percentile(values: list[float], percentile: int) -> float | None:
    """Return nearest-rank percentile value."""
    if not values:
        return None
    ordered = sorted(values)
    rank = math.ceil((percentile / 100.0) * len(ordered))
    rank = min(max(rank, 1), len(ordered))
    return ordered[rank - 1]


def derive_thresholds(samples_w: list[float]) -> ThresholdResult:
    """Derive active/non-heating thresholds from power distribution."""
    values = [
        v
        for v in (_finite_non_negative(sample) for sample in samples_w)
        if v is not None
    ]
    sample_count = len(values)
    if sample_count < THRESHOLD_MIN_SAMPLES:
        return ThresholdResult(False, None, None, "insufficient_samples", sample_count)

    min_v = min(values)
    max_v = max(values)
    if max_v <= min_v:
        return ThresholdResult(
            False,
            None,
            None,
            "insufficient_separation",
            sample_count,
            low_mean_w=min_v,
            high_mean_w=max_v,
        )

    width = (max_v - min_v) / THRESHOLD_HISTOGRAM_BINS
    if width <= 0:
        return ThresholdResult(
            False, None, None, "insufficient_separation", sample_count
        )

    bins = [0] * THRESHOLD_HISTOGRAM_BINS
    for value in values:
        index = int((value - min_v) / width)
        if index >= THRESHOLD_HISTOGRAM_BINS:
            index = THRESHOLD_HISTOGRAM_BINS - 1
        bins[index] += 1

    centers = [min_v + (i + 0.5) * width for i in range(THRESHOLD_HISTOGRAM_BINS)]
    total = float(sample_count)
    sum_total = sum(count * center for count, center in zip(bins, centers))

    sum_b = 0.0
    w_b = 0.0
    best_index = -1
    best_var = -1.0
    for index, (count, center) in enumerate(zip(bins, centers)):
        w_b += count
        if w_b <= 0:
            continue
        w_f = total - w_b
        if w_f <= 0:
            break
        sum_b += count * center
        mean_b = sum_b / w_b
        mean_f = (sum_total - sum_b) / w_f
        between = w_b * w_f * (mean_b - mean_f) ** 2
        if between > best_var:
            best_var = between
            best_index = index

    if best_index < 0:
        return ThresholdResult(
            False, None, None, "insufficient_cluster_balance", sample_count
        )

    low_count = sum(bins[: best_index + 1])
    high_count = sample_count - low_count
    if low_count <= 0 or high_count <= 0:
        return ThresholdResult(
            False, None, None, "insufficient_cluster_balance", sample_count
        )

    if (
        low_count / sample_count < THRESHOLD_MIN_CLUSTER_SHARE
        or high_count / sample_count < THRESHOLD_MIN_CLUSTER_SHARE
    ):
        return ThresholdResult(
            False, None, None, "insufficient_cluster_balance", sample_count
        )

    low_mean = (
        sum(
            count * center
            for count, center in zip(bins[: best_index + 1], centers[: best_index + 1])
        )
        / low_count
    )
    high_mean = (
        sum(
            count * center
            for count, center in zip(bins[best_index + 1 :], centers[best_index + 1 :])
        )
        / high_count
    )

    separation = high_mean - low_mean
    if separation < THRESHOLD_MIN_SEPARATION_W:
        return ThresholdResult(
            False,
            None,
            None,
            "insufficient_separation",
            sample_count,
            low_mean_w=low_mean,
            high_mean_w=high_mean,
        )

    non_heating = low_mean + 0.35 * separation
    active_heating = low_mean + 0.75 * separation

    if active_heating <= non_heating:
        return ThresholdResult(
            False,
            None,
            None,
            "insufficient_separation",
            sample_count,
            low_mean_w=low_mean,
            high_mean_w=high_mean,
        )

    return ThresholdResult(
        True,
        active_heating_w=active_heating,
        non_heating_w=non_heating,
        confidence="ready",
        sample_count=sample_count,
        low_mean_w=low_mean,
        high_mean_w=high_mean,
    )


def build_daily_observation(
    *,
    day: date,
    tz_name: str,
    power_samples: list[tuple[datetime, float]],
    shower_detected: bool,
    thresholds: ThresholdResult,
) -> DailyObservation:
    """Build one day observation from timestamped power samples."""
    day_start_local = datetime.combine(day, time.min, dt_util.get_time_zone(tz_name))
    day_end_local = day_start_local + timedelta(days=1)

    samples = sorted(
        (
            (ts.astimezone(day_start_local.tzinfo), value)
            for ts, value in power_samples
            if day_start_local - MAX_GAP
            <= ts.astimezone(day_start_local.tzinfo)
            <= day_end_local + MAX_GAP
        ),
        key=lambda item: item[0],
    )

    category: Category = "shower" if shower_detected else "no_shower"
    if not thresholds.available:
        return DailyObservation(
            day=day,
            weekday=day.weekday(),
            category=category,
            runtime_hours=0.0,
            valid=False,
            excluded_reason=f"threshold_{thresholds.confidence}",
            coverage_ratio=0.0,
            max_gap_minutes=24 * 60,
            active_segments=0,
        )

    # Find latest sample before day start as initial value.
    initial_value: float | None = None
    for ts, value in samples:
        if ts <= day_start_local:
            initial_value = value
        else:
            break

    timeline: list[tuple[datetime, float]] = []
    if initial_value is not None:
        timeline.append((day_start_local, initial_value))

    for ts, value in samples:
        if day_start_local <= ts <= day_end_local:
            timeline.append((ts, value))

    if not timeline:
        return DailyObservation(
            day=day,
            weekday=day.weekday(),
            category=category,
            runtime_hours=0.0,
            valid=False,
            excluded_reason="missing_power",
            coverage_ratio=0.0,
            max_gap_minutes=24 * 60,
            active_segments=0,
        )

    if timeline[-1][0] < day_end_local:
        timeline.append((day_end_local, timeline[-1][1]))

    max_gap_seconds = 0.0
    missing_seconds = 0.0
    runtime_seconds = 0.0
    active_segments = 0
    active = False

    # Unknown period at the start of day when no sample exists before day start.
    if timeline[0][0] > day_start_local:
        start_gap = (timeline[0][0] - day_start_local).total_seconds()
        max_gap_seconds = max(max_gap_seconds, start_gap)
        missing_seconds += start_gap

    for (start, value), (end, _next_value) in pairwise(timeline):
        if end <= start:
            continue
        gap = (end - start).total_seconds()
        # State-change streams can legitimately have long unchanged periods.
        # Treat them as covered once a value is known.
        max_gap_seconds = max(max_gap_seconds, min(gap, MAX_GAP.total_seconds()))

        if not active and value >= (thresholds.active_heating_w or math.inf):
            active = True
            active_segments += 1
        elif active and value <= (thresholds.non_heating_w or -math.inf):
            active = False

        if active:
            runtime_seconds += gap

    day_seconds = (day_end_local - day_start_local).total_seconds()
    coverage_ratio = max(0.0, min(1.0, (day_seconds - missing_seconds) / day_seconds))
    max_gap_minutes = max_gap_seconds / 60.0

    if coverage_ratio < MIN_COVERAGE_RATIO:
        return DailyObservation(
            day=day,
            weekday=day.weekday(),
            category=category,
            runtime_hours=runtime_seconds / 3600.0,
            valid=False,
            excluded_reason="insufficient_coverage",
            coverage_ratio=coverage_ratio,
            max_gap_minutes=max_gap_minutes,
            active_segments=active_segments,
        )

    if max_gap_seconds > MAX_GAP.total_seconds():
        return DailyObservation(
            day=day,
            weekday=day.weekday(),
            category=category,
            runtime_hours=runtime_seconds / 3600.0,
            valid=False,
            excluded_reason="excessive_gap",
            coverage_ratio=coverage_ratio,
            max_gap_minutes=max_gap_minutes,
            active_segments=active_segments,
        )

    # Conservative low-demand safeguard: tiny runtime with no clear cycles.
    runtime_hours = runtime_seconds / 3600.0
    if runtime_hours < 0.5 and active_segments <= 1:
        return DailyObservation(
            day=day,
            weekday=day.weekday(),
            category=category,
            runtime_hours=runtime_hours,
            valid=False,
            excluded_reason="low_confidence_low_demand",
            coverage_ratio=coverage_ratio,
            max_gap_minutes=max_gap_minutes,
            active_segments=active_segments,
        )

    return DailyObservation(
        day=day,
        weekday=day.weekday(),
        category=category,
        runtime_hours=runtime_hours,
        valid=True,
        excluded_reason=None,
        coverage_ratio=coverage_ratio,
        max_gap_minutes=max_gap_minutes,
        active_segments=active_segments,
    )


def _sample_time(sample: tuple[datetime, float]) -> datetime:
    return sample[0]


def build_daily_observations(
    *,
    today: date,
    tz_name: str,
    power_samples: Sequence[tuple[datetime, float]],
    shower_days: Collection[date],
    thresholds: ThresholdResult,
    days: int = ROLLING_WINDOW_DAYS,
) -> list[DailyObservation]:
    """Build one observation for each of the ``days`` days before ``today``.

    ``power_samples`` must be sorted by time. Each day only looks at the
    samples within ``MAX_GAP`` of it, so the total work grows linearly with
    the number of samples instead of with samples times days.
    """
    tz = dt_util.get_time_zone(tz_name)
    observations: list[DailyObservation] = []
    for offset in range(days, 0, -1):
        day = today - timedelta(days=offset)
        day_start = datetime.combine(day, time.min, tz)
        day_end = day_start + timedelta(days=1)
        first = bisect_left(power_samples, day_start - MAX_GAP, key=_sample_time)
        last = bisect_right(power_samples, day_end + MAX_GAP, key=_sample_time)
        observations.append(
            build_daily_observation(
                day=day,
                tz_name=tz_name,
                power_samples=list(power_samples[first:last]),
                shower_detected=day in shower_days,
                thresholds=thresholds,
            )
        )
    return observations


def _select_learning_set(
    observations: list[DailyObservation],
    weekday: int,
    category: Category,
) -> tuple[list[DailyObservation], SourceLevel]:
    valid = [ob for ob in observations if ob.valid and ob.category != "unknown"]
    levels: list[tuple[SourceLevel, list[DailyObservation]]] = [
        (
            "same_weekday_same_category",
            [ob for ob in valid if ob.weekday == weekday and ob.category == category],
        ),
        (
            "same_category",
            [ob for ob in valid if ob.category == category],
        ),
    ]

    for level, candidates in levels:
        if len(candidates) >= MIN_LEARNED_SAMPLES:
            return candidates, level

    return [], "default"


def estimate_runtime(
    observations: list[DailyObservation],
    *,
    weekday: int,
    category: Category,
    default_runtime_hours: float = DEFAULT_RUNTIME_HOURS,
) -> RuntimeEstimate:
    """Estimate runtime from valid observations with fallback hierarchy."""
    candidates, source_level = _select_learning_set(observations, weekday, category)
    if not candidates:
        return RuntimeEstimate(
            required_hours=default_runtime_hours,
            percentile_hours=None,
            sample_count=0,
            source_level="default",
        )

    runtimes = [
        ob.runtime_hours for ob in candidates if math.isfinite(ob.runtime_hours)
    ]
    if not runtimes:
        return RuntimeEstimate(
            required_hours=default_runtime_hours,
            percentile_hours=None,
            sample_count=len(candidates),
            source_level=source_level,
        )

    percentile_value = nearest_rank_percentile(runtimes, PERCENTILE)
    learned = percentile_value if percentile_value is not None else max(runtimes)
    sample_count = len(runtimes)

    if sample_count < MIN_LEARNED_SAMPLES:
        runtime = default_runtime_hours
    elif sample_count < FULL_LEARNED_SAMPLES:
        weight = (sample_count - MIN_LEARNED_SAMPLES) / (
            FULL_LEARNED_SAMPLES - MIN_LEARNED_SAMPLES
        )
        runtime = (default_runtime_hours * (1.0 - weight)) + (learned * weight)
    else:
        runtime = learned

    return RuntimeEstimate(
        required_hours=runtime,
        percentile_hours=learned,
        sample_count=sample_count,
        source_level=source_level,
    )


def compute_max_hours_adequacy(
    observations: list[DailyObservation], max_hours: float
) -> tuple[Literal["sufficient", "insufficient", "unknown"], dict[str, int]]:
    """Assess max-hours adequacy from repeated demand evidence."""
    valid = [ob for ob in observations if ob.valid]
    if len(valid) < 10:
        return "unknown", {"valid_days": len(valid), "exceed_days": 0}

    exceed_days = sum(1 for ob in valid if ob.runtime_hours > max_hours + 0.01)
    if exceed_days >= 3:
        return "insufficient", {"valid_days": len(valid), "exceed_days": exceed_days}
    if exceed_days == 0:
        return "sufficient", {"valid_days": len(valid), "exceed_days": exceed_days}
    return "unknown", {"valid_days": len(valid), "exceed_days": exceed_days}


def _parse_slot_datetime(value: object, tz_name: str) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        dt = dt_util.parse_datetime(value)
        if dt is None:
            return None
    else:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=dt_util.get_time_zone(tz_name))
    return dt.astimezone(dt_util.get_time_zone(tz_name))


def _extract_price_slot(
    slot: dict,
    *,
    tz_name: str,
    window_start: datetime,
    window_end: datetime,
) -> PlannedSlot | None:
    start = _parse_slot_datetime(slot.get("start") or slot.get("from"), tz_name)
    if start is None:
        return None

    end = _parse_slot_datetime(slot.get("end") or slot.get("to"), tz_name)
    if end is None:
        end = start + timedelta(minutes=SLOT_MINUTES)

    # Compare instants: a slot ending in the hour repeated when the clocks go
    # back has a negative wall-clock length.
    if end.timestamp() - start.timestamp() != SLOT_MINUTES * 60:
        return None

    cost = _finite_non_negative(slot.get("cost"))
    if cost is None:
        return None

    if start < window_start or end > window_end:
        return None

    return PlannedSlot(start=start, end=end, cost=cost)


def build_schedule_plan(
    *,
    now_local: datetime,
    today_category: Category,
    shower_detected_today: bool,
    required_runtime_hours: float,
    max_hours: float,
    rated_power_kw: float,
    raw_price_slots: list[dict],
    tz_name: str,
    fixed_slots: Sequence[PlannedSlot] = (),
) -> SchedulePlan:
    """Create the fixed cheapest ON-slot plan for the current planning window.

    Slots that have already ended at ``now_local`` are never selected, so a
    plan made in the middle of a window (for example after a restart) only
    uses the time that is left.

    ``fixed_slots`` are slots of an earlier plan for this window that have
    already started; they are kept and count toward the required runtime.
    """
    today_2000 = datetime.combine(
        now_local.date(), time(PLANNING_HOUR, 0), tzinfo=now_local.tzinfo
    )
    if now_local < today_2000:
        window_start = today_2000 - timedelta(days=1)
    else:
        window_start = today_2000
    window_end = window_start + timedelta(days=1)

    required_hours = max(0.0, required_runtime_hours)
    required_slots = math.ceil(required_hours / SLOT_HOURS)
    max_slots = max(0, math.floor(max_hours / SLOT_HOURS + 1e-9))

    runtime_capped = required_slots > max_slots
    target_slots = min(required_slots, max_slots)

    fixed = [
        slot
        for slot in fixed_slots
        if window_start.timestamp() <= slot.start.timestamp()
        and slot.end.timestamp() <= window_end.timestamp()
    ]
    fixed_starts = {slot.start.timestamp() for slot in fixed}
    eligible: list[PlannedSlot] = []
    for slot in raw_price_slots:
        extracted = _extract_price_slot(
            slot,
            tz_name=tz_name,
            window_start=window_start,
            window_end=window_end,
        )
        if (
            extracted is not None
            and extracted.end > now_local
            and extracted.start.timestamp() not in fixed_starts
        ):
            eligible.append(extracted)

    eligible.sort(key=lambda slot: (slot.cost, slot.start))
    fixed = fixed[:target_slots]
    selected = tuple(
        sorted(
            fixed + eligible[: max(0, target_slots - len(fixed))],
            key=lambda slot: slot.start.timestamp(),
        )
    )

    incomplete_reason: str | None = None
    complete = True
    if runtime_capped:
        complete = False
        incomplete_reason = "runtime_capped"
    if len(fixed) + len(eligible) < target_slots:
        complete = False
        incomplete_reason = "insufficient_slots"

    expected_cost = sum(slot.cost * rated_power_kw * SLOT_HOURS for slot in selected)

    return SchedulePlan(
        window_start=window_start,
        window_end=window_end,
        category=today_category,
        shower_detected_today=shower_detected_today,
        required_runtime_hours=required_hours,
        required_slots=required_slots,
        selected_slots=selected,
        expected_cost=expected_cost,
        runtime_capped=runtime_capped,
        complete=complete,
        incomplete_reason=incomplete_reason,
    )


def plan_state_at(now_local: datetime, plan: SchedulePlan | None) -> str:
    """Return recommended state for current time from fixed ON slots."""
    if plan is None:
        return "off"
    now_ts = now_local.timestamp()
    for slot in plan.selected_slots:
        if slot.start.timestamp() <= now_ts < slot.end.timestamp():
            return "on"
    return "off"
