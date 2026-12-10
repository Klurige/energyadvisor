"""Runtime models for the Energy Advisor integration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .coordinators.elpris_debug_coordinator import ElprisDebugCoordinator
    from .coordinators.grid_resale_coordinator import GridResaleCoordinator
    from .coordinators.heating_forecast_coordinator import (
        HeatingForecastCoordinator,
    )
    from .coordinators.household_forecast_coordinator import (
        HouseholdForecastCoordinator,
    )
    from .coordinators.nordpool_coordinator import NordpoolDataCoordinator
    from .coordinators.performance_coordinator import PerformanceCoordinator
    from .coordinators.solar_forecast_coordinator import SolarForecastCoordinator
    from .sensor.compactlevels import CompactLevelsSensor
    from .sensor.heatingforecastsensor import HeatingForecastSensor
    from .sensor.householdforecastsensor import HouseholdForecastSensor
    from .sensor.price import PriceSensor
    from .sensor.solarforecastsensor import SolarForecastSensor
    from .sensor.waterheaterschedulesensor import WaterHeaterScheduleSensor


@dataclass(slots=True)
class EnergyAdvisorRuntimeData:
    """Per-config-entry runtime data.

    async_setup_entry creates the coordinators that need no entities; the
    sensor platform adds the entities and the coordinators that use them.
    """

    levels_sensor: PriceSensor | None = None
    compact_sensor: CompactLevelsSensor | None = None
    coordinator: NordpoolDataCoordinator | ElprisDebugCoordinator | None = None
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
