"""Tests for Energy Advisor config and options flow behavior."""

import json
from pathlib import Path
from unittest.mock import MagicMock

from homeassistant.helpers import config_validation as cv
import pytest
import voluptuous as vol
import voluptuous_serialize

from custom_components.energyadvisor import config_flow as config_flow_module
from custom_components.energyadvisor.config_flow import (
    EnergyAdvisorFlowHandler,
    EnergyAdvisorOptionFlowHandler,
    _validate_nordpool_prices_sensor,
)
from custom_components.energyadvisor.config_flow_helpers import (
    _parse_unit_of_measurement,
)
from custom_components.energyadvisor.const import (
    CONF_BATHROOM_HUMIDITY_ENTITY,
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_CHARGE_POWER_ENTITY,
    CONF_BATTERY_DEGRADATION_COST,
    CONF_BATTERY_MAX_CHARGE_POWER_W,
    CONF_BATTERY_MAX_DISCHARGE_POWER_W,
    CONF_BATTERY_MAX_SOC_PCT,
    CONF_BATTERY_MIN_SOC_PCT,
    CONF_BATTERY_OPTIMIZATION_HORIZON_HOURS,
    CONF_BATTERY_SELL_MARGIN,
    CONF_BATTERY_SELL_RESERVE_PCT,
    CONF_BATTERY_SOC_ENTITY,
    CONF_CENTRAL_HEATING_ACTIVE_ENTITY,
    CONF_CENTRAL_HEATING_POWER_ENTITY,
    CONF_CENTRAL_HEATING_POWER_W,
    CONF_DEBUG,
    CONF_DEHUMIDIFIER_POWER_ENTITY,
    CONF_DEHUMIDIFIER_POWER_W,
    CONF_ELECTRICITY_VAT,
    CONF_FORECAST_ENTITY,
    CONF_FORECAST_TOMORROW_ENTITY,
    CONF_GRID_ENERGY_TAX,
    CONF_GRID_EXPORT_ENTITY,
    CONF_GRID_FIXED_CREDIT,
    CONF_GRID_FIXED_FEE,
    CONF_GRID_IMPORT_ENTITY,
    CONF_GRID_NOTE,
    CONF_GRID_VARIABLE_CREDIT,
    CONF_GRID_VARIABLE_FEE,
    CONF_HIGH_THRESHOLD,
    CONF_LOW_THRESHOLD,
    CONF_NORDPOOL_PRICES_SENSOR,
    CONF_OUTDOOR_TEMPERATURE_ENTITY,
    CONF_POOL_PUMP_POWER_ENTITY,
    CONF_POOL_PUMP_POWER_W,
    CONF_POWER_ENTITY,
    CONF_POWER_METER_CONSUMPTION,
    CONF_SUPPLIER_FIXED_CREDIT,
    CONF_SUPPLIER_FIXED_FEE,
    CONF_SUPPLIER_NOTE,
    CONF_SUPPLIER_VARIABLE_CREDIT,
    CONF_SUPPLIER_VARIABLE_FEE,
    CONF_WATER_HEATER_ACTIVE_ENTITY,
    CONF_WATER_HEATER_MAX_HOURS,
    CONF_WATER_HEATER_POWER_ENTITY,
    CONF_WATER_HEATER_POWER_W,
    DOMAIN,
)

COMMON_TRANSLATED_STEPS = {
    "supplier_fees_and_credits": [
        CONF_SUPPLIER_NOTE,
        CONF_SUPPLIER_FIXED_FEE,
        CONF_SUPPLIER_VARIABLE_FEE,
        CONF_SUPPLIER_FIXED_CREDIT,
        CONF_SUPPLIER_VARIABLE_CREDIT,
    ],
    "grid_fees_and_credits": [
        CONF_GRID_NOTE,
        CONF_GRID_FIXED_FEE,
        CONF_GRID_VARIABLE_FEE,
        CONF_GRID_FIXED_CREDIT,
        CONF_GRID_VARIABLE_CREDIT,
    ],
    "taxes_and_vat": [CONF_GRID_ENERGY_TAX, CONF_ELECTRICITY_VAT],
    "solar_forecast": [
        CONF_FORECAST_ENTITY,
        CONF_POWER_ENTITY,
        CONF_FORECAST_TOMORROW_ENTITY,
    ],
    "battery": [
        CONF_BATTERY_CAPACITY_KWH,
        CONF_BATTERY_MAX_CHARGE_POWER_W,
        CONF_BATTERY_MAX_DISCHARGE_POWER_W,
        CONF_BATTERY_SOC_ENTITY,
        CONF_BATTERY_CHARGE_POWER_ENTITY,
    ],
    "battery_optimization": [
        CONF_BATTERY_OPTIMIZATION_HORIZON_HOURS,
        CONF_BATTERY_MIN_SOC_PCT,
        CONF_BATTERY_MAX_SOC_PCT,
        CONF_BATTERY_DEGRADATION_COST,
        CONF_BATTERY_SELL_MARGIN,
        CONF_BATTERY_SELL_RESERVE_PCT,
    ],
    "grid_metering": [CONF_GRID_IMPORT_ENTITY, CONF_GRID_EXPORT_ENTITY],
    "household": [CONF_POWER_METER_CONSUMPTION, CONF_OUTDOOR_TEMPERATURE_ENTITY],
    "household_activity": [
        CONF_WATER_HEATER_ACTIVE_ENTITY,
        CONF_CENTRAL_HEATING_ACTIVE_ENTITY,
        CONF_CENTRAL_HEATING_POWER_ENTITY,
        CONF_CENTRAL_HEATING_POWER_W,
    ],
    "hot_water": [
        CONF_WATER_HEATER_POWER_ENTITY,
        CONF_WATER_HEATER_POWER_W,
        CONF_WATER_HEATER_MAX_HOURS,
        CONF_BATHROOM_HUMIDITY_ENTITY,
    ],
    "flexible_loads": [
        CONF_POOL_PUMP_POWER_ENTITY,
        CONF_POOL_PUMP_POWER_W,
        CONF_DEHUMIDIFIER_POWER_ENTITY,
        CONF_DEHUMIDIFIER_POWER_W,
    ],
}


