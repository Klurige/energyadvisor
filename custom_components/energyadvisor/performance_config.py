"""Observer-only settings, deliberately separate from planner options."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from typing import Any

from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    TimeSelector,
)
import voluptuous as vol

from .battery_planner import DEFAULT_ROUND_TRIP_EFFICIENCY

PREFIX = "performance_"
SOURCES = {
    "import": "sensor.elmatare_cumulative_active_import",
    "export": "sensor.elmatare_cumulative_active_export",
    "phase_1": "sensor.elmatare_current_phase_1",
    "phase_2": "sensor.elmatare_current_phase_2",
    "phase_3": "sensor.elmatare_current_phase_3",
    "charge": "sensor.batteries_total_charge",
    "discharge": "sensor.batteries_total_discharge",
    "soc": "sensor.batteries_state_of_capacity",
    "battery_power": "sensor.batteries_charge_discharge_power",
    "solar": "sensor.solenergi",
    "load": "sensor.beraknad_energianvandning",
    "heater_switch": "switch.teknik_varmvatten_brytare",
    "heater_power": "sensor.varmvatten_effekt",
    "heater_energy": "sensor.varmvatten_energi",
    "heater_auto": "input_boolean.auto_varmvatten",
    "charge_limit": "number.batteries_maximum_charging_power",
    "discharge_limit": "number.batteries_maximum_discharging_power",
}
SHARED_SOURCES = {
    "soc": "battery_soc_entity",
    "battery_power": "battery_charge_power_entity",
    "heater_power": "water_heater_power_entity",
}


@dataclass(frozen=True)
class EvaluationSettings:
    """Physical assumptions and scoring rules; never fed back to planning."""

    capacity_kwh: float = 15.0
    charge_kw: float = 5.0
    discharge_kw: float = 5.0
    min_soc: float = 5.0
    max_soc: float = 100.0
    efficiency: float = DEFAULT_ROUND_TRIP_EFFICIENCY
    step_kwh: float = 0.25
    main_fuse_a: float = 20.0
    phase_margin_a: float = 2.0
    heating_threshold_w: float = 1190.0
    heater_kw: float = 1.2
    heater_avg_kw: float | None = None
    heater_max_kw: float | None = None
    heater_power_source: str = "configured"
    battery_score_floor_sek_per_kwh: float = 1.0
    overload_cap_seconds: float = 0.0
    archive_phase_floor_a: float = 12.0
    power_tolerance_w: float = 200.0
    soc_tolerance_pct: float = 10.0
    tariff_start: int = 6
    tariff_end: int = 20
    tariff_weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    baseline_start: int = 0
    baseline_end: int = 4
    price_weight: float = 40.0
    battery_weight: float = 30.0
    heater_weight: float = 15.0
    control_weight: float = 15.0

    @classmethod
    def from_options(cls, options: dict[str, Any]) -> EvaluationSettings:
        shared = {
            "capacity_kwh": ("battery_capacity_kwh", 1),
            "charge_kw": ("battery_max_charge_power_w", 0.001),
            "discharge_kw": ("battery_max_discharge_power_w", 0.001),
            "min_soc": ("battery_min_soc_pct", 1),
            "max_soc": ("battery_max_soc_pct", 1),
            "heater_kw": ("water_heater_power_w", 0.001),
        }
        defaults = cls()
        values: dict[str, Any] = {}
        for key in cls.__dataclass_fields__:
            value = options.get(PREFIX + key)
            if value is None and key in shared:
                source, factor = shared[key]
                if options.get(source) is not None:
                    value = float(options[source]) * factor
            if value is not None:
                values[key] = (
                    tuple(int(day) for day in value)
                    if key == "tariff_weekdays"
                    else value
                )
        if (
            "discharge_kw" not in values
            and options.get("battery_max_charge_power_w") is not None
        ):
            values["discharge_kw"] = values.get("charge_kw", defaults.charge_kw)
        return cls(**values)


def source_entities(options: dict[str, Any]) -> dict[str, str]:
    return {
        role: options.get(PREFIX + role + "_entity")
        or options.get(SHARED_SOURCES.get(role, ""))
        or default
        for role, default in SOURCES.items()
    }


def settings_schema(options: dict[str, Any]) -> vol.Schema:
    settings = EvaluationSettings.from_options(options)
    schema: dict = {
        vol.Optional(
            PREFIX + "time", default=options.get(PREFIX + "time", "00:20:00")
        ): TimeSelector(),
    }
    bounds = {
        "capacity_kwh": (0.25, 1000),
        "charge_kw": (0.01, 1000),
        "discharge_kw": (0.01, 1000),
        "min_soc": (0, 99.9),
        "max_soc": (0.1, 100),
        "efficiency": (0.01, 1),
        "step_kwh": (0.05, 2),
        "main_fuse_a": (1, 1000),
        "phase_margin_a": (0, 100),
        "battery_score_floor_sek_per_kwh": (0.01, 10000),
        "overload_cap_seconds": (0, 86400),
        "archive_phase_floor_a": (0, 1000),
        "heating_threshold_w": (1, 100000),
        "power_tolerance_w": (1, 10000),
        "soc_tolerance_pct": (0.1, 100),
    }
    for key, (low, high) in bounds.items():
        schema[vol.Optional(PREFIX + key, default=getattr(settings, key))] = vol.All(
            vol.Coerce(float), vol.Range(min=low, max=high)
        )
    schema[
        vol.Optional(
            PREFIX + "heater_kw",
            description={"suggested_value": options.get(PREFIX + "heater_kw")},
        )
    ] = vol.All(vol.Coerce(float), vol.Range(min=0.01, max=100))
    for key in ("tariff_start", "tariff_end", "baseline_start", "baseline_end"):
        schema[vol.Optional(PREFIX + key, default=getattr(settings, key))] = vol.All(
            vol.Coerce(int), vol.Range(min=0, max=24)
        )
    schema[
        vol.Optional(
            PREFIX + "tariff_weekdays",
            default=[str(day) for day in settings.tariff_weekdays],
        )
    ] = SelectSelector(
        SelectSelectorConfig(options=[str(day) for day in range(7)], multiple=True)
    )
    return vol.Schema(schema)


def sources_schema(options: dict[str, Any]) -> vol.Schema:
    entities = source_entities(options)
    schema = {
        vol.Optional(PREFIX + role + "_entity", default=entity): EntitySelector(
            EntitySelectorConfig(domain=entity.split(".")[0])
        )
        for role, entity in entities.items()
    }
    for role in ("controller_automations", "phase_guard_automations"):
        schema[vol.Optional(PREFIX + role, default=options.get(PREFIX + role, []))] = (
            EntitySelector(EntitySelectorConfig(domain="automation", multiple=True))
        )
    schema[
        vol.Optional(
            PREFIX + "phase_guard_entity",
            description={
                "suggested_value": options.get(PREFIX + "phase_guard_entity", "")
            },
        )
    ] = EntitySelector(EntitySelectorConfig(domain="binary_sensor"))
    return vol.Schema(schema)


def weights_schema(options: dict[str, Any]) -> vol.Schema:
    settings = EvaluationSettings.from_options(options)
    return vol.Schema(
        {
            vol.Optional(
                PREFIX + key + "_weight", default=getattr(settings, key + "_weight")
            ): vol.All(vol.Coerce(float), vol.Range(min=0, max=100))
            for key in ("price", "battery", "heater", "control")
        }
    )


def serializable_options(data: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value.isoformat() if isinstance(value, time) else value
        for key, value in data.items()
    }
