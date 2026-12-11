"""Performance accounting, physical benchmark and evidence reconstruction."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.energyadvisor.performance import (
    FORMULA_VERSION,
    ActualSlot,
    DayEvidence,
    Interval,
    aggregate_days,
    baseline_cost,
    battery_flows,
    battery_value,
    churn_metrics,
    day_bounds,
    efficiency_fit,
    evaluate_day,
    export_loss,
    heater_cost,
    heater_runs,
    hindsight_benchmark,
    price_capture,
)
from custom_components.energyadvisor.performance_config import (
    EvaluationSettings,
    settings_schema,
    source_entities,
    sources_schema,
    weights_schema,
)
from custom_components.energyadvisor.performance_history import (
    build_evidence,
    counter_intervals,
    integrate_energy,
    split_power_energy,
    statistic_intervals,
)
from custom_components.energyadvisor.services import async_setup_performance_service

DAY = date(2026, 11, 27)
START, END = day_bounds(DAY, "Europe/Stockholm")


def test_sensor_platform_imports_with_modern_target_api_without_legacy_helper():
    """Cold-load in an executor, matching HA's platform import path."""
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
from concurrent.futures import ThreadPoolExecutor
import importlib
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

from homeassistant.helpers import service

del service.async_extract_referenced_entity_ids
target = ModuleType("homeassistant.helpers.target")
selection = object()
target.TargetSelection = Mock(return_value=selection)
target.async_extract_referenced_entity_ids = Mock(
    return_value=SimpleNamespace(
        referenced={"number.direct"},
        indirectly_referenced={"number.indirect"},
    )
)
sys.modules[target.__name__] = target

with ThreadPoolExecutor(max_workers=1) as executor:
    platform = executor.submit(
        importlib.import_module, "custom_components.energyadvisor.sensor"
    ).result(timeout=20)