def _make_state(
    state_value: str = "1.23",
    attributes: dict | None = None,
) -> MagicMock:
    """Build a simple Home Assistant state mock."""
    state = MagicMock()
    state.state = state_value
    state.attributes = attributes or {}
    return state


# --- Tests for _parse_unit_of_measurement ---


@pytest.mark.parametrize(
    "unit_str, expected",
    [
        ("SEK/kWh", ("SEK", "kWh")),
        ("EUR/MWh", ("EUR", "MWh")),
        ("SEK/kW", ("SEK", "kW")),
        ("EUR", ("EUR", None)),
        ("kWh", (None, "kWh")),
        ("MWh", (None, "MWh")),
        ("", (None, None)),
        (None, (None, None)),
        ("  SEK / kWh  ", ("SEK", "kWh")),
        ("/", (None, None)),
        ("a/b/c", (None, None)),
        ("NOK/Wh", ("NOK", "Wh")),
    ],
    ids=[
        "currency_slash_energy",
        "eur_slash_mwh",
        "currency_slash_kw",
        "currency_only",
        "energy_only_kwh",
        "energy_only_mwh",
        "empty_string",
        "none_input",
        "whitespace_around_parts",
        "slash_only",
        "triple_slash",
        "nok_slash_wh",
    ],
)
def test_parse_unit_of_measurement(unit_str, expected):
    """Test _parse_unit_of_measurement parses various formats correctly."""
    assert _parse_unit_of_measurement(unit_str) == expected


@pytest.mark.parametrize("language", ["en", "sv"])
def test_config_and_options_flow_fields_have_translations(language: str) -> None:
    """Test every config and options flow parameter has a label and description."""
    translations = json.loads(
        Path(f"custom_components/energyadvisor/translations/{language}.json").read_text(
            encoding="utf-8"
        )
    )
    expected_steps = {
        "config": {
            "user": [CONF_NORDPOOL_PRICES_SENSOR],
            "thresholds": [CONF_LOW_THRESHOLD, CONF_HIGH_THRESHOLD],
            **COMMON_TRANSLATED_STEPS,
        },
        "options": {
            "price_source": [
                CONF_NORDPOOL_PRICES_SENSOR,
                CONF_LOW_THRESHOLD,
                CONF_HIGH_THRESHOLD,
                CONF_DEBUG,
            ],
            **COMMON_TRANSLATED_STEPS,
        },
    }

    missing = []
    for section, steps in expected_steps.items():
        translated_steps = translations[section]["step"]
        for step_id, fields in steps.items():
            step = translated_steps.get(step_id, {})
            data = step.get("data", {})
            descriptions = step.get("data_description", {})
            for field in fields:
                if field not in data:
                    missing.append(f"{section}.{step_id}.data.{field}")
                if field not in descriptions:
                    missing.append(f"{section}.{step_id}.data_description.{field}")

    assert missing == []


# --- Tests for _validate_nordpool_prices_sensor ---


@pytest.mark.asyncio
async def test_validate_nordpool_prices_sensor_valid():
    """Test validation succeeds for a valid sensor."""
    hass = MagicMock()
    state = MagicMock()
    state.state = "1.23"
    state.attributes = {
        "unit_of_measurement": "SEK/kWh",
        "currency": "SEK",
    }
    hass.states.get.return_value = state

    is_valid, attrs = await _validate_nordpool_prices_sensor(hass, "sensor.nordpool")

    assert DOMAIN == "energyadvisor"
    assert is_valid is True
    assert attrs["currency"] == "SEK"
    assert attrs["energy_unit"] == "kWh"


@pytest.mark.asyncio
async def test_validate_nordpool_prices_sensor_empty_entity_id():
    """Test validation fails for empty entity id."""
    hass = MagicMock()
    is_valid, attrs = await _validate_nordpool_prices_sensor(hass, "")
    assert is_valid is False
    assert attrs is None


@pytest.mark.asyncio
async def test_validate_nordpool_prices_sensor_not_found():
    """Test validation fails when sensor entity does not exist."""
    hass = MagicMock()
    hass.states.get.return_value = None

    is_valid, attrs = await _validate_nordpool_prices_sensor(hass, "sensor.nonexistent")

    assert is_valid is False
    assert attrs is None


