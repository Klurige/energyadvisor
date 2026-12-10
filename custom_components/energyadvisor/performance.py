"""Deterministic performance accounting and a physical hindsight benchmark.

All functions here operate on snapshots, without Home Assistant state access.
Energy is AC-side kWh; SoC is stored energy, with symmetric conversion losses.
"""

from __future__ import annotations

import base64
import binascii
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
import json
import math
from statistics import mean
import zlib
from zoneinfo import ZoneInfo

from .performance_config import EvaluationSettings

EPSILON = 1e-8
# Rolling battery-efficiency fit: the least evidence before a value is reliable.
EFFICIENCY_MIN_DAYS = 7
EFFICIENCY_MIN_CYCLES = 2.0
EFFICIENCY_PLAUSIBLE = (0.5, 1.0)
FORMULA_VERSION = 3
EVIDENCE_SCHEMA_VERSION = 2
HEATER_RUN_FIELDS = (
    "runs",
    "required_runtime_hours",
    "delivered_runtime_hours",
    "runtime_fulfilment",
    "scheduled_runtime_hours",
    "runtime_window_coverage",
    "runtime_capped",
    "external_pauses",
    "phase_guard_pauses",
    "manual_overrides",
    "unattributed_switch_changes",
)


def _pack_rows(rows: list) -> list | dict:
    """Losslessly compress large JSON arrays when it reduces storage."""
    raw = json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode()
    encoded = base64.b64encode(zlib.compress(raw)).decode("ascii")
    if len(encoded) + 35 < len(raw):
        return {"encoding": "zlib-json", "data": encoded}
    return rows


def _unpack_rows(value: list | dict) -> list:
    if isinstance(value, list):
        return value
    if not isinstance(value, dict) or value.get("encoding") != "zlib-json":
        raise ValueError("Unsupported evidence array encoding")
    try:
        result = json.loads(
            zlib.decompress(base64.b64decode(value["data"], validate=True))
        )
    except (KeyError, TypeError, binascii.Error, zlib.error, ValueError) as err:
        raise ValueError("Invalid compressed evidence array") from err
    if not isinstance(result, list):
        # Callers catch ValueError for every malformed archive.
        raise ValueError("Invalid evidence array")  # noqa: TRY004
    return result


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
    battery_in_kwh: float | None = None
    battery_out_kwh: float | None = None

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
    observer_first_seen: float | None = None
    phase_floor_a: float | None = None
    archived_safety: dict | None = None
    heater_threshold_w: float | None = None
    archived_heater_runs: dict | None = None
    evidence_schema_version: int = EVIDENCE_SCHEMA_VERSION

    def to_dict(self) -> dict:
        """Serialize evidence compactly without losing interval precision."""
        origin, _ = day_bounds(date.fromisoformat(self.day), self.timezone)

        def encode(row: Interval) -> list:
            values = [row.start - origin, row.end - origin, row.value]
            if row.attributes or row.context is not None:
                values.append(row.attributes)
            if row.context is not None:
                values.append(row.context)
            return values

        packed = _pack_rows if self.evidence_schema_version >= 2 else lambda rows: rows
        result = {
            "evidence_schema_version": self.evidence_schema_version,
            "day": self.day,
            "timezone": self.timezone,
            "slots": [list(asdict(slot).values()) for slot in self.slots],
            "coverage": self.coverage,
            "series": {
                role: packed([encode(r) for r in rows])
                for role, rows in self.series.items()
            },
            "heater_plans": list(self.heater_plans),
            "writes": packed(list(self.writes)),
            "flags": list(self.flags),
            "totals": self.totals,
            "hourly_import": list(self.hourly_import),
            "observer_first_seen": self.observer_first_seen,
            "phase_floor_a": self.phase_floor_a,
            "archived_safety": self.archived_safety,
        }
        if self.evidence_schema_version >= 2:
            result["heater_threshold_w"] = self.heater_threshold_w
            result["archived_heater_runs"] = self.archived_heater_runs
        return result

    @classmethod
    def from_dict(cls, data: dict) -> DayEvidence:
        if data.get("evidence_schema_version") not in (1, EVIDENCE_SCHEMA_VERSION):
            raise ValueError("archive_schema_outdated")
        origin, _ = day_bounds(date.fromisoformat(data["day"]), data["timezone"])

        def decode(row: list) -> Interval:
            return Interval(
                origin + row[0],
                origin + row[1],
                row[2],
                row[3] if len(row) > 3 else {},
                row[4] if len(row) > 4 else None,
            )

        return cls(
            day=data["day"],
            timezone=data["timezone"],
            slots=tuple(ActualSlot(*row) for row in data["slots"]),
            coverage=data["coverage"],
            series={
                role: tuple(decode(row) for row in _unpack_rows(rows))
                for role, rows in data["series"].items()
            },
            heater_plans=tuple(data["heater_plans"]),
            writes=tuple(_unpack_rows(data["writes"])),
            flags=tuple(data["flags"]),
            totals=data["totals"],
            hourly_import=tuple(data["hourly_import"]),
            observer_first_seen=data.get("observer_first_seen"),
            phase_floor_a=data.get("phase_floor_a"),
            archived_safety=data.get("archived_safety"),
            heater_threshold_w=data.get("heater_threshold_w"),
            archived_heater_runs=data.get("archived_heater_runs"),
            evidence_schema_version=data["evidence_schema_version"],
        )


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


