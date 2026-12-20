"""Accounting, persistence and HA boundaries for the grid resale ledger."""

import asyncio
import csv
from datetime import UTC, datetime, timedelta
import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from homeassistant.core import State
from homeassistant.exceptions import ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.energyadvisor.config_flow import EnergyAdvisorOptionFlowHandler
from custom_components.energyadvisor.const import DOMAIN
from custom_components.energyadvisor.coordinators.grid_resale_coordinator import (
    GridResaleCoordinator,
)
from custom_components.energyadvisor.grid_resale import (
    CONF_RESALE_SOURCES_NEED_REVIEW,
    POWER_KEYS,
    STOCKHOLM,
    ResaleLedger,
    flows,
    migrate_resale_options,
    power_kw,
)
from custom_components.energyadvisor.grid_resale_http import GridResaleExportView
from custom_components.energyadvisor.sensor.gridresalesensor import GridResaleSensor
from custom_components.energyadvisor.services import async_setup_resale_services
from custom_components.energyadvisor.sqlite_db import SQLiteDatabase

BASE = datetime(2025, 6, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)


def values(battery=0.0, imported=0.0, exported=0.0, solar=0.0):
    return {
        "battery": battery,
        "grid_import": imported,
        "grid_export": exported,
        "solar": solar,
    }


@pytest.fixture
def ledger(tmp_path):
    instance = ResaleLedger(tmp_path / "ledger.sqlite3")
    instance.initialize()
    instance.configuration({"entities": {"battery": "sensor.battery"}})
    return instance


def add(ledger, hour, readings, start=BASE, quality="measured"):
    return ledger.record(
        start + hour * HOUR,
        start + (hour + 1) * HOUR,
        readings,
        readings or {},
        1,
        quality=quality,
    )


def test_household_use_and_solar_replenishment_do_not_consume_allowance(ledger):
    add(ledger, 0, values(battery=1, imported=2))
    add(ledger, 1, values(battery=-1))
    add(ledger, 2, values(battery=1, solar=1))
    add(ledger, 3, values(battery=-1, exported=1))
    summary = ledger.summary(BASE)
    assert summary["grid_charged_kwh"] == 1
    assert summary["eligible_export_kwh"] == 1
    assert summary["allowance_kwh"] == 0


def test_two_daily_cycles_cap_exports_and_do_not_credit_household_import(ledger):
    add(ledger, 0, values(battery=1, imported=2))
    add(ledger, 1, values(battery=-2, exported=2))
    add(ledger, 2, values(imported=3))
    add(ledger, 3, values(battery=1, imported=1))
    add(ledger, 4, values(battery=-1, exported=1))
    add(ledger, 5, values(battery=-1, exported=1))
    assert ledger.summary(BASE)["eligible_export_kwh"] == 2
    assert ledger.summary(BASE)["allowance_kwh"] == 0


def test_solar_cannot_create_allowance_or_count_as_direct_export(ledger):
    add(ledger, 0, values(battery=2, imported=1, solar=2))
    add(ledger, 1, values(battery=-1, exported=1))
    assert ledger.summary(BASE)["eligible_export_kwh"] == 0
    add(ledger, 2, values(battery=1, imported=1))
    add(ledger, 3, values(battery=-1, exported=2, solar=2))
    assert ledger.summary(BASE)["allowance_kwh"] == 1
    assert flows(values(battery=-3, exported=3, solar=1), 1) == (0, 2)


def test_swedish_year_boundary_expires_allowance_and_splits_interval(ledger):
    midnight = datetime(2026, 1, 1, tzinfo=STOCKHOLM).astimezone(UTC)
    ledger.record(
        midnight - HOUR * 2, midnight - HOUR, values(battery=2, imported=2), {}, 1
    )
    ledger.record(
        midnight - HOUR, midnight + HOUR, values(battery=-1, exported=1), {}, 1
    )
    assert ledger.summary(midnight - timedelta(seconds=1))["eligible_export_kwh"] == 1
    assert ledger.summary(midnight)["eligible_export_kwh"] == 0
    assert ledger.summary(midnight)["allowance_kwh"] == 0
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM intervals").fetchone()[0] == 3


def test_charge_crossing_new_year_is_split_between_allowances(ledger):
    midnight = datetime(2026, 1, 1, tzinfo=STOCKHOLM).astimezone(UTC)
    ledger.record(
        midnight - HOUR, midnight + HOUR, values(battery=1, imported=1), {}, 1
    )
    ledger.record(
        midnight + HOUR, midnight + HOUR * 2, values(battery=-2, exported=2), {}, 1
    )
    assert ledger.summary(midnight)["eligible_export_kwh"] == 1


def test_earlier_export_is_not_retroactively_qualified_by_later_charge(ledger):
    add(ledger, 0, values(battery=-1, exported=1))
    add(ledger, 1, values(battery=1, imported=1))
    assert ledger.summary(BASE)["eligible_export_kwh"] == 0
    assert ledger.summary(BASE)["allowance_kwh"] == 1


def test_historical_replay_is_idempotent_and_updates_later_exports(ledger):
    add(ledger, 3, values(battery=-1, exported=1))
    add(ledger, 4, values(battery=-1, exported=1))
    rows = [
        (
            BASE,
            BASE + HOUR,
            values(battery=2, imported=2),
            {"mean": 2},
            "hourly_estimate",
        ),
        (BASE + HOUR, BASE + HOUR * 2, values(battery=-1), {}, "hourly_estimate"),
    ]
    assert ledger.record_many(rows, 1, "history_hourly_estimate") == (2, 0)
    assert ledger.summary(BASE)["eligible_export_kwh"] == 2
    assert ledger.summary(BASE)["allowance_kwh"] == 0
    assert ledger.record_many(rows, 1, "history_hourly_estimate") == (0, 2)
    assert ledger.summary(BASE)["interval_count"] == 4
    reopened = ResaleLedger(ledger.path)
    reopened.initialize()
    assert reopened.summary(BASE) == ledger.summary(BASE)


def test_unsorted_history_chunk_replays_once_and_keeps_estimates_visible(ledger):
    rows = [
        (BASE + HOUR, BASE + HOUR * 2, values(battery=-1, exported=1), {}, "measured"),
        (BASE, BASE + HOUR, values(battery=1, imported=1), {}, "hourly_estimate"),
    ]
    assert ledger.record_many(rows, 1, "history_hourly_estimate") == (2, 0)
    summary = ledger.summary(BASE)
    assert summary["eligible_export_kwh"] == 1
    assert summary["estimated_interval_count"] == 1
    assert summary["allowance_kwh"] == 0


def test_partial_overlap_never_double_counts_live_intervals(ledger):
    add(ledger, 0, values(battery=1, imported=1))
    assert (
        ledger.record(
            BASE + HOUR / 2, BASE + HOUR * 2, values(battery=10, imported=10), {}, 1
        )
        == 0
    )
    assert ledger.summary(BASE)["grid_charged_kwh"] == 1