@pytest.mark.asyncio
async def test_validate_nordpool_prices_sensor_unavailable():
    """Test validation fails when sensor is unavailable."""
    hass = MagicMock()
    state = MagicMock()
    state.state = "unavailable"
    hass.states.get.return_value = state

    is_valid, attrs = await _validate_nordpool_prices_sensor(hass, "sensor.nordpool")

    assert is_valid is False
    assert attrs is None


@pytest.mark.asyncio
async def test_validate_nordpool_prices_sensor_defaults():
    """Test validation returns defaults when sensor has no unit attributes."""
    hass = MagicMock()
    state = MagicMock()
    state.state = "42.0"
    state.attributes = {}
    hass.states.get.return_value = state

    is_valid, attrs = await _validate_nordpool_prices_sensor(hass, "sensor.nordpool")

    assert is_valid is True
    assert attrs["currency"] == "EUR"
    assert attrs["energy_unit"] == "MWh"


# --- Original tests ---


@pytest.mark.asyncio
async def test_options_flow_init_step_contains_price_and_threshold_fields() -> None:
    """Test options flow has a hierarchical settings menu."""
    config_entry = MagicMock()
    config_entry.options = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    hass = MagicMock()
    hass.states.get.return_value = None
    handler.hass = hass

    result = await handler.async_step_init()
    assert result["type"] == "menu"
    assert result["step_id"] == "init"
    assert set(result["menu_options"]) == {
        "price_settings",
        "battery_settings",
        "forecast_settings",
        "grid_metering",
        "performance",
        "done",
    }

    result = await handler.async_step_price_settings(None)
    assert result["type"] == "menu"
    assert "price_source" in result["menu_options"]
    assert (await handler.async_step_battery_settings(None))["type"] == "menu"
    assert (await handler.async_step_forecast_settings(None))["type"] == "menu"


@pytest.mark.asyncio
async def test_options_flow_household_steps_contain_new_load_fields() -> None:
    """Test options flow household steps contain the load forecast entities."""
    config_entry = MagicMock()
    config_entry.options = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    handler.current_options = dict(config_entry.options)
    handler.unit_of_measurement = "EUR/kWh"
    hass = MagicMock()
    hass.states.get.return_value = None
    handler.hass = hass

    result = await handler.async_step_household()
    schema = result["data_schema"].schema
    schema_keys = [getattr(k, "schema", k) for k in schema]

    assert CONF_POWER_METER_CONSUMPTION in schema_keys
    assert CONF_OUTDOOR_TEMPERATURE_ENTITY in schema_keys
    assert CONF_WATER_HEATER_ACTIVE_ENTITY not in schema_keys

    result = await handler.async_step_household_activity()
    schema = result["data_schema"].schema
    schema_keys = [getattr(k, "schema", k) for k in schema]

    assert CONF_WATER_HEATER_ACTIVE_ENTITY in schema_keys
    assert CONF_CENTRAL_HEATING_ACTIVE_ENTITY in schema_keys
    assert CONF_CENTRAL_HEATING_POWER_ENTITY in schema_keys
    assert CONF_CENTRAL_HEATING_POWER_W in schema_keys
    assert CONF_POWER_METER_CONSUMPTION not in schema_keys


@pytest.mark.asyncio
async def test_options_flow_init_step_offers_debug_flag_defaulting_to_off() -> None:
    """Test the debug flag is offered and defaults to the stored value."""
    for stored, expected in ((None, False), (True, True)):
        config_entry = MagicMock()
        config_entry.options = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}
        if stored is not None:
            config_entry.options[CONF_DEBUG] = stored

        handler = EnergyAdvisorOptionFlowHandler()
        handler._config_entry = config_entry
        hass = MagicMock()
        hass.states.get.return_value = None
        handler.hass = hass

        await handler.async_step_init()
        result = await handler.async_step_price_source()
        debug_key = next(
            key
            for key in result["data_schema"].schema
            if getattr(key, "schema", key) == CONF_DEBUG
        )

        assert debug_key.default() is expected


