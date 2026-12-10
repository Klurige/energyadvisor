"""Test component setup."""

import asyncio
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from homeassistant.const import Platform
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.energyadvisor import (
    PLATFORMS,
    _async_migrate_entity_registry,
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.energyadvisor.const import (
    CONF_CENTRAL_HEATING_POWER_ENTITY,
    CONF_POWER_METER_CONSUMPTION,
    CONF_WEATHER_ENTITY,
    DOMAIN,
    PREFERRED_SENSOR_ENTITY_IDS,
    build_sensor_unique_id,
)
from custom_components.energyadvisor.models import EnergyAdvisorRuntimeData


class MockCurrency:
    """Mock for pynordpool Currency enum member."""

    def __init__(self, value):
        self.value = value


@pytest.fixture(autouse=True)
def mock_pynordpool():
    """Provide a function-scoped mock of the pynordpool package."""
    mod = types.ModuleType("pynordpool")
    mod.Currency = [
        MockCurrency("SEK"),
        MockCurrency("NOK"),
        MockCurrency("DKK"),
        MockCurrency("EUR"),
    ]
    mod.Area = object
    mod.HourPrice = object
    mod.DeliveryPeriodData = object
    mod.DeliveryPeriodEntry = object
    mod.DeliveryPeriodsData = object
    mod.NordPoolClient = object
    mod.NordPoolEmptyResponseError = type(
        "NordPoolEmptyResponseError", (Exception,), {}
    )
    mod.NordPoolError = type("NordPoolError", (Exception,), {})
    mod.NordPoolResponseError = type("NordPoolResponseError", (Exception,), {})
    mod.NordPoolAuthenticationError = type(
        "NordPoolAuthenticationError", (Exception,), {}
    )
    mod.AREAS = {}
    sys.modules["pynordpool"] = mod
    yield
    sys.modules.pop("pynordpool", None)


async def test_async_setup(hass):
    """Test the component gets setup."""
    assert await async_setup_component(hass, DOMAIN, {}) is True


async def test_async_unload_entry(hass):
    """Test that unloading a config entry forwards to platform unload."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)

    # Set up first so there's something to unload
    assert await async_setup_component(hass, DOMAIN, {}) is True

    result = await hass.config_entries.async_unload(entry.entry_id)
    assert result is True


async def test_async_update_options_triggers_reload(hass, nordpool_resolved):
    """Test that updating options triggers a config entry reload."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)

    assert await async_setup_component(hass, DOMAIN, {}) is True

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload"
    ) as mock_reload:
        hass.config_entries.async_update_entry(entry, options={"new_key": "new_val"})
        await hass.async_block_till_done()
        mock_reload.assert_called_once_with(entry.entry_id)


async def test_migrate_v1_to_v2_renames_area_id(hass):
    """Test migration renames nordpool_area_id to nordpool_prices_sensor."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data={"nordpool_area_id": "se3"},
        options={
            "nordpool_area_id": "se3",
            "price_divisor": 100,
            "low_threshold": 0.1,
        },
    )
    entry.add_to_hass(hass)

    assert await async_setup_component(hass, DOMAIN, {}) is True

    assert entry.version == 2
    assert "nordpool_area_id" not in entry.options
    assert "nordpool_area_id" not in entry.data
    assert (
        entry.options["nordpool_prices_sensor"] == "sensor.nord_pool_se3_current_price"
    )
    assert entry.data["nordpool_prices_sensor"] == "sensor.nord_pool_se3_current_price"
    assert entry.options["price_divisor"] == 1


async def test_migrate_v1_to_v2_preserves_existing_new_key(hass):
    """Test migration preserves nordpool_prices_sensor if already present."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data={"nordpool_prices_sensor": "sensor.my_custom_sensor"},
        options={
            "nordpool_prices_sensor": "sensor.my_custom_sensor",
            "price_divisor": 100,
        },
    )
    entry.add_to_hass(hass)

    assert await async_setup_component(hass, DOMAIN, {}) is True

    assert entry.version == 2
    assert entry.options["nordpool_prices_sensor"] == "sensor.my_custom_sensor"
    assert entry.options["price_divisor"] == 1


