"""Durable accounting for grid energy charged to a battery and later resold."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import csv
from datetime import UTC, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from .const import (
    CONF_BATTERY_CHARGE_POWER_ENTITY,
    CONF_GRID_EXPORT_ENTITY,
    CONF_GRID_IMPORT_ENTITY,
    CONF_POWER_ENTITY,
    LOGGER,
)

STOCKHOLM = ZoneInfo("Europe/Stockholm")
RULE_VERSION = 1
CONF_RESALE_SOURCES_NEED_REVIEW = "grid_resale_sources_need_review"
POWER_KEYS = {
    "grid_import": CONF_GRID_IMPORT_ENTITY,
    "grid_export": CONF_GRID_EXPORT_ENTITY,
    "battery": CONF_BATTERY_CHARGE_POWER_ENTITY,
    "solar": CONF_POWER_ENTITY,
}
_LEGACY_POWER_KEYS = {
    "grid_import": "resale_grid_import_entity",
    "grid_export": "resale_grid_export_entity",
    "battery": "resale_battery_power_entity",
    "solar": "resale_solar_power_entity",
}
MAX_CAPTURE_GAP = 120
# Exports are named by a random hex id; the download view accepts only these.
EXPORT_NAME = re.compile(r"[a-f0-9]{32}\.csv")
EXPORT_RETENTION_SECONDS = 24 * 3600
# A live interval without grid charging or battery export is extended by the
# next reading that has none either, up to this length. Only the reading at
# the start of the interval is stored as its evidence.
ZERO_FLOW_MAX_INTERVAL = timedelta(minutes=15)
LEDGER_SCHEMA_VERSION = 3
# Source evidence is stored as [version, [state, unit, reported offset in
# microseconds from the sample time] per role in this order] when that turns
# back into exactly the canonical JSON; other evidence is stored as JSON.
EVIDENCE_ROLES = ("battery", "grid_export", "grid_import", "solar")
COMPACT_EVIDENCE_VERSION = 1


def migrate_resale_options(options: dict) -> tuple[dict, bool]:
    """Reuse shared inputs without silently replacing another feature's sources."""
    migrated = dict(options)
    migrated.pop("grid_resale_enabled", None)
    conflict = False
    for role, legacy_key in _LEGACY_POWER_KEYS.items():
        entity = migrated.pop(legacy_key, None)
        if not entity:
            continue
        shared_key = POWER_KEYS[role]
        if not migrated.get(shared_key):
            migrated[shared_key] = entity
        elif migrated[shared_key] != entity:
            conflict = True
    if migrated.pop("grid_resale_positive_charge", True) is False:
        conflict = True
    if conflict:
        migrated[CONF_RESALE_SOURCES_NEED_REVIEW] = True
    return migrated, bool(migrated.get(CONF_RESALE_SOURCES_NEED_REVIEW))


def resale_sources_configured(options: dict) -> bool:
    """Require distinct shared inputs and acknowledgement of legacy conflicts."""
    selected = [options.get(key) for key in POWER_KEYS.values()]
    return (
        not options.get(CONF_RESALE_SOURCES_NEED_REVIEW)
        and all(isinstance(entity, str) and entity for entity in selected)
        and len(set(selected)) == len(POWER_KEYS)
    )


def power_kw(value: object, unit: str | None) -> float | None:
    """Reject unavailable readings and unsupported units instead of assuming W."""
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(number) or unit not in ("W", "kW"):
        return None
    return number / 1000 if unit == "W" else number


def flows(values: dict[str, float], hours: float) -> tuple[float, float]:
    """Return conservative grid-to-battery and battery-to-grid energy in kWh.

    All PV is allocated to charging/export first, so ambiguous solar flows
    cannot create an allowance or an eligible export. Measurement boundaries
    must be compatible; PV must not include battery inverter output.
    """
    solar = values["solar"]
    charge = min(values["grid_import"], max(0.0, values["battery"] - solar))
    exported = min(
        max(0.0, -values["battery"]), max(0.0, values["grid_export"] - solar)
    )
    return charge * hours, exported * hours


def year_segments(start: datetime, end: datetime):
    """Split an interval exactly at Swedish tax-year boundaries."""
    while start < end:
        year = start.astimezone(STOCKHOLM).year
        boundary = datetime(year + 1, 1, 1, tzinfo=STOCKHOLM).astimezone(UTC)
        stop = min(end, boundary)
        yield year, start, stop
        start = stop