@pytest.mark.asyncio
async def test_options_flow_init_step_clears_debug_flag_when_omitted() -> None:
    """Test an unchecked debug box (omitted from the input) turns the flag off."""
    config_entry = MagicMock()
    config_entry.options = {
        CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices",
        CONF_DEBUG: True,
    }
    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    state = MagicMock()
    state.state = "1.23"
    state.attributes = {"unit_of_measurement": "EUR/kWh", "currency": "EUR"}
    hass = MagicMock()
    hass.states.get.return_value = state
    handler.hass = hass

    await handler.async_step_init()
    await handler.async_step_price_source(
        {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}
    )
    assert handler.current_options[CONF_DEBUG] is False

    await handler.async_step_price_source(
        {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices", CONF_DEBUG: True}
    )
    assert handler.current_options[CONF_DEBUG] is True


@pytest.mark.asyncio
async def test_options_flow_threshold_validation_error() -> None:
    """Test options flow returns validation error when low >= high."""
    config_entry = MagicMock()
    config_entry.options = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    state = MagicMock()
    state.state = "1.23"
    state.attributes = {
        "unit_of_measurement": "EUR/kWh",
        "currency": "EUR",
    }
    hass = MagicMock()
    hass.states.get.return_value = state
    handler.hass = hass

    await handler.async_step_init()
    result = await handler.async_step_price_source(
        {
            CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices",
            CONF_LOW_THRESHOLD: 2.0,
            CONF_HIGH_THRESHOLD: 1.0,
        }
    )

    assert result["type"] == "form"
    assert result["errors"]["base"] == "low_threshold_higher_than_high_threshold"


@pytest.mark.asyncio
async def test_main_flow_thresholds_proceeds_to_solar_forecast() -> None:
    """Test thresholds step proceeds to solar_forecast step."""
    handler = EnergyAdvisorFlowHandler()
    handler.hass = MagicMock()
    handler.data = {
        CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices",
    }

    result = await handler.async_step_thresholds(
        {
            CONF_LOW_THRESHOLD: 0.10,
            CONF_HIGH_THRESHOLD: 0.20,
        }
    )

    assert result["type"] == "form"
    assert result["step_id"] == "solar_forecast"


@pytest.mark.asyncio
async def test_main_flow_user_prefills_dev_default_prices_sensor(monkeypatch) -> None:
    """Test initial add-flow step uses the dev default prices sensor."""
    monkeypatch.setattr(config_flow_module, "DEV_DEFAULTS_ENABLED", True)
    monkeypatch.setattr(
        config_flow_module,
        "DEV_DEFAULTS",
        {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"},
    )

    handler = EnergyAdvisorFlowHandler()
    handler.hass = MagicMock()

    result = await handler.async_step_user()

    assert result["type"] == "form"
    assert result["data_schema"]({})[CONF_NORDPOOL_PRICES_SENSOR] == (
        "sensor.nordpool_prices"
    )


@pytest.mark.asyncio
async def test_main_flow_solar_forecast_rejects_missing_tomorrow_entity() -> None:
    """Test solar step validates the optional tomorrow forecast entity."""
    handler = EnergyAdvisorFlowHandler()
    handler.data = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    hass = MagicMock()
    hass.states.get.side_effect = lambda entity_id: {
        "sensor.solar_today": _make_state(
            "500",
            {"watts": {"2026-09-23T12:00:00+02:00": 500}},
        ),
        "sensor.solar_power": _make_state("1500"),
    }.get(entity_id)
    handler.hass = hass

    result = await handler.async_step_solar_forecast(
        {
            CONF_FORECAST_ENTITY: "sensor.solar_today",
            CONF_POWER_ENTITY: "sensor.solar_power",
            CONF_FORECAST_TOMORROW_ENTITY: "sensor.solar_tomorrow",
        }
    )

    assert result["type"] == "form"
    assert result["errors"][CONF_FORECAST_TOMORROW_ENTITY] == "entity_not_found"


@pytest.mark.asyncio
async def test_main_flow_solar_forecast_rejects_tomorrow_entity_without_forecast_data() -> (
    None
):
    """Test solar step rejects sensors that do not expose forecast slots."""
    handler = EnergyAdvisorFlowHandler()
    handler.data = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    hass = MagicMock()
    hass.states.get.side_effect = lambda entity_id: {
        "sensor.solar_today": _make_state(
            "500",
            {"watts": {"2026-09-23T12:00:00+02:00": 500}},
        ),
        "sensor.solar_power": _make_state("1500"),
        "sensor.solar_tomorrow": _make_state("20.243"),
    }.get(entity_id)
    handler.hass = hass

    result = await handler.async_step_solar_forecast(
        {
            CONF_FORECAST_ENTITY: "sensor.solar_today",
            CONF_POWER_ENTITY: "sensor.solar_power",
            CONF_FORECAST_TOMORROW_ENTITY: "sensor.solar_tomorrow",
        }
    )

    assert result["type"] == "form"
    assert result["errors"][CONF_FORECAST_TOMORROW_ENTITY] == "invalid_sensor"


@pytest.mark.asyncio
async def test_main_flow_solar_forecast_prefills_dev_default_entities(
    monkeypatch,
) -> None:
    """Test solar step uses dev defaults for entity selectors."""
    monkeypatch.setattr(config_flow_module, "DEV_DEFAULTS_ENABLED", True)
    monkeypatch.setattr(
        config_flow_module,
        "DEV_DEFAULTS",
        {
            CONF_FORECAST_ENTITY: "sensor.solar_today",
            CONF_POWER_ENTITY: "sensor.remote_solarpower",
            CONF_FORECAST_TOMORROW_ENTITY: "sensor.solar_tomorrow",
        },
    )

    handler = EnergyAdvisorFlowHandler()
    handler.hass = MagicMock()
    handler.data = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    result = await handler.async_step_solar_forecast()

    assert result["type"] == "form"
    validated = result["data_schema"]({})
    assert validated[CONF_FORECAST_ENTITY] == "sensor.solar_today"
    assert validated[CONF_POWER_ENTITY] == "sensor.remote_solarpower"
    assert validated[CONF_FORECAST_TOMORROW_ENTITY] == "sensor.solar_tomorrow"


@pytest.mark.asyncio
async def test_main_flow_valid_solar_forecast_proceeds_to_battery() -> None:
    """Test valid solar settings proceed to the battery step."""
    handler = EnergyAdvisorFlowHandler()
    handler.data = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    hass = MagicMock()
    hass.states.get.side_effect = lambda entity_id: {
        "sensor.solar_today": _make_state(
            "500",
            {"watts": {"2026-09-23T12:00:00+02:00": 500}},
        ),
        "sensor.solar_power": _make_state("1500"),
    }.get(entity_id)
    handler.hass = hass

    result = await handler.async_step_solar_forecast(
        {
            CONF_FORECAST_ENTITY: "sensor.solar_today",
            CONF_POWER_ENTITY: "sensor.solar_power",
        }
    )

    assert result["type"] == "form"
    assert result["step_id"] == "battery"


@pytest.mark.asyncio
async def test_main_flow_battery_prefills_dev_default_optimizer_inputs(
    monkeypatch,
) -> None:
    """Test battery step uses dev defaults for battery hardware inputs."""
    monkeypatch.setattr(config_flow_module, "DEV_DEFAULTS_ENABLED", True)
    monkeypatch.setattr(
        config_flow_module,
        "DEV_DEFAULTS",
        {
            CONF_BATTERY_SOC_ENTITY: "sensor.remote_batterysoc",
            CONF_BATTERY_CHARGE_POWER_ENTITY: "sensor.remote_batterychargepower",
        },
    )

    handler = EnergyAdvisorFlowHandler()
    handler.hass = MagicMock()
    handler.data = {
        CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices",
        "unit_of_measurement": "EUR/kWh",
    }

    result = await handler.async_step_battery()

    assert result["type"] == "form"
    validated = result["data_schema"]({})
    serialized = voluptuous_serialize.convert(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )
    assert validated[CONF_BATTERY_SOC_ENTITY] == "sensor.remote_batterysoc"
    assert (
        validated[CONF_BATTERY_CHARGE_POWER_ENTITY]
        == "sensor.remote_batterychargepower"
    )
    assert "battery_optimization_enabled" not in validated

    result = await handler.async_step_battery_optimization()

    assert result["type"] == "form"
    validated = result["data_schema"]({})
    serialized = voluptuous_serialize.convert(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )
    assert set(validated) == {
        CONF_BATTERY_OPTIMIZATION_HORIZON_HOURS,
        CONF_BATTERY_MIN_SOC_PCT,
        CONF_BATTERY_MAX_SOC_PCT,
        CONF_BATTERY_SELL_MARGIN,
        CONF_BATTERY_SELL_RESERVE_PCT,
    }
    assert validated[CONF_BATTERY_SELL_MARGIN] == 0.5
    assert validated[CONF_BATTERY_OPTIMIZATION_HORIZON_HOURS] == 48
    assert validated[CONF_BATTERY_MIN_SOC_PCT] == 5.0
    assert validated[CONF_BATTERY_MAX_SOC_PCT] == 100.0
    assert validated[CONF_BATTERY_SELL_RESERVE_PCT] == 30.0
    with pytest.raises(vol.Invalid):
        result["data_schema"]({CONF_BATTERY_SELL_RESERVE_PCT: 101})
    assert any(field["name"] == CONF_BATTERY_DEGRADATION_COST for field in serialized)
    assert not any(field["type"] == "boolean" for field in serialized)


@pytest.mark.asyncio
async def test_main_flow_battery_defaults_max_discharge_to_charge_power() -> None:
    """Test battery step defaults max discharge power to max charge power."""
    handler = EnergyAdvisorFlowHandler()
    handler.hass = MagicMock()
    handler.data = {
        CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices",
        CONF_BATTERY_CAPACITY_KWH: 10.0,
        CONF_BATTERY_MAX_CHARGE_POWER_W: 5000.0,
        "unit_of_measurement": "EUR/kWh",
    }

    result = await handler.async_step_battery()

    assert result["type"] == "form"
    validated = result["data_schema"]({})
    assert validated[CONF_BATTERY_MAX_DISCHARGE_POWER_W] == 5000.0


@pytest.mark.asyncio
async def test_main_flow_battery_requires_capacity_and_power_together() -> None:
    """Test battery step requires capacity and max power together."""
    handler = EnergyAdvisorFlowHandler()
    handler.data = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}
    handler.hass = MagicMock()

    result = await handler.async_step_battery(
        {
            CONF_BATTERY_CAPACITY_KWH: 10.0,
        }
    )

    assert result["type"] == "form"
    assert (
        result["errors"][CONF_BATTERY_MAX_CHARGE_POWER_W] == "battery_setting_required"
    )


@pytest.mark.asyncio
async def test_main_flow_battery_rejects_invalid_soc_bounds() -> None:
    """Test battery step rejects inverted SoC bounds."""
    handler = EnergyAdvisorFlowHandler()
    handler.data = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}
    handler.hass = MagicMock()

    handler.data[CONF_BATTERY_CAPACITY_KWH] = 10.0
    handler.data[CONF_BATTERY_MAX_CHARGE_POWER_W] = 5000.0

    result = await handler.async_step_battery_optimization(
        {
            CONF_BATTERY_MIN_SOC_PCT: 90.0,
            CONF_BATTERY_MAX_SOC_PCT: 10.0,
        }
    )

    assert result["type"] == "form"
    assert result["errors"][CONF_BATTERY_MIN_SOC_PCT] == "battery_soc_bounds_invalid"