def test_raw_history_recovers_rejected_intervals_with_exportable_audit_trail(
    ledger, tmp_path
):
    add(ledger, 0, None, quality="missing_or_stale")
    add(ledger, 1, None, quality="missing_or_stale")
    add(ledger, 2, values(battery=-1, exported=1))
    corrected = ledger.configuration({"entities": {"battery": "sensor.signed"}})
    rows = [
        (
            BASE,
            BASE + HOUR,
            values(battery=2, imported=2),
            {"raw": "charging"},
            "raw_reconstruction",
        ),
        (
            BASE + HOUR,
            BASE + HOUR * 2,
            values(battery=-1, exported=1),
            {"raw": "discharging"},
            "raw_reconstruction",
        ),
    ]
    assert ledger.record_many(rows, corrected, "history_raw") == (2, 0)
    summary = ledger.summary(BASE)
    assert summary["grid_charged_kwh"] == 2
    assert summary["eligible_export_kwh"] == 2
    assert summary["allowance_kwh"] == 0
    assert summary["interval_count"] == 3
    assert ledger.record_many(rows, corrected, "history_raw") == (0, 2)
    ledger.initialize()
    assert ledger.summary(BASE) == summary
    with ledger.export_csv(tmp_path / "exports").open(
        encoding="utf-8-sig", newline=""
    ) as stream:
        exported = list(csv.DictReader(stream))
    revisions = [r for r in exported if r["record_type"] == "interval_revisions"]
    assert len(revisions) == 2
    samples = {r["id"]: r for r in exported if r["record_type"] == "samples"}
    for row in revisions:
        assert row["quality"] == "missing_or_stale"
        assert samples[row["sample_id"]]["configuration_id"] == "1"
        assert samples[row["replacement_sample_id"]]["configuration_id"] == str(
            corrected
        )


def test_raw_recovery_splits_rejected_boundaries_and_rebuilds_totals(ledger):
    add(ledger, 0, None, quality="missing_or_stale")
    rows = [
        (
            BASE + HOUR / 4,
            BASE + HOUR * 3 / 4,
            values(battery=2, imported=2),
            {},
            "raw_reconstruction",
        )
    ]
    assert ledger.record_many(rows, 1, "history_raw") == (1, 0)
    summary = ledger.summary(BASE)
    assert summary["grid_charged_kwh"] == 1
    assert summary["allowance_kwh"] == 1
    assert summary["interval_count"] == 3
    assert summary["flagged_intervals"] == 3
    with sqlite3.connect(ledger.path) as conn:
        intervals = conn.execute(
            "SELECT start_utc, end_utc, quality, allowance_kwh "
            "FROM intervals ORDER BY start_utc"
        ).fetchall()
    assert intervals == [
        (
            BASE.isoformat(),
            (BASE + HOUR / 4).isoformat(),
            "missing_or_stale",
            0,
        ),
        (
            (BASE + HOUR / 4).isoformat(),
            (BASE + HOUR * 3 / 4).isoformat(),
            "raw_reconstruction",
            1,
        ),
        (
            (BASE + HOUR * 3 / 4).isoformat(),
            (BASE + HOUR).isoformat(),
            "missing_or_stale",
            1,
        ),
    ]
    assert ledger.record_many(rows, 1, "history_raw") == (0, 1)


@pytest.mark.parametrize(
    "old_quality,old_values,source,quality",
    [
        ("measured", values(), "history_raw", "raw_reconstruction"),
        ("hourly_estimate", values(), "history_raw", "raw_reconstruction"),
        ("missing_or_stale", None, "history_hourly_estimate", "hourly_estimate"),
        ("missing_or_stale", None, "history_raw", "hourly_estimate"),
        (
            "missing_or_stale",
            values(battery=1, imported=1),
            "history_raw",
            "raw_reconstruction",
        ),
    ],
)
def test_recovery_never_replaces_valid_or_credited_data_or_uses_estimates(
    ledger, old_quality, old_values, source, quality
):
    add(ledger, 0, old_values, quality=old_quality)
    before = ledger.summary(BASE)
    rows = [(BASE, BASE + HOUR, values(battery=2, imported=2), {}, quality)]
    assert ledger.record_many(rows, 1, source) == (0, 1)
    assert ledger.summary(BASE) == before
    with sqlite3.connect(ledger.path) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM interval_revisions").fetchone()[0] == 0
        )


def test_recovery_rolls_back_revisions_and_replacements_on_failure(ledger):
    add(ledger, 0, None, quality="missing_or_stale")
    rows = [
        (BASE, BASE + HOUR, values(battery=1, imported=1), {}, "raw_reconstruction"),
        (
            BASE + HOUR,
            BASE + HOUR * 2,
            values(imported=float("nan")),
            {},
            "raw_reconstruction",
        ),
    ]
    with pytest.raises(ValueError):
        ledger.record_many(rows, 1, "history_raw")
    assert ledger.summary(BASE)["grid_charged_kwh"] == 0
    with sqlite3.connect(ledger.path) as conn:
        assert (
            conn.execute("SELECT quality FROM intervals").fetchone()[0]
            == "missing_or_stale"
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM interval_revisions").fetchone()[0] == 0
        )


def test_version_one_ledger_upgrades_without_losing_evidence(ledger):
    add(ledger, 0, values(battery=1, imported=1))
    before = ledger.summary(BASE)
    with sqlite3.connect(ledger.path) as conn:
        conn.execute("DROP TABLE interval_revisions")
        conn.execute("PRAGMA user_version=1")
    ledger.initialize()
    assert ledger.summary(BASE) == before
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 1


def test_invalid_readings_and_downtime_never_create_energy(ledger):
    add(ledger, 0, None, quality="missing_or_stale")
    ledger.note_gap(BASE + HOUR, BASE + HOUR * 2, 1)
    add(ledger, 2, values(battery=-1, exported=1))
    assert ledger.summary(BASE)["eligible_export_kwh"] == 0
    assert add(ledger, 1, values(battery=1, imported=1)) == 1
    assert ledger.summary(BASE)["eligible_export_kwh"] == 1
    for bad in (float("nan"), float("inf"), -1):
        with pytest.raises(ValueError):
            add(ledger, 4, values(imported=bad))


def test_export_deletes_only_its_own_exports_older_than_a_day(ledger, tmp_path):
    from custom_components.energyadvisor.grid_resale import EXPORT_RETENTION_SECONDS

    directory = tmp_path / "exports"
    old = ledger.export_csv(directory)
    recent = ledger.export_csv(directory)
    unrelated = directory / "notes.csv"
    unrelated.write_text("keep")
    stale = time.time() - EXPORT_RETENTION_SECONDS - 60
    for path in (old, unrelated):
        os.utime(path, (stale, stale))

    new = ledger.export_csv(directory)

    assert not old.exists()
    assert recent.exists()
    assert new.exists()
    assert unrelated.exists()


def test_complete_csv_has_source_evidence_settings_imports_and_years(ledger, tmp_path):
    add(ledger, 0, values(battery=1, imported=1))
    add(ledger, 1, values(battery=-1, exported=1), quality="hourly_estimate")
    ledger.log_import(BASE, BASE + HOUR * 2, "hourly_estimate", 2, 0)
    path = ledger.export_csv(tmp_path / "exports")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert {row["record_type"] for row in rows} == {
        "configurations",
        "samples",
        "intervals",
        "year_totals",
        "imports",
    }
    assert (
        sum(
            float(row["eligible_kwh"])
            for row in rows
            if row["record_type"] == "intervals"
        )
        == 1
    )
    assert (
        json.loads(
            next(
                row["evidence_json"] for row in rows if row["record_type"] == "samples"
            )
        )["battery"]
        == 1
    )
    add(ledger, 2, values(battery=1, imported=1))
    with path.open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.DictReader(stream)) == rows


@pytest.mark.parametrize(
    "value,unit,expected",
    [
        ("1000", "W", 1),
        ("-2", "kW", -2),
        ("unavailable", "W", None),
        ("nan", "W", None),
        ("inf", "kW", None),
        ("1", "kWh", None),
    ],
)
def test_power_validation(value, unit, expected):
    assert power_kw(value, unit) == expected


