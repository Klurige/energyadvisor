"""Passive evidence capture, daily evaluation and persistent reports."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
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
from ..performance import aggregate_days, evaluate_day, finite
from ..performance_config import EvaluationSettings, PREFIX, source_entities
from ..performance_history import build_evidence, load_recorder

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from ..sensor.price import PriceSensor
    from ..sensor.batterychargemodesensor import BatteryChargeModeSensor
    from ..sensor.waterheaterschedulesensor import (
        WaterHeaterScheduleSensor,
        WaterHeaterDiagnosticsSensor,
    )

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1
EVIDENCE_DAYS = 35
RESULT_DAYS = 400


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
        self._state: dict = {
            "results": {},
            "prices": {},
            "battery_plans": {},
            "heater_plans": {},
            "writes": [],
            "contexts": {},
            "capture_segments": [],
        }
        self._lock = asyncio.Lock()
        self._unsubscribers = []
        self._tasks: set[asyncio.Task] = set()
        self._stopping = False
        self._capture_start: float | None = None

    async def async_setup(self) -> None:
        restored = await self._store.async_load()
        if restored:
            self._state.update(restored)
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
        await super().async_shutdown()

    @callback
    def _heartbeat(self, now: datetime) -> None:
        stamp = now.timestamp()
        if (
            self._capture_start is None
            or stamp - self._state["capture_segments"][-1][1] > 120
        ):
            self._capture_start = stamp
            self._state["capture_segments"].append([stamp, stamp])
        self._state["capture_segments"][-1][1] = stamp
        self._capture_plans()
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
        self._schedule_save()

    @callback
    def _capture_plans(self) -> None:
        now = dt_util.utcnow().timestamp()
        for rate in self.price._rates:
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
                    "currency": self.price._currency,
                }
        if self.battery.available:
            current = next(
                (
                    rate
                    for rate in self.price._rates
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

    def _schedule_save(self) -> None:
        if not self._stopping:
            self._store.async_delay_save(self._storage_data, 10)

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
        }

    @callback
    def _automation_triggered(self, event: Event) -> None:
        entity = event.data.get("entity_id")
        if entity in self.entry.options.get(PREFIX + "phase_guard_automations", []):
            self._state["contexts"][event.context.id] = "phase_guard"
        elif entity in self.entry.options.get(PREFIX + "controller_automations", []):
            self._state["contexts"][event.context.id] = "controller"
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
        try:
            await self.async_evaluate(day)
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            _LOGGER.exception("Performance evaluation failed for %s", day)

    async def _catch_up(self) -> None:
        # Let Recorder and entity platforms finish startup before querying.
        await asyncio.sleep(30)
        yesterday = dt_util.now().date() - timedelta(days=1)
        results = self._state["results"]
        latest = max(results, default=yesterday.isoformat())
        first = max(date.fromisoformat(latest), yesterday - timedelta(days=29))
        missing = [
            first + timedelta(days=i) for i in range((yesterday - first).days + 1)
        ]
        for day in reversed(missing):
            if self._stopping:
                return
            await self._scheduled_evaluate(day)

    def _publish(self) -> None:
        yesterday = dt_util.now().date() - timedelta(days=1)
        results = self._state["results"]
        self.async_set_updated_data(
            {
                "yesterday": results.get(yesterday.isoformat()),
                "rolling_7_days": aggregate_days(results, yesterday, 7),
                "rolling_30_days": aggregate_days(results, yesterday, 30),
            }
        )

    async def async_evaluate(self, day: date) -> dict:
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
                try:
                    recorder = get_instance(self.hass)
                except KeyError as err:
                    raise ValueError(
                        "Recorder must be enabled for performance evaluation"
                    ) from err
                snapshot = await recorder.async_add_executor_job(
                    load_recorder, self.hass, day, self.hass.config.time_zone, entities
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
                result = await self.hass.async_add_executor_job(
                    evaluate_day, evidence, self.settings
                )
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as err:
                self.async_set_update_error(UpdateFailed(str(err)))
                raise
            result["evaluated_at"] = dt_util.utcnow().isoformat()
            result["source_entities"] = dict(self.entities)
            result["currency"] = self.price._currency or self.entry.options.get(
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
            await self._store.async_save(self._storage_data())
            self._publish()
            return result