async def test_migrate_v2_entry_not_modified(hass):
    """Test that v2 entries are not modified by migration."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={"nordpool_prices_sensor": "sensor.test"},
        options={
            "nordpool_prices_sensor": "sensor.test",
            "price_divisor": 1,
        },
    )
    entry.add_to_hass(hass)

    assert await async_setup_component(hass, DOMAIN, {}) is True

    assert entry.version == 2
    assert entry.options["nordpool_prices_sensor"] == "sensor.test"
    assert entry.options["price_divisor"] == 1


async def test_entity_registry_migration_uses_preferred_entity_ids(hass):
    """Current entity IDs should migrate to the preferred staged naming."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="sensor.nord_pool_se4_current_price",
        data={},
        options={},
    )
    entry.add_to_hass(hass)

    registry = er.async_get(hass)
    current_entity_ids = {
        "price": "sensor.energy_advisor_price",
        "compactlevels": "sensor.energy_advisor_compact_levels",
        "compactbatterymodes": "sensor.energy_advisor_compact_battery_modes",
        "batterychargemode": "sensor.energy_advisor_battery_charge_mode",
        "waterheater": "binary_sensor.energy_advisor_water_heater_schedule",
        "waterheaterdiagnostics": "sensor.energy_advisor_water_heater_diagnostics",
        "base_load": "sensor.energy_advisor_load_forecast_refined",
        "solarforecast": "sensor.energy_advisor_solar_forecast_refined",
        "heating_forecast": "sensor.energy_advisor_heating_forecast_2",
        "grid_resale": "sensor.energy_advisor_grid_energy_reexported_2",
    }

    for sensor_key, current_entity_id in current_entity_ids.items():
        domain = "binary_sensor" if sensor_key == "waterheater" else "sensor"
        created = registry.async_get_or_create(
            domain,
            DOMAIN,
            f"{entry.entry_id}_{sensor_key}",
            config_entry=entry,
            translation_key=sensor_key,
            has_entity_name=True,
            original_name=sensor_key,
        )
        registry.async_update_entity(
            created.entity_id,
            new_entity_id=current_entity_id,
        )

    legacy = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "legacy_waterheaterschedule",
        config_entry=entry,
        translation_key="waterheaterschedule",
        has_entity_name=True,
        original_name="waterheaterschedule",
    )
    registry.async_update_entity(
        legacy.entity_id,
        new_entity_id="sensor.energy_advisor_water_heater_schedule",
    )

    hass.states.async_set(
        "sensor.energy_advisor_solar_forecast",
        "restored-placeholder",
    )
    hass.states.async_set(
        "sensor.energy_advisor_load_forecast",
        "restored-placeholder",
    )
    await _async_migrate_entity_registry(hass, entry)

    assert registry.async_get("sensor.energy_advisor_water_heater_schedule") is None
    for sensor_key, preferred_entity_id in PREFERRED_SENSOR_ENTITY_IDS.items():
        migrated = registry.async_get(preferred_entity_id)
        assert migrated is not None
        assert migrated.config_entry_id == entry.entry_id
        assert migrated.unique_id == build_sensor_unique_id(entry, sensor_key)

    assert hass.states.get("sensor.energy_advisor_solar_forecast") is None


@pytest.mark.parametrize("unique_id", [None, "nordpool_test"])
async def test_registry_migration_removes_only_retired_evaluation_entities(
    hass, unique_id
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=unique_id)
    other_entry = MockConfigEntry(domain=DOMAIN, unique_id="other")
    entry.add_to_hass(hass)
    other_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    removed_ids = []
    for key in (
        "daily_savings",
        "battery_capture_ratio",
        "max_phase_current",
        "tariff_window_peak",
        "export_loss",
        "inverter_writes",
    ):
        created = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            build_sensor_unique_id(entry, key),
            config_entry=entry,
        )
        renamed = registry.async_update_entity(
            created.entity_id, new_entity_id=f"sensor.custom_{key}"
        )
        removed_ids.append(renamed.entity_id)

    kept = [
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            build_sensor_unique_id(entry, "performance"),
            config_entry=entry,
            suggested_object_id="my_energy_efficiency",
        ),
        registry.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            build_sensor_unique_id(entry, "waterheater"),
            config_entry=entry,
            suggested_object_id="energy_advisor_waterheater",
        ),
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "unrelated_daily_savings",
            config_entry=entry,
        ),
        registry.async_get_or_create(
            "sensor",
            "other_integration",
            build_sensor_unique_id(entry, "daily_savings"),
            config_entry=entry,
        ),
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            build_sensor_unique_id(other_entry, "daily_savings"),
            config_entry=other_entry,
        ),
    ]

    await _async_migrate_entity_registry(hass, entry)
    await _async_migrate_entity_registry(hass, entry)

    assert all(registry.async_get(entity_id) is None for entity_id in removed_ids)
    for entity in kept:
        assert registry.async_get(entity.entity_id) == entity


