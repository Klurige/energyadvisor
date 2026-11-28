"""Numeric performance entities with statistics-compatible metadata."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ..const import build_sensor_unique_id
from ..coordinators.performance_coordinator import PerformanceCoordinator

DESCRIPTIONS = (
    SensorEntityDescription(
        key="performance",
        name="Performance",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:gauge",
    ),
    SensorEntityDescription(
        key="daily_savings",
        name="Daily savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
    ),
    SensorEntityDescription(
        key="battery_capture_ratio",
        name="Battery capture ratio",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-check",
    ),
    SensorEntityDescription(
        key="max_phase_current",
        name="Max phase current",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement="A",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="tariff_window_peak",
        name="Tariff window peak",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement="kW",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="export_loss",
        name="Export loss",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
    ),
    SensorEntityDescription(
        key="inverter_writes",
        name="Inverter writes",
        native_unit_of_measurement="writes",
        state_class=SensorStateClass.TOTAL,
        icon="mdi:counter",
    ),
)
PATHS = {
    "performance": ("score",),
    "daily_savings": ("baseline", "savings"),
    "battery_capture_ratio": ("battery", "capture_ratio_pct"),
    "max_phase_current": ("safety", "max_phase_current_a"),
    "tariff_window_peak": ("power_peak", "peak_kw"),
    "export_loss": ("export_loss", "loss"),
    "inverter_writes": ("control_churn", "writes"),
}


class PerformanceSensor(CoordinatorEntity[PerformanceCoordinator], SensorEntity):
    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"yesterday", "data_quality"})

    def __init__(self, coordinator, entry, device_info, description) -> None:
        super().__init__(coordinator)
        self.entity_description = replace(
            description, name=None, translation_key=description.key
        )
        self._entry = entry
        self._attr_device_info = device_info
        self._attr_unique_id = build_sensor_unique_id(entry, description.key)
        self.entity_id = f"sensor.energy_advisor_{description.key}"
        if description.device_class == SensorDeviceClass.MONETARY:
            self._attr_native_unit_of_measurement = (
                coordinator.price._currency or entry.options.get("currency")
            )

    @property
    def native_value(self) -> float | int | None:
        report = (self.coordinator.data or {}).get("yesterday")
        if report is None:
            return None
        value = report
        for key in PATHS[self.entity_description.key]:
            value = value.get(key) if isinstance(value, dict) else None
        if (
            self.entity_description.key == "inverter_writes"
            and report["data_quality"].get("write_capture", {}).get("coverage", 0) < 0.9
        ):
            return None
        return value

    @property
    def native_unit_of_measurement(self) -> str | None:
        if self.entity_description.device_class == SensorDeviceClass.MONETARY:
            return self.coordinator.price._currency or self._entry.options.get(
                "currency"
            )
        return self.entity_description.native_unit_of_measurement

    @property
    def last_reset(self) -> datetime | None:
        if self.entity_description.state_class != SensorStateClass.TOTAL:
            return None
        report = (self.coordinator.data or {}).get("yesterday")
        if report is None:
            return None
        return datetime.combine(
            date.fromisoformat(report["date"]),
            datetime.min.time(),
            ZoneInfo(self.hass.config.time_zone),
        )

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        report = data.get("yesterday")
        if self.entity_description.key != "performance":
            return {"evaluated_date": report["date"] if report else None}
        return {
            "evaluated_date": report["date"] if report else None,
            "status": report["status"] if report else "not_evaluated",
            "yesterday": report,
            "rolling_7_days": data.get("rolling_7_days"),
            "rolling_30_days": data.get("rolling_30_days"),
            "top_losses": report.get("top_losses", []) if report else [],
            "data_quality": report.get("data_quality", {}) if report else {},
        }
