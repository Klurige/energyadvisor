"""Runtime models for the Energy Advisor integration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .coordinators.performance_coordinator import PerformanceCoordinator
    from .coordinators.grid_resale_coordinator import GridResaleCoordinator
    from .sensor.compactlevels import CompactLevelsSensor
    from .sensor.price import PriceSensor
    from .coordinators.nordpool_coordinator import NordpoolDataCoordinator
    from .coordinators.elpris_debug_coordinator import ElprisDebugCoordinator
    from .sensor.householdforecastsensor import HouseholdForecastSensor
    from .coordinators.household_forecast_coordinator import (
        HouseholdForecastCoordinator,
    )
    from .sensor.solarforecastsensor import SolarForecastSensor
    from .sensor.waterheaterschedulesensor import WaterHeaterScheduleSensor
    from .sensor.heatingforecastsensor import HeatingForecastSensor
    from .coordinators.heating_forecast_coordinator import (
        HeatingForecastCoordinator,
    )
    from .coordinators.solar_forecast_coordinator import SolarForecastCoordinator


@dataclass(slots=True)
class EnergyAdvisorRuntimeData:
    """Per-config-entry runtime data."""

    levels_sensor: PriceSensor
    compact_sensor: CompactLevelsSensor
    coordinator: NordpoolDataCoordinator | ElprisDebugCoordinator
    household_sensor: HouseholdForecastSensor | None = None
    household_coordinator: HouseholdForecastCoordinator | None = None
    heating_sensor: HeatingForecastSensor | None = None
    heating_coordinator: HeatingForecastCoordinator | None = None
    solar_sensor: SolarForecastSensor | None = None
    solar_coordinator: SolarForecastCoordinator | None = None
    debug_coordinator: ElprisDebugCoordinator | None = None
    water_heater_sensor: WaterHeaterScheduleSensor | None = None
    grid_resale_coordinator: GridResaleCoordinator | None = None
    performance_coordinator: PerformanceCoordinator | None = None
