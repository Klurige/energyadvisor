"""Tests for water-heater planner primitives."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.energyadvisor.water_heater_planner import (
    DailyObservation,
    HeatingWindow,
    build_daily_observation,
    build_daily_observations,
    build_schedule_plan,
    build_window_observation,
    build_window_observations,
    classify_humidity,
    compute_max_hours_adequacy,
    derive_thresholds,
    duration_weighted_percentile,
    estimate_runtime,
    heating_power_model,
    planning_window_start,
)

TZ = ZoneInfo("Europe/Stockholm")


def test_threshold_detection_finds_distinct_clusters() -> None:
    samples = [5.0] * 500 + [1900.0] * 500

    thresholds = derive_thresholds(samples)

    assert thresholds.available is True
    assert thresholds.confidence == "ready"
    assert thresholds.non_heating_w is not None
    assert thresholds.active_heating_w is not None
    assert thresholds.active_heating_w > thresholds.non_heating_w


def test_threshold_detection_reports_insufficient_separation() -> None:
    samples = [100.0] * 500 + [220.0] * 500

    thresholds = derive_thresholds(samples)

    assert thresholds.available is False
    assert thresholds.confidence == "insufficient_separation"


def test_daily_observation_splits_cross_midnight_runtime() -> None:
    thresholds = derive_thresholds([0.0] * 500 + [1800.0] * 500)
    samples = [
        (datetime(2026, 1, 1, 0, 0, tzinfo=TZ), 0.0),
        (datetime(2026, 1, 1, 23, 30, tzinfo=TZ), 1800.0),
        (datetime(2026, 1, 2, 0, 30, tzinfo=TZ), 0.0),
    ]

    jan1 = build_daily_observation(
        day=datetime(2026, 1, 1, tzinfo=TZ).date(),
        tz_name="Europe/Stockholm",
        power_samples=samples,
        shower_detected=False,
        thresholds=thresholds,
    )
    jan2 = build_daily_observation(
        day=datetime(2026, 1, 2, tzinfo=TZ).date(),
        tz_name="Europe/Stockholm",
        power_samples=samples,
        shower_detected=True,
        thresholds=thresholds,
    )

    assert jan1.valid is True
    assert jan2.valid is True
    assert jan1.runtime_hours == 0.5
    assert jan2.runtime_hours == 0.5
    assert jan1.category == "no_shower"
    assert jan2.category == "shower"


def test_runtime_estimate_uses_sparse_hierarchy_and_blending() -> None:
    observations = [
        DailyObservation(
            day=datetime(2026, 1, 1).date() + timedelta(days=index),
            weekday=2,
            category="shower",
            runtime_hours=5.0,
            valid=True,
            excluded_reason=None,
            coverage_ratio=1.0,
            max_gap_minutes=5.0,
            active_segments=2,
        )
        for index in range(12)
    ]

    estimate = estimate_runtime(observations, weekday=2, category="shower")

    assert estimate.source_level == "same_weekday_same_category"
    assert estimate.sample_count == 12
    assert 4.0 < estimate.required_hours < 5.1


def test_schedule_plan_selects_cheapest_slots_and_marks_cap() -> None:
    now = datetime(2026, 3, 1, 20, 0, tzinfo=TZ)
    slots = []
    for index, cost in enumerate([2.0, 1.0, 4.0, 0.5, 3.0, 0.9]):
        start = now + timedelta(minutes=15 * index)
        slots.append(
            {"start": start, "end": start + timedelta(minutes=15), "cost": cost}
        )

    plan = build_schedule_plan(
        now_local=now,
        today_category="shower",
        shower_detected_today=True,
        required_runtime_hours=2.0,
        max_hours=1.0,
        rated_power_kw=3.0,
        raw_price_slots=slots,
        tz_name="Europe/Stockholm",
    )

    assert plan.runtime_capped is True
    assert plan.complete is False
    assert len(plan.selected_slots) == 4
    assert sorted(slot.cost for slot in plan.selected_slots) == [0.5, 0.9, 1.0, 2.0]


def test_max_hours_adequacy_needs_repeated_evidence() -> None:
    observations = []
    for index in range(12):
        observations.append(
            DailyObservation(
                day=datetime(2026, 1, 1).date() + timedelta(days=index),
                weekday=index % 7,
                category="shower",
                runtime_hours=6.0 if index < 3 else 3.0,
                valid=True,
                excluded_reason=None,
                coverage_ratio=1.0,
                max_gap_minutes=5.0,
                active_segments=2,
            )
        )

    adequacy, evidence = compute_max_hours_adequacy(observations, max_hours=4.0)

    assert adequacy == "insufficient"
    assert evidence["exceed_days"] == 3


def test_daily_observations_match_per_day_build_on_all_samples() -> None:
    thresholds = derive_thresholds([0.0] * 500 + [1800.0] * 500)
    start = datetime(2026, 1, 1, tzinfo=TZ)
    # One sample every 10 min for 6 days, heating 22:00-02:00 every night;
    # a 2-hour gap on Jan 3 makes that day invalid.
    samples = []
    for step in range(6 * 24 * 6):
        ts = start + timedelta(minutes=10 * step)
        if ts.date() == datetime(2026, 1, 3).date() and 10 <= ts.hour < 12:
            continue
        heating = ts.hour >= 22 or ts.hour < 2
        samples.append((ts, 1800.0 if heating else 0.0))
    today = datetime(2026, 1, 7).date()
    shower_days = {datetime(2026, 1, 4).date()}

    observations = build_daily_observations(
        today=today,
        tz_name="Europe/Stockholm",
        power_samples=samples,
        shower_days=shower_days,
        thresholds=thresholds,
        days=8,
    )

    expected = [
        build_daily_observation(
            day=today - timedelta(days=offset),
            tz_name="Europe/Stockholm",
            power_samples=samples,
            shower_detected=today - timedelta(days=offset) in shower_days,
            thresholds=thresholds,
        )
        for offset in range(8, 0, -1)
    ]
    assert observations == expected
    assert any(ob.valid for ob in observations)
    assert any(not ob.valid for ob in observations)
    assert [ob.category for ob in observations].count("shower") == 1


def test_schedule_plan_made_mid_window_skips_ended_slots() -> None:
    window_start = datetime(2026, 3, 1, 20, 0, tzinfo=TZ)
    now = window_start + timedelta(hours=2, minutes=5)
    slots = []
    for index in range(16):
        start = window_start + timedelta(minutes=15 * index)
        # The cheapest slots are all in the past.
        cost = 0.1 if index < 8 else 1.0 + index
        slots.append(
            {"start": start, "end": start + timedelta(minutes=15), "cost": cost}
        )

    plan = build_schedule_plan(
        now_local=now,
        today_category="no_shower",
        shower_detected_today=False,
        required_runtime_hours=0.5,
        max_hours=4.0,
        rated_power_kw=3.0,
        raw_price_slots=slots,
        tz_name="Europe/Stockholm",
    )

    assert [slot.start for slot in plan.selected_slots] == [
        window_start + timedelta(hours=2),
        window_start + timedelta(hours=2, minutes=15),
    ]
    assert plan.complete is True


def _window_samples(start, *, shower=False, cutoff=False):
    power = []
    humidity = [(start - timedelta(minutes=30 - 5 * index), 50.0) for index in range(6)]
    for index in range(289):
        ts = start + timedelta(minutes=5 * index)
        power.append((ts, 1800.0 if 24 <= index < (60 if cutoff else 48) else 0.0))
        humidity.append((ts, 65.0 if shower and 36 <= index < 39 else 50.0))
    return power, humidity


def test_humidity_requires_sustained_rise_and_coverage() -> None:
    start = datetime(2026, 1, 1, 20, tzinfo=TZ)
    end = start + timedelta(days=1)
    _, humidity = _window_samples(start, shower=True)

    assert classify_humidity(humidity, start, end) == "shower"
    one_spike = [
        (ts, 65.0 if ts == start + timedelta(hours=3) else 50.0) for ts, _ in humidity
    ]
    assert classify_humidity(one_spike, start, end) == "no_shower"
    missing = [
        (
            ts,
            (
                -1.0
                if start + timedelta(hours=7) <= ts < start + timedelta(hours=11)
                else value
            ),
        )
        for ts, value in humidity
    ]
    assert classify_humidity(missing, start, end) == "unknown"
    assert classify_humidity(humidity[:10], start, end) == "unknown"
    hour_missing = [
        (
            ts,
            (
                -1.0
                if start + timedelta(hours=7) <= ts < start + timedelta(hours=8)
                else value
            ),
        )
        for ts, value in humidity
    ]
    assert classify_humidity(hour_missing, start, end) == "unknown"


def test_window_learning_excludes_cutoffs_and_unknown_humidity() -> None:
    start = datetime(2026, 1, 1, 20, tzinfo=TZ)
    end = start + timedelta(days=1)
    thresholds = derive_thresholds([0.0] * 500 + [1800.0] * 500)
    window = HeatingWindow(
        start, end, ((start + timedelta(hours=2), start + timedelta(hours=5)),)
    )
    power, humidity = _window_samples(start, shower=True)
    observation = build_window_observation(
        window=window,
        power_samples=power,
        humidity_samples=humidity,
        thresholds=thresholds,
    )
    assert observation.valid
    assert observation.category == "shower"
    assert observation.day == start.date()
    assert observation.runtime_hours == 2.0

    cut_off, _ = _window_samples(start, cutoff=True)
    interrupted = build_window_observation(
        window=window,
        power_samples=cut_off,
        humidity_samples=humidity,
        thresholds=thresholds,
    )
    assert not interrupted.valid
    assert interrupted.excluded_reason == "incomplete_heating_cycle"

    later_cutoff = [
        (
            ts,
            (
                1800.0
                if start + timedelta(hours=5) <= ts < start + timedelta(hours=6)
                else value
            ),
        )
        for ts, value in power
    ]
    later_interrupted = build_window_observation(
        window=window,
        power_samples=later_cutoff,
        humidity_samples=humidity,
        thresholds=thresholds,
    )
    assert later_interrupted.excluded_reason == "incomplete_heating_cycle"

    missing_power = [
        (
            ts,
            (
                -1.0
                if start + timedelta(hours=7) <= ts < start + timedelta(hours=8)
                else value
            ),
        )
        for ts, value in power
    ]
    assert (
        build_window_observation(
            window=window,
            power_samples=missing_power,
            humidity_samples=humidity,
            thresholds=thresholds,
        ).excluded_reason
        == "insufficient_power_coverage"
    )

    unknown = build_window_observation(
        window=window,
        power_samples=power,
        humidity_samples=humidity[:10],
        thresholds=thresholds,
    )
    assert not unknown.valid
    assert unknown.excluded_reason == "insufficient_humidity_coverage"

    without_schedule = build_window_observation(
        window=HeatingWindow(start, end, ()),
        power_samples=power,
        humidity_samples=humidity,
        thresholds=thresholds,
    )
    assert without_schedule.excluded_reason == "incomplete_heating_cycle"


def test_window_observations_use_local_20_to_20_windows() -> None:
    start = datetime(2026, 1, 1, 20, tzinfo=TZ)
    end = start + timedelta(days=1)
    power, humidity = _window_samples(start, shower=True)
    window = HeatingWindow(
        start, end, ((start + timedelta(hours=2), start + timedelta(hours=5)),)
    )
    observations = build_window_observations(
        now=end,
        tz_name="Europe/Stockholm",
        power_samples=power,
        humidity_samples=humidity,
        windows=[window],
        thresholds=derive_thresholds([0.0] * 500 + [1800.0] * 500),
    )
    assert observations[-1].day == start.date()
    assert observations[-1].valid
    assert observations[-1].category == "shower"
    assert planning_window_start(end - timedelta(minutes=1)) == start
    assert planning_window_start(end) == end


def test_learning_requires_category_specific_history() -> None:
    observations = [
        DailyObservation(
            day=datetime(2026, 1, 1).date() + timedelta(days=index),
            weekday=index % 7,
            category="no_shower",
            runtime_hours=1.0,
            valid=True,
            excluded_reason=None,
            coverage_ratio=1.0,
            max_gap_minutes=5.0,
            active_segments=1,
        )
        for index in range(20)
    ]
    assert (
        estimate_runtime(observations, weekday=1, category="no_shower").required_hours
        == 1
    )
    missing_shower = estimate_runtime(
        observations, weekday=1, category="shower", default_runtime_hours=4.0
    )
    assert missing_shower.required_hours == 4.0
    assert missing_shower.source_level == "default"


def test_window_learning_handles_daylight_saving_transition() -> None:
    start = datetime(2026, 3, 28, 20, tzinfo=TZ)
    end = datetime(2026, 3, 29, 20, tzinfo=TZ)
    start_utc = start.astimezone(timezone.utc)
    samples = [
        (start_utc + timedelta(minutes=5 * index), 50.0) for index in range(23 * 12 + 1)
    ]
    humidity = [
        (start_utc - timedelta(minutes=30 - 5 * index), 50.0) for index in range(6)
    ] + samples
    power = [
        (ts, 1800.0 if 12 <= index < 36 else 0.0)
        for index, (ts, _) in enumerate(samples)
    ]
    window = HeatingWindow(
        start,
        end,
        ((start_utc + timedelta(hours=1), start_utc + timedelta(hours=4)),),
    )
    result = build_window_observation(
        window=window,
        power_samples=power,
        humidity_samples=humidity,
        thresholds=derive_thresholds([0.0] * 500 + [1800.0] * 500),
    )
    assert result.valid
    assert result.runtime_hours == 2.0
    assert result.coverage_ratio == 1.0


def test_power_model_excludes_transient_and_includes_low_stage():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    samples = [(start, 2612)]
    for index in range(100):
        power = 1250 if index < 53 else 2100 if index < 99 else 2150
        samples.append((start + timedelta(seconds=30 + 300 * index), power))
    end = start + timedelta(seconds=30 + 300 * 100)
    samples.append((end, 0))
    model = heating_power_model(samples, end, 3000, 300, 1400)
    assert model.status == "learned"
    assert model.average_w == pytest.approx(1650, abs=10)
    assert model.max_w == 2100
    assert model.low_stage_below_threshold


def test_power_model_falls_back_when_heating_time_is_insufficient():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    samples = [(start + timedelta(minutes=5 * i), 1250) for i in range(25)]
    model = heating_power_model(samples, samples[-1][0], 3000, 300, None)
    assert model.status == "fallback_insufficient_heating_time"
    assert model.average_w == model.max_w == 3000


def test_weighted_power_percentile_uses_lower_convention():
    assert (
        duration_weighted_percentile([(1000, 600), (2000, 300), (3000, 100)], 0.95)
        == 3000
    )
    assert duration_weighted_percentile([(1000, 960), (3000, 40)], 0.95) == 1000