def exclusion_reasons(missing: list[str]) -> list[str]:
    energy_roles = {
        "import",
        "export",
        "charge",
        "discharge",
        "solar",
        "load",
        "heater_energy",
    }
    reasons = []
    for role in sorted(set(missing)):
        if role in energy_roles:
            reasons.append("missing_energy_" + role)
        elif role.startswith("battery_benchmark_"):
            reasons.append("benchmark_" + role.removeprefix("battery_benchmark_"))
        else:
            reasons.append("missing_" + role)
    return reasons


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


def price_capture(
    slots: tuple[ActualSlot, ...],
    benchmark: dict | None = None,
    heater: dict | None = None,
) -> dict:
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
    opportunities_available = (
        benchmark is not None
        and benchmark.get("value_including_inventory") is not None
        and heater is not None
        and heater.get("optimal_cost") is not None
        and heater.get("energy_kwh") is not None
    )
    battery_opportunity = (
        max(0.0, benchmark["value_including_inventory"])
        if opportunities_available
        else None
    )
    heater_opportunity = (
        max(0.0, heater["energy_kwh"] * average - heater["optimal_cost"])
        if opportunities_available
        else None
    )
    achievable = (
        max(battery_opportunity + heater_opportunity, 1.0)
        if opportunities_available
        else None
    )
    denominator = (
        achievable
        if savings >= 0 and achievable is not None
        else reference - cheap if savings >= 0 else dear - reference
    )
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
        "battery_opportunity": battery_opportunity,
        "heater_opportunity": heater_opportunity,
        "achievable": achievable,
        "opportunity_fallback": not opportunities_available,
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
    counter_efficiency = (
        (discharged + delta * eta) / charged
        if charged > EPSILON and delta is not None
        else None
    )
    flows = battery_flows(slots)
    ac_in = ac_out = loss = None
    efficiency = counter_efficiency
    if flows is not None:
        ac_in, ac_out = flows
        if delta is not None:
            loss = ac_in - ac_out - delta
            if ac_in > EPSILON:
                efficiency = (ac_out + delta * eta) / ac_in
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
        "efficiency_source": (
            "battery_power"
            if loss is not None and ac_in > EPSILON
            else ("energy_counters" if counter_efficiency is not None else None)
        ),
        "counter_round_trip_efficiency_pct": (
            100 * counter_efficiency if counter_efficiency is not None else None
        ),
        "power_charged_kwh": ac_in,
        "power_discharged_kwh": ac_out,
        "loss_kwh": loss,
        "inventory_change_kwh": delta,
    }


