"""Overall energy-use efficiency score and detailed evaluation attributes."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ..const import build_sensor_unique_id
from ..coordinators.performance_coordinator import PerformanceCoordinator

DESCRIPTION = SensorEntityDescription(
    key="performance",
    translation_key="performance",
    native_unit_of_measurement="%",
    state_class=SensorStateClass.MEASUREMENT,
    entity_category=EntityCategory.DIAGNOSTIC,
    icon="mdi:gauge",
)


class PerformanceSensor(CoordinatorEntity[PerformanceCoordinator], SensorEntity):
    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"yesterday", "data_quality"})

    def __init__(self, coordinator, entry, device_info) -> None:
        super().__init__(coordinator)
        self.entity_description = DESCRIPTION
        self._attr_device_info = device_info
        self._attr_unique_id = build_sensor_unique_id(entry, DESCRIPTION.key)
        self.entity_id = "sensor.energy_advisor_performance"

    async def async_update(self) -> None:
        """Reports are pushed by evaluation, not fetched on entity refresh."""

    @property
    def native_value(self) -> float | int | None:
        report = (self.coordinator.data or {}).get("yesterday")
        return report["score"] if report else None

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        report = data.get("yesterday")
        return {
            "evaluated_date": report["date"] if report else None,
            "status": report["status"] if report else "not_evaluated",
            "missing_required": report.get("missing_required", []) if report else [],
            "yesterday": report,
            "rolling_7_days": data.get("rolling_7_days"),
            "rolling_30_days": data.get("rolling_30_days"),
            "top_losses": report.get("top_losses", []) if report else [],
            "data_quality": report.get("data_quality", {}) if report else {},
        }