def make_coordinator(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            **{key: f"sensor.resale_{role}" for role, key in POWER_KEYS.items()},
        },
    )
    entry.add_to_hass(hass)
    return entry, GridResaleCoordinator(hass, entry)


async def test_unconfigured_sources_are_not_captured_on_every_update(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(
        domain=DOMAIN, options={POWER_KEYS["grid_import"]: "sensor.resale_import"}
    )
    entry.add_to_hass(hass)
    coordinator = GridResaleCoordinator(hass, entry)
    hass.states.async_set("sensor.resale_import", "1", {"unit_of_measurement": "kW"})
    await coordinator.async_setup()
    try:
        assert coordinator.data["quality_status"] == "sources_not_configured"
        with patch.object(
            coordinator, "_async_capture", wraps=coordinator._async_capture
        ) as capture:
            for value in ("2", "3"):
                hass.states.async_set(
                    "sensor.resale_import", value, {"unit_of_measurement": "kW"}
                )
                await hass.async_block_till_done()
        capture.assert_not_called()
    finally:
        await coordinator.async_shutdown()


def snapshot(at, readings):
    return {
        key: {"state": value, "unit": "kW", "reported_utc": at.isoformat()}
        for key, value in readings.items()
    }


async def test_live_capture_uses_signed_shared_power_and_rejects_capture_gaps(
    hass, tmp_path
):
    entry, coordinator = make_coordinator(hass, tmp_path)
    assert (
        coordinator.entities["battery"] == entry.options["battery_charge_power_entity"]
    )
    await hass.async_add_executor_job(coordinator.ledger.initialize)
    coordinator._configuration_id = await hass.async_add_executor_job(
        coordinator.ledger.configuration, {}
    )
    await coordinator._async_capture(
        BASE, snapshot(BASE, values(battery=1, imported=1))
    )
    stop = BASE + timedelta(seconds=60)
    await coordinator._async_capture(
        stop, snapshot(stop, values(battery=-1, exported=1))
    )
    stop2 = stop + timedelta(seconds=60)
    await coordinator._async_capture(
        stop2, snapshot(stop2, values(battery=1, imported=1))
    )
    assert coordinator.data["eligible_export_kwh"] == pytest.approx(1 / 60)
    await coordinator._async_capture(
        stop2 + HOUR, snapshot(stop2 + HOUR, values(battery=1, imported=1))
    )
    assert coordinator.data["grid_charged_kwh"] == pytest.approx(1 / 60)
    assert coordinator.data["quality_status"] == "missing_or_stale"
    sensor = GridResaleSensor(entry, {}, coordinator)
    assert sensor.native_value == pytest.approx(1 / 60)
    assert sensor.last_reset == datetime(2025, 1, 1, tzinfo=STOCKHOLM)
    await coordinator.async_shutdown()


async def test_live_capture_holds_unchanged_sources_but_rejects_unavailable(
    hass, tmp_path
):
    _, coordinator = make_coordinator(hass, tmp_path)
    await hass.async_add_executor_job(coordinator.ledger.initialize)
    coordinator._configuration_id = await hass.async_add_executor_job(
        coordinator.ledger.configuration, {}
    )
    old = BASE - HOUR * 12
    await coordinator._async_capture(BASE, snapshot(old, values(battery=1, imported=1)))
    await coordinator._async_capture(
        BASE + timedelta(minutes=1),
        snapshot(old, values(battery=-1, exported=1)),
    )
    unavailable = snapshot(old, values(battery=-1, exported=1))
    unavailable["solar"]["state"] = "unavailable"
    await coordinator._async_capture(BASE + timedelta(minutes=2), unavailable)
    assert coordinator.data["grid_charged_kwh"] == pytest.approx(1 / 60)
    assert coordinator.data["eligible_export_kwh"] == pytest.approx(1 / 60)
    assert coordinator.data["quality_status"] == "measured"
    await coordinator._async_capture(
        BASE + timedelta(minutes=3), snapshot(old, values())
    )
    assert coordinator.data["quality_status"] == "missing_or_stale"
    assert coordinator.data["eligible_export_kwh"] == pytest.approx(1 / 60)
    assert coordinator.data["source_entities"] == coordinator.entities
    await coordinator.async_shutdown()


async def test_capture_database_failure_marks_sensor_unavailable(hass, tmp_path):
    _, coordinator = make_coordinator(hass, tmp_path)
    coordinator.ledger.summary = MagicMock(
        side_effect=sqlite3.OperationalError("disk full")
    )
    await coordinator._async_capture_event(BASE, snapshot(BASE, values()))
    assert not coordinator.last_update_success
    assert isinstance(coordinator.last_exception, sqlite3.OperationalError)


async def test_raw_history_uses_actual_power_and_does_not_bridge_missing_data(
    hass, tmp_path
):
    _, coordinator = make_coordinator(hass, tmp_path)
    history = {
        entity: [
            State(
                entity,
                str(reading * 1000),
                {"unit_of_measurement": "W"},
                last_changed=BASE,
                last_updated=BASE,
            )
        ]
        for role, entity in coordinator.entities.items()
        for reading in [values(battery=1, imported=1)[role]]
    }
    with patch(
        "homeassistant.components.recorder.history.get_significant_states",
        return_value=history,
    ):
        rows = coordinator._load_raw(BASE, BASE + timedelta(seconds=60))
        assert len(rows) == 1
        assert rows[0][2]["battery"] == 1
        assert coordinator._load_raw(BASE, BASE + HOUR) == []


async def test_raw_history_holds_unchanged_sources_and_respects_unavailability(
    hass, tmp_path
):
    _, coordinator = make_coordinator(hass, tmp_path)

    def state(role, value, at):
        return State(
            coordinator.entities[role],
            str(value),
            {"unit_of_measurement": "kW"},
            last_changed=at,
            last_updated=at,
        )

    history = {
        entity: [state(role, reading, BASE - HOUR)]
        for role, entity in coordinator.entities.items()
        for reading in [values(battery=1, imported=1)[role]]
    }
    history[coordinator.entities["grid_import"]].extend(
        state("grid_import", 1, BASE + timedelta(minutes=minute))
        for minute in (1, 2, 3)
    )
    with patch(
        "homeassistant.components.recorder.history.get_significant_states",
        return_value=history,
    ):
        rows = coordinator._load_raw(BASE, BASE + timedelta(minutes=4))
        assert sum(
            flows(readings, (end - start).total_seconds() / 3600)[0]
            for start, end, readings, _, _ in rows
        ) == pytest.approx(4 / 60)
        history[coordinator.entities["solar"]].extend(
            [
                state("solar", "unavailable", BASE + timedelta(minutes=2)),
                state("solar", 0, BASE + timedelta(minutes=3)),
            ]
        )
        rows = coordinator._load_raw(BASE, BASE + timedelta(minutes=4))
        assert sum(
            flows(readings, (end - start).total_seconds() / 3600)[0]
            for start, end, readings, _, _ in rows
        ) == pytest.approx(3 / 60)
        rows = coordinator._load_raw(BASE, BASE + HOUR)
        assert all(end <= BASE + timedelta(minutes=2) for _, end, *_ in rows)


async def test_hourly_import_validates_units_and_preserves_estimate_provenance(
    hass, tmp_path
):
    _, coordinator = make_coordinator(hass, tmp_path)
    metadata = {
        entity: (i, {"has_mean": True, "unit_of_measurement": "W"})
        for i, entity in enumerate(coordinator.entities.values())
    }
    statistics = {
        entity: [
            {
                "start": BASE.timestamp(),
                "mean": values(battery=1000, imported=1000)[role],
            }
        ]
        for role, entity in coordinator.entities.items()
    }
    with (
        patch(
            "homeassistant.components.recorder.statistics.get_metadata",
            return_value=metadata,
        ),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            return_value=statistics,
        ),
    ):
        rows = coordinator._load_hourly(BASE, BASE + HOUR)
        assert len(rows) == 1
        assert rows[0][2]["battery"] == 1
        assert rows[0][4] == "hourly_estimate"
        statistics[coordinator.entities["solar"]] = []
        assert coordinator._load_hourly(BASE, BASE + HOUR)[0][2] is None
        metadata[coordinator.entities["solar"]][1]["unit_of_measurement"] = "kWh"
        with pytest.raises(ValueError, match="unit"):
            coordinator._load_hourly(BASE, BASE + HOUR)


