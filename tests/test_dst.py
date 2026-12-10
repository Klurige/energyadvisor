"""Slot grids and price lookups on the days the clocks change (Europe/Stockholm)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.util import dt as dt_util
import pytest

from custom_components.energyadvisor.sensor.price import rate_at
from custom_components.energyadvisor.util import (
    local_day_slot_starts_utc,
    slot_index_at,
)
from custom_components.energyadvisor.water_heater_planner import (
    PlannedSlot,
    _extract_price_slot,
    plan_state_at,
)

from .test_household_forecast_coordinator import _make_coordinator

TZ = ZoneInfo("Europe/Stockholm")
SPRING_FORWARD = datetime(2026, 3, 29, 12, 0, tzinfo=UTC)  # 14:00 CEST
FALL_BACK = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)  # 13:00 CET


@pytest.fixture(autouse=True)
def stockholm_time_zone():
    previous = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(TZ)
    yield
    dt_util.set_default_time_zone(previous)


@pytest.mark.parametrize(
    ("now", "count"),
    [(SPRING_FORWARD, 188), (FALL_BACK, 196), (datetime(2026, 6, 1, tzinfo=UTC), 192)],
)
def test_slot_grid_covers_two_local_days_without_repeats(now, count):
    starts = local_day_slot_starts_utc(now, TZ)

    assert len(starts) == len(set(starts)) == count
    assert all(b - a == timedelta(minutes=15) for a, b in pairwise(starts))
    assert starts[0].astimezone(TZ).time().hour == 0
    end = (starts[-1] + timedelta(minutes=15)).astimezone(TZ)
    assert (end.date() - now.astimezone(TZ).date()).days == 2
    assert end.hour == 0 and end.minute == 0


def test_slot_index_is_elapsed_time_not_wall_clock_on_spring_forward():
    starts = local_day_slot_starts_utc(SPRING_FORWARD, TZ)

    # 14:00 CEST is 13 hours after midnight, not 14.
    assert slot_index_at(starts, SPRING_FORWARD) == 13 * 4
    assert slot_index_at(starts, starts[-1] + timedelta(minutes=15)) is None


@pytest.mark.parametrize("now", [SPRING_FORWARD, FALL_BACK])
def test_household_current_slot_is_the_one_starting_at_local_now(tmp_path: Path, now):
    coordinator, _ = _make_coordinator(tmp_path)
    slots = coordinator._build_constant_forecast_slots(1.0, now)
    index = coordinator._current_slot_index_local(dt_util.as_local(now))

    assert len(slots) == len(coordinator._forecast_slot_starts_utc(now))
    assert slots[index]["from"] == dt_util.as_local(now).strftime("%Y-%m-%dT%H:%M")


def test_household_fall_back_day_lists_the_repeated_hour_twice(tmp_path: Path):
    coordinator, _ = _make_coordinator(tmp_path)
    slots = coordinator._build_constant_forecast_slots(1.0, FALL_BACK)
    starts = [slot["from"] for slot in slots]

    assert starts.count("2026-10-25T02:00") == 2
    assert "2026-03-29T02:00" not in [
        slot["from"]
        for slot in coordinator._build_constant_forecast_slots(1.0, SPRING_FORWARD)
    ]


def test_heating_current_slot_on_spring_forward():
    from custom_components.energyadvisor.coordinators.heating_forecast_coordinator import (
        HeatingForecastCoordinator,
    )

    starts = HeatingForecastCoordinator._slot_starts_utc(SPRING_FORWARD)
    coordinator = SimpleNamespace(
        _slot_starts_utc=HeatingForecastCoordinator._slot_starts_utc,
        _forecast_slots=[
            {"from": dt_util.as_local(start).strftime("%Y-%m-%dT%H:%M"), "load": i}
            for i, start in enumerate(starts)
        ],
    )
    with patch(
        "custom_components.energyadvisor.coordinators.heating_forecast_coordinator"
        ".dt_util.now",
        return_value=dt_util.as_local(SPRING_FORWARD),
    ):
        value = HeatingForecastCoordinator.current_heating_kw.fget(coordinator)

    assert value == 13 * 4


def test_price_lookup_picks_the_second_pass_of_the_repeated_hour():
    """At 02:10 CET the slot is 02:00-02:15 CET, not the CEST one an hour earlier."""
    first_pass = datetime(2026, 10, 25, 0, 0, tzinfo=UTC)  # 02:00 CEST
    second_pass = datetime(2026, 10, 25, 1, 0, tzinfo=UTC)  # 02:00 CET
    rates = [
        {
            "start": start.astimezone(TZ),
            "end": (start + timedelta(minutes=15)).astimezone(TZ),
        }
        for start in (first_pass, second_pass)
    ]
    now = (second_pass + timedelta(minutes=10)).astimezone(TZ)

    assert rate_at(rates, now) is rates[1]


def test_water_heater_keeps_the_slot_that_ends_in_the_repeated_hour():
    window_start = datetime(2026, 10, 24, 20, 0, tzinfo=TZ)
    start = datetime(2026, 10, 25, 0, 45, tzinfo=UTC)  # 02:45 CEST
    slot = _extract_price_slot(
        {"start": start.isoformat(), "end": (start + timedelta(minutes=15)).isoformat()}
        | {"cost": 1.0},
        tz_name="Europe/Stockholm",
        window_start=window_start,
        window_end=window_start + timedelta(days=1),
    )

    assert slot is not None
    plan = SimpleNamespace(selected_slots=(slot,))
    inside = (start + timedelta(minutes=5)).astimezone(TZ)
    an_hour_later = (start + timedelta(hours=1, minutes=5)).astimezone(TZ)
    assert plan_state_at(inside, plan) == "on"
    assert plan_state_at(an_hour_later, plan) == "off"
    assert isinstance(slot, PlannedSlot)


def test_solar_forecast_ends_at_local_midnight_after_tomorrow_on_fall_back():
    from custom_components.energyadvisor.coordinators import (
        solar_forecast_coordinator as solar,
    )

    from .test_solar_forecast_coordinator import _make_coordinator as make_solar

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return FALL_BACK.astimezone(tz)

    coord = make_solar()
    coord.correction_factors = {}
    coord.intraday_scaling = 1.0
    with patch.object(solar, "datetime", FrozenDatetime):
        entries = coord._build_forecast_from_data({FALL_BACK: 500.0})

    ends = [entry["end"] for entry in entries]
    assert len(entries) == 196
    assert ends[-1] == "2026-10-27T00:00"
    assert ends.count("2026-10-25T02:15") == 2


@pytest.mark.parametrize(
    ("now", "hours"),
    [
        (datetime(2026, 3, 28, 13, 0, tzinfo=TZ), 23),
        (datetime(2026, 10, 24, 13, 0, tzinfo=TZ), 25),
        (datetime(2026, 6, 1, 13, 0, tzinfo=TZ), 24),
    ],
)
def test_nordpool_waits_until_13_local_tomorrow_across_dst(now, hours):
    from custom_components.energyadvisor.coordinators.nordpool_coordinator import (
        seconds_until_local,
    )

    assert seconds_until_local(now, 1, 13) == hours * 3600
    assert seconds_until_local(now.replace(hour=1), 0, 13) == 12 * 3600
