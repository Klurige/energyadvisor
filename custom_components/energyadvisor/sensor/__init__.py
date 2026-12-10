"""Sensor platform wiring for Energy Advisor.

This package assembles the price, battery, water-heater and forecast sensors,
including the compact price-level and battery-mode diagnostics. The compact
battery modes follow published battery plans independently of price updates.
"""

from __future__ import annotations

import asyncio
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.loader import async_get_integration

from ..const import (
    CONF_CENTRAL_HEATING_POWER_ENTITY,
    CONF_DEBUG,
    CONF_FORECAST_ENTITY,
    CONF_NORDPOOL_PRICES_SENSOR,
    CONF_POWER_ENTITY,
    CONF_POWER_METER_CONSUMPTION,
    CONF_WEATHER_ENTITY,
    DOMAIN,
)
from ..coordinators.elpris_debug_coordinator import (
    ElprisDebugCoordinator,
    area_from_entity_id,
)
from ..coordinators.grid_resale_coordinator import GridResaleCoordinator
from ..coordinators.heating_forecast_coordinator import HeatingForecastCoordinator
from ..coordinators.household_forecast_coordinator import (
    HouseholdForecastCoordinator,
)
from ..coordinators.nordpool_coordinator import NordpoolDataCoordinator
from ..coordinators.performance_coordinator import PerformanceCoordinator
from ..coordinators.solar_forecast_coordinator import SolarForecastCoordinator
from ..models import EnergyAdvisorRuntimeData
from .batterychargemodesensor import BatteryChargeModeSensor
from .compactbatterymodes import CompactBatteryModesSensor
from .compactlevels import CompactLevelsSensor
from .gridresalesensor import GridResaleSensor
from .heatingforecastsensor import HeatingForecastSensor
from .householdforecastsensor import HouseholdForecastSensor
from .performance import (
    STATISTICS,
    PerformanceBatteryEfficiencySensor,
    PerformanceSensor,
    PerformanceStatisticSensor,
)
from .price import PriceSensor
from .solarforecastsensor import SolarForecastSensor
from .waterheaterschedulesensor import (
    WaterHeaterDiagnosticsSensor,
    WaterHeaterScheduleSensor,
)

_LOGGER = logging.getLogger(__name__)