async def test_history_action_rejects_future_naive_and_unaligned_timestamps(
    hass, tmp_path
):
    _, coordinator = make_coordinator(hass, tmp_path)
    with pytest.raises(ValueError, match="timezone-aware"):
        await coordinator.async_import_history(
            BASE.replace(tzinfo=None), BASE + HOUR, "raw"
        )
    with pytest.raises(ValueError, match="future"):
        await coordinator.async_import_history(BASE, datetime.now(UTC) + HOUR, "raw")
    with pytest.raises(ValueError, match="whole UTC hour"):
        await coordinator.async_import_history(
            BASE + timedelta(minutes=1), BASE + HOUR, "hourly_estimate"
        )


async def test_history_orchestration_commits_chunks_and_skips_duplicate_intervals(
    hass, tmp_path
):
    _, coordinator = make_coordinator(hass, tmp_path)
    await hass.async_add_executor_job(coordinator.ledger.initialize)
    coordinator._configuration_id = await hass.async_add_executor_job(
        coordinator.ledger.configuration, {}
    )
    coordinator._load_raw = MagicMock(
        return_value=[
            (
                BASE,
                BASE + HOUR,
                values(battery=1, imported=1),
                {},
                "raw_reconstruction",
            ),
            (
                BASE + HOUR,
                BASE + HOUR * 2,
                values(battery=-1, exported=1),
                {},
                "raw_reconstruction",
            ),
        ]
    )
    recorder = SimpleNamespace(
        async_add_executor_job=AsyncMock(side_effect=lambda fn, *args: fn(*args)),
    )
    with patch("homeassistant.components.recorder.get_instance", return_value=recorder):
        response = await coordinator.async_import_history(BASE, BASE + HOUR * 2, "raw")
        assert response["inserted_intervals"] == 2
        response = await coordinator.async_import_history(BASE, BASE + HOUR * 2, "raw")
        assert response["inserted_intervals"] == 0
        assert response["overlapping_intervals_skipped"] == 2
    summary = await hass.async_add_executor_job(coordinator.ledger.summary, BASE)
    assert summary["eligible_export_kwh"] == 1
    await coordinator.async_shutdown()


async def test_setup_restart_and_new_year_keep_database_but_expire_allowance(
    hass, tmp_path
):
    from custom_components.energyadvisor import async_unload_entry
    from custom_components.energyadvisor.models import EnergyAdvisorRuntimeData
    from custom_components.energyadvisor.util import async_on_shutdown

    entry, coordinator = make_coordinator(hass, tmp_path)
    now = datetime.now(UTC)
    for entity in coordinator.entities.values():
        hass.states.async_set(entity, "0", {"unit_of_measurement": "kW"})
    await coordinator.async_setup()
    before = now - HOUR * 2
    await hass.async_add_executor_job(
        coordinator.ledger.record,
        before,
        before + HOUR,
        values(battery=1, imported=1),
        {},
        coordinator._configuration_id,
    )
    assert coordinator._unsubscribe_year_reset is not None
    await coordinator.async_shutdown()
    restored = GridResaleCoordinator(hass, entry)
    await restored.async_setup()
    assert restored.data["allowance_kwh"] == 1
    assert restored.data["recorded_restart_gaps"] == 1
    year = now.astimezone(STOCKHOLM).year
    boundary = datetime(year + 1, 1, 1, tzinfo=STOCKHOLM).astimezone(UTC)
    await restored._async_new_year(boundary)
    assert restored.data["tax_year"] == year + 1
    assert restored.data["eligible_export_kwh"] == 0
    assert restored.data["allowance_kwh"] == 0
    # Unloading runs the shutdown async_setup_entry registered for it.
    entry.runtime_data = EnergyAdvisorRuntimeData(grid_resale_coordinator=restored)
    async_on_shutdown(hass, entry, restored.async_shutdown)
    with patch.object(
        hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=True)
    ):
        assert await async_unload_entry(hass, entry)
    await entry._async_process_on_unload(hass)
    assert restored._unsubscribe is None
    assert restored.ledger.path.exists()
    data = await hass.async_add_executor_job(restored.ledger.summary, now)
    assert data["allowance_kwh"] == 1


async def test_options_save_without_resale_switch_or_required_sources(hass):
    handler = EnergyAdvisorOptionFlowHandler()
    handler.hass = hass
    handler._initialized = True
    handler.current_options = {"grid_resale_enabled": False}
    result = await handler.async_step_init()
    assert "grid_resale" not in result["menu_options"]
    result = await handler.async_step_done()
    assert result["type"] == "create_entry"
    assert "grid_resale_enabled" not in result["data"]


async def test_saving_valid_shared_sources_acknowledges_legacy_conflict(hass):
    handler = EnergyAdvisorOptionFlowHandler()
    handler.hass = hass
    handler._initialized = True
    handler.current_options = {CONF_RESALE_SOURCES_NEED_REVIEW: True}
    saved = await handler.async_step_done()
    assert saved["data"][CONF_RESALE_SOURCES_NEED_REVIEW] is True
    selected = {key: f"sensor.resale_{role}" for role, key in POWER_KEYS.items()}
    for entity in selected.values():
        hass.states.async_set(entity, "0", {"unit_of_measurement": "W"})
    handler.current_options.update(selected)
    hass.states.async_set(
        selected[POWER_KEYS["solar"]], "0", {"unit_of_measurement": "kWh"}
    )
    saved = await handler.async_step_done()
    assert saved["data"][CONF_RESALE_SOURCES_NEED_REVIEW] is True
    hass.states.async_set(
        selected[POWER_KEYS["solar"]], "0", {"unit_of_measurement": "W"}
    )
    saved = await handler.async_step_done()
    assert saved["type"] == "create_entry"
    assert saved["data"] == selected


@pytest.mark.parametrize("enabled", [None, False, True])
def test_legacy_sources_migrate_without_changing_shared_configuration(enabled):
    legacy = {
        "resale_grid_import_entity": "sensor.import",
        "resale_grid_export_entity": "sensor.export",
        "resale_battery_power_entity": "sensor.batteries_charge_discharge_power",
        "resale_solar_power_entity": "sensor.pv",
        "grid_resale_positive_charge": True,
    }
    if enabled is not None:
        legacy["grid_resale_enabled"] = enabled
    migrated, review = migrate_resale_options(legacy)
    assert not review
    assert migrated[POWER_KEYS["battery"]] == "sensor.batteries_charge_discharge_power"
    assert set(migrated) == set(POWER_KEYS.values())
    assert migrate_resale_options(migrated) == (migrated, False)
    legacy[POWER_KEYS["battery"]] = "sensor.shared_battery"
    migrated, review = migrate_resale_options(legacy)
    assert review
    assert migrated[POWER_KEYS["battery"]] == "sensor.shared_battery"
    assert migrated[CONF_RESALE_SOURCES_NEED_REVIEW] is True
    assert migrate_resale_options(migrated) == (migrated, True)
    legacy.pop(POWER_KEYS["battery"])
    legacy["grid_resale_positive_charge"] = False
    migrated, review = migrate_resale_options(legacy)
    assert review
    assert migrated[CONF_RESALE_SOURCES_NEED_REVIEW] is True