@pytest.mark.asyncio
async def test_main_flow_battery_rejects_missing_optimizer_entity() -> None:
    """Test battery step validates optional optimizer entities when provided."""
    handler = EnergyAdvisorFlowHandler()
    handler.data = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}
    hass = MagicMock()
    hass.states.get.return_value = None
    handler.hass = hass

    result = await handler.async_step_battery(
        {
            CONF_BATTERY_SOC_ENTITY: "sensor.battery_soc",
        }
    )

    assert result["type"] == "form"
    assert result["errors"][CONF_BATTERY_SOC_ENTITY] == "entity_not_found"


@pytest.mark.asyncio
async def test_main_flow_battery_step_creates_entry_and_preserves_zero_margin() -> None:
    """Test the full battery→flexible_loads chain creates an entry with zero margin."""
    base_data = {
        CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices",
        "unit_of_measurement": "EUR/kWh",
        "currency": "EUR",
        "energy_unit": "kWh",
        "price_divisor": 1,
    }
    hass = MagicMock()
    hass.states.get.side_effect = lambda entity_id: {
        "sensor.battery_soc": _make_state("70"),
        "sensor.battery_charge_power": _make_state("1200"),
        "sensor.grid_import": _make_state("200"),
        "sensor.grid_export": _make_state("50"),
        "sensor.power_meter": _make_state("12.5"),
        "sensor.outdoor_temp": _make_state("15"),
        "binary_sensor.water_heater_active": _make_state("off"),
        "binary_sensor.heating_active": _make_state("off"),
        "sensor.water_heater_power": _make_state("0"),
        "sensor.central_heating_power": _make_state("0"),
        "sensor.bathroom_humidity": _make_state("65"),
        "sensor.pool_pump_power": _make_state("0"),
        "sensor.dehumidifier_power": _make_state("0"),
    }.get(entity_id)

    handler = EnergyAdvisorFlowHandler()
    handler.data = dict(base_data)
    handler.hass = hass

    # Step: battery hardware
    result = await handler.async_step_battery(
        {
            CONF_BATTERY_CAPACITY_KWH: 10.0,
            CONF_BATTERY_MAX_CHARGE_POWER_W: 5000.0,
            CONF_BATTERY_MAX_DISCHARGE_POWER_W: 4500.0,
            CONF_BATTERY_SOC_ENTITY: "sensor.battery_soc",
            CONF_BATTERY_CHARGE_POWER_ENTITY: "sensor.battery_charge_power",
        }
    )
    assert result["step_id"] == "battery_optimization"

    result = await handler.async_step_battery_optimization(
        {
            CONF_BATTERY_OPTIMIZATION_HORIZON_HOURS: 36.0,
            CONF_BATTERY_MIN_SOC_PCT: 10.0,
            CONF_BATTERY_MAX_SOC_PCT: 90.0,
            CONF_BATTERY_DEGRADATION_COST: 0.0,
        }
    )
    assert result["step_id"] == "grid_metering"

    # Step: grid metering
    result = await handler.async_step_grid_metering(
        {
            CONF_GRID_IMPORT_ENTITY: "sensor.grid_import",
            CONF_GRID_EXPORT_ENTITY: "sensor.grid_export",
        }
    )
    assert result["step_id"] == "household"

    # Step: household load
    result = await handler.async_step_household(
        {
            CONF_POWER_METER_CONSUMPTION: "sensor.power_meter",
            CONF_OUTDOOR_TEMPERATURE_ENTITY: "sensor.outdoor_temp",
        }
    )
    assert result["step_id"] == "household_activity"

    result = await handler.async_step_household_activity(
        {
            CONF_WATER_HEATER_ACTIVE_ENTITY: "binary_sensor.water_heater_active",
            CONF_CENTRAL_HEATING_ACTIVE_ENTITY: "binary_sensor.heating_active",
            CONF_CENTRAL_HEATING_POWER_ENTITY: "sensor.central_heating_power",
            CONF_CENTRAL_HEATING_POWER_W: 2200.0,
        }
    )
    assert result["step_id"] == "hot_water"

    # Step: water heater
    result = await handler.async_step_hot_water(
        {
            CONF_WATER_HEATER_POWER_ENTITY: "sensor.water_heater_power",
            CONF_WATER_HEATER_POWER_W: 3500.0,
            CONF_WATER_HEATER_MAX_HOURS: 4.0,
            CONF_BATHROOM_HUMIDITY_ENTITY: "sensor.bathroom_humidity",
        }
    )
    assert result["step_id"] == "flexible_loads"

    # Step: flexible loads — creates the entry
    result = await handler.async_step_flexible_loads(
        {
            CONF_POOL_PUMP_POWER_ENTITY: "sensor.pool_pump_power",
            CONF_POOL_PUMP_POWER_W: 500.0,
            CONF_DEHUMIDIFIER_POWER_ENTITY: "sensor.dehumidifier_power",
            CONF_DEHUMIDIFIER_POWER_W: 1500.0,
        }
    )
    assert result["type"] == "create_entry"
    assert result["options"][CONF_BATTERY_CAPACITY_KWH] == 10.0
    assert result["options"][CONF_BATTERY_MAX_DISCHARGE_POWER_W] == 4500.0
    assert "battery_optimization_enabled" not in result["options"]
    assert result["options"][CONF_BATTERY_OPTIMIZATION_HORIZON_HOURS] == 36.0
    assert result["options"][CONF_BATTERY_MIN_SOC_PCT] == 10.0
    assert result["options"][CONF_BATTERY_MAX_SOC_PCT] == 90.0
    assert result["options"][CONF_BATTERY_DEGRADATION_COST] == 0.0
    assert result["options"][CONF_BATTERY_SOC_ENTITY] == "sensor.battery_soc"
    assert result["options"][CONF_GRID_IMPORT_ENTITY] == "sensor.grid_import"
    assert result["options"][CONF_POWER_METER_CONSUMPTION] == "sensor.power_meter"
    assert (
        result["options"][CONF_WATER_HEATER_ACTIVE_ENTITY]
        == "binary_sensor.water_heater_active"
    )
    assert (
        result["options"][CONF_CENTRAL_HEATING_ACTIVE_ENTITY]
        == "binary_sensor.heating_active"
    )
    assert (
        result["options"][CONF_CENTRAL_HEATING_POWER_ENTITY]
        == "sensor.central_heating_power"
    )
    assert result["options"][CONF_CENTRAL_HEATING_POWER_W] == 2200.0
    assert result["options"][CONF_WATER_HEATER_POWER_W] == 3500.0
    assert result["options"][CONF_POOL_PUMP_POWER_W] == 500.0
    assert result["options"][CONF_DEHUMIDIFIER_POWER_W] == 1500.0


