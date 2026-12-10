"""Recorder reads and interval reconstruction for performance evaluation."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import UTC, date, datetime, timedelta
from itertools import accumulate, pairwise
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from .performance import (
    ActualSlot,
    DayEvidence,
    Interval,
    day_bounds,
    finite,
    union_minutes,
    value_at,
)

ENERGY_ROLES = (
    "import",
    "export",
    "charge",
    "discharge",
    "solar",
    "load",
    "heater_energy",
)
NUMERIC_ROLES = {
    *ENERGY_ROLES,
    "phase_1",
    "phase_2",
    "phase_3",
    "soc",
    "battery_power",
    "heater_power",
    "charge_limit",
    "discharge_limit",
    "price",
}
ENERGY_FIELDS = {
    "import": "imported",
    "export": "exported",
    "charge": "charged",
    "discharge": "discharged",
    "solar": "solar",
    "load": "load",
    "heater_energy": "heater",
}


def load_recorder(
    hass: HomeAssistant, day: date, tz_name: str, entities: dict[str, str]
) -> dict:
    """Run only on the Recorder executor, never the event loop."""
    from homeassistant.components.recorder.history import get_significant_states
    from homeassistant.components.recorder.statistics import (
        get_metadata,
        statistics_during_period,
    )

    start, end = day_bounds(day, tz_name)
    begin = datetime.fromtimestamp(start, UTC) - timedelta(days=1)
    finish = datetime.fromtimestamp(end, UTC) + timedelta(minutes=5)
    ids = list(set(entities.values()))
    history = get_significant_states(
        hass,
        begin,
        finish,
        ids,
        include_start_time_state=True,
        significant_changes_only=False,
    )
    readings = {}
    for role, entity in entities.items():
        readings[role] = [
            {
                "time": state.last_updated.timestamp(),
                "state": state.state,
                "attributes": dict(state.attributes),
                "context": state.context.id,
                "parent": state.context.parent_id,
                "user": state.context.user_id,
            }
            for state in history.get(entity, [])
            if isinstance(state, State)
        ]
    statistic_ids = {
        entities[role] for role in (*ENERGY_ROLES, "phase_1", "phase_2", "phase_3")
    }
    metadata = get_metadata(hass, statistic_ids=statistic_ids)
    stats = {}
    for period in ("5minute", "hour"):
        stats[period] = statistics_during_period(
            hass,
            datetime.fromtimestamp(start, UTC) - timedelta(hours=1),
            datetime.fromtimestamp(end, UTC),
            statistic_ids,
            period,
            None,
            {"sum", "max"},
        )
    return {
        "readings": readings,
        "statistics": stats,
        "units": {
            entity: data[1].get("unit_of_measurement")
            for entity, data in metadata.items()
        },
    }


def stamp(value: Any) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    return float(value)


def unit_factor(unit: str | None, role: str) -> float | None:
    if role in ENERGY_ROLES:
        return {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0}.get(unit)
    if role in ("battery_power", "heater_power"):
        return {"W": 1.0, "kW": 1000.0}.get(unit)
    if role.startswith("phase_"):
        return 1.0 if unit == "A" else None
    if role == "soc":
        return 1.0 if unit == "%" else None
    return 1.0


def reconstruct_series(
    role: str, readings: list[dict], end: float, contexts: dict[str, str]
) -> tuple[Interval, ...]:
    result = []
    ordered = sorted(readings, key=lambda row: row["time"])
    for index, row in enumerate(ordered):
        finish = ordered[index + 1]["time"] if index + 1 < len(ordered) else end
        attributes = row.get("attributes", {})
        value: float | str | None = row["state"]
        if role in NUMERIC_ROLES:
            number = finite(value)
            factor = unit_factor(attributes.get("unit_of_measurement"), role)
            value = (
                number * factor if number is not None and factor is not None else None
            )
        elif value in ("unknown", "unavailable"):
            value = None
        cause = contexts.get(row.get("context", "")) or contexts.get(
            row.get("parent", "")
        )
        if row.get("user"):
            cause = "manual"
        attributes = {**attributes, "cause": cause or "unknown"}
        if finish > row["time"]:
            result.append(
                Interval(row["time"], finish, value, attributes, row.get("context"))
            )
    return tuple(result)


def interval_mean(
    series: tuple[Interval, ...], start: float, end: float, attribute: str | None = None
) -> tuple[float | None, float]:
    total = known = 0.0
    for row in series:
        seconds = max(0.0, min(end, row.end) - max(start, row.start))
        value = (
            finite(row.attributes.get(attribute)) if attribute else finite(row.value)
        )
        if seconds and value is not None:
            total += value * seconds
            known += seconds
    coverage = known / (end - start)
    return (total / known if coverage >= 0.9 else None), coverage


def split_power_energy(
    series: tuple[Interval, ...], start: float, end: float
) -> tuple[float | None, float | None]:
    """Return the kWh charged and discharged from signed power (W) in a span.

    Positive power charges and negative power discharges, so a charge and a
    discharge within the span are both counted. Like ``interval_mean`` it
    needs 90 % coverage, and scales the known part up to the whole span.
    """
    charged = discharged = known = 0.0
    for row in series:
        seconds = max(0.0, min(end, row.end) - max(start, row.start))
        value = finite(row.value)
        if seconds and value is not None:
            known += seconds
            if value > 0:
                charged += value * seconds
            else:
                discharged -= value * seconds
    if known < 0.9 * (end - start) or known <= 0:
        return None, None
    scale = (end - start) / known / 3_600_000
    return charged * scale, discharged * scale


def counter_intervals(
    readings: list[dict], role: str, flags: set[str]
) -> tuple[Interval, ...]:
    intervals = []
    ordered = sorted(readings, key=lambda row: row["time"])
    for previous, current in pairwise(ordered):
        left, right = finite(previous["state"]), finite(current["state"])
        factor = unit_factor(current["attributes"].get("unit_of_measurement"), role)
        if left is None or right is None or factor is None:
            continue
        if previous["attributes"].get("unit_of_measurement") != current[
            "attributes"
        ].get("unit_of_measurement"):
            flags.add(f"{role}_unit_changed")
            continue
        seconds = current["time"] - previous["time"]
        delta = (right - left) * factor
        if delta < 0:
            flags.add(f"{role}_counter_reset")
            # The reset interval has unknown consumption before the reset.
            continue
        if seconds <= 0 or (seconds > 2700 and delta > 0):
            continue
        intervals.append(Interval(previous["time"], current["time"], delta / seconds))
    return tuple(intervals)


def statistic_intervals(
    rows: list[dict], seconds: int, factor: float | None
) -> tuple[Interval, ...]:
    if factor is None:
        return ()
    result = []
    ordered = sorted(rows, key=lambda row: stamp(row["start"]))
    for previous, current in pairwise(ordered):
        before, after = finite(previous.get("sum")), finite(current.get("sum"))
        begin = stamp(current["start"])
        if (
            before is None
            or after is None
            or after < before
            or abs(begin - stamp(previous["start"]) - seconds) > 1
        ):
            continue
        result.append(
            Interval(begin, begin + seconds, (after - before) * factor / seconds)
        )
    return tuple(result)


def integrate_energy(
    series: tuple[Interval, ...], start: float, end: float
) -> tuple[float | None, float]:
    average, coverage = interval_mean(series, start, end)
    return (
        average * coverage * (end - start) if average is not None else None
    ), coverage


class _SpanIndex:
    """Find the rows of a series that can overlap a span, by bisection.

    Each slot of the day used to scan every reading of every series. Rows are
    kept in start order (a stable sort, so the series' own order is kept for
    equal starts), and a running maximum of the ends makes the lookup correct
    even when rows overlap.
    """

    def __init__(self) -> None:
        self._entries: dict[int, tuple] = {}

    def _entry(self, series: tuple[Interval, ...]) -> tuple:
        entry = self._entries.get(id(series))
        if entry is None or entry[0] is not series:
            ordered = sorted(series, key=lambda row: row.start)
            entry = (
                series,
                ordered,
                [row.start for row in ordered],
                list(accumulate((row.end for row in ordered), max)),
            )
            self._entries[id(series)] = entry
        return entry

    def span(
        self, series: tuple[Interval, ...], start: float, end: float
    ) -> tuple[Interval, ...]:
        _, ordered, starts, max_ends = self._entry(series)
        return tuple(ordered[bisect_right(max_ends, start) : bisect_left(starts, end)])

    def at(self, series: tuple[Interval, ...], stamp: float) -> Interval | None:
        _, ordered, starts, max_ends = self._entry(series)
        return value_at(
            tuple(ordered[bisect_right(max_ends, stamp) : bisect_right(starts, stamp)]),
            stamp,
        )


def build_evidence(
    day: date,
    tz_name: str,
    entities: dict[str, str],
    recorder: dict,
    journal: dict,
) -> DayEvidence:
    """Normalize Recorder observations without pretending hourly data is 15-min."""
    start, end = day_bounds(day, tz_name)
    flags: set[str] = set()
    contexts = journal.get("contexts", {})
    readings = recorder.get("readings", {})
    series = {
        role: reconstruct_series(role, rows, end + 300, contexts)
        for role, rows in readings.items()
    }
    rates = [
        Interval(row["start"], row["end"], row["cost"], {"credit": row["credit"]})
        for row in journal.get("prices", {}).values()
    ]
    # Prefer retained full-precision slots; scalar Recorder prices are also exact.
    retained_prices = tuple(sorted(rates, key=lambda row: row.start))
    plans = [
        Interval(
            row["start"], row["end"], row["mode"], {"target_soc": row["target_soc"]}
        )
        for row in journal.get("battery_plans", {}).values()
    ]
    retained_plans = tuple(sorted(plans, key=lambda row: row.start))
    energy_series = {}
    hourly_series = {}
    totals = {}
    coverage: dict[str, dict] = {}
    for role in ENERGY_ROLES:
        entity = entities[role]
        factor = unit_factor(recorder.get("units", {}).get(entity), role)
        raw = counter_intervals(readings.get(role, []), role, flags)
        short = statistic_intervals(
            recorder.get("statistics", {}).get("5minute", {}).get(entity, []),
            300,
            factor,
        )
        hourly = statistic_intervals(
            recorder.get("statistics", {}).get("hour", {}).get(entity, []), 3600, factor
        )
        energy_series[role] = (raw, short)
        hourly_series[role] = hourly
        raw_total, raw_coverage = integrate_energy(raw, start, end)
        short_total, short_coverage = integrate_energy(short, start, end)
        hour_total, hour_coverage = integrate_energy(hourly, start, end)
        total, source = (
            (short_total, "5minute_statistics")
            if short_coverage >= 0.9
            else (
                (raw_total, "history")
                if raw_coverage >= 0.9
                else (hour_total, "hourly_statistics")
            )
        )
        if total is not None:
            totals[role] = total
        coverage[role] = {
            "coverage": max(raw_coverage, short_coverage, hour_coverage),
            "resolution_ok": max(raw_coverage, short_coverage) >= 0.9,
            "source": source,
            "required": True,
            "unit": "kWh",
        }
    slots = []
    energy_known = {role: 0.0 for role in ENERGY_ROLES}
    price_known = credit_known = plan_known = 0.0
    index = _SpanIndex()
    for begin in range(int(start), int(end), 900):
        finish = min(begin + 900, end)

        values = {}
        for role in ENERGY_ROLES:
            raw, short = energy_series[role]
            value, covered = integrate_energy(
                index.span(short, begin, finish), begin, finish
            )
            if value is None:
                value, covered = integrate_energy(
                    index.span(raw, begin, finish), begin, finish
                )
            values[ENERGY_FIELDS[role]] = value
            energy_known[role] += covered * (finish - begin)
        prices = index.span(retained_prices, begin, finish)
        recorded_prices = index.span(series.get("price", ()), begin, finish)
        cost, cost_coverage = interval_mean(prices, begin, finish)
        credit, credit_coverage = interval_mean(prices, begin, finish, "credit")
        if cost is None:
            cost, cost_coverage = interval_mean(recorded_prices, begin, finish)
        if credit is None:
            credit, credit_coverage = interval_mean(
                recorded_prices, begin, finish, "credit"
            )
        price_known += cost_coverage * (finish - begin)
        credit_known += credit_coverage * (finish - begin)
        effective = index.at(retained_plans, begin) or index.at(
            series.get("battery_plan", ()), begin
        )
        mode = (
            str(effective.value) if effective and effective.value is not None else None
        )
        target = finite(effective.attributes.get("target_soc")) if effective else None
        if mode is not None and target is not None:
            plan_known += finish - begin
        soc_first = index.at(series.get("soc", ()), begin)
        soc_last = index.at(series.get("soc", ()), finish)
        battery_power = index.span(series.get("battery_power", ()), begin, finish)
        power, _ = interval_mean(battery_power, begin, finish)
        battery_in, battery_out = split_power_energy(battery_power, begin, finish)
        slots.append(
            ActualSlot(
                start=begin,
                end=finish,
                cost=cost,
                credit=credit,
                soc_start=finite(soc_first.value) if soc_first else None,
                soc_end=finite(soc_last.value) if soc_last else None,
                power_w=power,
                mode=mode,
                target_soc=target,
                battery_in_kwh=battery_in,
                battery_out_kwh=battery_out,
                **values,
            )
        )
    for role in ENERGY_ROLES:
        coverage[role]["slot_coverage"] = energy_known[role] / (end - start)
        coverage[role]["resolution_ok"] = coverage[role]["slot_coverage"] >= 0.9
    for role in (
        "phase_1",
        "phase_2",
        "phase_3",
        "soc",
        "battery_power",
        "heater_power",
        "heater_switch",
        "heater_auto",
        "charge_limit",
        "discharge_limit",
    ):
        rows = series.get(role, ())
        known = sum(
            max(0.0, min(end, r.end) - max(start, r.start))
            for r in rows
            if r.value is not None
        )
        coverage[role] = {
            "coverage": known / (end - start),
            "resolution_ok": True,
            "source": "history_state_intervals",
            "required": role not in ("charge_limit", "discharge_limit"),
            "assumption": "Recorded states persist until changed or unavailable",
        }
    for phase in ("phase_1", "phase_2", "phase_3"):
        entity = entities[phase]
        factor = unit_factor(recorder.get("units", {}).get(entity), phase)
        extrema = [
            float(row["max"]) * factor
            for row in recorder.get("statistics", {}).get("hour", {}).get(entity, [])
            if start <= stamp(row["start"]) < end
            and finite(row.get("max")) is not None
            and factor is not None
        ]
        if extrema:
            totals[phase + "_max_a"] = max(extrema)
    for role, known in (
        ("price", price_known),
        ("credit", credit_known),
        ("battery_plan", plan_known),
    ):
        coverage[role] = {
            "coverage": known / (end - start),
            "source": "retained_plan_or_history",
            "required": True,
        }
    guard = series.get("phase_guard", ())
    if guard:
        series["heater_switch"] = tuple(
            Interval(
                row.start,
                row.end,
                row.value,
                (
                    {**row.attributes, "cause": "phase_guard"}
                    if row.value == "off"
                    and row.attributes.get("cause", "unknown") == "unknown"
                    and (active := value_at(guard, row.start))
                    and active.value == "on"
                    else row.attributes
                ),
                row.context,
            )
            for row in series.get("heater_switch", ())
        )
    first_seen = journal.get("observer_first_seen")
    capture_start = max(start, first_seen) if first_seen is not None else start
    capture = [
        (max(capture_start, row[0]), min(end, row[1]))
        for row in journal.get("capture_segments", [])
        if row[1] > capture_start and row[0] < end
    ]
    coverage["write_capture"] = {
        "coverage": (
            union_minutes(capture) * 60 / (end - capture_start)
            if capture_start < end
            else 0
        ),
        "required": first_seen is None or end > first_seen,
        "source": "observer_uptime",
    }
    heater_plans = dict(journal.get("heater_plans", {}))
    for row in series.get("heater_diagnostics", ()):
        attrs = row.attributes
        begin = dt_util.parse_datetime(str(attrs.get("window_start", "")))
        finish = dt_util.parse_datetime(str(attrs.get("window_end", "")))
        if begin is None or finish is None:
            continue
        key = str(begin.timestamp())
        if key in heater_plans:
            continue
        selected = [
            {
                "start": max(r.start, begin.timestamp()),
                "end": min(r.end, finish.timestamp()),
            }
            for r in series.get("heater_plan", ())
            if r.value == "on"
            and r.start < finish.timestamp()
            and r.end > begin.timestamp()
        ]
        heater_plans[key] = {
            "id": key,
            "start": begin.timestamp(),
            "end": finish.timestamp(),
            "required_hours": attrs.get("required_runtime_hours"),
            "runtime_capped": attrs.get("runtime_capped"),
            "slots": selected,
        }
    relevant_plans = tuple(
        p
        for p in heater_plans.values()
        if p["start"] < end and p["end"] > start and p.get("required_hours") is not None
    )
    return DayEvidence(
        day=day.isoformat(),
        timezone=tz_name,
        slots=tuple(slots),
        coverage=coverage,
        series=series,
        heater_plans=relevant_plans,
        writes=tuple(journal.get("writes", [])),
        flags=tuple(sorted(flags)),
        totals=totals,
        hourly_import=tuple(
            {"start": r.start, "energy": float(r.value) * 3600}
            for r in hourly_series.get("import", ())
            if start <= r.start < end
        ),
        observer_first_seen=first_seen,
    )