async def test_conflicting_legacy_sources_raise_repair_without_touching_ledger(
    hass, nordpool_resolved
):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.energyadvisor import async_setup_entry

    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            POWER_KEYS["battery"]: "sensor.batteries_charge_discharge_power",
            "resale_battery_power_entity": "sensor.old_charge_only",
        },
    )
    entry.add_to_hass(hass)
    hass.http = MagicMock()
    with (
        patch(
            "custom_components.energyadvisor._async_migrate_entity_registry",
            new=AsyncMock(),
        ),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", new=AsyncMock()
        ),
    ):
        assert await async_setup_entry(hass, entry)
    assert entry.options[CONF_RESALE_SOURCES_NEED_REVIEW] is True
    assert (
        entry.options[POWER_KEYS["battery"]]
        == "sensor.batteries_charge_discharge_power"
    )
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"grid_resale_shared_sources_{entry.entry_id}"
        )
        is not None
    )


@pytest.mark.parametrize("configuration", ["missing", "partial", "duplicate", "review"])
async def test_always_present_sensor_handles_incomplete_or_unreviewed_sources(
    hass, tmp_path, configuration
):
    hass.config.config_dir = str(tmp_path)
    options = {key: f"sensor.resale_{role}" for role, key in POWER_KEYS.items()}
    if configuration == "missing":
        options = {}
    elif configuration == "partial":
        options.pop(POWER_KEYS["solar"])
    elif configuration == "duplicate":
        options[POWER_KEYS["solar"]] = options[POWER_KEYS["battery"]]
    else:
        options[CONF_RESALE_SOURCES_NEED_REVIEW] = True
    entry = MockConfigEntry(domain=DOMAIN, options=options)
    entry.add_to_hass(hass)
    coordinator = GridResaleCoordinator(hass, entry)
    await coordinator.async_setup()
    sensor = GridResaleSensor(entry, {}, coordinator)
    assert not sensor.available
    assert coordinator.data["quality_status"] == (
        "sources_need_review" if configuration == "review" else "sources_not_configured"
    )
    await coordinator._async_capture(
        BASE, snapshot(BASE, values(battery=1, imported=1))
    )
    await coordinator._async_capture(
        BASE + HOUR, snapshot(BASE + HOUR, values(battery=1, imported=1))
    )
    assert coordinator.data["grid_charged_kwh"] == 0
    assert coordinator.data["interval_count"] == 0
    with pytest.raises(ValueError, match="shared"):
        await coordinator.async_import_history(BASE, BASE + HOUR, "raw")
    await coordinator.async_shutdown()


@pytest.mark.parametrize("enabled", [None, False, True])
async def test_resale_coordinator_and_sensor_are_always_created(enabled):
    from tests.test_debug_mode import (
        _coordinator,
        _entry,
        _hass,
        setup_coordinators,
        setup_sensor_platform,
    )

    hass = _hass()
    entry = _entry()
    if enabled is not None:
        entry.options["grid_resale_enabled"] = enabled
    coordinator = _coordinator()
    coordinator_class = MagicMock(return_value=coordinator)
    runtime_data = await setup_coordinators(
        hass, entry, GridResaleCoordinator=coordinator_class
    )
    coordinator_class.assert_called_once_with(hass, entry)
    coordinator.async_setup.assert_awaited_once()
    assert runtime_data.grid_resale_coordinator is coordinator

    entities = await setup_sensor_platform(hass, entry, runtime_data)
    sensors = [entity for entity in entities if isinstance(entity, GridResaleSensor)]
    assert len(sensors) == 1
    assert sensors[0].coordinator is coordinator


async def test_actual_solar_source_can_be_configured_without_forecast(hass):
    handler = EnergyAdvisorOptionFlowHandler()
    handler.hass = hass
    handler._initialized = True
    hass.states.async_set("sensor.pv", "500", {"unit_of_measurement": "W"})
    result = await handler.async_step_solar_forecast({POWER_KEYS["solar"]: "sensor.pv"})
    assert result["type"] == "menu"
    assert handler.current_options[POWER_KEYS["solar"]] == "sensor.pv"


async def test_export_and_history_services_resolve_entries_and_return_responses(hass):
    coordinator = SimpleNamespace(
        async_export=AsyncMock(return_value={"download_url": "/api/private.csv"}),
        async_import_history=AsyncMock(return_value={"inserted_intervals": 2}),
    )
    hass.data[DOMAIN] = {"one": SimpleNamespace(grid_resale_coordinator=coordinator)}
    async_setup_resale_services(hass)
    result = await hass.services.async_call(
        DOMAIN, "export_grid_resale", {}, blocking=True, return_response=True
    )
    assert result["download_url"] == "/api/private.csv"
    result = await hass.services.async_call(
        DOMAIN,
        "import_grid_resale_history",
        {
            "start": BASE.isoformat(),
            "end": (BASE + HOUR).isoformat(),
        },
        blocking=True,
        return_response=True,
    )
    assert result["inserted_intervals"] == 2
    hass.data[DOMAIN]["two"] = SimpleNamespace(grid_resale_coordinator=coordinator)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "export_grid_resale", {}, blocking=True, return_response=True
        )


@pytest.mark.parametrize(
    "service", ["export_grid_resale", "import_grid_resale_history"]
)
async def test_resale_services_are_for_admins_and_automations(
    hass, hass_admin_user, hass_read_only_user, service
):
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    coordinator = SimpleNamespace(
        async_export=AsyncMock(return_value={}),
        async_import_history=AsyncMock(return_value={}),
    )
    hass.data[DOMAIN] = {"one": SimpleNamespace(grid_resale_coordinator=coordinator)}
    async_setup_resale_services(hass)
    data = (
        {"start": BASE.isoformat(), "end": (BASE + HOUR).isoformat()}
        if service == "import_grid_resale_history"
        else {}
    )

    async def call(context=None):
        return await hass.services.async_call(
            DOMAIN, service, data, blocking=True, return_response=True, context=context
        )

    with pytest.raises(Unauthorized):
        await call(Context(user_id=hass_read_only_user.id))
    assert coordinator.async_export.await_count == 0
    assert coordinator.async_import_history.await_count == 0
    await call(Context(user_id=hass_admin_user.id))
    await call()  # an automation has no user
    called = (
        coordinator.async_import_history
        if service == "import_grid_resale_history"
        else coordinator.async_export
    )
    assert called.await_count == 2


async def test_private_export_view_rejects_path_traversal(hass):
    view = GridResaleExportView(hass)
    with pytest.raises(web.HTTPNotFound):
        await view.get(MagicMock(), "../../token.txt")