@pytest.mark.asyncio
async def test_options_flow_requires_solar_power_pair() -> None:
    """Test options flow solar step requires forecast and power entities together."""
    config_entry = MagicMock()
    config_entry.options = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    handler.current_options = dict(config_entry.options)
    handler.unit_of_measurement = "EUR/kWh"

    hass = MagicMock()
    hass.states.get.side_effect = lambda entity_id: {
        "sensor.solar_today": _make_state("500"),
    }.get(entity_id)
    handler.hass = hass

    result = await handler.async_step_solar_forecast(
        {
            CONF_FORECAST_ENTITY: "sensor.solar_today",
        }
    )

    assert result["type"] == "form"
    assert result["errors"][CONF_POWER_ENTITY] == "solar_entity_required"


@pytest.mark.asyncio
async def test_options_flow_rejects_missing_tomorrow_entity() -> None:
    """Test options flow solar step validates the optional tomorrow forecast entity."""
    config_entry = MagicMock()
    config_entry.options = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    handler.current_options = dict(config_entry.options)
    handler.unit_of_measurement = "EUR/kWh"

    hass = MagicMock()
    hass.states.get.side_effect = lambda entity_id: {
        "sensor.solar_today": _make_state("500"),
        "sensor.solar_power": _make_state("1500"),
    }.get(entity_id)
    handler.hass = hass

    result = await handler.async_step_solar_forecast(
        {
            CONF_FORECAST_ENTITY: "sensor.solar_today",
            CONF_POWER_ENTITY: "sensor.solar_power",
            CONF_FORECAST_TOMORROW_ENTITY: "sensor.solar_tomorrow",
        }
    )

    assert result["type"] == "form"
    assert result["errors"][CONF_FORECAST_TOMORROW_ENTITY] == "entity_not_found"


