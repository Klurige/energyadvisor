"""Overall energy-use efficiency score and detailed evaluation attributes."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfElectricCurrent, UnitOfPower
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
    _unrecorded_attributes = frozenset(
        {"yesterday", "data_quality", "day_status_summary", "exclusions"}
    )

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
            "day_status_summary": data.get("day_status_summary"),
            "exclusions": data.get("exclusions", {}),
        }


STATISTICS = (
    (
        "daily_savings",
        "baseline",
        "savings",
        SensorDeviceClass.MONETARY,
        SensorStateClass.TOTAL,
        None,
    ),
    (
        "battery_score",
        "component_scores",
        "battery",
        None,
        SensorStateClass.MEASUREMENT,
        PERCENTAGE,
    ),
    (
        "price_score",
        "component_scores",
        "price",
        None,
        SensorStateClass.MEASUREMENT,
        PERCENTAGE,
    ),
    (
        "max_phase_current",
        "safety",
        "max_phase_current_a",
        SensorDeviceClass.CURRENT,
        SensorStateClass.MEASUREMENT,
        UnitOfElectricCurrent.AMPERE,
    ),
    (
        "tariff_window_peak",
        "power_peak",
        "peak_kw",
        SensorDeviceClass.POWER,
        SensorStateClass.MEASUREMENT,
        UnitOfPower.KILO_WATT,
    ),
    (
        "export_loss",
        "export_loss",
        "loss",
        SensorDeviceClass.MONETARY,
        SensorStateClass.TOTAL,
        None,
    ),
    (
        "inverter_writes",
        "control_churn",
        "writes",
        None,
        SensorStateClass.MEASUREMENT,
        None,
    ),
)


class PerformanceStatisticSensor(
    CoordinatorEntity[PerformanceCoordinator], SensorEntity
):
    """A yesterday metric suitable for Home Assistant long-term statistics."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry, device_info, definition) -> None:
        super().__init__(coordinator)
        name, self._group, self._metric, device_class, state_class, unit = definition
        key = "performance_stat_" + name
        self.entity_description = SensorEntityDescription(
            key=key,
            translation_key=key,
            device_class=device_class,
            state_class=state_class,
            native_unit_of_measurement=unit,
        )
        self._attr_device_info = device_info
        self._attr_unique_id = build_sensor_unique_id(entry, key)

    @property
    def native_unit_of_measurement(self):
        if self.device_class == SensorDeviceClass.MONETARY:
            report = (self.coordinator.data or {}).get("yesterday") or {}
            return report.get("currency") or self.coordinator.entry.options.get(
                "currency"
            )
        return self.entity_description.native_unit_of_measurement

    @property
    def native_value(self) -> float | int | None:
        report = (self.coordinator.data or {}).get("yesterday")
        if not report:
            return None
        return report.get(self._group, {}).get(self._metric)
