"""Sensor platform wiring for Energy Advisor.

This package assembles the price, battery, water-heater and forecast sensors,
including the compact price-level and battery-mode diagnostics. The compact
battery modes follow published battery plans independently of price updates.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.loader import async_get_integration

from ..const import (
    CONF_DEBUG,
    CONF_NORDPOOL_PRICES_SENSOR,
    DOMAIN,
)
from ..coordinators.elpris_debug_coordinator import (
    ElprisDebugCoordinator,
    area_from_entity_id,
)
from ..coordinators.nordpool_coordinator import NordpoolDataCoordinator
from ..coordinators.performance_coordinator import PerformanceCoordinator
from ..models import EnergyAdvisorRuntimeData
from ..util import async_on_shutdown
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

    runtime_data: EnergyAdvisorRuntimeData = entry.runtime_data
    runtime_data.levels_sensor = levels_sensor
    runtime_data.compact_sensor = compact_levels_sensor
    runtime_data.water_heater_sensor = water_heater_sensor

    # The coordinators without entity inputs were created, and their shutdown
    # registered, by async_setup_entry.
    if (household := runtime_data.household_coordinator) is not None:
        runtime_data.household_sensor = HouseholdForecastSensor(
            hass, entry, device_info, household
        )
        entities.append(runtime_data.household_sensor)
    if (heating := runtime_data.heating_coordinator) is not None:
        runtime_data.heating_sensor = HeatingForecastSensor(entry, device_info, heating)
        entities.append(runtime_data.heating_sensor)
    if (solar := runtime_data.solar_coordinator) is not None:
        solar.attach_price_sensor(levels_sensor)
        runtime_data.solar_sensor = SolarForecastSensor(hass, entry, device_info, solar)
        entities.append(runtime_data.solar_sensor)
    if (resale := runtime_data.grid_resale_coordinator) is not None:
        entities.append(GridResaleSensor(entry, device_info, resale))

    prices_sensor_entity_id = entry.options.get(CONF_NORDPOOL_PRICES_SENSOR, "")
    currency_from_config = entry.options.get("currency", "") or None
    coordinator: NordpoolDataCoordinator | ElprisDebugCoordinator
    if entry.options.get(CONF_DEBUG, False):
        coordinator = ElprisDebugCoordinator(
            hass,
            levels_sensor.async_update_data,
            area_from_entity_id(prices_sensor_entity_id),
            currency_from_config,
        )
        runtime_data.debug_coordinator = coordinator
    else:
        nordpool_config_entry_id = _resolve_nordpool_config_entry_id(
            hass, prices_sensor_entity_id
        )
        if nordpool_config_entry_id is None:
            # async_setup_entry checked this already; the entry's unload
            # closes the coordinators it created.
            return
        coordinator = NordpoolDataCoordinator(
            hass,
            nordpool_config_entry_id,
            levels_sensor.async_update_data,
            currency_from_config,
        )
    runtime_data.coordinator = coordinator

    performance = PerformanceCoordinator(
        hass,
        entry,
        levels_sensor,
        battery_sensor,
        water_heater_sensor,
        water_heater_diagnostics_sensor,
    )
    runtime_data.performance_coordinator = performance
    async_on_shutdown(hass, entry, performance.async_shutdown)
    await performance.async_setup()
    entities.append(PerformanceSensor(performance, entry, device_info))
    entities.extend(
        PerformanceStatisticSensor(performance, entry, device_info, definition)
        for definition in STATISTICS
    )
    entities.append(PerformanceBatteryEfficiencySensor(performance, entry, device_info))

    async_add_entities(entities, True)
    async_on_shutdown(hass, entry, _stopper(coordinator))
    coordinator.start()


def _stopper(coordinator: NordpoolDataCoordinator | ElprisDebugCoordinator):
    async def stop() -> None:
        coordinator.stop()

    return stop