async def test_export_download_requires_an_admin(
    hass,
    hass_client,
    hass_client_no_auth,
    hass_read_only_access_token,
    tmp_path,
    monkeypatch,
):
    from aiohttp.resolver import ThreadedResolver
    from homeassistant.setup import async_setup_component

    monkeypatch.setattr("aiohttp.connector.DefaultResolver", ThreadedResolver)
    hass.config.config_dir = str(tmp_path)
    assert await async_setup_component(hass, "http", {})
    hass.http.register_view(GridResaleExportView(hass))
    directory = tmp_path / "energyadvisor" / "exports"
    directory.mkdir(parents=True)
    filename = "a" * 32 + ".csv"
    (directory / filename).write_text("record_type,tax_year\nintervals,2025\n")
    url = "/api/energyadvisor/grid_resale/" + filename
    client = await hass_client_no_auth()
    response = await client.get(url)
    assert response.status == 401
    client = await hass_client(hass_read_only_access_token)
    response = await client.get(url)
    assert response.status == 401  # the tax records are for admins only
    client = await hass_client()
    response = await client.get(url)
    assert response.status == 200
    assert "intervals,2025" in await response.text()


@pytest.fixture
def backup_gate():
    """Fail the test, and free the ledger, if a test leaves the gate paused."""
    from custom_components.energyadvisor.grid_resale import BACKUP_GATE

    yield BACKUP_GATE
    leaked = BACKUP_GATE.paused
    BACKUP_GATE.resume(BACKUP_GATE._owner)
    assert not leaked


def hold_session(gate):
    """Keep one ledger session open until the returned event is set.

    Errors raised while leaving the session are collected in the list.
    """
    entered, release, errors = threading.Event(), threading.Event(), []

    def run():
        try:
            with gate.session():
                entered.set()
                release.wait(5)
        except RuntimeError as err:
            errors.append(err)

    thread = threading.Thread(target=run)
    thread.start()
    assert entered.wait(5)
    return thread, release, errors


async def wait_until_resumed(gate):
    for _ in range(250):
        if not gate.paused:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("ledger stayed paused")


async def test_backup_hooks_pause_ledger_with_no_wal_side_files(
    hass, ledger, backup_gate
):
    """A backup must never list -wal/-shm files that vanish before archiving."""
    from custom_components.energyadvisor import backup

    forecast_path = ledger.path.parent / "forecast.db"
    forecast = sqlite3.connect(forecast_path, check_same_thread=False)
    forecast.execute("PRAGMA journal_mode=WAL")
    forecast.execute("CREATE TABLE t (x)")
    forecast.execute("INSERT INTO t VALUES (1)")
    forecast.commit()
    database = SQLiteDatabase(hass, "forecast", lambda: forecast)
    database.connection  # noqa: B018 - opens it
    hass.data.setdefault(DOMAIN, {})["entry"] = SimpleNamespace(
        solar_coordinator=SimpleNamespace(database=database),
        household_coordinator=None,
    )

    await backup.async_pre_backup(hass)
    try:
        assert not list(ledger.path.parent.glob("ledger.sqlite3-*"))
        assert (ledger.path.parent / "forecast.db-wal").stat().st_size == 0
        writer = threading.Thread(target=add, args=(ledger, 0, values(imported=1.0)))
        writer.start()
        writer.join(0.2)
        assert writer.is_alive()
        # Forecast jobs wait for the backup too.
        assert database.lock.locked()
    finally:
        await backup.async_post_backup(hass)
    assert not database.lock.locked()
    writer.join(5)
    assert not writer.is_alive()
    assert ledger.latest_end() == BASE + HOUR
    await backup.async_post_backup(hass)  # a second resume does nothing
    assert not backup_gate.paused
    forecast.close()
    hass.data[DOMAIN].pop("entry")


async def test_failed_backup_never_releases_a_running_ledger_write(
    hass, ledger, backup_gate, monkeypatch
):
    """HA runs post-backup after a failed pre-backup; it must not free the gate."""
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.energyadvisor import backup

    monkeypatch.setattr(backup, "PAUSE_TIMEOUT_SECONDS", 0.1)
    holder, release, errors = hold_session(backup_gate)

    with pytest.raises(HomeAssistantError, match="stayed busy"):
        await backup.async_pre_backup(hass)
    assert not backup_gate.paused
    await backup.async_post_backup(hass)

    # The running session must close without an error.
    release.set()
    await hass.async_add_executor_job(holder.join, 5)
    assert not holder.is_alive() and not errors
    await hass.async_add_executor_job(add, ledger, 0, values(imported=1.0))
    assert ledger.latest_end() == BASE + HOUR


async def test_sessions_wait_while_backup_drains_and_continue_after_timeout(
    hass, ledger, backup_gate, monkeypatch
):
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.energyadvisor import backup

    monkeypatch.setattr(backup, "PAUSE_TIMEOUT_SECONDS", 0.5)
    holder, release, _ = hold_session(backup_gate)
    pre = hass.async_create_task(backup.async_pre_backup(hass))
    await asyncio.sleep(0.1)
    writer = threading.Thread(target=add, args=(ledger, 0, values(imported=1.0)))
    writer.start()
    writer.join(0.1)
    assert writer.is_alive()  # held back so the backup can drain

    with pytest.raises(HomeAssistantError):
        await pre
    await hass.async_add_executor_job(writer.join, 5)
    assert not writer.is_alive()
    release.set()
    holder.join(5)
    assert ledger.latest_end() == BASE + HOUR


async def test_cancelled_pre_backup_does_not_leave_ledger_paused(
    hass, ledger, backup_gate
):
    from custom_components.energyadvisor import backup

    holder, release, _ = hold_session(backup_gate)
    pre = hass.async_create_task(backup.async_pre_backup(hass))
    await asyncio.sleep(0.1)
    pre.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pre

    # The worker thread completes the pause once the session closes; the
    # cancelled backup must undo it.
    release.set()
    holder.join(5)
    await wait_until_resumed(backup_gate)
    await backup.async_post_backup(hass)
    await hass.async_add_executor_job(add, ledger, 0, values(imported=1.0))
    assert ledger.latest_end() == BASE + HOUR


async def test_pre_backup_resumes_everything_when_a_database_pause_fails(
    hass, ledger, backup_gate
):
    from custom_components.energyadvisor import backup

    first = SQLiteDatabase(hass, "first", MagicMock())
    second = SQLiteDatabase(hass, "second", MagicMock())
    second.async_pause_for_backup = AsyncMock(side_effect=RuntimeError)
    hass.data.setdefault(DOMAIN, {})["entry"] = SimpleNamespace(
        solar_coordinator=SimpleNamespace(database=first),
        household_coordinator=SimpleNamespace(database=second),
    )
    try:
        with pytest.raises(RuntimeError):
            await backup.async_pre_backup(hass)
        assert not backup_gate.paused
        assert not first.lock.locked()
        await backup.async_post_backup(hass)
        await hass.async_add_executor_job(add, ledger, 0, values(imported=1.0))
    finally:
        hass.data[DOMAIN].pop("entry")


async def test_pre_backup_fails_when_a_forecast_database_stays_busy(
    hass, ledger, backup_gate, monkeypatch
):
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.energyadvisor import backup

    monkeypatch.setattr(backup, "PAUSE_TIMEOUT_SECONDS", 0.1)
    database = SQLiteDatabase(hass, "busy", MagicMock())
    hass.data.setdefault(DOMAIN, {})["entry"] = SimpleNamespace(
        solar_coordinator=SimpleNamespace(database=database),
        household_coordinator=None,
    )
    await database.lock.acquire()  # a long-running job
    try:
        with pytest.raises(HomeAssistantError, match="stayed busy"):
            await backup.async_pre_backup(hass)
        assert not backup_gate.paused
        await backup.async_post_backup(hass)
        # The job's lock is still its own.
        assert database.lock.locked()
    finally:
        database.lock.release()
        hass.data[DOMAIN].pop("entry")


