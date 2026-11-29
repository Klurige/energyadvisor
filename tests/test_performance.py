"""Performance accounting, physical benchmark and evidence reconstruction."""

from dataclasses import replace
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.energyadvisor.performance import (
    ActualSlot,
    DayEvidence,
    Interval,
    aggregate_days,
    baseline_cost,
    battery_value,
    churn_metrics,
    day_bounds,
    evaluate_day,
    export_loss,
    heater_runs,
    hindsight_benchmark,
    price_capture,
)
from custom_components.energyadvisor.performance_config import (
    EvaluationSettings,
    settings_schema,
    sources_schema,
    weights_schema,
    source_entities,
)
from custom_components.energyadvisor.performance_history import (
    build_evidence,
    counter_intervals,
    statistic_intervals,
    integrate_energy,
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
    )
    assert result.returncode == 0, result.stdout + result.stderr


def slot(index=0, **changes):
    values = dict(
        start=START + index * 900,
        end=START + (index + 1) * 900,
        cost=1.0,
        credit=0.5,
        imported=0.25,
        exported=0.0,
        charged=0.0,
        discharged=0.0,
        solar=0.0,
        load=0.25,
        heater=0.0,
        soc_start=5.0,
        soc_end=5.0,
        power_w=0.0,
        mode="standby",
        target_soc=5.0,
    )
    return ActualSlot(**{**values, **changes})


def evidence(**changes):
    values = dict(
        day=DAY.isoformat(),
        timezone="Europe/Stockholm",
        slots=tuple(slot(i) for i in range(96)),
        coverage={"import": {"coverage": 1.0}},
        series={
            phase: (Interval(START, END, 10.0),)
            for phase in ("phase_1", "phase_2", "phase_3")
        },
    )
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
        slot(0, cost=1, imported=2, charged=1, load=1),
        slot(1, cost=3, imported=0, discharged=1, load=1),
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
    import voluptuous_serialize
    from homeassistant.helpers import config_validation as cv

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
        SimpleNamespace(entity_id="sensor.price", _currency="SEK"),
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
async def test_observer_counts_requests_but_does_not_call_control_services(hass):
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )
    from homeassistant.core import Event

    price = SimpleNamespace(_rates=[], _currency="SEK")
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
    from custom_components.energyadvisor.sensor import async_setup_entry
    from custom_components.energyadvisor.sensor.performance import PerformanceSensor
    from tests.test_debug_mode import _entry, _hass

    hass = _hass()
    entry = _entry()
    if legacy_enabled is not None:
        entry.options["performance_enabled"] = legacy_enabled
    add_entities = MagicMock()
    with (
        patch(
            "custom_components.energyadvisor.sensor.async_get_integration",
            new=AsyncMock(return_value=MagicMock(version="1.0")),
        ),
        patch(
            "custom_components.energyadvisor.sensor._resolve_nordpool_config_entry_id",
            return_value="nordpool_entry",
        ),
        patch("custom_components.energyadvisor.sensor.NordpoolDataCoordinator"),
        patch(
            "custom_components.energyadvisor.sensor.GridResaleCoordinator",
            autospec=True,
        ),
        patch(
            "custom_components.energyadvisor.sensor.PerformanceCoordinator.async_setup",
            new_callable=AsyncMock,
        ) as setup,
    ):
        await async_setup_entry(hass, entry, add_entities)

    setup.assert_awaited_once()
    coordinator = entry.runtime_data.performance_coordinator
    assert coordinator is not None
    sensors = [
        entity
        for entity in add_entities.call_args.args[0]
        if isinstance(entity, PerformanceSensor)
    ]
    assert len(sensors) == 1
    assert all(sensor.coordinator is coordinator for sensor in sensors)


def test_performance_settings_have_no_enable_switch():
    schema = settings_schema({"performance_enabled": False})
    assert "performance_enabled" not in {str(key) for key in schema.schema}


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
async def test_observer_setup_and_unload_leave_existing_sensor_values_untouched(hass):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )
    from custom_components.energyadvisor.sensor.price import PriceSensor
    from custom_components.energyadvisor.sensor.batterychargemodesensor import (
        BatteryChargeModeSensor,
    )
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