async def test_new_performance_statistics_survive_registry_migration(hass):
    from custom_components.energyadvisor.sensor.performance import STATISTICS

    entry = MockConfigEntry(domain=DOMAIN, unique_id="statistics")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    entities = [
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            build_sensor_unique_id(entry, "performance_stat_" + definition[0]),
            config_entry=entry,
        )
        for definition in STATISTICS
    ]
    await _async_migrate_entity_registry(hass, entry)
    await _async_migrate_entity_registry(hass, entry)
    assert all(registry.async_get(entity.entity_id) == entity for entity in entities)


async def test_async_setup_registers_services_and_export_view_once(hass):
    hass.http = MagicMock()
    with patch("custom_components.energyadvisor.async_setup_services") as services:
        assert await async_setup(hass, {})

    services.assert_called_once_with(hass)
    hass.http.register_view.assert_called_once()
    assert hass.services.has_service(DOMAIN, "export_grid_resale")
    assert hass.services.has_service(DOMAIN, "evaluate")


async def test_async_setup_entry_creates_runtime_data_and_owns_its_coordinators(
    hass, nordpool_resolved
):
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    unload_callbacks = []
    entry.async_on_unload = unload_callbacks.append
    entry.add_update_listener = MagicMock(return_value=lambda: None)
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)

    with (
        patch(
            "custom_components.energyadvisor._async_migrate_entity_registry",
            new=AsyncMock(),
        ) as mock_migrate,
        patch(
            "custom_components.energyadvisor.GridResaleCoordinator", autospec=True
        ) as resale_class,
    ):
        assert await async_setup_entry(hass, entry) is True

    mock_migrate.assert_awaited_once_with(hass, entry, rename_entity_ids=False)
    assert hass.config_entries.async_forward_entry_setups.await_args_list == [
        call(entry, [Platform.SENSOR]),
        call(entry, [Platform.BINARY_SENSOR]),
    ]
    runtime_data = entry.runtime_data
    assert isinstance(runtime_data, EnergyAdvisorRuntimeData)
    assert hass.data[DOMAIN][entry.entry_id] is runtime_data
    assert runtime_data.grid_resale_coordinator is resale_class.return_value
    # Not configured, so not created.
    assert runtime_data.household_coordinator is None
    assert runtime_data.solar_coordinator is None
    entry.add_update_listener.assert_called_once()

    resale = resale_class.return_value
    for callback in unload_callbacks:
        result = callback()
        if asyncio.iscoroutine(result):
            await result
    resale.async_shutdown.assert_awaited()
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_failed_setup_closes_the_coordinators_already_created(
    hass, nordpool_resolved
):
    """A coordinator created before setup fails must not keep running."""
    from homeassistant.config_entries import ConfigEntryState

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={
            CONF_POWER_METER_CONSUMPTION: "sensor.meter",
            CONF_CENTRAL_HEATING_POWER_ENTITY: "sensor.heating",
            CONF_WEATHER_ENTITY: "weather.home",
        },
    )
    entry.add_to_hass(hass)
    hass.http = MagicMock()
    household = MagicMock(async_setup=AsyncMock(), async_shutdown=AsyncMock())
    heating = MagicMock(
        async_setup=AsyncMock(side_effect=RuntimeError("boom")),
        async_shutdown=AsyncMock(),
    )
    with (
        patch(
            "custom_components.energyadvisor._async_migrate_entity_registry",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.energyadvisor.HouseholdForecastCoordinator",
            return_value=household,
        ),
        patch(
            "custom_components.energyadvisor.HeatingForecastCoordinator",
            return_value=heating,
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    household.async_shutdown.assert_awaited()
    heating.async_shutdown.assert_awaited()
    assert entry.entry_id not in hass.data.get(DOMAIN, {})


async def test_async_unload_entry_keeps_the_services():
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.runtime_data = SimpleNamespace(debug_coordinator=None)
    hass = MagicMock()
    hass.data = {DOMAIN: {}}
    hass.config_entries = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.services = MagicMock()

    assert await async_unload_entry(hass, entry) is True

    hass.config_entries.async_unload_platforms.assert_awaited_once_with(
        entry, PLATFORMS
    )
    hass.services.async_remove.assert_not_called()


async def test_setup_retries_when_nord_pool_entry_cannot_be_resolved(hass):
    """Without a Nord Pool entry the entry must retry, not load with no entities."""
    from homeassistant.config_entries import ConfigEntryState

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={"nordpool_prices_sensor": "sensor.not_from_nordpool"},
    )
    entry.add_to_hass(hass)
    hass.http = MagicMock()
    forward = AsyncMock(return_value=True)
    hass.config_entries.async_forward_entry_setups = forward

    await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    forward.assert_not_awaited()


async def test_entity_ids_are_renamed_once_and_user_renames_survive_setup(hass):
    from custom_components.energyadvisor import async_migrate_entry

    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="prices", version=2, minor_version=1
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        build_sensor_unique_id(entry, "price"),
        config_entry=entry,
        translation_key="price",
        suggested_object_id="old_auto_price",
    )

    assert await async_migrate_entry(hass, entry)
    assert entry.minor_version == 2
    assert registry.async_get(PREFERRED_SENSOR_ENTITY_IDS["price"]) is not None

    registry.async_update_entity(
        PREFERRED_SENSOR_ENTITY_IDS["price"], new_entity_id="sensor.house_price"
    )
    assert await async_migrate_entry(hass, entry)  # already migrated
    await _async_migrate_entity_registry(hass, entry, rename_entity_ids=False)

    renamed = registry.async_get("sensor.house_price")
    assert renamed is not None and renamed.id == created.id
    assert registry.async_get(PREFERRED_SENSOR_ENTITY_IDS["price"]) is None


