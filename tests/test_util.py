"""Tests for the util module."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.energyadvisor.util import (
    build_levels_payload_from_rates,
    infer_level_length_minutes,
)

UTC = ZoneInfo("UTC")


def _rate(start: datetime, minutes: int, level: str) -> dict:
    return {
        "start": start,
        "end": start + timedelta(minutes=minutes),
        "level": level,
    }


def test_infer_level_length_minutes():
    """Test native level length detection."""
    start = datetime(2025, 8, 9, 0, 0, tzinfo=UTC)
    rates = [_rate(start, 15, "Low")]
    assert infer_level_length_minutes(rates) == 15


def test_build_levels_payload_trims_unknown_tail_when_not_requested():
    """Test trailing unknown slots are trimmed by default."""
    start = datetime(2025, 8, 9, 0, 0, tzinfo=UTC)
    rates = [
        _rate(start, 15, "Low"),
        _rate(start + timedelta(minutes=15), 15, "High"),
    ]

    result = build_levels_payload_from_rates(
        rates,
        low_threshold=1.0,
        high_threshold=2.0,
        reference_time=datetime(2025, 8, 9, 12, 0, tzinfo=UTC),
        requested_length=15,
        fill_unknown=False,
    )

    assert result["level_length"] == 15
    assert result["levels"] == "LH"


def test_build_levels_payload_fill_unknown_returns_two_days():
    """Test fill_unknown keeps the full two-day window."""
    start = datetime(2025, 8, 9, 0, 0, tzinfo=UTC)
    rates = [
        _rate(start, 15, "Low"),
        _rate(start + timedelta(minutes=15), 15, "High"),
    ]

    result = build_levels_payload_from_rates(
        rates,
        low_threshold=1.0,
        high_threshold=2.0,
        reference_time=datetime(2025, 8, 9, 12, 0, tzinfo=UTC),
        requested_length=15,
        fill_unknown=True,
    )

    assert result["levels"].startswith("LH")
    assert len(result["levels"]) == 192
    assert set(result["levels"][2:]) == {"U"}


def test_build_levels_payload_is_aligned_to_current_day():
    """Test tomorrow-only data preserves today's unknown prefix."""
    tomorrow = datetime(2025, 8, 10, 0, 0, tzinfo=UTC)
    rates = [_rate(tomorrow + timedelta(minutes=15 * i), 15, "Low") for i in range(4)]

    result = build_levels_payload_from_rates(
        rates,
        low_threshold=1.0,
        high_threshold=2.0,
        reference_time=datetime(2025, 8, 9, 12, 0, tzinfo=UTC),
        requested_length=60,
        fill_unknown=False,
    )

    assert result["levels"] == ("U" * 24) + "L"


def test_build_levels_payload_aggregates_from_existing_levels():
    """Test aggregation follows the main sensor's level decisions."""
    start = datetime(2025, 8, 9, 0, 0, tzinfo=UTC)
    rates = [
        *[_rate(start + timedelta(minutes=15 * i), 15, "Low") for i in range(4)],
        *[_rate(start + timedelta(minutes=60 + 15 * i), 15, "High") for i in range(4)],
        *[_rate(start + timedelta(minutes=120 + 15 * i), 15, "Low") for i in range(4)],
        *[
            _rate(start + timedelta(minutes=180 + 15 * i), 15, "Medium")
            for i in range(4)
        ],
    ]

    result = build_levels_payload_from_rates(
        rates,
        low_threshold=1.0,
        high_threshold=2.0,
        reference_time=datetime(2025, 8, 9, 12, 0, tzinfo=UTC),
        requested_length=120,
        fill_unknown=False,
    )

    assert result["levels"] == "HM"


async def test_store_data_function_runs_on_the_event_loop(hass):
    """Store writes call the data function in an executor; it must run on the loop."""
    import threading

    from custom_components.energyadvisor.util import on_event_loop

    threads = []

    def data():
        threads.append(threading.get_ident())
        return {"samples": [1, 2, 3]}

    wrapped = on_event_loop(hass, data)
    assert await hass.async_add_executor_job(wrapped) == {"samples": [1, 2, 3]}
    assert wrapped() == {"samples": [1, 2, 3]}
    assert threads == [hass.loop_thread_id, hass.loop_thread_id]
