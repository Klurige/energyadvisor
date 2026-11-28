"""Deterministic performance accounting and a physical hindsight benchmark.

All functions here operate on snapshots, without Home Assistant state access.
Energy is AC-side kWh; SoC is stored energy, with symmetric conversion losses.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
import math
from statistics import mean
from zoneinfo import ZoneInfo

from .performance_config import EvaluationSettings

EPSILON = 1e-8
FORMULA_VERSION = 1


@dataclass(frozen=True)
class Interval:
    start: float
    end: float
    value: float | str | None
    attributes: dict = field(default_factory=dict)
    context: str | None = None


@dataclass(frozen=True)
class ActualSlot:
    start: float
    end: float
    cost: float | None = None
    credit: float | None = None
    imported: float | None = None
    exported: float | None = None
    charged: float | None = None
    discharged: float | None = None
    solar: float | None = None
    load: float | None = None
    heater: float | None = None
    soc_start: float | None = None
    soc_end: float | None = None
    power_w: float | None = None
    mode: str | None = None
    target_soc: float | None = None

    @property
    def hours(self) -> float:
        return (self.end - self.start) / 3600


@dataclass(frozen=True)
class DayEvidence:
    day: str
    timezone: str
    slots: tuple[ActualSlot, ...]
    coverage: dict[str, dict]
    series: dict[str, tuple[Interval, ...]] = field(default_factory=dict)
    heater_plans: tuple[dict, ...] = ()
    writes: tuple[dict, ...] = ()
    flags: tuple[str, ...] = ()
    totals: dict[str, float] = field(default_factory=dict)
    hourly_import: tuple[dict, ...] = ()


def day_bounds(day: date, tz_name: str) -> tuple[float, float]:
    tz = ZoneInfo(tz_name)
    start = datetime.combine(day, datetime.min.time(), tz)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tz)
    return start.timestamp(), end.timestamp()


def finite(value: object) -> float | None:
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) else None


def clipped(value: float) -> float:
    return min(100.0, max(0.0, value))


def net_cost(net_kwh: float, cost: float, credit: float) -> float:
    return max(net_kwh, 0) * cost - max(-net_kwh, 0) * credit


def hindsight_benchmark(
    slots: tuple[ActualSlot, ...],
    settings: EvaluationSettings,
    start_soc: float,
    end_soc: float,
) -> dict:
    """Minimize grid cost with fixed endpoint inventory and strict AC limits.

    The grid includes both observed endpoints; no action is rounded up through
    a power/SoC bound. This is optimal on that grid, not a continuous optimum.
    """
    low = settings.capacity_kwh * settings.min_soc / 100
    high = settings.capacity_kwh * settings.max_soc / 100
    first = settings.capacity_kwh * start_soc / 100
    last = settings.capacity_kwh * end_soc / 100
    if not (
        low - EPSILON <= first <= high + EPSILON
        and low - EPSILON <= last <= high + EPSILON
    ):
        return {"status": "endpoint_outside_limits", "value": None}
    count = math.ceil((high - low) / settings.step_kwh)
    if count > 1000:
        raise ValueError("Benchmark SoC grid exceeds 1000 steps; increase step_kwh")
    states = sorted(
        {
            low,
            high,
            first,
            last,
            *(min(high, low + i * settings.step_kwh) for i in range(count + 1)),
        }
    )
    eta = math.sqrt(settings.efficiency)
    values = [math.inf] * len(states)
    values[states.index(first)] = 0.0
    traces: list[list[int]] = []
    reference = 0.0
    for slot in slots:
        if None in (slot.cost, slot.credit, slot.load, slot.solar):
            return {"status": "missing_slot_data", "value": None}
        cost, credit = float(slot.cost), float(slot.credit)
        net = float(slot.load) - float(slot.solar)
        reference += net_cost(net, cost, credit)
        following = [math.inf] * len(states)
        previous = [-1] * len(states)
        for source, stored in enumerate(states):
            if not math.isfinite(values[source]):
                continue
            for target, new_stored in enumerate(states):
                delta = new_stored - stored
                ac = delta / eta if delta >= 0 else delta * eta
                if ac > settings.charge_kw * slot.hours + EPSILON:
                    break
                if -ac > settings.discharge_kw * slot.hours + EPSILON:
                    continue
                candidate = values[source] + net_cost(net + ac, cost, credit)
                if candidate < following[target] - EPSILON:
                    following[target], previous[target] = candidate, source
        values = following
        traces.append(previous)
    index = states.index(last)
    optimal_cost = values[index]
    if not math.isfinite(optimal_cost):
        return {"status": "endpoint_unreachable", "value": None}
    trajectory = []
    for previous in reversed(traces):
        trajectory.append(100 * states[index] / settings.capacity_kwh)
        index = previous[index]
    return {
        "status": "ok",
        "value": reference - optimal_cost,
        "net_cost": optimal_cost,
        "no_battery_cost": reference,
        "end_soc_pct": list(reversed(trajectory)),
        "step_kwh": settings.step_kwh,
        "endpoint_tolerance_kwh": EPSILON,
    }


def price_capture(slots: tuple[ActualSlot, ...]) -> dict:
    usable = [s for s in slots if s.cost is not None and s.imported is not None]
    if not usable:
        return {"status": "missing_data"}
    energy = sum(float(s.imported) for s in usable)
    priced = [s for s in slots if s.cost is not None]
    average = sum(float(s.cost) * s.hours for s in priced) / sum(
        s.hours for s in priced
    )
    actual = sum(float(s.cost) * float(s.imported) for s in usable)
    reference = energy * average
    savings = reference - actual
    cheap = energy * min(float(s.cost) for s in priced)
    dear = energy * max(float(s.cost) for s in priced)
    denominator = reference - cheap if savings >= 0 else dear - reference
    score = 50 + 50 * savings / denominator if denominator > EPSILON else 50.0
    return {
        "status": "ok",
        "import_kwh": energy,
        "time_weighted_cost": average,
        "import_weighted_cost": actual / energy if energy > EPSILON else None,
        "import_cost": actual,
        "savings": savings,
        "savings_pct": 100 * savings / reference if reference > EPSILON else None,
        "score": clipped(score) if energy > EPSILON else None,
    }


def battery_value(slots: tuple[ActualSlot, ...], settings: EvaluationSettings) -> dict:
    usable = [
        s
        for s in slots
        if None not in (s.charged, s.discharged, s.cost, s.credit, s.load, s.solar)
    ]
    if not usable:
        return {"status": "missing_data", "value": None}
    charged = discharged = charge_cost = gross = exported = grid_charge = 0.0
    for slot in usable:
        charge, discharge = float(slot.charged), float(slot.discharged)
        net = float(slot.load) - float(slot.solar)
        solar_charge = min(charge, max(-net, 0))
        grid = charge - solar_charge
        to_load = min(discharge, max(net, 0))
        to_grid = discharge - to_load
        charge_cost += grid * float(slot.cost) + solar_charge * float(slot.credit)
        gross += to_load * float(slot.cost) + to_grid * float(slot.credit)
        charged += charge
        discharged += discharge
        grid_charge += grid
        exported += to_grid
    delta = None
    if slots and slots[0].soc_start is not None and slots[-1].soc_end is not None:
        delta = (
            settings.capacity_kwh
            * (float(slots[-1].soc_end) - float(slots[0].soc_start))
            / 100
        )
    eta = math.sqrt(settings.efficiency)
    efficiency = (
        (discharged + delta * eta) / charged
        if charged > EPSILON and delta is not None
        else None
    )
    usable_capacity = (
        settings.capacity_kwh * (settings.max_soc - settings.min_soc) / 100
    )
    return {
        "status": "ok",
        "value": gross - charge_cost,
        "gross_discharge_value": gross,
        "charge_cost": charge_cost,
        "charged_kwh": charged,
        "discharged_kwh": discharged,
        "grid_charge_kwh": grid_charge,
        "exported_kwh": exported,
        "spread_per_kwh": (
            (gross - charge_cost) / discharged if discharged > EPSILON else None
        ),
        "equivalent_full_cycles": (charged * eta + discharged / eta)
        / (2 * usable_capacity),
        "round_trip_efficiency_pct": (
            100 * efficiency if efficiency is not None else None
        ),
        "efficiency_reliable": efficiency is not None and 0 <= efficiency <= 1.05,
        "inventory_change_kwh": delta,
    }


def adherence(slots: tuple[ActualSlot, ...], settings: EvaluationSettings) -> dict:
    matches = tested = 0
    errors = []
    for slot in slots:
        if slot.target_soc is not None and slot.soc_end is not None:
            errors.append(abs(slot.target_soc - slot.soc_end))
        if slot.power_w is None or slot.mode is None:
            continue
        power, tolerance = slot.power_w, settings.power_tolerance_w
        mode = slot.mode
        end_soc = slot.soc_end
        target_soc = slot.target_soc
        tested += 1
        matched = False
        if mode in ("charge", "pvcharge"):
            matched = power >= -tolerance and (
                power > tolerance
                or (
                    end_soc is not None
                    and target_soc is not None
                    and end_soc >= target_soc - 1
                )
            )
        elif mode in ("discharge", "maxuse", "sell"):
            matched = power <= tolerance and (
                power < -tolerance
                or (end_soc is not None and end_soc <= settings.min_soc + 1)
                or (mode != "sell" and (slot.load or 0) <= (slot.solar or 0))
            )
        elif mode == "standby":
            matched = abs(power) <= tolerance
        else:
            tested -= 1
            continue
        matches += (
            matched
            and power <= settings.charge_kw * 1000 + tolerance
            and -power <= settings.discharge_kw * 1000 + tolerance
        )
    direction = 100 * matches / tested if tested else None
    mae = mean(errors) if errors else None
    soc_score = (
        clipped(100 * (1 - mae / settings.soc_tolerance_pct))
        if mae is not None
        else None
    )
    return {
        "direction_match_pct": direction,
        "soc_mae_pct": mae,
        "tested_slots": tested,
        "power_tolerance_w": settings.power_tolerance_w,
        "power_assessment": "direction_and_hardware_limits; modes have no watt setpoint",
        "score": (
            (direction + soc_score) / 2
            if direction is not None and soc_score is not None
            else None
        ),
    }


def duration_above(
    series: tuple[Interval, ...], threshold: float, start: float, end: float
) -> list[tuple[float, float]]:
    return [
        (max(row.start, start), min(row.end, end))
        for row in series
        if isinstance(row.value, (int, float))
        and row.value > threshold
        and min(row.end, end) > max(row.start, start)
    ]


def union_minutes(intervals: list[tuple[float, float]]) -> float:
    total = 0.0
    stop = -math.inf
    for start, end in sorted(intervals):
        total += max(0.0, end - max(start, stop))
        stop = max(stop, end)
    return total / 60


def safety_metrics(evidence: DayEvidence, settings: EvaluationSettings) -> dict:
    start, end = day_bounds(date.fromisoformat(evidence.day), evidence.timezone)
    phases = {}
    overloads = []
    for phase in ("phase_1", "phase_2", "phase_3"):
        series = evidence.series.get(phase, ())
        values = [
            float(r.value)
            for r in series
            if r.value is not None
            and isinstance(r.value, (int, float))
            and r.end > start
            and r.start < end
        ]
        if evidence.totals.get(phase + "_max_a") is not None:
            values.append(evidence.totals[phase + "_max_a"])
        above = duration_above(series, settings.main_fuse_a, start, end)
        overloads.extend(above)
        phases[phase] = {
            "max_a": max(values) if values else None,
            "minutes_above_margin": union_minutes(
                duration_above(
                    series, settings.main_fuse_a - settings.phase_margin_a, start, end
                )
            ),
            "minutes_above_fuse": union_minutes(above),
        }
    maxima = [p["max_a"] for p in phases.values() if p["max_a"] is not None]
    return {
        "phases": phases,
        "max_phase_current_a": max(maxima) if maxima else None,
        "overload_minutes": union_minutes(overloads),
    }


def value_at(series: tuple[Interval, ...], stamp: float) -> Interval | None:
    return next((row for row in series if row.start <= stamp < row.end), None)


def heater_runs(evidence: DayEvidence, settings: EvaluationSettings) -> dict:
    """Join heating across external pauses while keeping the parent plan/run."""
    series = evidence.series
    switch = series.get("heater_switch", ())
    power = series.get("heater_power", ())
    auto = series.get("heater_auto", ())
    runs = []
    pauses = overrides = confirmed_guard = 0
    day_start, day_end = day_bounds(date.fromisoformat(evidence.day), evidence.timezone)
    for index, row in enumerate(switch):
        if row.value not in ("on", "off"):
            continue
        if (
            index
            and switch[index - 1].value in ("on", "off")
            and switch[index - 1].value != row.value
            and day_start <= row.start < day_end
        ):
            automatic = value_at(auto, row.start)
            cause = row.attributes.get("cause", "unknown")
            if (automatic and automatic.value == "off") or cause == "manual":
                overrides += 1
    for plan in evidence.heater_plans:
        selected = sorted(plan.get("slots", []), key=lambda r: r["start"])
        windows: list[list[float]] = []
        for slot in selected:
            if windows and slot["start"] <= windows[-1][1] + EPSILON:
                windows[-1][1] = max(windows[-1][1], slot["end"])
            else:
                windows.append([slot["start"], slot["end"]])
        for start, end in windows:
            active_minutes = enabled_minutes = known_minutes = 0.0
            cutoff = False
            run_pauses = 0
            boundaries = sorted(
                {
                    start,
                    end,
                    *(
                        max(start, r.start)
                        for r in switch + power
                        if r.start < end and r.end > start
                    ),
                    *(
                        min(end, r.end)
                        for r in switch + power
                        if r.start < end and r.end > start
                    ),
                }
            )
            previous_switch = None
            was_heating = False
            for left, right in zip(boundaries, boundaries[1:]):
                sw, watts = value_at(switch, left), value_at(power, left)
                if (
                    sw is None
                    or sw.value not in ("on", "off")
                    or watts is None
                    or not isinstance(watts.value, (int, float))
                ):
                    previous_switch = None
                    was_heating = False
                    continue
                enabled = sw.value == "on"
                heating = enabled and watts.value > settings.heating_threshold_w
                minutes = (right - left) / 60
                known_minutes += minutes
                enabled_minutes += minutes if enabled else 0
                active_minutes += minutes if heating else 0
                if enabled and was_heating and not heating:
                    cutoff = True
                if (
                    previous_switch == "on"
                    and not enabled
                    and day_start <= left < day_end
                ):
                    run_pauses += 1
                    if sw.attributes.get("cause") == "phase_guard":
                        confirmed_guard += 1
                previous_switch = sw.value
                was_heating = heating
            pauses += run_pauses
            runs.append(
                {
                    "plan_id": plan.get("id"),
                    "start": start,
                    "end": end,
                    "heating_minutes": active_minutes,
                    "enabled_minutes": enabled_minutes,
                    "known_minutes": known_minutes,
                    "pauses": run_pauses,
                    "probable_thermostat_cutout": True if cutoff else None,
                }
            )
    completed = [p for p in evidence.heater_plans if day_start < p["end"] <= day_end]
    required = sum(p.get("required_hours", 0) for p in completed)
    completed_ids = {p.get("id") for p in completed}
    delivered = (
        sum(r["heating_minutes"] for r in runs if r["plan_id"] in completed_ids) / 60
    )
    satisfied = any(
        r["probable_thermostat_cutout"] for r in runs if r["plan_id"] in completed_ids
    )
    scheduled_hours = sum(
        (slot["end"] - slot["start"]) / 3600
        for plan in completed
        for slot in plan.get("slots", [])
    )
    known_hours = sum(
        run["known_minutes"] / 60 for run in runs if run["plan_id"] in completed_ids
    )
    return {
        "runs": runs,
        "required_runtime_hours": required if completed else None,
        "delivered_runtime_hours": delivered if completed else None,
        "runtime_fulfilment": (
            1.0
            if satisfied or (completed and required <= EPSILON)
            else min(1.0, delivered / required) if required > EPSILON else None
        ),
        "scheduled_runtime_hours": (scheduled_hours if completed else None),
        "runtime_window_coverage": (
            known_hours / scheduled_hours
            if scheduled_hours > EPSILON
            else 1.0 if completed else None
        ),
        "runtime_capped": (
            any(p.get("runtime_capped", False) for p in completed)
            if completed
            else None
        ),
        "external_pauses": pauses,
        "phase_guard_pauses": confirmed_guard,
        "manual_overrides": overrides,
        "unattributed_switch_changes": sum(
            1
            for i, r in enumerate(switch)
            if i
            and switch[i - 1].value != r.value
            and r.attributes.get("cause", "unknown") == "unknown"
            and day_start <= r.start < day_end
        ),
    }


def heater_cost(slots: tuple[ActualSlot, ...], settings: EvaluationSettings) -> dict:
    usable = [s for s in slots if s.heater is not None and s.cost is not None]
    energy = sum(float(s.heater) for s in usable)
    actual = sum(float(s.heater) * float(s.cost) for s in usable)
    if not usable:
        return {"status": "missing_data", "score": None}
    average = sum(float(s.cost) * s.hours for s in usable) / sum(
        s.hours for s in usable
    )

    def allocate(reverse: bool) -> tuple[float, float]:
        remaining, result = energy, 0.0
        for slot in sorted(usable, key=lambda s: float(s.cost), reverse=reverse):
            supplied = min(remaining, settings.heater_kw * slot.hours)
            result += supplied * float(slot.cost)
            remaining -= supplied
        return result, remaining

    best, missing = allocate(False)
    worst, _ = allocate(True)
    return {
        "status": "energy_exceeds_rated_capacity" if missing > EPSILON else "ok",
        "energy_kwh": energy,
        "cost": actual,
        "cost_per_kwh": actual / energy if energy > EPSILON else None,
        "day_average_cost": average,
        "savings_vs_day_average": energy * average - actual,
        "cost_vs_day_average_pct": (
            100 * actual / (energy * average) if energy * average > EPSILON else None
        ),
        "optimal_cost": best if missing <= EPSILON else None,
        "optimal_cost_per_kwh": (
            best / energy if energy > EPSILON and missing <= EPSILON else None
        ),
        "excess_cost": actual - best if missing <= EPSILON else None,
        "score": (
            clipped(100 * (worst - actual) / (worst - best))
            if worst - best > EPSILON and missing <= EPSILON
            else 100.0 if energy > EPSILON and missing <= EPSILON else None
        ),
    }


def baseline_cost(
    slots: tuple[ActualSlot, ...], settings: EvaluationSettings, tz_name: str
) -> dict:
    if not slots or any(
        None in (s.load, s.solar, s.heater, s.imported, s.exported, s.cost, s.credit)
        for s in slots
    ):
        return {"status": "missing_data", "savings": None}
    energy = sum(float(s.heater) for s in slots)
    remaining = energy
    baseline = actual = 0.0
    for slot in slots:
        hour = datetime.fromtimestamp(slot.start, ZoneInfo(tz_name)).hour
        allowed = (
            settings.baseline_start <= hour < settings.baseline_end
            if settings.baseline_start < settings.baseline_end
            else hour >= settings.baseline_start or hour < settings.baseline_end
        )
        heater = min(remaining, settings.heater_kw * slot.hours) if allowed else 0.0
        remaining -= heater
        net = float(slot.load) - float(slot.heater) + heater - float(slot.solar)
        baseline += net_cost(net, float(slot.cost), float(slot.credit))
        actual += float(slot.imported) * float(slot.cost) - float(
            slot.exported
        ) * float(slot.credit)
    return {
        "status": "ok" if remaining <= EPSILON else "heater_energy_does_not_fit",
        "net_cost": baseline if remaining <= EPSILON else None,
        "actual_net_cost": actual,
        "savings": baseline - actual if remaining <= EPSILON else None,
        "unplaced_heater_kwh": remaining,
    }


def peak_metrics(evidence: DayEvidence, settings: EvaluationSettings) -> dict:
    tz = ZoneInfo(evidence.timezone)
    hours: dict[float, dict] = {}
    for slot in evidence.slots:
        local = datetime.fromtimestamp(slot.start, tz)
        if (
            local.weekday() not in settings.tariff_weekdays
            or not settings.tariff_start <= local.hour < settings.tariff_end
        ):
            continue
        stamp = slot.start - local.minute * 60 - local.second
        record = hours.setdefault(
            stamp,
            {"import": 0.0, "grid_charge": 0.0, "seconds": 0.0, "charge_known": True},
        )
        if slot.imported is not None:
            record["import"] += slot.imported
            record["seconds"] += slot.end - slot.start
        if None in (slot.charged, slot.load, slot.solar):
            record["charge_known"] = False
        else:
            record["grid_charge"] += max(
                0.0,
                float(slot.charged) - max(0.0, float(slot.solar) - float(slot.load)),
            )
    for row in evidence.hourly_import:
        local = datetime.fromtimestamp(row["start"], tz)
        if (
            local.weekday() in settings.tariff_weekdays
            and settings.tariff_start <= local.hour < settings.tariff_end
        ):
            record = hours.get(row["start"])
            if record is None or record["seconds"] < 3600 - EPSILON:
                hours[row["start"]] = {
                    "import": row["energy"],
                    "grid_charge": 0.0,
                    "seconds": 3600,
                    "charge_known": False,
                }
    valid = [
        (stamp, row) for stamp, row in hours.items() if row["seconds"] >= 3600 - EPSILON
    ]
    if not valid:
        return {
            "peak_kw": None,
            "without_battery_charging_kw": None,
            "hour_start": None,
        }
    stamp, peak = max(valid, key=lambda item: item[1]["import"])
    return {
        "peak_kw": peak["import"],
        "without_battery_charging_kw": (
            max(0.0, peak["import"] - peak["grid_charge"])
            if peak["charge_known"]
            else None
        ),
        "hour_start": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
    }


def export_loss(slots: tuple[ActualSlot, ...], settings: EvaluationSettings) -> dict:
    supplies = []
    demands = []
    for slot in slots:
        if None in (
            slot.discharged,
            slot.exported,
            slot.load,
            slot.solar,
            slot.credit,
            slot.cost,
            slot.imported,
            slot.soc_end,
        ):
            continue
        exported = min(
            float(slot.exported),
            max(
                0.0,
                float(slot.discharged) - max(0.0, float(slot.load) - float(slot.solar)),
            ),
        )
        if exported > EPSILON:
            supplies.append([slot.start, float(slot.credit), exported])
        if float(slot.soc_end) <= settings.min_soc + 1:
            demands.append(
                [
                    slot.start,
                    float(slot.cost),
                    min(
                        float(slot.imported),
                        max(
                            0.0,
                            settings.discharge_kw * slot.hours - float(slot.discharged),
                        ),
                    ),
                ]
            )
    loss = matched = 0.0
    retained = {slot.start: 0.0 for slot in slots}
    for stamp, cost, demand in sorted(demands, key=lambda r: r[1], reverse=True):
        for source in sorted(supplies, key=lambda r: r[1]):
            if source[0] >= stamp or source[1] >= cost or source[2] <= EPSILON:
                continue
            # Retained energy must fit throughout the intervening SoC trace.
            between = [s for s in slots if source[0] <= s.start < stamp]
            headroom = min(
                (
                    settings.capacity_kwh
                    * (settings.max_soc - float(s.soc_end))
                    / 100
                    * math.sqrt(settings.efficiency)
                    - retained[s.start]
                    for s in between
                    if s.soc_end is not None
                ),
                default=0.0,
            )
            quantity = min(source[2], demand, max(0.0, headroom))
            loss += quantity * (cost - source[1])
            matched += quantity
            source[2] -= quantity
            demand -= quantity
            for slot in between:
                retained[slot.start] += quantity
    return {
        "loss": loss,
        "avoidable_export_kwh": matched,
        "method": "capacity_constrained_later_floor_imports",
    }


def churn_metrics(writes: tuple[dict, ...], start: float, end: float) -> dict:
    requests = [
        r for r in writes if r["kind"] == "request" and start <= r["time"] < end
    ]
    changes = [r for r in writes if r["kind"] == "change"]
    reverted = 0
    for row in requests:
        old = row.get("old")
        if old is None or old == row.get("value"):
            continue
        if any(
            other["entity"] == row["entity"]
            and 0 < other["time"] - row["time"] <= 900
            and other.get("value") == old
            for other in writes
            if other["kind"] == "request"
        ):
            reverted += 1
    return {
        "writes": len(requests),
        "observed_limit_changes": sum(start <= r["time"] < end for r in changes),
        "reverted_within_15_minutes": reverted,
        "repeated_requests": sum(r.get("old") == r.get("value") for r in requests),
        "score": 100 * (1 - reverted / len(requests)) if requests else 100.0,
    }


def evaluate_day(evidence: DayEvidence, settings: EvaluationSettings) -> dict:
    start, end = day_bounds(date.fromisoformat(evidence.day), evidence.timezone)
    slots = evidence.slots
    price = price_capture(slots)
    battery = battery_value(slots, settings)
    plan = adherence(slots, settings)
    heater = heater_cost(slots, settings)
    heater.update(heater_runs(evidence, settings))
    safety = safety_metrics(evidence, settings)
    churn = churn_metrics(evidence.writes, start, end)
    baseline = baseline_cost(slots, settings, evidence.timezone)
    exports = export_loss(slots, settings)
    benchmark = {"status": "missing_data", "value": None}
    complete_battery = slots and all(
        None not in (s.load, s.solar, s.cost, s.credit, s.charged, s.discharged)
        for s in slots
    )
    if (
        complete_battery
        and slots[0].soc_start is not None
        and slots[-1].soc_end is not None
    ):
        benchmark = hindsight_benchmark(
            slots, settings, slots[0].soc_start, slots[-1].soc_end
        )
    optimum = benchmark.get("value")
    capture = (
        100 * battery["value"] / optimum
        if optimum is not None
        and optimum > EPSILON
        and battery.get("value") is not None
        else None
    )
    battery["capture_ratio_pct"] = capture
    flags = list(evidence.flags)
    if capture is not None and capture > 101:
        flags.append("battery_value_above_discrete_benchmark")
    if (
        battery.get("round_trip_efficiency_pct") is not None
        and not battery["efficiency_reliable"]
    ):
        flags.append("battery_energy_balance_inconsistent")
    if any((s.charged or 0) > EPSILON and (s.discharged or 0) > EPSILON for s in slots):
        flags.append("intra_slot_battery_reversals_flow_allocation_estimated")
    inadequate = [
        role
        for role, quality in evidence.coverage.items()
        if quality.get("required", True)
        and (quality.get("coverage", 0) < 0.9 or not quality.get("resolution_ok", True))
    ]
    if not evidence.coverage:
        inadequate.append("coverage")
    control = None
    if plan["score"] is not None and battery.get("gross_discharge_value") is not None:
        export_score = clipped(
            100
            * (
                1
                - exports["loss"] / max(abs(battery["gross_discharge_value"]), EPSILON)
            )
        )
        control = 0.5 * plan["score"] + 0.25 * churn["score"] + 0.25 * export_score
    heater_score = heater.get("score")
    if heater_score is None and (heater.get("required_runtime_hours") or 0) > EPSILON:
        heater_score = 100.0
    if heater_score is not None and heater["runtime_fulfilment"] is not None:
        heater_score *= heater["runtime_fulfilment"]
    components = {
        "price": price.get("score"),
        "battery": (
            clipped(capture)
            if capture is not None
            else (
                0.0
                if optimum is not None
                and optimum <= EPSILON
                and (battery.get("value") or 0) < -EPSILON
                else None
            )
        ),
        "heater": heater_score,
        "control": control,
    }
    if settings.battery_weight and not complete_battery:
        inadequate.append("battery_slot_accounting")
    if settings.battery_weight and benchmark["status"] != "ok":
        inadequate.append("battery_benchmark_" + benchmark["status"])
    if settings.control_weight and control is None:
        inadequate.append("control_evidence")
    if (
        settings.heater_weight
        and heater.get("energy_kwh", 0) > EPSILON
        and heater["runtime_fulfilment"] is None
    ):
        inadequate.append("heater_plan_window")
    if settings.heater_weight and heater.get("status") != "ok":
        inadequate.append("heater_" + heater.get("status", "missing_data"))
    if (
        settings.heater_weight
        and heater.get("runtime_window_coverage") is not None
        and heater["runtime_window_coverage"] < 0.9
    ):
        inadequate.append("heater_runtime_window_coverage")
    weighted = [
        (score, getattr(settings, key + "_weight"))
        for key, score in components.items()
        if score is not None and getattr(settings, key + "_weight") > 0
    ]
    score = (
        sum(value * weight for value, weight in weighted)
        / sum(weight for _, weight in weighted)
        if weighted and not inadequate
        else None
    )
    if score is not None and safety["overload_minutes"] >= 1 - EPSILON:
        score = min(50.0, score)
    losses = []
    if safety["overload_minutes"] > 0:
        losses.append(
            (
                math.inf,
                f"Main fuse exceeded for {safety['overload_minutes']:.1f} min; maximum {safety['max_phase_current_a']:.1f} A",
            )
        )
    for amount, text in (
        (
            max(0.0, (optimum or 0) - (battery.get("value") or 0)),
            "Battery hindsight gap",
        ),
        (max(0.0, heater.get("excess_cost") or 0), "Water-heater scheduling"),
        (exports["loss"], "Premature battery export"),
        (max(0.0, -(price.get("savings") or 0)), "Import timing above daily average"),
    ):
        if amount > 0.01:
            losses.append((amount, f"{text}: {amount:.2f}"))
    if heater["runtime_capped"]:
        losses.append((math.inf, "Water-heater required runtime was capped"))
    return {
        "date": evidence.day,
        "status": "insufficient_data" if inadequate else "ok",
        "score": round(score, 2) if score is not None else None,
        "formula_version": FORMULA_VERSION,
        "duration_hours": (end - start) / 3600,
        "assumptions": asdict(settings),
        "data_quality": dict(evidence.coverage),
        "missing_required": sorted(set(inadequate)),
        "flags": flags,
        "recorder_totals": evidence.totals,
        "price_capture": price,
        "battery": battery,
        "benchmark": {k: v for k, v in benchmark.items() if k != "end_soc_pct"},
        "baseline": baseline,
        "adherence": plan,
        "water_heater": heater,
        "safety": safety,
        "power_peak": peak_metrics(evidence, settings),
        "export_loss": exports,
        "control_churn": churn,
        "component_scores": components,
        "scored_components": [
            key
            for key, value in components.items()
            if value is not None and getattr(settings, key + "_weight") > 0
        ],
        "top_losses": [
            text for _, text in sorted(losses, key=lambda row: row[0], reverse=True)[:3]
        ],
    }


def aggregate_days(results: dict[str, dict], anchor: date, days: int) -> dict:
    window = [
        results[(anchor - timedelta(days=i)).isoformat()]
        for i in range(days)
        if (anchor - timedelta(days=i)).isoformat() in results
    ]
    scored = [row for row in window if row["score"] is not None]

    def total(group: str, key: str) -> float:
        return sum(row.get(group, {}).get(key) or 0 for row in scored)

    optimal = total("benchmark", "value")
    imported = total("price_capture", "import_kwh")
    charged = total("battery", "charged_kwh")
    discharged = total("battery", "discharged_kwh")
    samples = sum(row["adherence"]["tested_slots"] for row in scored)
    maxima = [
        row["safety"]["max_phase_current_a"]
        for row in scored
        if row["safety"]["max_phase_current_a"] is not None
    ]
    peaks = [
        row["power_peak"]["peak_kw"]
        for row in scored
        if row["power_peak"]["peak_kw"] is not None
    ]
    result = {
        "calendar_days": days,
        "included_days": len(scored),
        "excluded_days": days - len(scored),
        "evaluated_days": len(window),
        "score": mean(row["score"] for row in scored) if scored else None,
        "daily_savings": total("baseline", "savings"),
        "price_capture_savings": total("price_capture", "savings"),
        "import_weighted_cost": (
            total("price_capture", "import_cost") / imported if imported else None
        ),
        "battery_value": total("battery", "value"),
        "optimal_battery_value": optimal,
        "battery_capture_ratio_pct": (
            100 * total("battery", "value") / optimal if optimal > EPSILON else None
        ),
        "charged_kwh": charged,
        "discharged_kwh": discharged,
        "battery_spread_per_kwh": (
            total("battery", "value") / discharged if discharged else None
        ),
        "equivalent_full_cycles": total("battery", "equivalent_full_cycles"),
        "direction_match_pct": (
            sum(
                (r["adherence"]["direction_match_pct"] or 0)
                * r["adherence"]["tested_slots"]
                for r in scored
            )
            / samples
            if samples
            else None
        ),
        "max_phase_current_a": max(maxima) if maxima else None,
        "peak_kw": max(peaks) if peaks else None,
        "overload_minutes": total("safety", "overload_minutes"),
        "export_loss": total("export_loss", "loss"),
        "inverter_writes": total("control_churn", "writes"),
        "reverted_writes": total("control_churn", "reverted_within_15_minutes"),
        "heater_energy_kwh": total("water_heater", "energy_kwh"),
        "heater_cost": total("water_heater", "cost"),
        "heater_cost_per_kwh": (
            total("water_heater", "cost") / total("water_heater", "energy_kwh")
            if total("water_heater", "energy_kwh")
            else None
        ),
        "heater_required_hours": total("water_heater", "required_runtime_hours"),
        "heater_delivered_hours": total("water_heater", "delivered_runtime_hours"),
        "heater_external_pauses": total("water_heater", "external_pauses"),
        "heater_phase_guard_pauses": total("water_heater", "phase_guard_pauses"),
        "heater_manual_overrides": total("water_heater", "manual_overrides"),
        "heater_capped_days": sum(
            bool(r["water_heater"]["runtime_capped"]) for r in scored
        ),
    }
    groups = {
        "price_capture": ("import_kwh", "import_cost", "savings"),
        "battery": (
            "value",
            "charge_cost",
            "gross_discharge_value",
            "charged_kwh",
            "discharged_kwh",
            "grid_charge_kwh",
            "exported_kwh",
            "equivalent_full_cycles",
            "inventory_change_kwh",
        ),
        "benchmark": ("value", "net_cost", "no_battery_cost"),
        "baseline": ("net_cost", "actual_net_cost", "savings", "unplaced_heater_kwh"),
        "water_heater": (
            "energy_kwh",
            "cost",
            "optimal_cost",
            "excess_cost",
            "savings_vs_day_average",
            "required_runtime_hours",
            "delivered_runtime_hours",
            "scheduled_runtime_hours",
            "external_pauses",
            "phase_guard_pauses",
            "manual_overrides",
            "unattributed_switch_changes",
        ),
        "control_churn": (
            "writes",
            "observed_limit_changes",
            "reverted_within_15_minutes",
            "repeated_requests",
        ),
        "export_loss": ("loss", "avoidable_export_kwh"),
    }
    result["metrics"] = {
        group: {key: total(group, key) for key in keys}
        for group, keys in groups.items()
    }
    metrics = result["metrics"]
    metrics["battery"].update(
        {
            "capture_ratio_pct": result["battery_capture_ratio_pct"],
            "spread_per_kwh": result["battery_spread_per_kwh"],
            "round_trip_efficiency_pct": (
                100
                * (
                    discharged
                    + sum(
                        (r["battery"].get("inventory_change_kwh") or 0)
                        * math.sqrt(r["assumptions"]["efficiency"])
                        for r in scored
                    )
                )
                / charged
                if charged > EPSILON
                else None
            ),
        }
    )
    reference = sum(
        r["price_capture"]["import_kwh"] * r["price_capture"]["time_weighted_cost"]
        for r in scored
    )
    duration = sum(r["duration_hours"] for r in scored)
    metrics["price_capture"].update(
        {
            "import_weighted_cost": result["import_weighted_cost"],
            "time_weighted_cost": (
                sum(
                    r["price_capture"]["time_weighted_cost"] * r["duration_hours"]
                    for r in scored
                )
                / duration
                if duration
                else None
            ),
            "savings_pct": (
                100 * total("price_capture", "savings") / reference
                if reference > EPSILON
                else None
            ),
        }
    )
    metrics["adherence"] = {
        "direction_match_pct": result["direction_match_pct"],
        "soc_mae_pct": (
            sum(
                (r["adherence"]["soc_mae_pct"] or 0) * r["adherence"]["tested_slots"]
                for r in scored
            )
            / samples
            if samples
            else None
        ),
    }
    metrics["safety"] = {
        "max_phase_current_a": result["max_phase_current_a"],
        "overload_minutes": result["overload_minutes"],
        "phases": {
            phase: {
                "max_a": max(
                    (
                        r["safety"]["phases"][phase]["max_a"]
                        for r in scored
                        if r["safety"]["phases"][phase]["max_a"] is not None
                    ),
                    default=None,
                ),
                "minutes_above_margin": sum(
                    r["safety"]["phases"][phase]["minutes_above_margin"] for r in scored
                ),
                "minutes_above_fuse": sum(
                    r["safety"]["phases"][phase]["minutes_above_fuse"] for r in scored
                ),
            }
            for phase in ("phase_1", "phase_2", "phase_3")
        },
    }
    peak_day = max(
        (r for r in scored if r["power_peak"]["peak_kw"] is not None),
        key=lambda r: r["power_peak"]["peak_kw"],
        default=None,
    )
    metrics["power_peak"] = (
        peak_day["power_peak"]
        if peak_day
        else {"peak_kw": None, "without_battery_charging_kw": None}
    )
    heater_energy = total("water_heater", "energy_kwh")
    metrics["water_heater"].update(
        {
            "cost_per_kwh": result["heater_cost_per_kwh"],
            "optimal_cost_per_kwh": (
                total("water_heater", "optimal_cost") / heater_energy
                if heater_energy
                else None
            ),
            "runtime_capped_days": result["heater_capped_days"],
            "runs": sum(len(r["water_heater"]["runs"]) for r in scored),
            "probable_thermostat_cutout_runs": sum(
                bool(run["probable_thermostat_cutout"])
                for r in scored
                for run in r["water_heater"]["runs"]
            ),
        }
    )
    roles = {role for r in window for role in r["data_quality"]}
    result["data_quality"] = {
        role: {
            "mean_coverage": mean(
                r["data_quality"].get(role, {}).get("coverage", 0) for r in window
            ),
            "days_below_90_pct": sum(
                r["data_quality"].get(role, {}).get("coverage", 0) < 0.9 for r in window
            ),
        }
        for role in sorted(roles)
    }
    result["available_recorder_totals"] = {
        key: sum(r.get("recorder_totals", {}).get(key, 0) for r in window)
        for key in (
            "import",
            "export",
            "charge",
            "discharge",
            "solar",
            "load",
            "heater_energy",
        )
    }
    return result