async def test_closed_forecast_database_is_not_paused(hass, backup_gate):
    from custom_components.energyadvisor import backup

    opener = MagicMock()
    database = SQLiteDatabase(hass, "closed", opener)
    await database.async_close()
    hass.data.setdefault(DOMAIN, {})["entry"] = SimpleNamespace(
        solar_coordinator=SimpleNamespace(database=database),
        household_coordinator=None,
    )
    try:
        await backup.async_pre_backup(hass)
        assert not database.lock.locked()
        await backup.async_post_backup(hass)
    finally:
        hass.data[DOMAIN].pop("entry")
    opener.assert_not_called()
    with pytest.raises(RuntimeError, match="closed"):
        database.connection  # noqa: B018


def test_backup_gate_resumes_only_for_its_own_token():
    from custom_components.energyadvisor.grid_resale import BackupGate

    gate = BackupGate()
    token = gate.pause(timeout=1)
    assert token is not None
    assert gate.pause(timeout=0) is None  # already paused
    gate.resume(object())
    gate.resume(None)
    assert gate.paused
    gate.resume(token)
    assert not gate.paused
    gate.resume(token)  # stale token does nothing
    assert not gate.paused


def test_sensor_writes_volatile_only_changes_at_most_every_15_minutes(freezer):
    coordinator = SimpleNamespace(
        data={"eligible_export_kwh": 1.0, "interval_count": 1, "tax_year": 2026},
        last_update_success=True,
        sources_configured=True,
    )
    sensor = GridResaleSensor(
        SimpleNamespace(entry_id="e", unique_id="u"), {}, coordinator
    )
    sensor.async_write_ha_state = MagicMock()

    sensor._handle_coordinator_update()
    coordinator.data = {**coordinator.data, "interval_count": 2}
    sensor._handle_coordinator_update()
    assert sensor.async_write_ha_state.call_count == 1

    coordinator.data = {**coordinator.data, "eligible_export_kwh": 1.5}
    sensor._handle_coordinator_update()
    assert sensor.async_write_ha_state.call_count == 2

    freezer.tick(15 * 60)
    coordinator.data = {**coordinator.data, "interval_count": 3}
    sensor._handle_coordinator_update()
    assert sensor.async_write_ha_state.call_count == 3
    assert "interval_count" in GridResaleSensor._unrecorded_attributes


def test_sensor_treats_running_charge_totals_as_volatile(freezer):
    """Grid charging changes the running totals but not the state."""
    data = {
        "eligible_export_kwh": 1.0,
        "grid_charged_kwh": 5.0,
        "allowance_kwh": 4.0,
        "flagged_intervals": 0,
        "estimated_interval_count": 0,
        "tax_year": 2026,
    }
    coordinator = SimpleNamespace(
        data=data, last_update_success=True, sources_configured=True
    )
    sensor = GridResaleSensor(
        SimpleNamespace(entry_id="e", unique_id="u"), {}, coordinator
    )
    sensor.async_write_ha_state = MagicMock()

    sensor._handle_coordinator_update()
    coordinator.data = {
        **data,
        "grid_charged_kwh": 5.1,
        "allowance_kwh": 4.1,
        "flagged_intervals": 1,
        "estimated_interval_count": 1,
    }
    sensor._handle_coordinator_update()
    assert sensor.async_write_ha_state.call_count == 1
    for key in ("grid_charged_kwh", "allowance_kwh", "flagged_intervals"):
        assert key in GridResaleSensor._unrecorded_attributes

    coordinator.data = {**coordinator.data, "tax_year": 2027}
    sensor._handle_coordinator_update()
    assert sensor.async_write_ha_state.call_count == 2


def _ledger_rows(ledger):
    import sqlite3

    with sqlite3.connect(ledger.path) as conn:
        return (
            conn.execute(
                "SELECT start_utc, eligible_kwh, allowance_kwh FROM intervals "
                "ORDER BY start_utc"
            ).fetchall(),
            conn.execute("SELECT * FROM year_totals").fetchall(),
        )