@pytest.mark.asyncio
async def test_options_flow_requires_battery_capacity_and_power_together() -> None:
    """Test options flow battery step requires capacity and max power together."""
    config_entry = MagicMock()
    config_entry.options = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    handler.current_options = dict(config_entry.options)
    handler.unit_of_measurement = "EUR/kWh"

    hass = MagicMock()
    hass.states.get.return_value = None
    handler.hass = hass

    result = await handler.async_step_battery(
        {
            CONF_BATTERY_CAPACITY_KWH: 10.0,
        }
    )

    assert result["type"] == "form"
    assert (
        result["errors"][CONF_BATTERY_MAX_CHARGE_POWER_W] == "battery_setting_required"
    )


@pytest.mark.asyncio
async def test_options_flow_rejects_missing_optimizer_entity() -> None:
    """Test options flow battery step validates optional optimizer entities when provided."""
    config_entry = MagicMock()
    config_entry.options = {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}

    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    handler.current_options = dict(config_entry.options)
    handler.unit_of_measurement = "EUR/kWh"

    hass = MagicMock()
    hass.states.get.return_value = None
    handler.hass = hass

    result = await handler.async_step_battery(
        {
            CONF_BATTERY_SOC_ENTITY: "sensor.battery_soc",
        }
    )

    assert result["type"] == "form"
    assert result["errors"][CONF_BATTERY_SOC_ENTITY] == "entity_not_found"