def evidence_digest(payload: str) -> bytes:
    """Identify canonical evidence JSON without indexing the whole text."""
    return hashlib.sha256(payload.encode()).digest()[:16]


def _microseconds(delta: timedelta) -> int:
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def encode_evidence(timestamp_utc: str, payload: str) -> str:
    """Return compact evidence that decodes to exactly payload, else payload."""
    try:
        evidence = json.loads(payload)
        if not isinstance(evidence, dict) or sorted(evidence) != list(EVIDENCE_ROLES):
            return payload
        base = datetime.fromisoformat(timestamp_utc)
        rows: list = [COMPACT_EVIDENCE_VERSION]
        for role in EVIDENCE_ROLES:
            reading = evidence[role]
            if not isinstance(reading, dict) or set(reading) != {
                "reported_utc",
                "state",
                "unit",
            }:
                return payload
            reported = reading["reported_utc"]
            offset = (
                None
                if reported is None
                else _microseconds(datetime.fromisoformat(reported) - base)
            )
            rows.append([reading["state"], reading["unit"], offset])
        compact = json.dumps(rows, separators=(",", ":"))
    except (AttributeError, TypeError, ValueError):
        return payload
    return compact if decode_evidence(timestamp_utc, compact) == payload else payload


def decode_evidence(timestamp_utc: str, stored: str) -> str:
    """Return the canonical evidence JSON of a stored samples row."""
    if not stored.startswith("["):
        return stored
    version, *rows = json.loads(stored)
    if version != COMPACT_EVIDENCE_VERSION or len(rows) != len(EVIDENCE_ROLES):
        raise ValueError(f"Unsupported compact evidence: {stored[:40]}")
    base = datetime.fromisoformat(timestamp_utc)
    return json.dumps(
        {
            role: {
                "reported_utc": (
                    None
                    if offset is None
                    else (base + timedelta(microseconds=offset)).isoformat()
                ),
                "state": state,
                "unit": unit,
            }
            for role, (state, unit, offset) in zip(EVIDENCE_ROLES, rows, strict=True)
        },
        sort_keys=True,
    )


SAMPLES_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS {name} (
        id INTEGER PRIMARY KEY,
        timestamp_utc TEXT NOT NULL,
        source TEXT NOT NULL,
        configuration_id INTEGER NOT NULL REFERENCES configurations(id),
        evidence_json TEXT NOT NULL,
        evidence_sha BLOB NOT NULL,
        UNIQUE(timestamp_utc, source, configuration_id, evidence_sha)
    )
    """


class BackupGate:
    """Keep ledger connections closed while a Home Assistant backup runs.

    Ledgers open a WAL connection per operation, so their -wal/-shm side files
    appear and vanish; a backup that lists them and then finds them gone fails.
    While the gate is paused no connection is open: all data is in the main
    file and the side files are absent for the whole backup.

    Only the caller that paused the gate can resume it, with the token that
    pause() returned. A resume from anyone else, or a second one, does nothing.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._open_sessions = 0
        self._owner: object | None = None

    @property
    def paused(self) -> bool:
        with self._condition:
            return self._owner is not None

    @contextmanager
    def session(self) -> Iterator[None]:
        """Wait while paused, then count the caller as an open session."""
        with self._condition:
            while self._owner is not None:
                self._condition.wait()
            self._open_sessions += 1
        try:
            yield
        finally:
            with self._condition:
                self._open_sessions -= 1
                self._condition.notify_all()

    def pause(self, timeout: float) -> object | None:
        """Hold new sessions, wait for open ones to close, return the token.

        Returns None, and lets sessions continue, when open sessions do not
        close within the timeout or the gate is already paused.
        """
        deadline = time.monotonic() + timeout
        with self._condition:
            if self._owner is not None:
                return None
            token = self._owner = object()
            while self._open_sessions:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._owner = None
                    self._condition.notify_all()
                    return None
                self._condition.wait(remaining)
            return token

    def resume(self, token: object | None) -> None:
        """Let sessions continue if the token is the one that paused the gate."""
        with self._condition:
            if token is None or token is not self._owner:
                return
            self._owner = None
            self._condition.notify_all()