assert platform.PerformanceCoordinator is not None
coordinator = importlib.import_module(
    "custom_components.energyadvisor.coordinators.performance_coordinator"
)
hass = object()
data = {"entity_id": ["number.direct"], "area_id": ["utility"], "value": 5000}
assert coordinator._service_targets(hass, data) == {
    "number.direct", "number.indirect"
}
target.TargetSelection.assert_called_once_with(data)
target.async_extract_referenced_entity_ids.assert_called_once_with(hass, selection)
""",
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def slot(index=0, **changes):
    values = {
        "start": START + index * 900,
        "end": START + (index + 1) * 900,
        "cost": 1.0,
        "credit": 0.5,
        "imported": 0.25,
        "exported": 0.0,
        "charged": 0.0,
        "discharged": 0.0,
        "solar": 0.0,
        "load": 0.25,
        "heater": 0.0,
        "soc_start": 5.0,
        "soc_end": 5.0,
        "power_w": 0.0,
        "mode": "standby",
        "target_soc": 5.0,
    }
    return ActualSlot(**{**values, **changes})


def evidence(**changes):
    values = {
        "day": DAY.isoformat(),
        "timezone": "Europe/Stockholm",
        "slots": tuple(slot(i) for i in range(96)),
        "coverage": {"import": {"coverage": 1.0}},
        "series": {
            phase: (Interval(START, END, 10.0),)
            for phase in ("phase_1", "phase_2", "phase_3")
        },
    }
    return DayEvidence(**{**values, **changes})


def test_hindsight_known_optimum_and_no_free_initial_inventory():
    settings = EvaluationSettings(
        capacity_kwh=1,
        min_soc=0,
        max_soc=100,
        charge_kw=4,
        discharge_kw=4,
        efficiency=1,
        step_kwh=0.25,
    )
    slots = (slot(0, cost=1, load=0), slot(1, cost=4, load=1))
    result = hindsight_benchmark(slots, settings, 0, 0)
    assert result["value"] == pytest.approx(3)
    assert result["end_soc_pct"] == [100, 0]
    same = hindsight_benchmark((slot(cost=4, load=1),), settings, 100, 100)
    assert same["value"] == pytest.approx(0)


def test_hindsight_respects_ac_power_losses_and_endpoint_inventory():
    settings = EvaluationSettings(
        capacity_kwh=1,
        min_soc=0,
        charge_kw=1,
        discharge_kw=1,
        efficiency=0.81,
        step_kwh=0.225,
    )
    result = hindsight_benchmark(
        (slot(0, cost=1, load=0), slot(1, cost=4, load=1)),
        settings,
        0,
        0,
    )
    assert result["value"] == pytest.approx(4 * 0.2025 - 0.25)
    assert result["end_soc_pct"] == pytest.approx([22.5, 0])


def test_price_capture_and_battery_value_fixed_data():
    slots = (
        slot(0, cost=1, imported=2, charged=1, load=1, power_w=4000.0),
        slot(1, cost=3, imported=0, discharged=1, load=1, power_w=-4000.0),
    )
    price = price_capture(slots)
    battery = battery_value(slots, EvaluationSettings(efficiency=1))
    assert price["time_weighted_cost"] == 2
    assert price["import_weighted_cost"] == 1
    assert price["savings"] == 2
    assert price["savings_pct"] == 50
    assert battery["value"] == 2
    assert battery["spread_per_kwh"] == 2
    assert battery["round_trip_efficiency_pct"] == 100


def test_solar_charge_is_valued_at_foregone_credit_and_export_at_credit():
    result = battery_value(
        (
            slot(0, solar=2, load=1, charged=1, credit=0.5),
            slot(1, load=0, discharged=1, exported=1, credit=2),
        ),
        EvaluationSettings(efficiency=1),
    )
    assert result["charge_cost"] == 0.5
    assert result["value"] == 1.5


def test_negative_prices_do_not_produce_invalid_savings_percentages():
    result = price_capture((slot(cost=-1), slot(1, cost=-2)))
    assert result["savings_pct"] is None
    assert 0 <= result["score"] <= 100


def test_one_overload_minute_caps_score_and_does_not_double_count_phases():
    data = evidence()
    series = dict(data.series)
    for phase in ("phase_1", "phase_3"):
        series[phase] = (
            Interval(START, START + 60, 22.5),
            Interval(START + 60, END, 10.0),
        )
    settings = EvaluationSettings(
        price_weight=0, battery_weight=0, heater_weight=0, control_weight=100
    )
    normal = evaluate_day(data, settings)
    overloaded = evaluate_day(replace(data, series=series), settings)
    assert normal["score"] == 100
    assert overloaded["score"] == 50
    assert overloaded["safety"]["overload_minutes"] == 1
    assert overloaded["safety"]["max_phase_current_a"] == 22.5


def test_missing_required_input_never_gets_a_neutral_score():
    result = evaluate_day(
        evidence(coverage={"import": {"coverage": 0.89}}), EvaluationSettings()
    )
    assert result["status"] == "insufficient_data"
    assert result["score"] is None
    assert "import" in result["missing_required"]


def test_heater_pause_resume_is_one_run_not_thermostat_cutout():
    series = {
        "heater_switch": (
            Interval(START, START + 600, "on"),
            Interval(START + 600, START + 900, "off", {"cause": "phase_guard"}),
            Interval(START + 900, START + 1800, "on"),
        ),
        "heater_power": (
            Interval(START, START + 600, 1200),
            Interval(START + 600, START + 900, 0),
            Interval(START + 900, START + 1800, 1200),
        ),
        "heater_auto": (Interval(START, END, "on"),),
    }
    plan = {
        "id": "test",
        "start": START,
        "end": START + 1800,
        "required_hours": 0.5,
        "runtime_capped": False,
        "slots": [
            {"start": START, "end": START + 900},
            {"start": START + 900, "end": START + 1800},
        ],
    }
    result = heater_runs(
        evidence(series=series, heater_plans=(plan,)), EvaluationSettings()
    )
    assert len(result["runs"]) == 1
    assert result["runs"][0]["heating_minutes"] == 25
    assert result["runs"][0]["probable_thermostat_cutout"] is None
    assert result["external_pauses"] == 1
    assert result["phase_guard_pauses"] == 1
    assert result["delivered_runtime_hours"] == pytest.approx(25 / 60)


def test_thermostat_inference_requires_switch_still_on():
    data = evidence(
        series={
            "heater_switch": (Interval(START, START + 1800, "on"),),
            "heater_power": (
                Interval(START, START + 600, 1200),
                Interval(START + 600, START + 1800, 0),
            ),
        },
        heater_plans=(
            {
                "id": "test",
                "start": START,
                "end": START + 1800,
                "required_hours": 0.5,
                "slots": [{"start": START, "end": START + 1800}],
            },
        ),
    )
    assert (
        heater_runs(data, EvaluationSettings())["runs"][0]["probable_thermostat_cutout"]
        is True
    )


def test_export_loss_does_not_reuse_exported_energy():
    result = export_loss(
        (
            slot(0, discharged=1, exported=1, load=0, credit=0.5),
            slot(1, imported=1, cost=2),
            slot(2, imported=1, cost=4),
        ),
        EvaluationSettings(),
    )
    assert result["avoidable_export_kwh"] == 1
    assert result["loss"] == 3.5


def test_baseline_keeps_heater_energy_and_detects_window_capacity():
    slots = tuple(slot(i, heater=0.25 if i >= 80 else 0) for i in range(96))
    result = baseline_cost(slots, EvaluationSettings(heater_kw=1), "Europe/Stockholm")
    assert result["status"] == "ok"
    capped = baseline_cost(slots, EvaluationSettings(heater_kw=0.5), "Europe/Stockholm")
    assert capped["savings"] is None
    assert capped["unplaced_heater_kwh"] == 2


def test_churn_includes_reversal_just_after_midnight():
    writes = (
        {
            "kind": "request",
            "entity": "number.a",
            "time": END - 300,
            "old": 0,
            "value": 5000,
        },
        {
            "kind": "request",
            "entity": "number.a",
            "time": END + 300,
            "old": 5000,
            "value": 0,
        },
    )
    result = churn_metrics(writes, START, END)
    assert result["writes"] == 1
    assert result["reverted_within_15_minutes"] == 1


@pytest.mark.parametrize(
    ("day", "slots"), [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100)]
)
def test_local_calendar_day_handles_dst(day, slots):
    first, last = day_bounds(day, "Europe/Stockholm")
    assert (last - first) / 900 == slots


def test_statistics_sum_is_reset_adjusted_and_never_upsampled_from_hours():
    entities = source_entities({})
    rows = [{"start": START - 3600, "sum": 100}]
    rows.extend({"start": START + i * 3600, "sum": 101 + i} for i in range(24))
    recorder = {
        "readings": {},
        "units": {entities["import"]: "kWh"},
        "statistics": {"hour": {entities["import"]: rows}},
    }
    data = build_evidence(DAY, "Europe/Stockholm", entities, recorder, {})
    assert data.totals["import"] == 24
    assert data.coverage["import"]["coverage"] == 1
    assert data.coverage["import"]["resolution_ok"] is False
    assert all(s.imported is None for s in data.slots)
    assert data.hourly_import[0]["energy"] == 1


def test_raw_counter_reset_interval_is_missing_not_negative_energy():
    readings = [
        {"time": START, "state": "100", "attributes": {"unit_of_measurement": "kWh"}},
        {
            "time": START + 900,
            "state": "0.5",
            "attributes": {"unit_of_measurement": "kWh"},
        },
    ]
    flags = set()
    assert counter_intervals(readings, "import", flags) == ()
    assert flags == {"import_counter_reset"}


def test_missing_energy_is_not_extrapolated_to_a_full_day():
    amount, coverage = integrate_energy(
        (Interval(START, START + 900 * 0.95, 1 / 900),), START, START + 900
    )
    assert coverage == pytest.approx(0.95)
    assert amount == pytest.approx(0.95)


def complete_recorder_day():
    entities = source_entities({})
    readings = {}
    for role in (
        "import",
        "export",
        "charge",
        "discharge",
        "solar",
        "load",
        "heater_energy",
    ):
        readings[role] = [
            {
                "time": START + i * 900,
                "state": str(i * 0.25 if role in ("import", "load") else 0),
                "attributes": {
                    "unit_of_measurement": "Wh" if role == "solar" else "kWh"
                },
            }
            for i in range(97)
        ]
    for role, value, unit in (
        ("soc", 5, "%"),
        ("battery_power", 0, "W"),
        ("heater_power", 0, "W"),
        ("phase_1", 10, "A"),
        ("phase_2", 10, "A"),
        ("phase_3", 10, "A"),
        ("heater_switch", "off", None),
        ("heater_auto", "on", None),
        ("charge_limit", 0, "W"),
        ("discharge_limit", 0, "W"),
    ):
        readings[role] = [
            {
                "time": START,
                "state": str(value),
                "attributes": {"unit_of_measurement": unit},
            }
        ]
    readings["price"] = [
        {"time": START, "state": "1.23456", "attributes": {"credit": 0.5}}
    ]
    readings["battery_plan"] = [
        {"time": START, "state": "standby", "attributes": {"target_soc": 5}}
    ]
    return entities, {"readings": readings}, {"capture_segments": [[START, END]]}


def test_complete_recorder_replay_uses_full_precision_prices_and_units():
    entities, recorder, journal = complete_recorder_day()
    # A retained price for another day must not hide Recorder's price history.
    journal["prices"] = {
        "other": {"start": END, "end": END + 900, "cost": 9, "credit": 8}
    }
    data = build_evidence(DAY, "Europe/Stockholm", entities, recorder, journal)
    report = evaluate_day(data, EvaluationSettings())
    assert report["status"] == "ok"
    assert report["recorder_totals"]["import"] == 24
    assert report["price_capture"]["import_cost"] == pytest.approx(24 * 1.23456)
    assert report["safety"]["max_phase_current_a"] == 10
    assert report["data_quality"]["write_capture"]["coverage"] == 1


def test_end_of_slot_soc_includes_the_reading_at_the_boundary():
    entities, recorder, journal = complete_recorder_day()
    recorder["readings"]["soc"].append(
        {
            "time": START + 900,
            "state": "10",
            "attributes": {"unit_of_measurement": "%"},
        }
    )
    data = build_evidence(DAY, "Europe/Stockholm", entities, recorder, journal)
    assert data.slots[0].soc_start == 5
    assert data.slots[0].soc_end == 10
    assert data.slots[1].soc_start == 10


def test_unknown_heater_switch_is_not_a_pause_or_thermostat_cutout():
    plan = {
        "id": "test",
        "start": START,
        "end": START + 1800,
        "required_hours": 0.5,
        "slots": [{"start": START, "end": START + 1800}],
    }
    data = evidence(
        heater_plans=(plan,),
        series={
            "heater_switch": (
                Interval(START, START + 600, "on"),
                Interval(START + 600, START + 900, None),
                Interval(START + 900, START + 1800, "on"),
            ),
            "heater_power": (
                Interval(START, START + 600, 1200),
                Interval(START + 600, START + 1800, 0),
            ),
            "heater_auto": (Interval(START, END, "off"),),
        },
    )
    result = heater_runs(data, EvaluationSettings())
    assert result["external_pauses"] == 0
    assert result["manual_overrides"] == 0
    assert result["runs"][0]["probable_thermostat_cutout"] is None


def test_heater_that_never_runs_is_not_a_not_applicable_component():
    plan = {
        "id": "test",
        "start": START,
        "end": END,
        "required_hours": 4,
        "slots": [{"start": START, "end": START + 4 * 3600}],
    }
    data = evidence(
        heater_plans=(plan,),
        series={
            "heater_switch": (Interval(START, END, "off"),),
            "heater_power": (Interval(START, END, 0),),
            "heater_auto": (Interval(START, END, "on"),),
        },
    )
    result = evaluate_day(data, EvaluationSettings())
    assert result["component_scores"]["heater"] == 0
    assert "heater" in result["scored_components"]


@pytest.mark.parametrize("schema", [settings_schema, sources_schema, weights_schema])
def test_evaluation_forms_serialize_for_home_assistant(schema):
    from homeassistant.helpers import config_validation as cv
    import voluptuous_serialize

    fields = voluptuous_serialize.convert(
        schema({}), custom_serializer=cv.custom_serializer
    )
    assert fields


@pytest.mark.asyncio
async def test_evaluation_is_idempotent_and_persists_results(hass):
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    _, recorder, journal = complete_recorder_day()
    await hass.config.async_set_time_zone("Europe/Stockholm")
    coordinator = PerformanceCoordinator(
        hass,
        SimpleNamespace(options={}, entry_id="test"),
        SimpleNamespace(entity_id="sensor.price", currency="SEK"),
        SimpleNamespace(entity_id="sensor.plan"),
        SimpleNamespace(entity_id="binary_sensor.heater"),
        SimpleNamespace(entity_id="sensor.diagnostics"),
    )
    coordinator._state.update(journal)
    coordinator._store = SimpleNamespace(async_save=AsyncMock())
    now = datetime(2026, 11, 28, 12, tzinfo=ZoneInfo("Europe/Stockholm"))
    recorder_instance = SimpleNamespace(
        async_add_executor_job=AsyncMock(return_value=recorder)
    )
    with (
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.get_instance",
            return_value=recorder_instance,
        ),
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.dt_util.now",
            return_value=now,
        ),
    ):
        first = await coordinator.async_evaluate(DAY)
        second = await coordinator.async_evaluate(DAY)
        assert first["score"] == second["score"]
        assert len(coordinator._state["results"]) == 1
        assert coordinator.data["yesterday"]["date"] == DAY.isoformat()
        persisted = coordinator._store.async_save.call_args.args[0]
        assert persisted["results"][DAY.isoformat()]["score"] == first["score"]
        assert coordinator.data["rolling_7_days"]["included_days"] == 1
    await coordinator.async_shutdown()


def test_inventory_adjusted_battery_score_and_baseline():
    actual = {
        "status": "ok",
        "value": -15.8124,
        "charge_cost": 19.4764,
        "grid_charge_kwh": 8.27,
        "inventory_change_kwh": 6.75,
        "gross_discharge_value": 3.664,
        "round_trip_efficiency_pct": None,
    }
    with (
        patch(
            "custom_components.energyadvisor.performance.battery_value",
            return_value=actual,
        ),
        patch(
            "custom_components.energyadvisor.performance.hindsight_benchmark",
            return_value={"status": "ok", "value": -13.2222},
        ),
    ):
        report = evaluate_day(evidence(), EvaluationSettings())
    battery = report["battery"]
    assert battery["p_charge"] == pytest.approx(2.3551, abs=0.0001)
    assert battery["inventory_value_sek"] == pytest.approx(15.081, abs=0.01)
    assert report["benchmark"]["value_including_inventory"] == pytest.approx(
        1.859, abs=0.01
    )
    assert battery["gap"] == pytest.approx(2.590, abs=0.01)
    assert battery["score_scale"] == pytest.approx(14.25)
    assert report["component_scores"]["battery"] == pytest.approx(81.82, abs=0.1)
    baseline = report["baseline"]
    assert (
        baseline["savings_without_battery_contribution"]
        == baseline["savings"] - baseline["battery_contribution"]
    )


def test_battery_score_uses_benchmark_when_above_floor():
    actual = {
        "status": "ok",
        "value": 27,
        "charge_cost": 0,
        "grid_charge_kwh": 0,
        "inventory_change_kwh": 0,
        "gross_discharge_value": 27,
        "round_trip_efficiency_pct": None,
    }
    with (
        patch(
            "custom_components.energyadvisor.performance.battery_value",
            return_value=actual,
        ),
        patch(
            "custom_components.energyadvisor.performance.hindsight_benchmark",
            return_value={"status": "ok", "value": 30},
        ),
    ):
        report = evaluate_day(evidence(), EvaluationSettings())
    assert report["battery"]["score_scale"] == 30
    assert report["component_scores"]["battery"] == pytest.approx(90)


def test_negative_inventory_uses_average_price_and_charge_losses():
    slots = tuple(
        replace(s, cost=2.623, soc_start=50, soc_end=30) for s in evidence().slots
    )
    report = evaluate_day(evidence(slots=slots), EvaluationSettings())
    assert report["battery"]["inventory_value_sek"] == pytest.approx(-8.295, abs=0.01)


def test_price_opportunities_and_fallback():
    slots = (slot(0, cost=1, imported=2), slot(1, cost=5, imported=0))
    result = price_capture(
        slots, {"value_including_inventory": 6}, {"energy_kwh": 2, "optimal_cost": 4}
    )
    assert result["savings"] == 4
    assert result["battery_opportunity"] == 6
    assert result["heater_opportunity"] == 2
    assert result["achievable"] == 8
    assert result["score"] == 75
    report = evaluate_day(evidence(slots=(slot(load=None),)), EvaluationSettings())
    assert "price_score_fallback" in report["flags"]


def test_heater_can_use_additional_max_power_capacity():
    settings = EvaluationSettings(heater_avg_kw=1, heater_max_kw=2)
    result = heater_cost((slot(heater=0.4),), settings)
    assert result["status"] == "ok"
    assert result["above_average_power"]
    assert result["optimal_cost"] == pytest.approx(0.4)
    assert (
        heater_cost((slot(heater=0.6),), settings)["status"]
        == "energy_exceeds_rated_capacity"
    )


def test_overload_cap_uses_configured_seconds():
    data = evidence()
    series = dict(data.series)
    series["phase_1"] = (Interval(START, START + 59, 21), Interval(START + 59, END, 10))
    settings = EvaluationSettings(
        price_weight=0, battery_weight=0, heater_weight=0, control_weight=100
    )
    assert evaluate_day(replace(data, series=series), settings)["score"] == 50
    assert (
        evaluate_day(
            replace(data, series=series), replace(settings, overload_cap_seconds=60)
        )["score"]
        == 100
    )
    series["phase_1"] = (
        Interval(START, START + 40, 21),
        Interval(START + 40, END, 10),
    )
    series["phase_2"] = (
        Interval(START, START + 40, 10),
        Interval(START + 40, START + 80, 21),
        Interval(START + 80, END, 10),
    )
    assert (
        evaluate_day(
            replace(data, series=series), replace(settings, overload_cap_seconds=60)
        )["score"]
        == 100
    )


def test_churn_penalizes_repeated_and_reverted_requests():
    writes = [
        {
            "kind": "request",
            "entity": f"number.repeat{i}",
            "time": START + i,
            "old": 0,
            "value": 0,
        }
        for i in range(150)
    ]
    for i in range(2):
        writes += [
            {
                "kind": "request",
                "entity": f"number.revert{i}",
                "time": START + 200,
                "old": 0,
                "value": 1,
            },
            {
                "kind": "request",
                "entity": f"number.revert{i}",
                "time": START + 201,
                "old": 1,
                "value": 0,
            },
        ]
    writes += [
        {
            "kind": "request",
            "entity": f"number.other{i}",
            "time": START + 300,
            "old": 0,
            "value": 1,
        }
        for i in range(6)
    ]
    result = churn_metrics(tuple(writes), START, END)
    assert result["writes"] == 160
    assert result["reverted_within_15_minutes"] == 2
    assert result["score"] == pytest.approx(51.9, abs=0.1)


def test_heater_runs_filter_wholly_outside_day():
    plan = {
        "id": "p",
        "start": START,
        "end": END + 7200,
        "required_hours": 1,
        "slots": [
            {"start": END - 900, "end": END + 900},
            {"start": END + 1800, "end": END + 2700},
        ],
    }
    runs = heater_runs(evidence(heater_plans=(plan,)), EvaluationSettings())["runs"]
    assert len(runs) == 1
    assert runs[0]["start"] == END - 900
    assert runs[0]["end"] == END + 900


def test_cross_midnight_heater_run_counts_only_observed_day():
    plan = {
        "id": "p",
        "start": START,
        "end": END + 3600,
        "required_hours": 1,
        "slots": [{"start": END - 900, "end": END + 900}],
    }
    data = evidence(
        heater_plans=(plan,),
        series={
            "heater_switch": (Interval(END - 900, END + 900, "on"),),
            "heater_power": (Interval(END - 900, END + 900, 1200),),
        },
    )
    run = heater_runs(data, EvaluationSettings())["runs"][0]
    assert run["end"] == END + 900
    assert run["heating_minutes"] == 15


def test_observer_before_day_excludes_churn_and_missing_plan_is_explicit():
    data = evidence(
        coverage={"write_capture": {"coverage": 0, "required": True}},
        observer_first_seen=END,
    )
    settings = EvaluationSettings(
        price_weight=0, battery_weight=0, heater_weight=0, control_weight=100
    )
    report = evaluate_day(data, settings)
    assert report["status"] == "ok"
    assert report["component_scores"]["control"] == 100
    data = replace(data, coverage={"battery_plan": {"coverage": 0, "required": True}})
    report = evaluate_day(data, settings)
    assert "missing_battery_plan" in report["exclusions"]


def test_archive_roundtrip_and_formula_version_aggregate():
    data = evidence(
        series={
            "heater_power": (Interval(START, END, 1200, {"cause": "manual"}, "ctx"),)
        }
    )
    assert DayEvidence.from_dict(data.to_dict()) == data
    report = evaluate_day(evidence(), EvaluationSettings())
    older = dict(report, date=(DAY - timedelta(days=1)).isoformat(), formula_version=1)
    aggregate = aggregate_days({report["date"]: report, older["date"]: older}, DAY, 7)
    assert aggregate["formula_versions"] == {str(FORMULA_VERSION): 1, "1": 1}
    assert "mixed_formula_versions" in aggregate["flags"]


def test_empty_long_term_buckets_do_not_bridge_history_gaps():
    assert (
        statistic_intervals(
            [{"start": START, "sum": 1}, {"start": START + 7200, "sum": 3}], 3600, 1
        )
        == ()
    )


def test_rolling_window_excludes_missing_days_without_averaging_ratios():
    settings = EvaluationSettings(battery_weight=0)
    report = evaluate_day(evidence(), settings)
    aggregate = aggregate_days({DAY.isoformat(): report}, DAY, 7)
    assert aggregate["included_days"] == 1
    assert aggregate["excluded_days"] == 6
    assert aggregate["score"] == report["score"]


@pytest.mark.asyncio
async def test_evaluate_service_uses_actual_domain_and_selected_entry():
    coordinator = SimpleNamespace(
        async_evaluate=AsyncMock(return_value={"date": DAY.isoformat()})
    )
    hass = MagicMock()
    hass.services.has_service.return_value = False
    hass.data = {
        "energyadvisor": {"test": SimpleNamespace(performance_coordinator=coordinator)}
    }
    async_setup_performance_service(hass)
    args = hass.services.async_register.call_args
    assert args.args[:2] == ("energyadvisor", "evaluate")
    response = await args.args[2](
        SimpleNamespace(data={"date": DAY, "entry_id": "test"})
    )
    coordinator.async_evaluate.assert_awaited_once_with(DAY)
    assert response == {"date": DAY.isoformat()}


@pytest.mark.asyncio
async def test_all_archived_requires_rescore_only():
    from homeassistant.exceptions import ServiceValidationError

    coordinator = SimpleNamespace(
        async_rescore_all=AsyncMock(return_value={"days_queued": 3})
    )
    hass = MagicMock()
    hass.services.has_service.return_value = False
    hass.data = {
        "energyadvisor": {"test": SimpleNamespace(performance_coordinator=coordinator)}
    }
    async_setup_performance_service(hass)
    handler = hass.services.async_register.call_args.args[2]
    with pytest.raises(ServiceValidationError, match="requires rescore_only"):
        await handler(SimpleNamespace(data={"all_archived": True}))
    response = await handler(
        SimpleNamespace(data={"all_archived": True, "rescore_only": True})
    )
    assert response == {"days_queued": 3}
    coordinator.async_rescore_all.assert_awaited_once()


@pytest.mark.asyncio
async def test_observer_counts_requests_but_does_not_call_control_services(hass):
    from homeassistant.core import Event

    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    price = SimpleNamespace(rates=[], currency="SEK")
    battery = SimpleNamespace(available=False)
    heater = SimpleNamespace()
    entry = SimpleNamespace(options={}, entry_id="test")
    coordinator = PerformanceCoordinator(
        hass,
        entry,
        price,
        battery,
        heater,
        SimpleNamespace(entity_id="sensor.diagnostics"),
    )
    hass.states.async_set("number.batteries_maximum_charging_power", 0)
    event = Event(
        "call_service",
        {
            "domain": "number",
            "service": "set_value",
            "service_data": {
                "entity_id": "number.batteries_maximum_charging_power",
                "value": 5000,
            },
        },
    )
    with patch(
        "homeassistant.core.ServiceRegistry.async_call", new=AsyncMock()
    ) as service:
        coordinator._service_called(event)
        assert coordinator._state["writes"][0]["value"] == 5000
        service.assert_not_called()
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_performance_options_never_change_existing_planner_settings():
    from custom_components.energyadvisor.config_flow import (
        EnergyAdvisorOptionFlowHandler,
    )

    flow = EnergyAdvisorOptionFlowHandler()
    flow.current_options = {"battery_capacity_kwh": 15, "battery_min_soc_pct": 5}
    await flow.async_step_performance_settings(
        {
            "performance_capacity_kwh": 20,
            "performance_min_soc": 10,
        }
    )
    assert flow.current_options["battery_capacity_kwh"] == 15
    assert flow.current_options["battery_min_soc_pct"] == 5
    assert flow.current_options["performance_capacity_kwh"] == 20


@pytest.mark.parametrize("legacy_enabled", [None, False, True])
@pytest.mark.asyncio
async def test_platform_always_starts_performance_and_registers_sensors(legacy_enabled):
    from custom_components.energyadvisor.sensor.performance import PerformanceSensor
    from tests.test_debug_mode import _entry, _hass, setup_sensor_platform

    hass = _hass()
    entry = _entry()
    if legacy_enabled is not None:
        entry.options["performance_enabled"] = legacy_enabled
    entities = await setup_sensor_platform(hass, entry)

    coordinator = entry.runtime_data.performance_coordinator
    assert coordinator is not None
    sensors = [entity for entity in entities if isinstance(entity, PerformanceSensor)]
    assert len(sensors) == 1
    assert all(sensor.coordinator is coordinator for sensor in sensors)


def test_performance_settings_have_no_enable_switch():
    schema = settings_schema({"performance_enabled": False})
    assert "performance_enabled" not in {str(key) for key in schema.schema}


def test_heater_power_precedence_and_unconfigured_fallback():
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    entry = SimpleNamespace(options={"water_heater_power_w": 3000}, entry_id="test")
    diagnostics = SimpleNamespace(
        extra_state_attributes={
            "average_heating_power_w": 1650,
            "max_heating_power_w": 2100,
            "power_model_status": "learned",
        }
    )
    coordinator = PerformanceCoordinator(
        MagicMock(), entry, MagicMock(), MagicMock(), MagicMock(), diagnostics
    )
    settings = coordinator._evaluation_settings()
    assert (
        settings.heater_avg_kw,
        settings.heater_max_kw,
        settings.heater_power_source,
    ) == (1.65, 2.1, "learned")
    entry.options["performance_heater_kw"] = 2.5
    settings = coordinator._evaluation_settings()
    assert (
        settings.heater_avg_kw,
        settings.heater_max_kw,
        settings.heater_power_source,
    ) == (2.5, 2.5, "performance_heater_kw")
    entry.options.pop("performance_heater_kw")
    diagnostics.extra_state_attributes["power_model_status"] = (
        "fallback_insufficient_heating_time"
    )
    assert coordinator._evaluation_settings().heater_avg_kw == 3
    entry.options["water_heater_power_w"] = None
    assert coordinator._evaluation_settings().heater_avg_kw == 3


@pytest.mark.parametrize("score", [73.0, None])
def test_performance_sensor_exposes_overall_score_and_keeps_details_in_attributes(
    score,
):
    from homeassistant.components.sensor import SensorStateClass
    from homeassistant.helpers.entity import EntityCategory

    from custom_components.energyadvisor.sensor.performance import (
        PerformanceSensor,
    )

    report = evaluate_day(evidence(), EvaluationSettings())
    report["score"] = score
    report["battery"]["capture_ratio_pct"] = 42.0
    report["battery"]["round_trip_efficiency_pct"] = 89.0
    if score is None:
        report["status"] = "insufficient_data"
        report["missing_required"] = ["write_capture"]
    coordinator = MagicMock()
    coordinator.data = {
        "yesterday": report,
        "rolling_7_days": {"score": 65},
        "rolling_30_days": {"score": 70},
    }
    entry = SimpleNamespace(unique_id="test", options={})
    sensor = PerformanceSensor(coordinator, entry, {})
    assert sensor.native_value == score
    assert sensor.state_class == SensorStateClass.MEASUREMENT
    assert sensor.entity_category == EntityCategory.DIAGNOSTIC
    assert sensor.native_unit_of_measurement == "%"
    assert sensor.entity_id == "sensor.energy_advisor_performance"
    assert sensor.unique_id == "test_performance"
    attributes = sensor.extra_state_attributes
    assert attributes["yesterday"] == report
    assert attributes["status"] == report["status"]
    assert attributes["missing_required"] == report["missing_required"]
    assert attributes["rolling_7_days"] == coordinator.data["rolling_7_days"]
    assert attributes["rolling_30_days"] == coordinator.data["rolling_30_days"]


def test_performance_sensor_before_first_evaluation():
    from custom_components.energyadvisor.sensor.performance import PerformanceSensor

    coordinator = MagicMock(data=None)
    sensor = PerformanceSensor(coordinator, SimpleNamespace(unique_id="test"), {})
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["status"] == "not_evaluated"
    assert sensor.extra_state_attributes["missing_required"] == []


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.asyncio
async def test_startup_backfills_missing_and_incomplete_days_newest_first(
    hass, freezer, existing
):
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    freezer.move_to("2026-11-29T12:00:00+00:00")
    yesterday = date(2026, 11, 28)
    coordinator = PerformanceCoordinator(
        hass,
        SimpleNamespace(options={}, entry_id="test"),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        None,
    )
    if existing:
        coordinator._state["results"] = {
            # Yesterday must be refreshed even if an earlier run succeeded.
            yesterday.isoformat(): {"status": "ok"},
            (yesterday - timedelta(days=1)).isoformat(): {"status": "ok"},
            (yesterday - timedelta(days=2)).isoformat(): {
                "status": "insufficient_data"
            },
            # Reports outside the rolling window remain untouched.
            (yesterday - timedelta(days=30)).isoformat(): {"status": "ok"},
        }
    coordinator._scheduled_evaluate = AsyncMock()
    with patch(
        "custom_components.energyadvisor.coordinators.performance_coordinator.asyncio.sleep",
        new_callable=AsyncMock,
    ) as sleep:
        await coordinator._catch_up()
    sleep.assert_awaited_once_with(30)
    assert [
        call.args[0] for call in coordinator._scheduled_evaluate.await_args_list
    ] == [
        yesterday - timedelta(days=offset)
        for offset in range(30)
        if not existing or offset != 1
    ]
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_startup_backfill_stops_between_days_when_unloading(hass):
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    coordinator = PerformanceCoordinator(
        hass,
        SimpleNamespace(options={}, entry_id="test"),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        None,
    )

    async def stop_after_first(_day):
        coordinator._stopping = True

    coordinator._scheduled_evaluate = AsyncMock(side_effect=stop_after_first)
    with patch(
        "custom_components.energyadvisor.coordinators.performance_coordinator.asyncio.sleep",
        new_callable=AsyncMock,
    ):
        await coordinator._catch_up()
    coordinator._scheduled_evaluate.assert_awaited_once()
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_performance_sensor_registers_with_initial_update_and_receives_reports(
    hass, freezer
):
    from homeassistant.helpers.entity_component import EntityComponent
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )
    from custom_components.energyadvisor.sensor.performance import PerformanceSensor

    freezer.move_to("2026-11-28T12:00:00+00:00")
    entry = MockConfigEntry(domain="energyadvisor", unique_id="test")
    entry.add_to_hass(hass)
    coordinator = PerformanceCoordinator(
        hass, entry, SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), None
    )
    coordinator._publish()
    sensor = PerformanceSensor(coordinator, entry, {})
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)

    await component.async_add_entities([sensor], update_before_add=True)
    state = hass.states.get("sensor.energy_advisor_performance")
    assert state is not None
    assert state.state == "unknown"
    assert state.attributes["status"] == "not_evaluated"

    # Generic entity refreshes must not invoke a nonexistent polling method.
    await sensor.async_update()
    report = evaluate_day(evidence(), EvaluationSettings())
    report["score"] = 73.0
    coordinator._state["results"][DAY.isoformat()] = report
    coordinator._publish()
    await hass.async_block_till_done()
    state = hass.states.get(sensor.entity_id)
    assert state.state == "73.0"
    assert state.attributes["yesterday"] == report

    await component.async_remove_entity(sensor.entity_id)
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_every_performance_sensor_survives_an_initial_update(hass, caplog):
    """The platform adds its sensors with update_before_add=True.

    HA drops an entity whose initial update raises, which once left the
    first statistic sensor (daily savings) out of the registry for good.
    """
    from homeassistant.helpers.entity_component import EntityComponent
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )
    from custom_components.energyadvisor.sensor.performance import (
        STATISTICS,
        PerformanceBatteryEfficiencySensor,
        PerformanceSensor,
        PerformanceStatisticSensor,
    )

    entry = MockConfigEntry(domain="energyadvisor", unique_id="test")
    entry.add_to_hass(hass)
    coordinator = PerformanceCoordinator(
        hass, entry, SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), None
    )
    coordinator._publish()
    sensors = [
        PerformanceSensor(coordinator, entry, {}),
        *(
            PerformanceStatisticSensor(coordinator, entry, {}, definition)
            for definition in STATISTICS
        ),
        PerformanceBatteryEfficiencySensor(coordinator, entry, {}),
    ]
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)

    await component.async_add_entities(sensors, update_before_add=True)
    await hass.async_block_till_done()

    assert "Error on device update" not in caplog.text
    for sensor in sensors:
        assert sensor.entity_id is not None
        assert hass.states.get(sensor.entity_id) is not None, sensor.unique_id

    for sensor in sensors:
        await component.async_remove_entity(sensor.entity_id)
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_observer_setup_and_unload_leave_existing_sensor_values_untouched(hass):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )
    from custom_components.energyadvisor.sensor.batterychargemodesensor import (
        BatteryChargeModeSensor,
    )
    from custom_components.energyadvisor.sensor.price import PriceSensor
    from custom_components.energyadvisor.sensor.waterheaterschedulesensor import (
        WaterHeaterScheduleSensor,
    )

    entry = MockConfigEntry(domain="energyadvisor", options={"currency": "SEK"})
    price = PriceSensor(hass, entry, {})
    battery = BatteryChargeModeSensor(hass, entry, {}, price)
    heater = WaterHeaterScheduleSensor(hass, entry, {}, price)
    before = (price.state, battery.state, heater.is_on)
    coordinator = PerformanceCoordinator(
        hass,
        entry,
        price,
        battery,
        heater,
        SimpleNamespace(entity_id="sensor.diagnostics"),
    )
    with patch(
        "homeassistant.core.ServiceRegistry.async_call", new=AsyncMock()
    ) as service:
        await coordinator.async_setup()
        assert (price.state, battery.state, heater.is_on) == before
        assert coordinator._capture_plans in price._update_listeners
        await coordinator.async_shutdown()
        service.assert_not_called()
    assert coordinator._capture_plans not in price._update_listeners
    assert coordinator._capture_plans not in battery._update_listeners
    assert coordinator._capture_plans not in heater._update_listeners


@pytest.mark.asyncio
async def test_archive_rescores_without_recorder_and_reports_missing_archive(hass):
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    _, recorder, journal = complete_recorder_day()
    for row in recorder["readings"]["charge"][1:]:
        row["state"] = "1"
    await hass.config.async_set_time_zone("Europe/Stockholm")
    entry = SimpleNamespace(options={}, entry_id="test")
    coordinator = PerformanceCoordinator(
        hass,
        entry,
        SimpleNamespace(entity_id="sensor.price", currency="SEK"),
        SimpleNamespace(entity_id="sensor.plan"),
        SimpleNamespace(entity_id="binary_sensor.heater"),
        SimpleNamespace(entity_id="sensor.diagnostics"),
    )
    coordinator._state.update(journal)
    coordinator._store = SimpleNamespace(
        async_save=AsyncMock(), async_delay_save=MagicMock()
    )
    coordinator._evidence_store = SimpleNamespace(
        async_save=AsyncMock(), async_delay_save=MagicMock()
    )
    now = datetime(2026, 11, 28, 12, tzinfo=ZoneInfo("Europe/Stockholm"))
    recorder_instance = SimpleNamespace(
        async_add_executor_job=AsyncMock(return_value=recorder)
    )
    with (
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.dt_util.now",
            return_value=now,
        ),
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.get_instance",
            return_value=recorder_instance,
        ),
    ):
        original = await coordinator.async_evaluate(DAY)
        assert DAY.isoformat() in coordinator._archives
        assert original["source"] == "recorder"
    coordinator.settings = replace(
        coordinator.settings, battery_score_floor_sek_per_kwh=3
    )
    fake_hass = MagicMock()
    fake_hass.services.has_service.return_value = False
    fake_hass.data = {
        "energyadvisor": {"test": SimpleNamespace(performance_coordinator=coordinator)}
    }
    async_setup_performance_service(fake_hass)
    handler = fake_hass.services.async_register.call_args.args[2]
    with (
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.dt_util.now",
            return_value=now,
        ),
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.get_instance",
            side_effect=AssertionError("Recorder accessed"),
        ),
    ):
        rescored = await handler(
            SimpleNamespace(data={"date": DAY, "rescore_only": True})
        )
        assert rescored["source"] == "archive"
        assert (
            rescored["component_scores"]["battery"]
            > original["component_scores"]["battery"]
        )
        rescored["water_heater"]["runtime_fulfilment"] = 0.42
        coordinator.settings = replace(
            coordinator.settings,
            heating_threshold_w=coordinator.settings.heating_threshold_w + 1,
        )
        rescored = await handler(
            SimpleNamespace(data={"date": DAY, "rescore_only": True})
        )
        assert "heater_threshold_archive_mismatch" in rescored["flags"]
        assert rescored["water_heater"]["runtime_fulfilment"] == 0.42
        with pytest.raises(ServiceValidationError, match="No evidence archive"):
            await handler(
                SimpleNamespace(
                    data={"date": DAY - timedelta(days=1), "rescore_only": True}
                )
            )
        assert coordinator.last_update_success
        coordinator._archives[DAY.isoformat()]["evidence_schema_version"] = 0
        with pytest.raises(ServiceValidationError, match="archive_schema_outdated"):
            await handler(SimpleNamespace(data={"date": DAY, "rescore_only": True}))
        assert coordinator._state["results"][DAY.isoformat()] is rescored
        assert "archive_schema_outdated" in rescored["flags"]
        assert coordinator.last_update_success
    await coordinator.async_shutdown()


def test_realistic_archive_size_and_threshold_rescore():
    import json

    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    entities, recorder, journal = complete_recorder_day()
    data = build_evidence(DAY, "Europe/Stockholm", entities, recorder, journal)
    series = dict(data.series)
    for phase in ("phase_1", "phase_2", "phase_3"):
        series[phase] = tuple(
            Interval(START + i * 300, START + (i + 1) * 300, 13 + i % 10 / 10)
            for i in range(288)
        )
    series["heater_power"] = tuple(
        Interval(START + i * 300, START + (i + 1) * 300, 1250 if i % 12 < 4 else 0)
        for i in range(288)
    )
    data = replace(data, series=series)
    settings = EvaluationSettings()
    original = evaluate_day(data, settings)
    archive = PerformanceCoordinator._archive_evidence(None, data, original, settings)
    encoded = json.dumps(archive, separators=(",", ":"), ensure_ascii=False).encode()
    assert len(encoded) < 50_000
    restored = DayEvidence.from_dict(archive)
    assert restored.to_dict() == archive
    changed = evaluate_day(
        restored, replace(settings, main_fuse_a=11, phase_margin_a=1)
    )
    assert "phase_threshold_below_archive_floor" in changed["flags"]
    assert changed["safety"] == original["safety"]


def test_classified_heater_archive_rescores_and_flags_threshold_changes():
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    series = dict(evidence().series)
    series["heater_switch"] = (Interval(START, START + 3600, "on"),)
    series["heater_auto"] = (Interval(START, START + 3600, "on"),)
    series["heater_power"] = tuple(
        Interval(
            START + i * 60,
            START + (i + 1) * 60,
            1250 + i if i < 30 else 50 + i,
        )
        for i in range(60)
    )
    plan = {
        "id": "p",
        "start": START,
        "end": START + 3600,
        "required_hours": 1,
        "slots": [{"start": START, "end": START + 3600}],
    }
    data = evidence(series=series, heater_plans=(plan,))
    settings = EvaluationSettings()
    original = evaluate_day(data, settings)
    archive = PerformanceCoordinator._archive_evidence(None, data, original, settings)
    restored = DayEvidence.from_dict(archive)
    assert len(restored.series["heater_power"]) == 2
    same = evaluate_day(restored, settings)
    assert same["water_heater"]["runs"] == original["water_heater"]["runs"]
    assert (
        same["water_heater"]["runtime_fulfilment"]
        == original["water_heater"]["runtime_fulfilment"]
    )
    changed = evaluate_day(restored, replace(settings, heating_threshold_w=1400))
    assert "heater_threshold_archive_mismatch" in changed["flags"]
    assert changed["water_heater"]["runs"] == original["water_heater"]["runs"]
    assert (
        changed["water_heater"]["runtime_fulfilment"]
        == original["water_heater"]["runtime_fulfilment"]
    )


def test_heater_runs_do_not_scan_each_series_for_each_boundary():
    power = tuple(
        Interval(START + i, START + i + 1, 1200 + i % 2) for i in range(10_000)
    )
    plan = {
        "id": "p",
        "start": START,
        "end": START + 10_000,
        "required_hours": 1,
        "slots": [{"start": START, "end": START + 10_000}],
    }
    data = evidence(
        heater_plans=(plan,),
        series={
            "heater_switch": (Interval(START, START + 10_000, "on"),),
            "heater_power": power,
        },
    )
    with patch(
        "custom_components.energyadvisor.performance.value_at",
        side_effect=AssertionError("linear search should not be used"),
    ):
        result = heater_runs(data, EvaluationSettings())
    assert result["runs"][0]["heating_minutes"] == pytest.approx(10_000 / 60)


def test_version_one_evidence_remains_readable():
    data = replace(evidence(), evidence_schema_version=1)
    archive = data.to_dict()
    assert DayEvidence.from_dict(archive) == data
    assert (
        evaluate_day(DayEvidence.from_dict(archive), EvaluationSettings())[
            "evidence_schema_version"
        ]
        == 1
    )


def test_compressed_evidence_roundtrips_exactly():
    rows = tuple(
        Interval(START + i * 0.125, START + (i + 1) * 0.125, 1200.0 + i / 7)
        for i in range(500)
    )
    data = evidence(series={"heater_power": rows})
    archive = data.to_dict()
    assert archive["series"]["heater_power"]["encoding"] == "zlib-json"
    assert DayEvidence.from_dict(archive) == data
    archive["series"]["heater_power"]["data"] = "not-valid-base64!"
    with pytest.raises(ValueError, match="Invalid compressed evidence"):
        DayEvidence.from_dict(archive)


@pytest.mark.asyncio
async def test_empty_recorder_classifies_unrecoverable_with_retention_reason(hass):
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    entry = SimpleNamespace(options={}, entry_id="test")
    coordinator = PerformanceCoordinator(
        hass,
        entry,
        SimpleNamespace(entity_id="sensor.price", currency="SEK"),
        SimpleNamespace(entity_id="sensor.plan"),
        SimpleNamespace(entity_id="binary_sensor.heater"),
        SimpleNamespace(entity_id="sensor.diagnostics"),
    )
    coordinator._store = SimpleNamespace(
        async_save=AsyncMock(), async_delay_save=MagicMock()
    )
    coordinator._evidence_store = SimpleNamespace(
        async_save=AsyncMock(), async_delay_save=MagicMock()
    )
    recorder = SimpleNamespace(
        keep_days=10, async_add_executor_job=AsyncMock(return_value={})
    )
    now = datetime(2026, 12, 20, 12, tzinfo=ZoneInfo("Europe/Stockholm"))
    with (
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.dt_util.now",
            return_value=now,
        ),
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.get_instance",
            return_value=recorder,
        ),
    ):
        result = await coordinator.async_evaluate(DAY)
        assert result["status"] == "unrecoverable"
        assert "outside_recorder_retention" in result["exclusions"]
        assert DAY.isoformat() not in coordinator._archives
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_startup_rescores_old_formula_from_archive(hass):
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    await hass.config.async_set_time_zone("Europe/Stockholm")
    coordinator = PerformanceCoordinator(
        hass,
        SimpleNamespace(options={}, entry_id="test"),
        SimpleNamespace(entity_id="sensor.price", currency="SEK"),
        SimpleNamespace(entity_id="sensor.plan"),
        SimpleNamespace(entity_id="binary_sensor.heater"),
        SimpleNamespace(entity_id="sensor.diagnostics"),
    )
    data = evidence()
    report = evaluate_day(data, EvaluationSettings())
    report["formula_version"] = 1
    coordinator._state["results"][DAY.isoformat()] = report
    coordinator._archives[DAY.isoformat()] = data.to_dict()
    coordinator._store = SimpleNamespace(
        async_save=AsyncMock(), async_delay_save=MagicMock()
    )
    coordinator._evidence_store = SimpleNamespace(
        async_save=AsyncMock(), async_delay_save=MagicMock()
    )
    now = datetime(2026, 11, 28, 12, tzinfo=ZoneInfo("Europe/Stockholm"))
    with (
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.dt_util.now",
            return_value=now,
        ),
        patch(
            "custom_components.energyadvisor.coordinators.performance_coordinator.get_instance",
            side_effect=AssertionError("Recorder accessed"),
        ),
    ):
        await coordinator._rescore_outdated()
    updated = coordinator._state["results"][DAY.isoformat()]
    assert updated["formula_version"] == FORMULA_VERSION
    assert updated["source"] == "archive"
    await coordinator.async_shutdown()


def test_partial_capture_uses_observed_portion_only():
    entities, recorder, journal = complete_recorder_day()
    journal["observer_first_seen"] = START + 12 * 3600
    journal["capture_segments"] = [[START + 12 * 3600, END]]
    data = build_evidence(DAY, "Europe/Stockholm", entities, recorder, journal)
    assert data.coverage["write_capture"]["coverage"] == 1
    assert "partial_write_capture" in evaluate_day(data, EvaluationSettings())["flags"]


def test_split_power_energy_counts_both_directions_within_a_slot():
    series = (
        Interval(START, START + 450, 4000.0),
        Interval(START + 450, START + 900, -2000.0),
    )
    charged, discharged = split_power_energy(series, START, START + 900)
    assert charged == pytest.approx(0.5)
    assert discharged == pytest.approx(0.25)


def test_split_power_energy_needs_coverage_and_scales_the_known_part():
    assert split_power_energy(
        (Interval(START, START + 800, 1000.0),), START, START + 900
    ) == (None, None)
    charged, discharged = split_power_energy(
        (
            Interval(START, START + 850, 1000.0),
            Interval(START + 850, START + 900, None),
        ),
        START,
        START + 900,
    )
    assert charged == pytest.approx(0.25)
    assert discharged == 0


def test_battery_flows_prefer_the_split_and_fall_back_to_mean_power():
    slots = (
        slot(0, power_w=0.0, battery_in_kwh=0.5, battery_out_kwh=0.25),
        slot(1, power_w=-2000.0),
    )
    assert battery_flows(slots) == pytest.approx((0.5, 0.75))
    assert battery_flows((slot(0), slot(1, power_w=None))) is None


def test_battery_value_measures_loss_and_efficiency_from_battery_power():
    slots = (
        slot(0, charged=1, power_w=4000.0, soc_start=5.0, soc_end=10.0),
        slot(1, cost=3, discharged=0.9, power_w=-3200.0, soc_start=10.0, soc_end=5.0),
    )
    result = battery_value(slots, EvaluationSettings(capacity_kwh=15, efficiency=1))
    assert result["power_charged_kwh"] == pytest.approx(1.0)
    assert result["power_discharged_kwh"] == pytest.approx(0.8)
    assert result["loss_kwh"] == pytest.approx(0.2)
    assert result["round_trip_efficiency_pct"] == pytest.approx(80)
    assert result["counter_round_trip_efficiency_pct"] == pytest.approx(90)
    assert result["efficiency_source"] == "battery_power"


def test_battery_value_falls_back_to_counters_without_power_charging():
    result = battery_value(
        (slot(0, charged=1, load=1), slot(1, cost=3, discharged=1, load=1)),
        EvaluationSettings(efficiency=1),
    )
    assert result["round_trip_efficiency_pct"] == 100
    assert result["efficiency_source"] == "energy_counters"


def test_efficiency_fit_separates_standby_from_per_kwh_loss():
    share, standby_kw = 0.06, 0.075
    days = [
        (share * t + standby_kw * 24, t, 24.0) for t in (4, 10, 20, 30, 15, 25, 8, 35)
    ]
    fit = efficiency_fit(days, 14.25)
    assert fit["method"] == "standby_split"
    assert fit["standby_w"] == pytest.approx(75)
    assert fit["loss_share_per_kwh"] == pytest.approx(share)
    assert fit["round_trip_efficiency_pct"] == pytest.approx(100 * 0.94 / 1.06)
    assert fit["reliable"]
    assert fit["suggested_planner_efficiency_pct"] == 89


def test_efficiency_fit_without_variation_treats_all_loss_per_kwh():
    fit = efficiency_fit([(2.0, 20.0, 24.0), (2.0, 20.0, 24.0)], 14.25)
    assert fit["method"] == "throughput_only"
    assert fit["standby_w"] == 0
    assert fit["loss_share_per_kwh"] == pytest.approx(0.1)
    assert not fit["reliable"]
    assert fit["suggested_planner_efficiency_pct"] is None


def test_efficiency_fit_rejects_negative_standby_and_needs_cycles():
    days = [(0.2 * t - 0.01 * 24, t, 24.0) for t in (5, 10, 15, 20, 25, 30, 35)]
    fit = efficiency_fit(days, 14.25)
    assert fit["method"] == "throughput_only"
    assert fit["standby_w"] == 0
    few_cycles = efficiency_fit([(0.5, 2.0, 24.0 + i % 2) for i in range(10)], 14.25)
    assert few_cycles["equivalent_full_cycles"] < 2
    assert not few_cycles["reliable"]
    assert efficiency_fit([], 14.25)["round_trip_efficiency_pct"] is None


def test_rolling_aggregate_publishes_the_efficiency_fit():
    reports = {}
    for offset, power in enumerate((2000.0, 3000.0, 4000.0)):
        slots = tuple(
            slot(
                i,
                power_w=power if i < 16 else (-power * 0.8 if i < 32 else 0.0),
                soc_start=5.0,
                soc_end=5.0,
            )
            for i in range(96)
        )
        report = evaluate_day(evidence(slots=slots), EvaluationSettings())
        day = (DAY - timedelta(days=offset)).isoformat()
        reports[day] = dict(report, date=day)
    fit = aggregate_days(reports, DAY, 30)["battery_efficiency"]
    assert fit["days"] == 3
    assert fit["loss_share_per_kwh"] == pytest.approx(0.2 / 1.8)
    assert fit["round_trip_efficiency_pct"] == pytest.approx(80)
    assert not fit["reliable"]


def test_archived_slots_without_power_split_still_decode():
    data = evidence()
    archive = data.to_dict()
    archive["slots"] = [row[:-2] for row in archive["slots"]]
    restored = DayEvidence.from_dict(archive)
    assert restored.slots[0].battery_in_kwh is None
    assert battery_flows(restored.slots) == (0.0, 0.0)


def test_battery_efficiency_sensor_reads_the_rolling_fit():
    from custom_components.energyadvisor.sensor.performance import (
        PerformanceBatteryEfficiencySensor,
    )

    coordinator = SimpleNamespace(
        data={
            "rolling_30_days": {
                "battery_efficiency": {
                    "round_trip_efficiency_pct": 88.5,
                    "standby_w": 76.0,
                    "reliable": True,
                    "suggested_planner_efficiency_pct": 89,
                }
            }
        }
    )
    sensor = PerformanceBatteryEfficiencySensor.__new__(
        PerformanceBatteryEfficiencySensor
    )
    sensor.coordinator = coordinator
    assert sensor.native_value == 88.5
    attributes = sensor.extra_state_attributes
    assert attributes["standby_w"] == 76.0
    assert attributes["suggested_planner_efficiency_pct"] == 89
    sensor.coordinator = SimpleNamespace(data=None)
    assert sensor.native_value is None


@pytest.mark.asyncio
async def test_unexpected_error_on_one_day_does_not_stop_the_others(hass, freezer):
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        FORMULA_VERSION,
        PerformanceCoordinator,
    )

    freezer.move_to("2026-11-29T12:00:00+00:00")
    coordinator = PerformanceCoordinator(
        hass,
        SimpleNamespace(options={}, entry_id="test"),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        None,
    )
    days = ["2026-11-01", "2026-11-02", "2026-11-03"]
    coordinator._archives = {day: {} for day in days}
    coordinator._state["results"] = {
        day: {"formula_version": FORMULA_VERSION - 1} for day in days
    }
    evaluated = []

    async def evaluate(day, **_kwargs):
        evaluated.append(day)
        if len(evaluated) == 1:
            raise KeyError("damaged archive")
        return {"status": "ok"}

    coordinator.async_evaluate = evaluate
    await coordinator._rescore_outdated()
    assert len(evaluated) == 3

    evaluated.clear()
    with patch(
        "custom_components.energyadvisor.coordinators.performance_coordinator.asyncio.sleep",
        new_callable=AsyncMock,
    ):
        coordinator._rescore_outdated = AsyncMock()
        await coordinator._catch_up()
    assert len(evaluated) >= 30  # every day of the window, despite the first error
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_heartbeat_and_unrelated_automations_do_not_rewrite_the_store(hass):
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )

    coordinator = PerformanceCoordinator(
        hass,
        SimpleNamespace(options={}, entry_id="test"),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        None,
    )
    coordinator._capture_plans = MagicMock()
    coordinator._store = MagicMock(async_save=AsyncMock())
    start = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    for minute in range(30):
        coordinator._heartbeat(start + timedelta(minutes=minute))
    delays = {
        call.args[1] for call in coordinator._store.async_delay_save.call_args_list
    }
    assert min(delays) >= 600  # minutes, not seconds

    coordinator._store.reset_mock()
    coordinator._automation_triggered(
        SimpleNamespace(
            data={"entity_id": "automation.lights"},
            context=SimpleNamespace(id="c1"),
        )
    )
    coordinator._store.async_delay_save.assert_not_called()
    await coordinator.async_shutdown()


def test_span_index_matches_a_full_scan_even_with_overlapping_rows():
    import random

    from custom_components.energyadvisor.performance import Interval, value_at
    from custom_components.energyadvisor.performance_history import (
        _SpanIndex,
        interval_mean,
    )

    rng = random.Random(7)
    rows = []
    stamp = 0.0
    for _ in range(2000):
        length = rng.choice([5.0, 30.0, 300.0, 2000.0])
        rows.append(Interval(stamp, stamp + length, rng.uniform(-5, 5)))
        stamp += rng.choice([length, length / 2, length * 2])  # overlaps and gaps
    series = tuple(rows)
    shuffled = tuple(rng.sample(rows, len(rows)))
    index = _SpanIndex()
    for _ in range(300):
        start = rng.uniform(-100, stamp + 100)
        end = start + 900
        # Sorted input sums in the same order, so results are identical.
        assert interval_mean(index.span(series, start, end), start, end) == (
            interval_mean(series, start, end)
        )
        fast, slow = (
            interval_mean(index.span(shuffled, start, end), start, end),
            interval_mean(shuffled, start, end),
        )
        assert fast[1] == pytest.approx(slow[1])
        assert (fast[0] is None) == (slow[0] is None)
        if fast[0] is not None:
            assert fast[0] == pytest.approx(slow[0])
        assert index.at(series, start) == value_at(series, start)
    assert len(index.span(series, 1000.0, 1900.0)) < 50