def _resolve_nordpool_config_entry_id(
    hass: HomeAssistant, prices_sensor_entity_id: str
) -> str | None:
    """Resolve the Nord Pool config entry used by the selected prices sensor."""
    entity_registry = er.async_get(hass)
    entity_entry = entity_registry.async_get(prices_sensor_entity_id)
    if entity_entry and entity_entry.config_entry_id:
        return entity_entry.config_entry_id

    nordpool_entries = hass.config_entries.async_entries("nordpool")
    if len(nordpool_entries) == 1:
        fallback_entry = nordpool_entries[0]
        _LOGGER.warning(
            "Could not resolve config entry for %s from the entity registry; "
            "falling back to the only loaded Nord Pool entry %s.",
            prices_sensor_entity_id,
            fallback_entry.entry_id,
        )
        return fallback_entry.entry_id

    _LOGGER.error(
        "Could not resolve which Nord Pool config entry owns %s.",
        prices_sensor_entity_id,
    )
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create and register all Energy Advisor sensor entities.

    Inputs:
        - Home Assistant instance and config entry options.
        - An entity-registration callback for the sensor platform.
    Outputs:
        - Registered sensor entities plus runtime data on the config entry.
        - A started Nord Pool coordinator (or the elprisetjustnu.se debug
          coordinator when the debug option is set) and optional solar
          coordinator.
    """
    integration = await async_get_integration(hass, DOMAIN)

    device_info = DeviceInfo(
        entry_type=DeviceEntryType.SERVICE,
        identifiers={(DOMAIN, entry.entry_id)},
        name="Energy Advisor",
        manufacturer="Energy Advisor",
        model="Energy Advisor",
        sw_version=str(integration.version) if integration.version else None,
        configuration_url=None,
    )

    levels_sensor = PriceSensor(hass, entry, device_info)
    compact_levels_sensor = CompactLevelsSensor(hass, entry, device_info, levels_sensor)
    battery_sensor = BatteryChargeModeSensor(hass, entry, device_info, levels_sensor)
    compact_battery_sensor = CompactBatteryModesSensor(
        hass, entry, device_info, battery_sensor
    )
    water_heater_sensor = WaterHeaterScheduleSensor(
        hass, entry, device_info, levels_sensor
    )
    water_heater_diagnostics_sensor = WaterHeaterDiagnosticsSensor(
        entry, device_info, water_heater_sensor
    )
    entities = [
        levels_sensor,
        compact_levels_sensor,
        battery_sensor,
        compact_battery_sensor,
        water_heater_diagnostics_sensor,
    ]

    household_coordinator: HouseholdForecastCoordinator | None = None
    household_sensor: HouseholdForecastSensor | None = None
    meter_entity = entry.options.get(CONF_POWER_METER_CONSUMPTION)
    if meter_entity:
        household_coordinator = HouseholdForecastCoordinator(hass, entry)
        await household_coordinator.async_setup(defer_initial_rebuild=True)
        household_sensor = HouseholdForecastSensor(
            hass,
            entry,
            device_info,
            household_coordinator,
        )
        entities.append(household_sensor)

    heating_coordinator: HeatingForecastCoordinator | None = None
    heating_sensor: HeatingForecastSensor | None = None
    if entry.options.get(CONF_CENTRAL_HEATING_POWER_ENTITY) and entry.options.get(
        CONF_WEATHER_ENTITY
    ):
        heating_coordinator = HeatingForecastCoordinator(hass, entry)
        await heating_coordinator.async_setup()
        heating_sensor = HeatingForecastSensor(entry, device_info, heating_coordinator)
        entities.append(heating_sensor)

    solar_coordinator: SolarForecastCoordinator | None = None
    solar_sensor: SolarForecastSensor | None = None
    forecast_entity = entry.options.get(CONF_FORECAST_ENTITY)
    power_entity = entry.options.get(CONF_POWER_ENTITY)
    if forecast_entity and power_entity:
        solar_coordinator = SolarForecastCoordinator(hass, entry, levels_sensor)
        await solar_coordinator.async_setup()
        solar_sensor = SolarForecastSensor(hass, entry, device_info, solar_coordinator)
        entities.append(solar_sensor)

    prices_sensor_entity_id = entry.options.get(CONF_NORDPOOL_PRICES_SENSOR, "")
    currency_from_config = entry.options.get("currency", "") or None
    coordinator: NordpoolDataCoordinator | ElprisDebugCoordinator
    debug_coordinator: ElprisDebugCoordinator | None = None

    if entry.options.get(CONF_DEBUG, False):
        debug_coordinator = ElprisDebugCoordinator(
            hass,
            levels_sensor.async_update_data,
            area_from_entity_id(prices_sensor_entity_id),
            currency_from_config,
        )
        coordinator = debug_coordinator
    else:
        nordpool_config_entry_id_to_use = _resolve_nordpool_config_entry_id(
            hass, prices_sensor_entity_id
        )
        if nordpool_config_entry_id_to_use is None:
            if household_coordinator is not None:
                await household_coordinator.async_shutdown()
            if heating_coordinator is not None:
                await heating_coordinator.async_shutdown()
            if solar_coordinator is not None:
                await solar_coordinator.async_shutdown()
            return

        coordinator = NordpoolDataCoordinator(
            hass,
            nordpool_config_entry_id_to_use,
            levels_sensor.async_update_data,
            currency_from_config,
        )

    grid_resale_coordinator = GridResaleCoordinator(hass, entry)
    await grid_resale_coordinator.async_setup()
    entities.append(GridResaleSensor(entry, device_info, grid_resale_coordinator))

    runtime_data = EnergyAdvisorRuntimeData(
        levels_sensor=levels_sensor,
        compact_sensor=compact_levels_sensor,
        coordinator=coordinator,
        water_heater_sensor=water_heater_sensor,
        household_sensor=household_sensor,
        household_coordinator=household_coordinator,
        heating_sensor=heating_sensor,
        heating_coordinator=heating_coordinator,
        solar_sensor=solar_sensor,
        solar_coordinator=solar_coordinator,
        debug_coordinator=debug_coordinator,
        grid_resale_coordinator=grid_resale_coordinator,
    )
    entry.runtime_data = runtime_data

    performance = PerformanceCoordinator(
        hass,
        entry,
        levels_sensor,
        battery_sensor,
        water_heater_sensor,
        water_heater_diagnostics_sensor,
    )
    runtime_data.performance_coordinator = performance
    await performance.async_setup()
    entities.append(PerformanceSensor(performance, entry, device_info))
    entities.extend(
        PerformanceStatisticSensor(performance, entry, device_info, definition)
        for definition in STATISTICS
    )
    entities.append(PerformanceBatteryEfficiencySensor(performance, entry, device_info))

    async_add_entities(entities, True)
    coordinator.start()

    async def _async_shutdown_coordinators(_event=None) -> None:
        """Stop polling and close the forecast databases.

        Returned to async_on_unload as a coroutine, so that the unload, and a
        reload's new setup, wait until the old coordinators are closed.
        """
        _LOGGER.debug("Shutting down Energy Advisor coordinators.")
        coordinator.stop()
        forecast_coordinators = [
            forecast
            for forecast in (
                household_coordinator,
                heating_coordinator,
                solar_coordinator,
            )
            if forecast is not None
        ]
        results = await asyncio.gather(
            *(forecast.async_shutdown() for forecast in forecast_coordinators),
            return_exceptions=True,
        )
        for forecast, result in zip(forecast_coordinators, results, strict=True):
            if isinstance(result, Exception):
                _LOGGER.error(
                    "Shutting down %s failed",
                    type(forecast).__name__,
                    exc_info=result,
                )

    entry.async_on_unload(_async_shutdown_coordinators)
    # Entries are not unloaded when Home Assistant stops; close the databases
    # then as well so their WAL files are checkpointed.
    entry.async_on_unload(
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, _async_shutdown_coordinators
        )
    )