async def test_removing_an_entry_deletes_its_history_but_keeps_the_ledger(
    hass, tmp_path
):
    from pathlib import Path

    from custom_components.energyadvisor import async_remove_entry
    from custom_components.energyadvisor.coordinators.heating_forecast_coordinator import (
        HeatingForecastCoordinator,
    )
    from custom_components.energyadvisor.coordinators.household_forecast_coordinator import (
        HouseholdForecastCoordinator,
    )
    from custom_components.energyadvisor.coordinators.performance_coordinator import (
        PerformanceCoordinator,
    )
    from custom_components.energyadvisor.coordinators.solar_forecast_coordinator import (
        SolarForecastCoordinator,
    )

    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    other = MockConfigEntry(domain=DOMAIN, data={}, options={})
    household = HouseholdForecastCoordinator(hass, entry)
    performance = PerformanceCoordinator(
        hass, entry, MagicMock(), MagicMock(), MagicMock(), MagicMock()
    )
    # The paths the coordinators really use, so a renamed file is noticed.
    owned = [
        Path(household._db_path()),
        Path(household._db_path() + "-wal"),
        Path(SolarForecastCoordinator(hass, entry)._db_path()),
        Path(household._store.path),
        Path(HeatingForecastCoordinator(hass, entry)._store.path),
        Path(performance._store.path),
        Path(performance._evidence_store.path),
        tmp_path / ".storage" / f"{DOMAIN}.water_heater_samples.{entry.entry_id}",
    ]
    kept = [
        Path(HouseholdForecastCoordinator(hass, other)._db_path()),
        Path(hass.config.path(DOMAIN, f"grid_resale_{entry.entry_id}.sqlite3")),
    ]
    for path in owned + kept:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")

    await async_remove_entry(hass, entry)

    assert [path for path in owned if path.exists()] == []
    assert all(path.exists() for path in kept)