def battery_flows(slots: tuple[ActualSlot, ...]) -> tuple[float, float] | None:
    """Return the day's energy in and out of the battery from its power sensor.

    Each slot uses the energy split into charging and discharging when the
    evidence has it, and otherwise the slot's mean signed power, which nets a
    charge and a discharge within the same slot. A day with any slot without
    battery power gives ``None``: a gap would hide losses.
    """
    if not slots:
        return None
    charged = discharged = 0.0
    for slot in slots:
        if slot.battery_in_kwh is not None and slot.battery_out_kwh is not None:
            charged += float(slot.battery_in_kwh)
            discharged += float(slot.battery_out_kwh)
        elif slot.power_w is not None:
            energy = float(slot.power_w) / 1000 * slot.hours
            charged += max(energy, 0.0)
            discharged += max(-energy, 0.0)
        else:
            return None
    return charged, discharged


def efficiency_fit(days: list[tuple[float, float, float]], usable_kwh: float) -> dict:
    """Split battery losses into standby power and a per-kWh round trip.

    ``days`` holds ``(loss_kwh, throughput_kwh, hours)`` per day, where the loss
    is energy in minus energy out minus the change in stored energy and the
    throughput is energy in plus energy out. A least-squares fit of
    ``loss = b * throughput + standby_kw * hours`` gives the loss share ``b``
    of each kWh moved; a kWh charged then returns ``(1 - b) / (1 + b)``. That
    round trip excludes standby draw, which the battery uses whether it cycles
    or not, so it is the figure a planner deciding on one more cycle needs.
    When the days do not vary enough to separate the two, or the standby fit is
    negative, all loss is treated as per-kWh loss (``method`` says which).
    """
    throughput = sum(t for _, t, _ in days)
    cycles = throughput / (2 * usable_kwh) if usable_kwh > EPSILON else None
    result = {
        "days": len(days),
        "throughput_kwh": throughput,
        "equivalent_full_cycles": cycles,
        "loss_kwh": sum(loss for loss, _, _ in days),
        "loss_share_per_kwh": None,
        "standby_w": None,
        "round_trip_efficiency_pct": None,
        "method": None,
        "residual_kwh": None,
        "reliable": False,
        "suggested_planner_efficiency_pct": None,
    }
    if not days or throughput <= EPSILON:
        return result
    stt = sum(t * t for _, t, _ in days)
    shh = sum(h * h for _, _, h in days)
    sth = sum(t * h for _, t, h in days)
    slt = sum(loss * t for loss, t, _ in days)
    slh = sum(loss * h for loss, _, h in days)
    determinant = stt * shh - sth * sth
    share = standby_kw = None
    method = "throughput_only"
    if len(days) >= 3 and determinant > 1e-6 * stt * shh:
        share = (slt * shh - slh * sth) / determinant
        standby_kw = (stt * slh - sth * slt) / determinant
        method = "standby_split"
        if standby_kw < 0 or share < 0:
            share = standby_kw = None
            method = "throughput_only"
    if share is None:
        share, standby_kw = slt / stt, 0.0
    residual = math.sqrt(
        sum((loss - share * t - standby_kw * h) ** 2 for loss, t, h in days) / len(days)
    )
    efficiency = (1 - share) / (1 + share) if share > -1 else None
    reliable = (
        efficiency is not None
        and len(days) >= EFFICIENCY_MIN_DAYS
        and cycles is not None
        and cycles >= EFFICIENCY_MIN_CYCLES
        and EFFICIENCY_PLAUSIBLE[0] <= efficiency <= EFFICIENCY_PLAUSIBLE[1]
    )
    result.update(
        {
            "loss_share_per_kwh": share,
            "standby_w": 1000 * standby_kw,
            "round_trip_efficiency_pct": (
                100 * efficiency if efficiency is not None else None
            ),
            "method": method,
            "residual_kwh": residual,
            "reliable": reliable,
            "suggested_planner_efficiency_pct": (
                round(100 * efficiency) if reliable else None
            ),
        }
    )
    return result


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