BACKUP_GATE = BackupGate()


def prune_exports(directory: Path, now: float | None = None) -> None:
    """Delete exports older than EXPORT_RETENTION_SECONDS.

    Each export is a full copy of the tax records, so it is kept only long
    enough to be downloaded.
    """
    cutoff = (time.time() if now is None else now) - EXPORT_RETENTION_SECONDS
    for path in directory.iterdir():
        if EXPORT_NAME.fullmatch(path.name) is None:
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except FileNotFoundError:
            pass
        except OSError as err:
            LOGGER.warning("Could not delete old grid resale export %s: %s", path, err)


class ResaleLedger:
    """Keep source evidence and reproducible yearly allowances outside recorder."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """Open a connection that is closed before a backup may start."""
        with BACKUP_GATE.session():
            conn = sqlite3.connect(self.path, timeout=30)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA synchronous=FULL")
                yield conn
            finally:
                conn.close()

    def initialize(self) -> None:
        """Create a ledger, never deleting records on reload or schema changes."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self._session() as conn, conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, LEDGER_SCHEMA_VERSION):
                raise ValueError(f"Unsupported grid resale database version: {version}")
            conn.execute("PRAGMA journal_mode=WAL")
            migrate = self._has_version_2_samples(conn)
            if migrate:
                self._migrate_samples_to_v3(conn)
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS configurations (
                    id INTEGER PRIMARY KEY,
                    created_utc TEXT NOT NULL,
                    options_json TEXT NOT NULL UNIQUE,
                    rule_version INTEGER NOT NULL
                );
                """
                + SAMPLES_TABLE_SQL.format(name="samples")
                + """;
                CREATE INDEX IF NOT EXISTS resale_sample_source ON samples(source);
                CREATE TABLE IF NOT EXISTS year_totals (
                    tax_year INTEGER PRIMARY KEY,
                    grid_charged_kwh REAL NOT NULL,
                    eligible_export_kwh REAL NOT NULL,
                    allowance_kwh REAL NOT NULL,
                    estimated_interval_count INTEGER NOT NULL,
                    interval_count INTEGER NOT NULL,
                    flagged_intervals INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS intervals (
                    start_utc TEXT PRIMARY KEY,
                    end_utc TEXT NOT NULL,
                    tax_year INTEGER NOT NULL,
                    sample_id INTEGER NOT NULL REFERENCES samples(id),
                    quality TEXT NOT NULL,
                    grid_charge_kwh REAL NOT NULL,
                    battery_export_kwh REAL NOT NULL,
                    eligible_kwh REAL NOT NULL,
                    allowance_kwh REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS resale_year
                    ON intervals(tax_year, start_utc);
                CREATE INDEX IF NOT EXISTS resale_end ON intervals(end_utc);
                CREATE TABLE IF NOT EXISTS interval_revisions (
                    id INTEGER PRIMARY KEY,
                    superseded_utc TEXT NOT NULL,
                    replacement_sample_id INTEGER NOT NULL REFERENCES samples(id),
                    start_utc TEXT NOT NULL,
                    end_utc TEXT NOT NULL,
                    tax_year INTEGER NOT NULL,
                    sample_id INTEGER NOT NULL REFERENCES samples(id),
                    quality TEXT NOT NULL,
                    grid_charge_kwh REAL NOT NULL,
                    battery_export_kwh REAL NOT NULL,
                    eligible_kwh REAL NOT NULL,
                    allowance_kwh REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS imports (
                    id INTEGER PRIMARY KEY,
                    created_utc TEXT NOT NULL,
                    start_utc TEXT NOT NULL,
                    end_utc TEXT NOT NULL,
                    source TEXT NOT NULL,
                    inserted INTEGER NOT NULL,
                    skipped INTEGER NOT NULL
                );
                PRAGMA user_version=3;
                """
            )
        if migrate:
            with self._session() as conn:
                conn.execute("VACUUM")
            LOGGER.info("Grid resale ledger compacted (schema 3)")

    @staticmethod
    def _has_version_2_samples(conn: sqlite3.Connection) -> bool:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(samples)")}
        return bool(columns) and "evidence_sha" not in columns

    @staticmethod
    def _migrate_samples_to_v3(conn: sqlite3.Connection) -> None:
        """Rebuild samples with compact evidence, verifying every row.

        Ids are kept, so intervals and revisions still point at their
        evidence. Every stored row must decode back to the original JSON, and
        the row count must match, or nothing is changed.
        """
        LOGGER.info("Compacting the grid resale ledger (schema 3)")
        # Foreign keys must be off to swap the table that others reference.
        conn.commit()
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DROP TABLE IF EXISTS samples_v3")
            conn.execute(SAMPLES_TABLE_SQL.format(name="samples_v3"))
            rows = conn.execute(
                "SELECT id, timestamp_utc, source, configuration_id, evidence_json "
                "FROM samples ORDER BY id"
            )
            batch = []
            for sample_id, stamp, source, configuration_id, payload in rows:
                stored = encode_evidence(stamp, payload)
                if decode_evidence(stamp, stored) != payload:
                    raise ValueError(f"Sample {sample_id} would not round-trip")
                batch.append(
                    (
                        sample_id,
                        stamp,
                        source,
                        configuration_id,
                        stored,
                        evidence_digest(payload),
                    )
                )
                if len(batch) >= 5000:
                    conn.executemany(
                        "INSERT INTO samples_v3 VALUES (?, ?, ?, ?, ?, ?)", batch
                    )
                    batch.clear()
            if batch:
                conn.executemany(
                    "INSERT INTO samples_v3 VALUES (?, ?, ?, ?, ?, ?)", batch
                )
            old_count = conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
            new_count = conn.execute("SELECT COUNT(*) FROM samples_v3").fetchone()[0]
            if old_count != new_count:
                raise ValueError(
                    f"Ledger migration copied {new_count} of {old_count} samples"
                )
            conn.execute("DROP TABLE samples")
            conn.execute("ALTER TABLE samples_v3 RENAME TO samples")
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError("Ledger migration broke a sample reference")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")

    def configuration(self, options: dict) -> int:
        """Retain the source mapping and polarity used for each observation."""
        payload = json.dumps(options, sort_keys=True)
        with self._session() as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO configurations "
                "(created_utc, options_json, rule_version) VALUES (?, ?, ?)",
                (datetime.now(UTC).isoformat(), payload, RULE_VERSION),
            )
            return conn.execute(
                "SELECT id FROM configurations WHERE options_json=?", (payload,)
            ).fetchone()[0]

    def note_gap(self, start: datetime, end: datetime, configuration_id: int) -> None:
        """Retain downtime evidence without preventing a later historical fill."""
        with self._session() as conn, conn:
            self._insert_sample(
                conn,
                start.isoformat(),
                "restart_gap",
                configuration_id,
                json.dumps({"end_utc": end.isoformat(), "reason": "restart"}),
            )

    def record(
        self,
        start: datetime,
        end: datetime,
        values: dict[str, float] | None,
        evidence: dict,
        configuration_id: int,
        source: str = "live",
        quality: str = "measured",
    ) -> int:
        """Store evidence and nonoverlapping intervals atomically.

        Historical inserts replay affected years, including already-recorded
        exports. Export is processed before charging in the same interval.
        """
        with self._session() as conn, conn:
            inserted, replay_from = self._record(
                conn, start, end, values, evidence, configuration_id, source, quality
            )
            for year, since in replay_from.items():
                self._replay(conn, year, since)
        return inserted

    def record_many(
        self, rows: list, configuration_id: int, source: str
    ) -> tuple[int, int]:
        """Commit a historical chunk and replay each affected year only once."""
        inserted = skipped = 0
        replay_from: dict[int, str] = {}
        with self._session() as conn, conn:
            for start, end, values, evidence, quality in rows:
                added, affected = self._record(
                    conn,
                    start,
                    end,
                    values,
                    evidence,
                    configuration_id,
                    source,
                    quality,
                )
                inserted += added
                skipped += not added
                for year, since in affected.items():
                    replay_from[year] = min(since, replay_from.get(year, since))
            for year, since in replay_from.items():
                self._replay(conn, year, since)
        return inserted, skipped

    def _record(
        self,
        conn: sqlite3.Connection,
        start: datetime,
        end: datetime,
        values: dict[str, float] | None,
        evidence: dict,
        configuration_id: int,
        source: str,
        quality: str,
    ) -> tuple[int, dict[int, str]]:
        """Insert one observation; return the count and, per tax year, the
        start of the earliest interval whose successors need a replay."""
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            raise ValueError("A resale interval must have increasing aware timestamps")
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        if values is not None and (
            set(values) != set(POWER_KEYS)
            or any(not math.isfinite(v) for v in values.values())
            or any(values[key] < 0 for key in ("grid_import", "grid_export", "solar"))
        ):
            raise ValueError("Invalid resale power readings")
        inserted = 0
        replay_from: dict[int, str] = {}

        def needs_replay(year: int, since: str) -> None:
            replay_from[year] = min(since, replay_from.get(year, since))

        if self._extend_zero_flow_interval(
            conn, start, end, values, configuration_id, source, quality
        ):
            return 0, replay_from
        payload = json.dumps(evidence, sort_keys=True)
        sample_id = self._insert_sample(
            conn, start.isoformat(), source, configuration_id, payload
        )
        for year, begin, stop in year_segments(start, end):
            overlaps = conn.execute(
                "SELECT * FROM intervals WHERE start_utc < ? AND end_utc > ?",
                (stop.isoformat(), begin.isoformat()),
            ).fetchall()
            if overlaps:
                if (
                    source != "history_raw"
                    or quality != "raw_reconstruction"
                    or values is None
                    or any(
                        row["quality"] != "missing_or_stale"
                        or row["grid_charge_kwh"] != 0
                        or row["battery_export_kwh"] != 0
                        or row["eligible_kwh"] != 0
                        for row in overlaps
                    )
                ):
                    continue
                self._archive_invalid_intervals(conn, overlaps, begin, stop, sample_id)
                needs_replay(
                    year,
                    min(min(row["start_utc"] for row in overlaps), begin.isoformat()),
                )
            charged, exported = (
                flows(values, (stop - begin).total_seconds() / 3600)
                if values is not None
                else (0.0, 0.0)
            )
            previous = conn.execute(
                "SELECT allowance_kwh FROM intervals WHERE tax_year=? "
                "AND end_utc<=? ORDER BY start_utc DESC LIMIT 1",
                (year, begin.isoformat()),
            ).fetchone()
            allowance = previous[0] if previous else 0.0
            eligible = min(allowance, exported)
            conn.execute(
                "INSERT INTO intervals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    begin.isoformat(),
                    stop.isoformat(),
                    year,
                    sample_id,
                    quality,
                    charged,
                    exported,
                    eligible,
                    allowance - eligible + charged,
                ),
            )
            inserted += 1
            conn.execute(
                "INSERT INTO year_totals VALUES (?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(tax_year) DO UPDATE SET "
                "grid_charged_kwh=grid_charged_kwh+excluded.grid_charged_kwh, "
                "eligible_export_kwh=eligible_export_kwh+excluded.eligible_export_kwh, "
                "allowance_kwh=excluded.allowance_kwh, "
                "estimated_interval_count=estimated_interval_count+excluded.estimated_interval_count, "
                "interval_count=interval_count+1, flagged_intervals=flagged_intervals+excluded.flagged_intervals",
                (
                    year,
                    charged,
                    eligible,
                    allowance - eligible + charged,
                    int(quality == "hourly_estimate"),
                    int(quality != "measured"),
                ),
            )
            if conn.execute(
                "SELECT 1 FROM intervals WHERE tax_year=? AND start_utc>? LIMIT 1",
                (year, begin.isoformat()),
            ).fetchone():
                needs_replay(year, begin.isoformat())
        return inserted, replay_from

    @staticmethod
    def _insert_sample(
        conn: sqlite3.Connection,
        timestamp_utc: str,
        source: str,
        configuration_id: int,
        payload: str,
    ) -> int:
        """Store evidence once and return its id."""
        digest = evidence_digest(payload)
        conn.execute(
            "INSERT OR IGNORE INTO samples "
            "(timestamp_utc, source, configuration_id, evidence_json, evidence_sha) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                timestamp_utc,
                source,
                configuration_id,
                encode_evidence(timestamp_utc, payload),
                digest,
            ),
        )
        return conn.execute(
            "SELECT id FROM samples WHERE timestamp_utc=? AND source=? "
            "AND configuration_id=? AND evidence_sha=?",
            (timestamp_utc, source, configuration_id, digest),
        ).fetchone()[0]

    @staticmethod
    def _extend_zero_flow_interval(
        conn: sqlite3.Connection,
        start: datetime,
        end: datetime,
        values: dict[str, float] | None,
        configuration_id: int,
        source: str,
        quality: str,
    ) -> bool:
        """Extend the latest live zero-flow interval instead of adding one.

        Only when neither interval charges from or exports to the grid, they
        are contiguous, in one tax year, of one quality and configuration, and
        the result is at most ZERO_FLOW_MAX_INTERVAL long. Allowances and
        totals are unchanged by such an interval, so nothing needs a replay.
        """
        if source != "live":
            return False
        segments = list(year_segments(start, end))
        if len(segments) != 1:
            return False
        if values is not None and flows(
            values, (end - start).total_seconds() / 3600
        ) != (0.0, 0.0):
            return False
        previous = conn.execute(
            "SELECT i.start_utc, i.tax_year, i.quality, i.grid_charge_kwh, "
            "i.battery_export_kwh, i.eligible_kwh, s.source, s.configuration_id "
            "FROM intervals i JOIN samples s ON s.id = i.sample_id "
            "WHERE i.end_utc = ?",
            (start.isoformat(),),
        ).fetchone()
        if (
            previous is None
            or previous["tax_year"] != segments[0][0]
            or previous["quality"] != quality
            or previous["grid_charge_kwh"] != 0
            or previous["battery_export_kwh"] != 0
            or previous["eligible_kwh"] != 0
            or previous["source"] != "live"
            or previous["configuration_id"] != configuration_id
            or end - datetime.fromisoformat(previous["start_utc"])
            > ZERO_FLOW_MAX_INTERVAL
            or conn.execute(
                "SELECT 1 FROM intervals WHERE start_utc >= ? LIMIT 1",
                (start.isoformat(),),
            ).fetchone()
        ):
            return False
        conn.execute(
            "UPDATE intervals SET end_utc=? WHERE start_utc=?",
            (end.isoformat(), previous["start_utc"]),
        )
        return True

    @staticmethod
    def _archive_invalid_intervals(
        conn: sqlite3.Connection,
        overlaps: list[sqlite3.Row],
        start: datetime,
        end: datetime,
        replacement_sample_id: int,
    ) -> None:
        """Keep rejected calculations and evidence when raw history repairs them."""
        for row in overlaps:
            conn.execute(
                "INSERT INTO interval_revisions "
                "(superseded_utc, replacement_sample_id, start_utc, end_utc, tax_year, "
                "sample_id, quality, grid_charge_kwh, battery_export_kwh, eligible_kwh, allowance_kwh) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now(UTC).isoformat(),
                    replacement_sample_id,
                    *tuple(row),
                ),
            )
            conn.execute("DELETE FROM intervals WHERE start_utc=?", (row["start_utc"],))
            for begin, stop in (
                (datetime.fromisoformat(row["start_utc"]), start),
                (end, datetime.fromisoformat(row["end_utc"])),
            ):
                if begin < stop:
                    conn.execute(
                        "INSERT INTO intervals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (begin.isoformat(), stop.isoformat(), *tuple(row)[2:]),
                    )

    @staticmethod
    def _replay(conn: sqlite3.Connection, year: int, since: str = "") -> None:
        """Recompute allowances from the interval starting at since onward.

        Intervals before since are unchanged, so the running totals start from
        their sums and the last one's allowance instead of a full-year pass.
        """
        prefix = conn.execute(
            "SELECT COALESCE(SUM(grid_charge_kwh), 0), COALESCE(SUM(eligible_kwh), 0), "
            "COALESCE(SUM(quality='hourly_estimate'), 0), "
            "COALESCE(SUM(quality!='measured'), 0), COUNT(*) "
            "FROM intervals WHERE tax_year=? AND start_utc<?",
            (year, since),
        ).fetchone()
        charged, exported, estimated, flagged, count = prefix
        last = conn.execute(
            "SELECT allowance_kwh FROM intervals WHERE tax_year=? AND start_utc<? "
            "ORDER BY start_utc DESC LIMIT 1",
            (year, since),
        ).fetchone()
        allowance = last[0] if last else 0.0
        rows = conn.execute(
            "SELECT * FROM intervals WHERE tax_year=? AND start_utc>=? "
            "ORDER BY start_utc",
            (year, since),
        ).fetchall()
        for row in rows:
            eligible = min(allowance, row["battery_export_kwh"])
            allowance += row["grid_charge_kwh"] - eligible
            charged += row["grid_charge_kwh"]
            exported += eligible
            estimated += row["quality"] == "hourly_estimate"
            flagged += row["quality"] != "measured"
            conn.execute(
                "UPDATE intervals SET eligible_kwh=?, allowance_kwh=? WHERE start_utc=?",
                (eligible, allowance, row["start_utc"]),
            )
        conn.execute(
            "UPDATE year_totals SET grid_charged_kwh=?, eligible_export_kwh=?, "
            "allowance_kwh=?, estimated_interval_count=?, interval_count=?, "
            "flagged_intervals=? WHERE tax_year=?",
            (charged, exported, allowance, estimated, count + len(rows), flagged, year),
        )

    def summary(self, now: datetime) -> dict:
        """Read the selected tax year without carrying a prior year's allowance."""
        year = now.astimezone(STOCKHOLM).year
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM year_totals WHERE tax_year=?", (year,)
            ).fetchone()
            coverage = conn.execute(
                "SELECT (SELECT MIN(start_utc) FROM intervals), "
                "(SELECT MAX(end_utc) FROM intervals)"
            ).fetchone()
            gaps = conn.execute(
                "SELECT COUNT(*) FROM samples WHERE source='restart_gap'"
            ).fetchone()[0]
            return {
                **(
                    dict(row)
                    if row
                    else {
                        "grid_charged_kwh": 0.0,
                        "eligible_export_kwh": 0.0,
                        "allowance_kwh": 0.0,
                        "estimated_interval_count": 0,
                        "interval_count": 0,
                        "flagged_intervals": 0,
                    }
                ),
                "tax_year": year,
                "coverage_start": coverage[0],
                "last_recorded_utc": coverage[1],
                "rule_version": RULE_VERSION,
                "recorded_restart_gaps": gaps,
                "history_import_count": conn.execute(
                    "SELECT COUNT(*) FROM imports"
                ).fetchone()[0],
            }

    def latest_end(self) -> datetime | None:
        with self._session() as conn:
            value = conn.execute("SELECT MAX(end_utc) FROM intervals").fetchone()[0]
        return datetime.fromisoformat(value) if value else None

    def log_import(
        self, start: datetime, end: datetime, source: str, inserted: int, skipped: int
    ) -> None:
        with self._session() as conn, conn:
            conn.execute(
                "INSERT INTO imports (created_utc, start_utc, end_utc, source, inserted, skipped) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    datetime.now(UTC).isoformat(),
                    start.isoformat(),
                    end.isoformat(),
                    source,
                    inserted,
                    skipped,
                ),
            )

    def export_csv(self, directory: Path) -> Path:
        """Export every table from one read transaction to a private CSV file."""
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        prune_exports(directory)
        path = directory / f"{uuid4().hex}.csv"
        tables = (
            "configurations",
            "samples",
            "intervals",
            "interval_revisions",
            "year_totals",
            "imports",
        )
        try:
            with self._session() as conn, open(
                path,
                "x",
                encoding="utf-8-sig",
                newline="",
                opener=lambda name, flags: os.open(name, flags, 0o600),
            ) as output:
                conn.execute("BEGIN")
                columns = {
                    table: [
                        r[1]
                        for r in conn.execute(f"PRAGMA table_info({table})")
                        if r[1] != "evidence_sha"
                    ]
                    for table in tables
                }
                fields = list(
                    dict.fromkeys(key for cols in columns.values() for key in cols)
                )
                writer = csv.DictWriter(output, fieldnames=["record_type", *fields])
                writer.writeheader()
                for table in tables:
                    for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                        record = dict(row)
                        if table == "samples":
                            record.pop("evidence_sha", None)
                            record["evidence_json"] = decode_evidence(
                                record["timestamp_utc"], record["evidence_json"]
                            )
                        writer.writerow({"record_type": table, **record})
        except (OSError, sqlite3.Error):
            path.unlink(missing_ok=True)
            raise
        return path
