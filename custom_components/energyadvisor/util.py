"""Shared helpers for the Energy Advisor integration."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, time, timedelta, tzinfo
import logging
import threading
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.util.async_ import run_callback_threadsafe

_LOGGER = logging.getLogger(__name__)

LEVEL_TO_COMPACT = {
    "Low": "L",
    "Medium": "M",
    "High": "H",
    "Unknown": "U",
}


def level_to_compact(level: str | None) -> str:
    """Translate a human-readable level into its compact representation."""
    return LEVEL_TO_COMPACT.get(level or "", "U")


def format_compact_window(
    levels: str, level_length: int, seconds_since_midnight: int
) -> tuple[int, dict[str, str], int]:
    """Format one hour of history and twelve hours starting at the current slot."""
    minutes = seconds_since_midnight / 60
    past = future = ""
    next_update = 5
    if levels and level_length > 0:
        index = int(minutes / level_length)
        history_length = int(60 / level_length)
        future_length = 12 * history_length
        past = levels[max(0, index - history_length) : index]
        future = levels[index : index + future_length]
        past = past.rjust(history_length, "U")
        future = future.ljust(future_length, "U")
        next_update = max(1, int((level_length - minutes % level_length) * 60))
    return (
        int(minutes),
        {"compact": f"{int(minutes)}:{level_length}:{past}:{future}"},
        next_update,
    )


def infer_level_length_minutes(rates: Sequence[Mapping[str, Any]]) -> int:
    """Infer the native slot length from the first valid rate entry."""
    for rate in rates:
        start = rate.get("start")
        end = rate.get("end")
        if isinstance(start, datetime) and isinstance(end, datetime) and end > start:
            return max(1, int((end - start).total_seconds() / 60))
    return 0


def _chunk_to_level(chunk: Sequence[str]) -> str:
    """Collapse minute-level data into one compact level."""
    if not chunk or any(level == "U" for level in chunk):
        return "U"
    if all(level == "L" for level in chunk):
        return "L"
    if all(level in {"L", "M"} for level in chunk):
        return "M"
    return "H"


def build_levels_payload_from_rates(
    rates: Sequence[Mapping[str, Any]],
    low_threshold: float | None,
    high_threshold: float | None,
    reference_time: datetime,
    requested_length: int = 0,
    fill_unknown: bool = False,
) -> dict[str, int | float | str | None]:
    """Build a compact two-day level string from internal rate data."""
    level_length = requested_length or infer_level_length_minutes(rates)
    if level_length <= 0:
        return {
            "level_length": 0,
            "levels": "",
            "low_threshold": low_threshold,
            "high_threshold": high_threshold,
        }

    day_start = reference_time.replace(hour=0, minute=0, second=0, microsecond=0)
    range_end = day_start + timedelta(days=2)
    total_minutes = max(0, int((range_end - day_start).total_seconds() / 60))
    minute_levels = ["U"] * total_minutes

    for rate in sorted(rates, key=lambda item: item["start"]):
        start = rate.get("start")
        end = rate.get("end")
        if (
            not isinstance(start, datetime)
            or not isinstance(end, datetime)
            or end <= start
        ):
            continue

        overlap_start = max(start, day_start)
        overlap_end = min(end, range_end)
        if overlap_end <= overlap_start:
            continue

        start_index = max(0, int((overlap_start - day_start).total_seconds() // 60))
        end_index = min(
            total_minutes, int((overlap_end - day_start).total_seconds() // 60)
        )
        if end_index <= start_index:
            continue

        minute_levels[start_index:end_index] = [level_to_compact(rate.get("level"))] * (
            end_index - start_index
        )

    levels = "".join(
        _chunk_to_level(minute_levels[index : index + level_length])
        for index in range(0, total_minutes, level_length)
    )
    if not fill_unknown:
        levels = levels.rstrip("U")

    return {
        "level_length": level_length,
        "levels": levels,
        "low_threshold": low_threshold,
        "high_threshold": high_threshold,
    }


def on_event_loop[T](
    hass: HomeAssistant, data_func: Callable[[], T]
) -> Callable[[], T]:
    """Wrap a Store data function so that it always runs on the event loop.

    Store.async_delay_save calls the function in an executor thread when it
    writes. A function that reads collections the event loop keeps changing
    could then fail with "changed size during iteration" and the save would be
    lost. From another thread the wrapper runs the function on the loop and
    waits for its result.
    """

    def snapshot() -> T:
        if threading.get_ident() == hass.loop_thread_id:
            return data_func()
        return run_callback_threadsafe(hass.loop, data_func).result()

    return snapshot


def local_day_slot_starts_utc(
    now: datetime, tz: tzinfo, *, days: int = 2, slot_minutes: int = 15
) -> list[datetime]:
    """Return UTC slot starts from local midnight today to local midnight + days.

    Slots step in UTC, so a day has 92, 96 or 100 slots around DST changes.
    Stepping in local wall-clock time instead repeats an hour of slots when the
    clocks go forward and skips one when they go back.
    """
    today = now.astimezone(tz).date()
    start = datetime.combine(today, time(0), tzinfo=tz).astimezone(UTC)
    end = datetime.combine(today + timedelta(days=days), time(0), tzinfo=tz)
    end_utc = end.astimezone(UTC)
    step = timedelta(minutes=slot_minutes)
    starts = []
    moment = start
    while moment < end_utc:
        starts.append(moment)
        moment += step
    return starts


def slot_index_at(
    starts: Sequence[datetime], now: datetime, *, slot_minutes: int = 15
) -> int | None:
    """Return the index of the slot in starts that contains now, if any."""
    index = bisect_right(starts, now) - 1
    if index < 0 or now >= starts[index] + timedelta(minutes=slot_minutes):
        return None
    return index


def async_on_shutdown(
    hass: HomeAssistant,
    entry: ConfigEntry,
    shutdown: Callable[[], Awaitable[None]],
) -> None:
    """Run shutdown when the entry unloads, its setup fails, or HA stops.

    Register it right after creating what it closes: Home Assistant runs the
    entry's unload callbacks when setup fails part way, so nothing created
    before the failure is left running. Entries are not unloaded when Home
    Assistant stops, so the stop event runs it too. Unloading waits for it.
    """

    async def run(_event: Event | None = None) -> None:
        try:
            await shutdown()
        except Exception:
            _LOGGER.exception("Shutting down %s failed", shutdown)

    entry.async_on_unload(run)
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, run))