def test_history_import_replays_only_from_the_first_changed_interval(ledger):
    import sqlite3

    # Live hours 10..39 alternate charging and exporting, leaving gaps.
    for hour in range(10, 40):
        if hour % 3:
            add(ledger, hour, values(battery=1 + hour % 2, imported=2))
        else:
            add(ledger, hour, values(battery=-1.5, exported=1.5))
    # History fills hours 0..9 (charges) and a stale gap is left untouched.
    rows = [
        (
            BASE + h * HOUR,
            BASE + (h + 1) * HOUR,
            values(battery=1, imported=1),
            {},
            "hourly_estimate",
        )
        for h in range(5, 10)
    ]
    updates: list[str] = []
    assert ledger.record_many(rows, 1, "history_hourly_estimate") == (5, 0)
    incremental = _ledger_rows(ledger)

    # A full-year replay must agree with the incremental one.
    with sqlite3.connect(ledger.path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE intervals SET eligible_kwh=-1, allowance_kwh=-1")
        ResaleLedger._replay(conn, 2025)
    assert _ledger_rows(ledger) == incremental
    assert incremental[1][0][5] == 35  # interval_count

    # Replaying from an interval leaves earlier rows alone.
    with sqlite3.connect(ledger.path) as conn:
        conn.row_factory = sqlite3.Row
        conn.set_trace_callback(updates.append)
        ResaleLedger._replay(conn, 2025, (BASE + 30 * HOUR).isoformat())
    assert sum(s.startswith("UPDATE intervals") for s in updates) == 10
    assert _ledger_rows(ledger) == incremental


MINUTE = timedelta(minutes=1)


def live_evidence(at, imported="1.2", battery="0"):
    """Evidence shaped like a live snapshot of the four source states."""
    return {
        "battery": {
            "reported_utc": (at - 30 * MINUTE).isoformat(),
            "state": battery,
            "unit": "W",
        },
        "grid_export": {
            "reported_utc": (at - timedelta(hours=9, microseconds=7)).isoformat(),
            "state": "0.0",
            "unit": "kW",
        },
        "grid_import": {
            "reported_utc": at.isoformat(),
            "state": imported,
            "unit": "kW",
        },
        "solar": {"reported_utc": None, "state": None, "unit": None},
    }


def record_live(ledger, start, end, readings, evidence=None, quality="measured"):
    return ledger.record(
        start, end, readings, evidence or live_evidence(start), 1, "live", quality
    )


def test_live_evidence_is_stored_compactly_and_decodes_exactly():
    from custom_components.energyadvisor.grid_resale import (
        decode_evidence,
        encode_evidence,
    )

    stamp = BASE.isoformat()
    payload = json.dumps(live_evidence(BASE), sort_keys=True)
    stored = encode_evidence(stamp, payload)
    assert stored.startswith("[1,")
    assert len(stored) < len(payload) / 2
    assert decode_evidence(stamp, stored) == payload

    other = json.dumps({"end_utc": stamp, "reason": "restart"}, sort_keys=True)
    assert encode_evidence(stamp, other) == other
    assert decode_evidence(stamp, other) == other
    # A local-time report would not round-trip exactly, so it stays JSON.
    local = live_evidence(BASE)
    local["solar"] = {
        "reported_utc": BASE.astimezone(STOCKHOLM).isoformat(),
        "state": "0",
        "unit": "W",
    }
    local_payload = json.dumps(local, sort_keys=True)
    assert encode_evidence(stamp, local_payload) == local_payload


def _make_version_2_ledger(path, rows):
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE configurations (id INTEGER PRIMARY KEY, created_utc TEXT NOT NULL,
                options_json TEXT NOT NULL UNIQUE, rule_version INTEGER NOT NULL);
            CREATE TABLE samples (id INTEGER PRIMARY KEY, timestamp_utc TEXT NOT NULL,
                source TEXT NOT NULL,
                configuration_id INTEGER NOT NULL REFERENCES configurations(id),
                evidence_json TEXT NOT NULL,
                UNIQUE(timestamp_utc, source, configuration_id, evidence_json));
            CREATE TABLE intervals (start_utc TEXT PRIMARY KEY, end_utc TEXT NOT NULL,
                tax_year INTEGER NOT NULL, sample_id INTEGER NOT NULL REFERENCES samples(id),
                quality TEXT NOT NULL, grid_charge_kwh REAL NOT NULL,
                battery_export_kwh REAL NOT NULL, eligible_kwh REAL NOT NULL,
                allowance_kwh REAL NOT NULL);
            CREATE TABLE year_totals (tax_year INTEGER PRIMARY KEY,
                grid_charged_kwh REAL NOT NULL, eligible_export_kwh REAL NOT NULL,
                allowance_kwh REAL NOT NULL, estimated_interval_count INTEGER NOT NULL,
                interval_count INTEGER NOT NULL, flagged_intervals INTEGER NOT NULL);
            CREATE TABLE interval_revisions (id INTEGER PRIMARY KEY,
                superseded_utc TEXT NOT NULL,
                replacement_sample_id INTEGER NOT NULL REFERENCES samples(id),
                start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
                tax_year INTEGER NOT NULL,
                sample_id INTEGER NOT NULL REFERENCES samples(id),
                quality TEXT NOT NULL, grid_charge_kwh REAL NOT NULL,
                battery_export_kwh REAL NOT NULL, eligible_kwh REAL NOT NULL,
                allowance_kwh REAL NOT NULL);
            CREATE TABLE imports (id INTEGER PRIMARY KEY, created_utc TEXT NOT NULL,
                start_utc TEXT NOT NULL, end_utc TEXT NOT NULL, source TEXT NOT NULL,
                inserted INTEGER NOT NULL, skipped INTEGER NOT NULL);
            INSERT INTO configurations VALUES (1, '2025-01-01T00:00:00+00:00', '{}', 1);
            PRAGMA user_version=2;
            """)
        for sample_id, (stamp, source, payload) in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO samples VALUES (?, ?, ?, 1, ?)",
                (sample_id, stamp, source, payload),
            )
            conn.execute(
                "INSERT INTO intervals VALUES (?, ?, 2025, ?, 'measured', 0, 0, 0, 0)",
                (stamp, stamp.replace("T00", "T01"), sample_id),
            )


def test_version_2_ledger_is_compacted_without_changing_any_evidence(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    rows = [
        (
            (BASE + day * 24 * HOUR).isoformat(),
            "live" if day % 2 else "history_raw",
            json.dumps(live_evidence(BASE + day * 24 * HOUR), sort_keys=True),
        )
        for day in range(20)
    ]
    rows.append(
        (
            (BASE + 30 * 24 * HOUR).isoformat(),
            "restart_gap",
            json.dumps({"end_utc": BASE.isoformat(), "reason": "restart"}),
        )
    )
    _make_version_2_ledger(path, rows)
    ledger = ResaleLedger(path)
    before = ledger.export_csv(tmp_path / "before")

    ledger.initialize()

    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        stored = conn.execute(
            "SELECT id, evidence_json FROM samples ORDER BY id"
        ).fetchall()
        assert [row[0] for row in stored] == list(range(1, 22))
        assert sum(row[1].startswith("[1,") for row in stored) == 20
        assert not any(
            "evidence_json" in (row[0] or "")
            for row in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND tbl_name='samples'"
            )
        )
    after = ledger.export_csv(tmp_path / "after")
    with before.open(encoding="utf-8-sig", newline="") as old, after.open(
        encoding="utf-8-sig", newline=""
    ) as new:
        old_rows = [
            {
                k: v
                for k, v in row.items()
                if k in ("record_type", "id", "evidence_json")
            }
            for row in csv.DictReader(old)
            if row["record_type"] == "samples"
        ]
        new_rows = [
            {
                k: v
                for k, v in row.items()
                if k in ("record_type", "id", "evidence_json")
            }
            for row in csv.DictReader(new)
            if row["record_type"] == "samples"
        ]
    assert new_rows == old_rows
    # The same reading is still recognised as already stored.
    start = datetime.fromisoformat(rows[1][0])
    ledger.record(
        start, start + MINUTE, None, json.loads(rows[1][2]), 1, "live", "measured"
    )
    with sqlite3.connect(path) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM samples WHERE timestamp_utc=?", (rows[1][0],)
            ).fetchone()[0]
            == 1
        )


def test_zero_flow_live_readings_extend_one_interval_up_to_15_minutes(ledger):
    idle = values(imported=1.0)
    for minute in range(0, 20):
        start = BASE + minute * MINUTE
        record_live(ledger, start, start + MINUTE, idle, live_evidence(start))

    with sqlite3.connect(ledger.path) as conn:
        intervals = conn.execute(
            "SELECT start_utc, end_utc FROM intervals ORDER BY start_utc"
        ).fetchall()
        samples = conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
    assert intervals == [
        (BASE.isoformat(), (BASE + 15 * MINUTE).isoformat()),
        ((BASE + 15 * MINUTE).isoformat(), (BASE + 20 * MINUTE).isoformat()),
    ]
    assert samples == 2
    assert ledger.latest_end() == BASE + 20 * MINUTE


def test_flows_and_quality_changes_start_a_new_interval(ledger):
    idle = values(imported=1.0)
    charging = values(battery=2.0, imported=3.0)
    exporting = values(battery=-2.0, exported=2.0)
    steps = [idle, idle, charging, charging, idle, exporting, idle, idle]
    for minute, readings in enumerate(steps):
        start = BASE + minute * MINUTE
        record_live(ledger, start, start + MINUTE, readings)
    record_live(
        ledger, BASE + 8 * MINUTE, BASE + 9 * MINUTE, None, quality="missing_or_stale"
    )

    with sqlite3.connect(ledger.path) as conn:
        rows = conn.execute(
            "SELECT start_utc, end_utc, quality FROM intervals ORDER BY start_utc"
        ).fetchall()
    starts = [(datetime.fromisoformat(row[0]) - BASE) // MINUTE for row in rows]
    # 0-1 idle merged, 2 and 3 charge, 4 idle, 5 export, 6-7 idle merged,
    # 8 stale.
    assert starts == [0, 2, 3, 4, 5, 6, 8]
    summary = ledger.summary(BASE)
    assert summary["grid_charged_kwh"] == pytest.approx(2 * 2.0 / 60)
    assert summary["eligible_export_kwh"] == pytest.approx(2.0 / 60)


def test_history_and_noncontiguous_readings_are_not_merged(ledger):
    idle = values(imported=1.0)
    record_live(ledger, BASE, BASE + MINUTE, idle)
    record_live(ledger, BASE + 2 * MINUTE, BASE + 3 * MINUTE, idle)
    ledger.record(
        BASE + 3 * MINUTE,
        BASE + 4 * MINUTE,
        idle,
        live_evidence(BASE + 3 * MINUTE),
        1,
        "history_raw",
        "raw_reconstruction",
    )
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM intervals").fetchone()[0] == 3