def _joined_heater_intervals(
    switch: tuple[Interval, ...],
    power: tuple[Interval, ...],
    switch_ends: list[float],
    power_ends: list[float],
    start: float,
    end: float,
):
    """Sweep ordered, non-overlapping state intervals across a planned window."""
    switch_index = bisect_right(switch_ends, start)
    power_index = bisect_right(power_ends, start)
    cursor = start
    while cursor < end:
        while switch_index < len(switch) and switch[switch_index].end <= cursor:
            switch_index += 1
        while power_index < len(power) and power[power_index].end <= cursor:
            power_index += 1
        next_switch = switch[switch_index] if switch_index < len(switch) else None
        next_power = power[power_index] if power_index < len(power) else None
        sw = next_switch if next_switch and next_switch.start <= cursor else None
        watts = next_power if next_power and next_power.start <= cursor else None
        switch_boundary = sw.end if sw else next_switch.start if next_switch else end
        power_boundary = watts.end if watts else next_power.start if next_power else end
        finish = min(end, switch_boundary, power_boundary)
        if finish <= cursor:
            raise ValueError("Invalid heater interval ordering")
        yield cursor, finish, sw, watts
        cursor = finish


def heater_runs(evidence: DayEvidence, settings: EvaluationSettings) -> dict:
    """Join heating across external pauses while keeping the parent plan/run."""
    series = evidence.series
    switch = series.get("heater_switch", ())
    power = series.get("heater_power", ())
    auto = series.get("heater_auto", ())
    switch_ends = [row.end for row in switch]
    power_ends = [row.end for row in power]
    runs = []
    pauses = overrides = confirmed_guard = 0
    day_start, day_end = day_bounds(date.fromisoformat(evidence.day), evidence.timezone)
    auto_index = 0
    for index, row in enumerate(switch):
        if row.value not in ("on", "off"):
            continue
        if (
            index
            and switch[index - 1].value in ("on", "off")
            and switch[index - 1].value != row.value
            and day_start <= row.start < day_end
        ):
            while auto_index < len(auto) and auto[auto_index].end <= row.start:
                auto_index += 1
            automatic = (
                auto[auto_index]
                if auto_index < len(auto)
                and auto[auto_index].start <= row.start < auto[auto_index].end
                else None
            )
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
            completed_plan = day_start < plan["end"] <= day_end
            if start >= day_end or (end <= day_start and not completed_plan):
                continue
            observed_start = start if completed_plan else max(start, day_start)
            observed_end = min(end, day_end)
            active_minutes = enabled_minutes = known_minutes = 0.0
            cutoff = False
            run_pauses = 0
            previous_switch = None
            was_heating = False
            for left, right, sw, watts in _joined_heater_intervals(
                switch, power, switch_ends, power_ends, observed_start, observed_end
            ):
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
        "runs": [r for r in runs if r["start"] < day_end and r["end"] > day_start],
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

    avg_kw = (
        settings.heater_avg_kw
        if settings.heater_avg_kw is not None
        else settings.heater_kw
    )
    max_kw = (
        settings.heater_max_kw
        if settings.heater_max_kw is not None
        else settings.heater_kw
    )

    def allocate(reverse: bool) -> tuple[float, float, bool]:
        remaining, result = energy, 0.0
        ordered = sorted(usable, key=lambda s: float(s.cost), reverse=reverse)
        for index, power in enumerate((avg_kw, max(0.0, max_kw - avg_kw))):
            for slot in ordered:
                supplied = min(remaining, power * slot.hours)
                result += supplied * float(slot.cost)
                remaining -= supplied
            if index == 0:
                above_average = remaining > EPSILON
        return result, remaining, above_average

    best, missing, above_average = allocate(False)
    worst, _, _ = allocate(True)
    return {
        "status": "energy_exceeds_rated_capacity" if missing > EPSILON else "ok",
        "energy_kwh": energy,
        "above_average_power": above_average,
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
        avg_kw = (
            settings.heater_avg_kw
            if settings.heater_avg_kw is not None
            else settings.heater_kw
        )
        heater = min(remaining, avg_kw * slot.hours) if allowed else 0.0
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
        "hour_start": datetime.fromtimestamp(stamp, UTC).isoformat(),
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
    repeated = sum(r.get("old") == r.get("value") for r in requests)
    return {
        "writes": len(requests),
        "writes_per_day": len(requests) * 86400 / (end - start) if end > start else 0,
        "observed_limit_changes": sum(start <= r["time"] < end for r in changes),
        "reverted_within_15_minutes": reverted,
        "repeated_requests": repeated,
        "score": clipped(
            100 * (1 - (reverted + 0.5 * repeated) / max(len(requests), 1))
        ),
    }


def evaluate_day(evidence: DayEvidence, settings: EvaluationSettings) -> dict:
    start, end = day_bounds(date.fromisoformat(evidence.day), evidence.timezone)
    slots = evidence.slots
    price = price_capture(slots)
    battery = battery_value(slots, settings)
    plan = adherence(slots, settings)
    heater = heater_cost(slots, settings)
    heater_threshold_mismatch = (
        evidence.heater_threshold_w is not None
        and settings.heating_threshold_w != evidence.heater_threshold_w
    )
    if heater_threshold_mismatch:
        if evidence.archived_heater_runs is None:
            raise ValueError("archive_heater_run_metrics_missing")
        heater.update(evidence.archived_heater_runs)
    else:
        heater.update(heater_runs(evidence, settings))
    safety = safety_metrics(evidence, settings)
    below_archive_floor = (
        evidence.phase_floor_a is not None
        and settings.main_fuse_a - settings.phase_margin_a < evidence.phase_floor_a
    )
    if below_archive_floor and evidence.archived_safety is not None:
        safety = evidence.archived_safety
    first_seen = evidence.observer_first_seen
    before_observer = first_seen is not None and end <= first_seen
    partial_observer = first_seen is not None and start < first_seen < end
    churn = churn_metrics(evidence.writes, max(start, first_seen or start), end)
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
    battery.setdefault("inventory_value_sek", None)
    battery.setdefault("value_including_inventory", None)
    benchmark.setdefault("value_including_inventory", None)
    baseline.setdefault("battery_contribution", None)
    baseline.setdefault("savings_without_battery_contribution", None)
    optimum = benchmark.get("value")
    delta = battery.get("inventory_change_kwh")
    average_price = price.get("time_weighted_cost")
    inventory = None
    if delta is not None and average_price is not None:
        grid_charge = battery.get("grid_charge_kwh", 0)
        p_charge = (
            battery["charge_cost"] / grid_charge if grid_charge > 0 else average_price
        )
        sqrt_eta = math.sqrt(settings.efficiency)
        inventory = (
            delta * sqrt_eta * p_charge
            if delta >= 0
            else delta / sqrt_eta * average_price
        )
        battery["inventory_value_sek"] = inventory
        battery["p_charge"] = p_charge
        battery["value_including_inventory"] = battery["value"] + inventory
        if optimum is not None:
            benchmark["value_including_inventory"] = optimum + inventory
        if baseline.get("net_cost") is not None:
            baseline["battery_contribution"] = battery["value_including_inventory"]
            baseline["savings"] = baseline["net_cost"] - (
                baseline["actual_net_cost"] - inventory
            )
            baseline["savings_without_battery_contribution"] = (
                baseline["savings"] - baseline["battery_contribution"]
            )
    usable_kwh = settings.capacity_kwh * (settings.max_soc - settings.min_soc) / 100
    floor = settings.battery_score_floor_sek_per_kwh * usable_kwh
    benchmark_with_inventory = benchmark.get("value_including_inventory")
    actual_with_inventory = battery.get("value_including_inventory")
    capture = (
        100 * actual_with_inventory / benchmark_with_inventory
        if actual_with_inventory is not None
        and benchmark_with_inventory is not None
        and benchmark_with_inventory > floor
        else None
    )
    gap = (
        max(0.0, optimum - battery["value"])
        if optimum is not None and battery.get("value") is not None
        else None
    )
    scale = (
        max(benchmark_with_inventory, floor)
        if benchmark_with_inventory is not None
        else None
    )
    battery_score = (
        clipped(100 * (1 - gap / scale)) if gap is not None and scale else None
    )
    battery["gap"] = gap
    battery["score_scale"] = scale
    battery["capture_ratio_pct"] = capture
    flags = list(evidence.flags)
    if below_archive_floor:
        flags.append("phase_threshold_below_archive_floor")
    if heater_threshold_mismatch:
        flags.append("heater_threshold_archive_mismatch")
    price = price_capture(slots, benchmark, heater)
    if price.get("opportunity_fallback"):
        flags.append("price_score_fallback")
    if heater.get("above_average_power"):
        flags.append("heater_above_average_power")
    if partial_observer:
        flags.append("partial_write_capture")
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
        and not (role == "write_capture" and before_observer)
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
        control = (
            (0.5 * plan["score"] + 0.25 * export_score) / 0.75
            if before_observer
            else 0.5 * plan["score"] + 0.25 * churn["score"] + 0.25 * export_score
        )
    heater_score = heater.get("score")
    if heater_score is None and (heater.get("required_runtime_hours") or 0) > EPSILON:
        heater_score = 100.0
    if heater_score is not None and heater["runtime_fulfilment"] is not None:
        heater_score *= heater["runtime_fulfilment"]
    components = {
        "price": price.get("score"),
        "battery": battery_score,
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
    if score is not None and any(
        phase["minutes_above_fuse"] * 60 > settings.overload_cap_seconds
        for phase in safety["phases"].values()
    ):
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
    exclusions = exclusion_reasons(inadequate)
    return {
        "date": evidence.day,
        "status": "insufficient_data" if inadequate else "ok",
        "score": round(score, 2) if score is not None else None,
        "formula_version": FORMULA_VERSION,
        "evidence_schema_version": evidence.evidence_schema_version,
        "duration_hours": (end - start) / 3600,
        "assumptions": asdict(settings),
        "data_quality": dict(evidence.coverage),
        "missing_required": sorted(set(inadequate)),
        "exclusions": exclusions,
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
    formula_versions: dict[str, int] = {}
    for row in scored:
        version = str(row.get("formula_version", 1))
        formula_versions[version] = formula_versions.get(version, 0) + 1
    result["formula_versions"] = formula_versions
    result["flags"] = ["mixed_formula_versions"] if len(formula_versions) > 1 else []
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
            "round_trip_efficiency_pct": _window_efficiency(scored),
        }
    )
    result["battery_efficiency"] = efficiency_fit(
        [
            (
                r["battery"]["loss_kwh"],
                r["battery"]["power_charged_kwh"]
                + r["battery"]["power_discharged_kwh"],
                r["duration_hours"],
            )
            for r in window
            if r.get("battery", {}).get("loss_kwh") is not None
        ],
        _usable_kwh(window),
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


def _usable_kwh(rows: list[dict]) -> float:
    """Return the usable battery window of the newest report that has one."""
    for row in rows:
        assumptions = row.get("assumptions") or {}
        if None not in (
            assumptions.get("capacity_kwh"),
            assumptions.get("min_soc"),
            assumptions.get("max_soc"),
        ):
            return (
                assumptions["capacity_kwh"]
                * (assumptions["max_soc"] - assumptions["min_soc"])
                / 100
            )
    return 0.0


def _window_efficiency(rows: list[dict]) -> float | None:
    """Return the window's energy-balance efficiency in percent.

    Days measured with battery power use those flows; older reports fall back
    to the energy counters, as their daily figure did.
    """
    charged = discharged = 0.0
    for row in rows:
        battery = row["battery"]
        delta = battery.get("inventory_change_kwh") or 0
        stored = delta * math.sqrt(row["assumptions"]["efficiency"])
        if battery.get("power_charged_kwh") is not None:
            charged += battery["power_charged_kwh"]
            discharged += battery["power_discharged_kwh"] + stored
        else:
            charged += battery.get("charged_kwh") or 0
            discharged += (battery.get("discharged_kwh") or 0) + stored
    return 100 * discharged / charged if charged > EPSILON else None
