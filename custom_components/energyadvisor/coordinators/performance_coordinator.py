"""Passive evidence capture, daily evaluation and persistent reports."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
import logging
import sqlite3
from typing import TYPE_CHECKING

from homeassistant.components.recorder import get_instance
from homeassistant.core import (
    EVENT_CALL_SERVICE,
    Event,
    HomeAssistant,
    ServiceCall,
    callback,
)
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

try:
    from homeassistant.helpers.target import (
        TargetSelection,
        async_extract_referenced_entity_ids,
    )
except ModuleNotFoundError as err:
    if err.name != "homeassistant.helpers.target":
        raise
    # Home Assistant 2025 keeps target resolution in the service helper.
    from homeassistant.helpers.service import (
        async_extract_referenced_entity_ids as _extract_service_targets,
    )

    def _service_targets(hass: HomeAssistant, data: dict) -> set[str]:
        selected = _extract_service_targets(
            hass, ServiceCall(hass, "number", "set_value", data)
        )
        return selected.referenced | selected.indirectly_referenced

else:

    def _service_targets(hass: HomeAssistant, data: dict) -> set[str]:
        selected = async_extract_referenced_entity_ids(hass, TargetSelection(data))
        return selected.referenced | selected.indirectly_referenced


from ..const import DOMAIN
from ..performance import (
    FORMULA_VERSION,
    HEATER_RUN_FIELDS,
    DayEvidence,
    aggregate_days,
    day_bounds,
    evaluate_day,
    exclusion_reasons,
    finite,
)
from ..performance_config import PREFIX, EvaluationSettings, source_entities
from ..performance_history import build_evidence, load_recorder
from ..util import on_event_loop

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from ..sensor.batterychargemodesensor import BatteryChargeModeSensor
    from ..sensor.price import PriceSensor
    from ..sensor.waterheaterschedulesensor import (
        WaterHeaterDiagnosticsSensor,
        WaterHeaterScheduleSensor,
    )

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1
EVIDENCE_DAYS = 35
RESULT_DAYS = 400


SAVE_DELAY_S = 10
HEARTBEAT_SAVE_DELAY_S = 900
PRUNE_INTERVAL_S = 3600


class PerformanceCoordinator(DataUpdateCoordinator[dict]):
    """Observe plans and HA events without issuing any equipment commands."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        price: PriceSensor,
        battery: BatteryChargeModeSensor,
        heater: WaterHeaterScheduleSensor,
        diagnostics: WaterHeaterDiagnosticsSensor,
    ) -> None:
        super().__init__(hass, _LOGGER, name="Energy Advisor performance")
        self.entry = entry
        self.price = price
        self.battery = battery
        self.heater = heater
        self.diagnostics = diagnostics
        self.settings = EvaluationSettings.from_options(dict(entry.options))
        self.entities = source_entities(dict(entry.options))
        self._store: Store[dict] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.performance.{entry.entry_id}"
        )
        self._evidence_store: Store[dict] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.performance_evidence.{entry.entry_id}"
        )
        self._archives: dict[str, dict] = {}
        self._state: dict = {
            "results": {},
            "prices": {},
            "battery_plans": {},
            "heater_plans": {},
            "writes": [],
            "contexts": {},
            "capture_segments": [],
            "observer_first_seen": None,
        }
        self._lock = asyncio.Lock()
        self._unsubscribers = []
        self._tasks: set[asyncio.Task] = set()
        self._stopping = False
        self._capture_start: float | None = None
        self._last_prune: float | None = None

    async def _async_update_data(self) -> dict:
        """Keep the published report; evaluation pushes new ones.

        Entities still request a refresh, for example when they are added
        with update_before_add, and HA drops an entity whose refresh raises.
        """
        return self.data

    async def async_setup(self) -> None:
        restored = await self._store.async_load()
        if restored:
            self._state.update(restored)
        for result in self._state["results"].values():
            result.setdefault("source", "recorder")
            result.setdefault("evidence_schema_version", None)
        if (
            self._state["observer_first_seen"] is None
            and self._state["capture_segments"]
        ):
            self._state["observer_first_seen"] = min(
                row[0] for row in self._state["capture_segments"]
            )
        self._archives = await self._evidence_store.async_load() or {}
        self._publish()
        self._unsubscribers.extend(
            [
                self.price.async_add_update_listener(self._capture_plans),
                self.battery.async_add_update_listener(self._capture_plans),
                self.heater.async_add_update_listener(self._capture_plans),
                self.hass.bus.async_listen(EVENT_CALL_SERVICE, self._service_called),
                self.hass.bus.async_listen(
                    "automation_triggered", self._automation_triggered
                ),
                async_track_state_change_event(
                    self.hass,
                    [self.entities["charge_limit"], self.entities["discharge_limit"]],
                    self._limit_changed,
                ),
                async_track_time_interval(
                    self.hass, self._heartbeat, timedelta(minutes=1)
                ),
            ]
        )
        when = dt_util.parse_time(self.entry.options.get(PREFIX + "time", "00:20:00"))
        if when is None:
            raise ValueError("Invalid performance evaluation time")
        self._unsubscribers.append(
            async_track_time_change(
                self.hass,
                self._daily,
                hour=when.hour,
                minute=when.minute,
                second=when.second,
            )
        )
        self._heartbeat(dt_util.utcnow())
        self._spawn(self._catch_up())

    def _spawn(self, coroutine) -> None:
        if self._stopping:
            coroutine.close()
            return
        task = self.hass.async_create_background_task(
            coroutine, "energyadvisor performance"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def async_shutdown(self) -> None:
        self._stopping = True
        for remove in self._unsubscribers:
            remove()
        self._unsubscribers.clear()
        for task in tuple(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
        # A service evaluation can also be in flight.
        async with self._lock:
            await self._store.async_save(self._storage_data())
            await self._evidence_store.async_save(dict(self._archives))
        await super().async_shutdown()

    @callback
    def _heartbeat(self, now: datetime) -> None:
        stamp = now.timestamp()
        if self._state["observer_first_seen"] is None:
            self._state["observer_first_seen"] = stamp
        if (
            self._capture_start is None
            or stamp - self._state["capture_segments"][-1][1] > 120
        ):
            self._capture_start = stamp
            self._state["capture_segments"].append([stamp, stamp])
        self._state["capture_segments"][-1][1] = stamp
        self._capture_plans()
        # The heartbeat runs every minute. Pruning and saving that often
        # rewrote the whole store each minute; a lost heartbeat only shortens
        # the recorded uptime, and shutdown saves everything.
        if self._last_prune is not None and stamp - self._last_prune < PRUNE_INTERVAL_S:
            self._schedule_save(HEARTBEAT_SAVE_DELAY_S)
            return
        self._last_prune = stamp
        cutoff = stamp - EVIDENCE_DAYS * 86400
        for key in ("prices", "battery_plans", "heater_plans"):
            self._state[key] = {
                k: row for k, row in self._state[key].items() if row["end"] >= cutoff
            }
        self._state["writes"] = [
            row for row in self._state["writes"] if row["time"] >= cutoff
        ]
        self._state["capture_segments"] = [
            row for row in self._state["capture_segments"] if row[1] >= cutoff
        ]
        self._state["contexts"] = dict(list(self._state["contexts"].items())[-20000:])
        self._schedule_save(HEARTBEAT_SAVE_DELAY_S)

    @callback
    def _capture_plans(self) -> None:
        now = dt_util.utcnow().timestamp()
        rates = self.price.rates
        for rate in rates:
            cost, credit = finite(rate.get("cost")), finite(rate.get("credit"))
            if cost is None or credit is None:
                continue
            start, end = rate["start"].timestamp(), rate["end"].timestamp()
            key = str(start)
            if start <= now < end or start > now or key not in self._state["prices"]:
                self._state["prices"][key] = {
                    "start": start,
                    "end": end,
                    "cost": cost,
                    "credit": credit,
                    "currency": self.price.currency,
                }
        if self.battery.available:
            current = next(
                (
                    rate
                    for rate in rates
                    if rate["start"].timestamp() <= now < rate["end"].timestamp()
                ),
                None,
            )
            target = finite(self.battery.extra_state_attributes.get("target_soc"))
            if current is not None and target is not None:
                start = current["start"].timestamp()
                self._state["battery_plans"][str(start)] = {
                    "start": start,
                    "end": current["end"].timestamp(),
                    "mode": self.battery.state,
                    "target_soc": target,
                    "captured": now,
                }
        if (
            getattr(self.heater, "hass", None) is not None
            and self.heater._plan is not None
        ):
            plan = self.heater._plan
            key = str(plan.window_start.timestamp())
            self._state["heater_plans"][key] = {
                "id": key,
                "start": plan.window_start.timestamp(),
                "end": plan.window_end.timestamp(),
                "required_hours": plan.required_runtime_hours,
                "runtime_capped": plan.runtime_capped,
                "slots": [
                    {"start": s.start.timestamp(), "end": s.end.timestamp()}
                    for s in plan.selected_slots
                ],
            }
        self._schedule_save()

    def _schedule_save(self, delay: float = SAVE_DELAY_S) -> None:
        """Save within delay seconds; an earlier pending save is kept."""
        if not self._stopping:
            self._store.async_delay_save(
                on_event_loop(self.hass, self._storage_data), delay
            )

    def _storage_data(self) -> dict:
        # Evidence records are replaced, not mutated. Only containers and the
        # active uptime segment need copying before an executor can read them.
        return {
            "results": dict(self._state["results"]),
            "prices": dict(self._state["prices"]),
            "battery_plans": dict(self._state["battery_plans"]),
            "heater_plans": dict(self._state["heater_plans"]),
            "contexts": dict(self._state["contexts"]),
            "writes": list(self._state["writes"]),
            "capture_segments": [list(row) for row in self._state["capture_segments"]],
            "observer_first_seen": self._state["observer_first_seen"],
        }

    @callback
    def _automation_triggered(self, event: Event) -> None:
        entity = event.data.get("entity_id")
        if entity in self.entry.options.get(PREFIX + "phase_guard_automations", []):
            self._state["contexts"][event.context.id] = "phase_guard"
        elif entity in self.entry.options.get(PREFIX + "controller_automations", []):
            self._state["contexts"][event.context.id] = "controller"
        else:
            return
        self._schedule_save()

    @callback
    def _service_called(self, event: Event) -> None:
        data = event.data
        parent_cause = self._state["contexts"].get(event.context.parent_id)
        if parent_cause:
            self._state["contexts"][event.context.id] = parent_cause
        if data.get("domain") != "number" or data.get("service") != "set_value":
            return
        service_data = data.get("service_data", {})
        targets = _service_targets(self.hass, service_data)
        value = finite(service_data.get("value"))
        if value is None:
            return
        for entity in (self.entities["charge_limit"], self.entities["discharge_limit"]):
            if entity not in targets:
                continue
            previous = self.hass.states.get(entity)
            self._state["writes"].append(
                {
                    "kind": "request",
                    "time": event.time_fired.timestamp(),
                    "entity": entity,
                    "value": value,
                    "old": finite(previous.state) if previous else None,
                    "context": event.context.id,
                }
            )
        self._schedule_save()

    @callback
    def _limit_changed(self, event: Event) -> None:
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if (
            old is None
            or new is None
            or finite(new.state) is None
            or old.state == new.state
        ):
            return
        self._state["writes"].append(
            {
                "kind": "change",
                "time": event.time_fired.timestamp(),
                "entity": event.data["entity_id"],
                "old": finite(old.state),
                "value": finite(new.state),
                "context": event.context.id,
            }
        )
        self._schedule_save()

    @callback
    def _daily(self, _now: datetime) -> None:
        self._spawn(self._scheduled_evaluate(dt_util.now().date() - timedelta(days=1)))

    async def _scheduled_evaluate(self, day: date) -> None:
        # One bad day (for example a damaged archive) must not stop the
        # evaluation of the days after it.
        try:
            await self.async_evaluate(day)
        except Exception:
            _LOGGER.exception("Performance evaluation failed for %s", day)

    async def _catch_up(self) -> None:
        # Let Recorder and entity platforms finish startup before querying.
        await asyncio.sleep(30)
        yesterday = dt_util.now().date() - timedelta(days=1)
        results = self._state["results"]
        for offset in range(30):
            if self._stopping:
                return
            day = yesterday - timedelta(days=offset)
            if (
                day == yesterday
                or results.get(day.isoformat(), {}).get("status") != "ok"
            ):
                await self._scheduled_evaluate(day)
                result = self._state["results"].get(day.isoformat(), {})
                if result.get("status") != "ok" and day.isoformat() in self._archives:
                    try:
                        result = await self.async_evaluate(day, rescore_only=True)
                    except Exception:
                        _LOGGER.exception(
                            "Unable to rescore archived evidence for %s", day
                        )
                _LOGGER.info(
                    "Performance catch-up %s: %s %s",
                    day,
                    result.get("status", "not_evaluated"),
                    result.get("exclusions", []),
                )
        await self._rescore_outdated()

    async def _rescore_outdated(self) -> None:
        for key in sorted(self._archives):
            if self._stopping:
                return
            result = self._state["results"].get(key)
            if result and result.get("formula_version") != FORMULA_VERSION:
                try:
                    await self.async_evaluate(
                        date.fromisoformat(key), rescore_only=True
                    )
                except ValueError as err:
                    if str(err) == "archive_schema_outdated":
                        result.setdefault("flags", [])
                        if "archive_schema_outdated" not in result["flags"]:
                            result["flags"].append("archive_schema_outdated")
                        self._schedule_save()
                    else:
                        _LOGGER.warning("Unable to rescore %s: %s", key, err)
                except Exception:
                    _LOGGER.exception("Unable to rescore %s", key)
                await asyncio.sleep(0)

    async def async_rescore_all(self) -> dict:
        if self._stopping:
            raise ValueError("Performance evaluation is shutting down")
        days = [date.fromisoformat(key) for key in sorted(self._archives)]

        async def run() -> None:
            for day in days:
                if self._stopping:
                    break
                try:
                    await self.async_evaluate(day, rescore_only=True)
                except ValueError as err:
                    _LOGGER.warning("Unable to rescore %s: %s", day, err)
                except Exception:
                    _LOGGER.exception("Unable to rescore %s", day)
                await asyncio.sleep(0)

        self._spawn(run())
        return {"days_queued": len(days)}

    def _publish(self) -> None:
        yesterday = dt_util.now().date() - timedelta(days=1)
        results = self._state["results"]
        groups = {
            key: {"count": 0, "dates": []}
            for key in (
                "scored_from_recorder",
                "scored_from_archive",
                "insufficient_data",
                "unrecoverable",
            )
        }
        exclusions = {}
        for offset in range(30):
            key = (yesterday - timedelta(days=offset)).isoformat()
            result = results.get(key)
            if (
                result
                and result.get("status") == "ok"
                and result.get("score") is not None
            ):
                group = "scored_from_" + result.get("source", "recorder")
            elif (
                result
                and result.get("status") == "unrecoverable"
                and key not in self._archives
            ):
                group = "unrecoverable"
            else:
                group = "insufficient_data"
            groups[group]["dates"].append(key)
            groups[group]["count"] += 1
            if group in ("insufficient_data", "unrecoverable"):
                exclusions[key] = (
                    result.get("exclusions")
                    or exclusion_reasons(result.get("missing_required", []))
                    or ["not_evaluated"]
                    if result
                    else ["not_evaluated"]
                )
        self.async_set_updated_data(
            {
                "yesterday": results.get(yesterday.isoformat()),
                "rolling_7_days": aggregate_days(results, yesterday, 7),
                "rolling_30_days": aggregate_days(results, yesterday, 30),
                "day_status_summary": groups,
                "exclusions": exclusions,
            }
        )

    def _evaluation_settings(self) -> EvaluationSettings:
        options = self.entry.options
        override = finite(options.get(PREFIX + "heater_kw"))
        attributes = getattr(self.diagnostics, "extra_state_attributes", {}) or {}
        average = finite(attributes.get("average_heating_power_w"))
        maximum = finite(attributes.get("max_heating_power_w"))
        if override is not None:
            return replace(
                self.settings,
                heater_avg_kw=override,
                heater_max_kw=override,
                heater_power_source="performance_heater_kw",
            )
        if attributes.get("power_model_status") == "learned" and average and maximum:
            return replace(
                self.settings,
                heater_avg_kw=average / 1000,
                heater_max_kw=maximum / 1000,
                heater_power_source="learned",
            )
        configured_w = finite(options.get("water_heater_power_w"))
        configured = (
            configured_w / 1000 if configured_w is not None else self.settings.heater_kw
        )
        return replace(
            self.settings,
            heater_avg_kw=configured,
            heater_max_kw=configured,
            heater_power_source="water_heater_power_w",
        )

    def _archive_evidence(
        self, evidence: DayEvidence, result: dict, settings: EvaluationSettings
    ) -> dict:
        start, end = day_bounds(date.fromisoformat(evidence.day), evidence.timezone)
        completing = [p for p in evidence.heater_plans if start < p["end"] <= end]
        heater_start = min((p["start"] for p in completing), default=start)
        series = {}
        totals = dict(evidence.totals)
        for phase in ("phase_1", "phase_2", "phase_3"):
            totals[phase + "_max_a"] = result["safety"]["phases"][phase]["max_a"]
            series[phase] = tuple(
                replace(
                    row,
                    start=max(start, row.start),
                    end=min(end, row.end),
                    attributes={},
                    context=None,
                )
                for row in evidence.series.get(phase, ())
                if isinstance(row.value, (int, float))
                and row.value > settings.archive_phase_floor_a
                and row.end > start
                and row.start < end
            )
        for role in ("heater_switch", "heater_power", "heater_auto"):
            series[role] = tuple(
                replace(
                    row,
                    start=max(heater_start, row.start),
                    end=min(end, row.end),
                    value=(
                        settings.heating_threshold_w + 1.0
                        if role == "heater_power"
                        and isinstance(row.value, (int, float))
                        and row.value > settings.heating_threshold_w
                        else (
                            settings.heating_threshold_w
                            if role == "heater_power"
                            and isinstance(row.value, (int, float))
                            else row.value
                        )
                    ),
                    attributes=(
                        {"cause": row.attributes["cause"]}
                        if role == "heater_switch"
                        and row.attributes.get("cause") not in (None, "unknown")
                        else {}
                    ),
                    context=None,
                )
                for row in evidence.series.get(role, ())
                if row.end > heater_start and row.start < end
            )
        for role, rows in series.items():
            merged = []
            for row in rows:
                if (
                    merged
                    and merged[-1].end == row.start
                    and merged[-1].value == row.value
                    and merged[-1].attributes == row.attributes
                ):
                    merged[-1] = replace(merged[-1], end=row.end)
                else:
                    merged.append(row)
            series[role] = tuple(merged)
        compact = replace(
            evidence,
            series=series,
            totals=totals,
            writes=tuple(
                row for row in evidence.writes if start <= row["time"] <= end + 900
            ),
            phase_floor_a=settings.archive_phase_floor_a,
            archived_safety=result["safety"],
            heater_threshold_w=settings.heating_threshold_w,
            archived_heater_runs={
                key: result["water_heater"][key] for key in HEATER_RUN_FIELDS
            },
        )
        return compact.to_dict()

    async def async_evaluate(self, day: date, *, rescore_only: bool = False) -> dict:
        if day >= dt_util.now().date():
            raise ValueError("Evaluate a completed local calendar day")
        if day < dt_util.now().date() - timedelta(days=RESULT_DAYS):
            raise ValueError("Date is outside the 400-day performance report retention")
        async with self._lock:
            if self._stopping:
                raise ValueError("Performance evaluation is shutting down")
            entities = {
                **self.entities,
                "price": self.price.entity_id,
                "battery_plan": self.battery.entity_id,
                "heater_plan": self.heater.entity_id,
                "heater_diagnostics": self.diagnostics.entity_id,
            }
            guard = self.entry.options.get(PREFIX + "phase_guard_entity")
            if guard:
                entities["phase_guard"] = guard
            try:
                if rescore_only:
                    archive = self._archives.get(day.isoformat())
                    if archive is None:
                        raise ValueError("No evidence archive for date")
                    try:
                        evidence = DayEvidence.from_dict(archive)
                    except ValueError as err:
                        if str(err) == "archive_schema_outdated":
                            old = self._state["results"].get(day.isoformat())
                            if (
                                old is not None
                                and "archive_schema_outdated"
                                not in old.setdefault("flags", [])
                            ):
                                old["flags"].append("archive_schema_outdated")
                                self._schedule_save()
                                self._publish()
                        raise
                    previous = self._state["results"].get(day.isoformat(), {})
                    if previous.get("safety") is not None:
                        evidence = replace(evidence, archived_safety=previous["safety"])
                    previous_heater = previous.get("water_heater", {})
                    if all(key in previous_heater for key in HEATER_RUN_FIELDS):
                        evidence = replace(
                            evidence,
                            archived_heater_runs={
                                key: previous_heater[key] for key in HEATER_RUN_FIELDS
                            },
                        )
                else:
                    try:
                        recorder = get_instance(self.hass)
                    except KeyError as err:
                        raise ValueError(
                            "Recorder must be enabled for performance evaluation"
                        ) from err
                    snapshot = await recorder.async_add_executor_job(
                        load_recorder,
                        self.hass,
                        day,
                        self.hass.config.time_zone,
                        entities,
                    )
                    journal = self._storage_data()
                    journal.pop("results")
                    evidence = await self.hass.async_add_executor_job(
                        build_evidence,
                        day,
                        self.hass.config.time_zone,
                        entities,
                        snapshot,
                        journal,
                    )
                settings = self._evaluation_settings()
                result = await self.hass.async_add_executor_job(
                    evaluate_day, evidence, settings
                )
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as err:
                if not rescore_only:
                    self.async_set_update_error(UpdateFailed(str(err)))
                raise
            result["source"] = "archive" if rescore_only else "recorder"
            if rescore_only:
                result["archive_size_bytes"] = len(
                    json.dumps(
                        archive, separators=(",", ":"), ensure_ascii=False
                    ).encode()
                )
            if not rescore_only:
                has_recorder_data = any(snapshot.get("readings", {}).values()) or any(
                    rows
                    for period in snapshot.get("statistics", {}).values()
                    for rows in period.values()
                )
                if has_recorder_data:
                    archive = await self.hass.async_add_executor_job(
                        self._archive_evidence, evidence, result, settings
                    )
                    self._archives[day.isoformat()] = archive
                    result["archive_size_bytes"] = len(
                        json.dumps(
                            archive, separators=(",", ":"), ensure_ascii=False
                        ).encode()
                    )
                    self._evidence_store.async_delay_save(
                        on_event_loop(self.hass, lambda: dict(self._archives)), 600
                    )
                elif result["status"] != "ok" and day.isoformat() not in self._archives:
                    result["status"] = "unrecoverable"
                    keep_days = getattr(recorder, "keep_days", None)
                    reason = (
                        "outside_recorder_retention"
                        if isinstance(keep_days, int)
                        and day < dt_util.now().date() - timedelta(days=keep_days)
                        else "not_recorded"
                    )
                    result["exclusions"].append(reason)
                previous = self._state["results"].get(day.isoformat())
                if (
                    not has_recorder_data
                    and previous
                    and (
                        day.isoformat() in self._archives
                        or (
                            previous.get("status") == "ok"
                            and previous.get("score") is not None
                        )
                    )
                ):
                    return previous
            result["evaluated_at"] = dt_util.utcnow().isoformat()
            result["source_entities"] = dict(self.entities)
            result["currency"] = self.price.currency or self.entry.options.get(
                "currency"
            )
            for index, text in enumerate(result["top_losses"]):
                if ": " in text and result["currency"]:
                    result["top_losses"][index] = f"{text} {result['currency']}"
            self._state["results"][day.isoformat()] = result
            cutoff = (dt_util.now().date() - timedelta(days=RESULT_DAYS)).isoformat()
            self._state["results"] = {
                key: value
                for key, value in self._state["results"].items()
                if key >= cutoff
            }
            self._archives = {
                key: value for key, value in self._archives.items() if key >= cutoff
            }
            await self._store.async_save(self._storage_data())
            self._publish()
            return result