@pytest.mark.asyncio
async def test_options_flow_preserves_zero_battery_margin() -> None:
    """Test a single battery settings page can be saved without clearing other options."""
    config_entry = MagicMock()
    config_entry.options = {
        CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices",
        CONF_BATTERY_CAPACITY_KWH: 10.0,
        CONF_BATTERY_MAX_CHARGE_POWER_W: 5000.0,
        CONF_BATTERY_SELL_MARGIN: 0.0,
    }

    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    handler.hass = MagicMock()
    handler.hass.states.get.return_value = None

    result = await handler.async_step_init()
    assert result["type"] == "menu"
    result = await handler.async_step_battery_settings(None)
    assert result["type"] == "menu"

    result = await handler.async_step_battery_optimization(
        {
            CONF_BATTERY_OPTIMIZATION_HORIZON_HOURS: 36.0,
            CONF_BATTERY_MIN_SOC_PCT: 10.0,
            CONF_BATTERY_MAX_SOC_PCT: 90.0,
            CONF_BATTERY_DEGRADATION_COST: 0.0,
            CONF_BATTERY_SELL_RESERVE_PCT: 20.0,
        }
    )
    assert result["step_id"] == "battery_settings"

    await handler.async_step_init()
    result = await handler.async_step_done(None)
    assert result["type"] == "create_entry"
    assert result["data"][CONF_BATTERY_CAPACITY_KWH] == 10.0
    assert result["data"][CONF_BATTERY_SELL_MARGIN] == 0.0
    assert result["data"][CONF_BATTERY_SELL_RESERVE_PCT] == 20.0
    assert result["data"][CONF_BATTERY_OPTIMIZATION_HORIZON_HOURS] == 36.0
    assert result["data"][CONF_BATTERY_MIN_SOC_PCT] == 10.0
    assert result["data"][CONF_BATTERY_MAX_SOC_PCT] == 90.0


@pytest.mark.asyncio
async def test_options_flow_clearing_solar_entities_turns_solar_off() -> None:
    """A cleared field must be removed, not refilled with the stored value."""
    config_entry = MagicMock()
    config_entry.options = {
        CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices",
        CONF_FORECAST_ENTITY: "sensor.solar_today",
        CONF_POWER_ENTITY: "sensor.solar_power",
    }
    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    handler.current_options = dict(config_entry.options)
    handler.unit_of_measurement = "EUR/kWh"
    handler.hass = MagicMock()

    form = await handler.async_step_solar_forecast()
    markers = {marker.schema: marker for marker in form["data_schema"].schema}
    forecast = markers[CONF_FORECAST_ENTITY]
    assert forecast.default is vol.UNDEFINED
    assert forecast.description["suggested_value"] == "sensor.solar_today"

    # The flow manager validates the submitted form against the shown schema.
    handler.cur_step = form
    submitted = form["data_schema"]({})
    assert submitted == {}
    await handler.async_step_solar_forecast(submitted)

    assert CONF_FORECAST_ENTITY not in handler.current_options
    assert CONF_POWER_ENTITY not in handler.current_options
    assert handler.current_options[CONF_NORDPOOL_PRICES_SENSOR]


@pytest.mark.asyncio
async def test_options_flow_clearing_threshold_keeps_suffix_and_drops_value(
    monkeypatch,
) -> None:
    config_entry = MagicMock()
    config_entry.options = {
        CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices",
        CONF_LOW_THRESHOLD: 0.5,
        CONF_HIGH_THRESHOLD: 2.0,
    }
    handler = EnergyAdvisorOptionFlowHandler()
    handler._config_entry = config_entry
    handler.current_options = dict(config_entry.options)
    handler.hass = MagicMock()
    monkeypatch.setattr(
        config_flow_module,
        "_validate_nordpool_prices_sensor",
        _async_return((True, {"unit_of_measurement": "EUR/kWh"})),
    )

    form = await handler.async_step_price_source()
    markers = {marker.schema: marker for marker in form["data_schema"].schema}
    assert markers[CONF_LOW_THRESHOLD].description == {
        "suggested_value": 0.5,
        "suffix": "EUR/kWh",
    }
    handler.cur_step = form
    await handler.async_step_price_source(
        form["data_schema"](
            {CONF_NORDPOOL_PRICES_SENSOR: "sensor.nordpool_prices"}
            | {CONF_HIGH_THRESHOLD: 2.0}
        )
    )
    assert CONF_LOW_THRESHOLD not in handler.current_options
    assert handler.current_options[CONF_HIGH_THRESHOLD] == 2.0


def _async_return(value):
    async def result(*args, **kwargs):
        return value

    return result


@pytest.mark.asyncio
async def test_config_flow_keeps_stored_values_as_plain_defaults() -> None:
    """Only the options flow turns stored values into suggestions."""
    from custom_components.energyadvisor.config_flow_helpers import (
        _build_solar_forecast_schema,
    )

    schema = vol.Schema(
        _build_solar_forecast_schema(
            {CONF_FORECAST_ENTITY: "sensor.f", CONF_POWER_ENTITY: "sensor.p"}
        )
    )
    assert schema({})[CONF_FORECAST_ENTITY] == "sensor.f"
