from collections import deque
from datetime import datetime, timedelta
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from homeassistant.core import State
from homeassistant.helpers.entity import EntityCategory
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    mock_restore_cache_with_extra_data,
)

from custom_components.energyadvisor.binary_sensor import (
    async_setup_entry as async_setup_binary_sensor,
)
from custom_components.energyadvisor.const import (
    CONF_BATHROOM_HUMIDITY_ENTITY,
    CONF_WATER_HEATER_MAX_HOURS,
    CONF_WATER_HEATER_POWER_ENTITY,
    CONF_WATER_HEATER_POWER_W,
    DOMAIN,
    PREFERRED_SENSOR_ENTITY_IDS,
)
from custom_components.energyadvisor.models import EnergyAdvisorRuntimeData
from custom_components.energyadvisor.sensor import waterheaterschedulesensor
from custom_components.energyadvisor.sensor.waterheaterschedulesensor import (
    PLAN_KEY,
    RESTORE_KEY,
    SAMPLE_RETENTION,
    WaterHeaterDiagnosticsSensor,
    WaterHeaterScheduleSensor,
)
from custom_components.energyadvisor.water_heater_planner import (
    DailyObservation,
    HeatingWindow,
    derive_thresholds,
)


def _schedule_sensor():
    hass = MagicMock()
    hass.config.time_zone = "UTC"
    hass.states.get.return_value = None
    entry = SimpleNamespace(entry_id="test", unique_id="test", options={})
    return WaterHeaterScheduleSensor(hass, entry, None, None), entry


def test_schedule_attributes_only_include_on_slots():
    schedule_sensor, _entry = _schedule_sensor()

    assert schedule_sensor.extra_state_attributes == {"on_slots": []}
    assert schedule_sensor.entity_description.key == "waterheater"
    assert schedule_sensor.entity_id == "binary_sensor.energy_advisor_waterheater"
    assert not schedule_sensor.is_on
    schedule_sensor._state = "on"
    assert schedule_sensor.is_on


def test_unconfigured_power_model_accepts_none_options():
    sensor, entry = _schedule_sensor()
    entry.options = {
        CONF_WATER_HEATER_POWER_W: None,
        "power_model_on_threshold_w": None,
    }
    sensor = WaterHeaterScheduleSensor(sensor.hass, entry, None, None)
    assert sensor._effective_power_w == 0
    assert sensor._power_model_on_threshold_w == 300


def test_hot_water_form_preserves_power_model_threshold():
    import voluptuous as vol

    from custom_components.energyadvisor.config_flow_helpers import (
        _build_hot_water_schema,
    )

    schema = vol.Schema(_build_hot_water_schema({"power_model_on_threshold_w": 450}))
    assert schema({})["power_model_on_threshold_w"] == 450


async def test_binary_sensor_platform_registers_schedule():
    schedule_sensor, _entry = _schedule_sensor()
    runtime_data = EnergyAdvisorRuntimeData(
        levels_sensor=MagicMock(),
        compact_sensor=MagicMock(),
        coordinator=MagicMock(),
        water_heater_sensor=schedule_sensor,
    )
    entry = SimpleNamespace(runtime_data=runtime_data)
    add_entities = MagicMock()

    await async_setup_binary_sensor(MagicMock(), entry, add_entities)

    add_entities.assert_called_once_with([schedule_sensor], True)


def test_diagnostics_sensor_contains_schedule_diagnostics():
    schedule_sensor, entry = _schedule_sensor()
    diagnostics_sensor = WaterHeaterDiagnosticsSensor(entry, None, schedule_sensor)

    assert diagnostics_sensor.entity_category == EntityCategory.DIAGNOSTIC
    diagnostic_attributes = diagnostics_sensor.extra_state_attributes
    assert diagnostic_attributes.keys() == schedule_sensor.diagnostic_attributes.keys()
    assert "on_slots" not in diagnostic_attributes
    assert diagnostics_sensor.native_value == "incomplete"


def test_diagnostics_sensor_updates_with_schedule():
    schedule_sensor, entry = _schedule_sensor()
    diagnostics_sensor = WaterHeaterDiagnosticsSensor(entry, None, schedule_sensor)
    diagnostics_sensor.async_write_ha_state = MagicMock()
    schedule_sensor.async_write_ha_state = MagicMock()
    schedule_sensor.async_add_update_listener(diagnostics_sensor._handle_update)

    schedule_sensor._refresh_state_only()

    diagnostics_sensor.async_write_ha_state.assert_called_once()


# -- sensor lifecycle with a real Home Assistant instance ----------------------

POWER_ENTITY = "sensor.water_heater_power"
HUMIDITY_ENTITY = "sensor.bathroom_humidity"
SCHEDULE_OPTIONS = {
    CONF_WATER_HEATER_POWER_ENTITY: POWER_ENTITY,
    CONF_BATHROOM_HUMIDITY_ENTITY: HUMIDITY_ENTITY,
    CONF_WATER_HEATER_POWER_W: 3000,
    CONF_WATER_HEATER_MAX_HOURS: 6,
}
STORE_KEY = f"{DOMAIN}.water_heater_samples.test"


def _local(*args: int) -> datetime:
    return datetime(*args, tzinfo=dt_util.get_default_time_zone())


def _window_rates(window_start: datetime) -> list[dict]:
    """96 quarter-hour prices for a 20:00-20:00 window, cheapest at night."""
    rates = []
    for index in range(96):
        start = window_start + timedelta(minutes=15 * index)
        rates.append(
            {
                "start": start,
                "end": start + timedelta(minutes=15),
                "cost": 1.0 + abs(index - 30) / 10,
            }
        )
    return rates


def _live_sensor(hass, rates: list[dict] | None = None) -> WaterHeaterScheduleSensor:
    hass.states.async_set(POWER_ENTITY, "0")
    hass.states.async_set(HUMIDITY_ENTITY, "50")
    entry = SimpleNamespace(entry_id="test", unique_id="test", options=SCHEDULE_OPTIONS)
    price_sensor = SimpleNamespace(
        _rates=rates or [],
        async_add_update_listener=MagicMock(return_value=lambda: None),
    )
    sensor = WaterHeaterScheduleSensor(hass, entry, None, price_sensor)
    sensor.async_write_ha_state = MagicMock()
    sensor.async_on_remove = MagicMock()
    return sensor


async def _add(hass, sensor: WaterHeaterScheduleSensor) -> None:
    await sensor.async_added_to_hass()
    await hass.async_block_till_done()


async def _remove(sensor: WaterHeaterScheduleSensor) -> None:
    for call in sensor.async_on_remove.call_args_list:
        call.args[0]()
    await sensor.async_will_remove_from_hass()


def _restore(hass, payload: dict) -> None:
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(PREFERRED_SENSOR_ENTITY_IDS["waterheater"], "off"),
                {"version": 1, RESTORE_KEY: payload},
            )
        ],
    )


async def test_first_start_plans_immediately_instead_of_at_planning_hour(
    hass, freezer
) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    window_start = _local(2026, 3, 1, 20, 0)
    sensor = _live_sensor(hass, _window_rates(window_start))

    await _add(hass, sensor)

    plan = sensor._plan
    assert plan is not None
    assert plan.window_start == window_start
    # No history yet: the configured starting runtime is planned.
    assert len(plan.selected_slots) == 24
    assert all(slot.end > dt_util.now() for slot in plan.selected_slots)
    await _remove(sensor)


async def test_restored_plan_from_an_ended_window_is_replaced(hass, freezer) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    old_start = _local(2026, 2, 27, 20, 0)
    _restore(
        hass,
        {
            PLAN_KEY: {
                "window_start": old_start.timestamp(),
                "window_end": (old_start + timedelta(days=1)).timestamp(),
                "category": "no_shower",
                "shower_detected_today": False,
                "required_runtime_hours": 0.25,
                "required_slots": 1,
                "expected_cost": 1.0,
                "runtime_capped": False,
                "complete": True,
                "incomplete_reason": None,
                "selected_slots": [
                    {
                        "start": old_start.timestamp(),
                        "end": (old_start + timedelta(minutes=15)).timestamp(),
                        "cost": 1.0,
                    }
                ],
            }
        },
    )
    sensor = _live_sensor(hass, _window_rates(_local(2026, 3, 1, 20, 0)))

    await _add(hass, sensor)

    assert sensor._plan.window_end == _local(2026, 3, 2, 20, 0)
    assert sensor._plan.selected_slots
    await _remove(sensor)


async def test_plan_without_prices_is_retried_but_a_real_plan_stays_fixed(
    hass, freezer
) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    sensor = _live_sensor(hass, rates=[])
    await _add(hass, sensor)
    assert sensor._plan.selected_slots == ()
    assert sensor._plan.incomplete_reason == "insufficient_slots"
    assert not sensor.available

    sensor._price_sensor._rates = _window_rates(_local(2026, 3, 1, 20, 0))
    price_listener = sensor._price_sensor.async_add_update_listener.call_args.args[0]
    price_listener()
    await hass.async_block_till_done()
    plan = sensor._plan
    assert len(plan.selected_slots) == 24
    assert sensor.available

    # New prices mid-window must not cause the heater to run a second time.
    sensor._price_sensor._rates = [
        {**rate, "cost": 10 - rate["cost"]} for rate in sensor._price_sensor._rates
    ]
    price_listener()
    await hass.async_block_till_done()
    assert sensor._plan is plan
    await _remove(sensor)


async def test_learning_runs_in_the_executor(hass, freezer) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    sensor = _live_sensor(hass, _window_rates(_local(2026, 3, 1, 20, 0)))
    loop_thread = threading.get_ident()
    learn_threads: list[int] = []
    real_learn = waterheaterschedulesensor._learn_from_samples

    def recording_learn(*args):
        learn_threads.append(threading.get_ident())
        return real_learn(*args)

    with patch.object(
        waterheaterschedulesensor, "_learn_from_samples", recording_learn
    ):
        await _add(hass, sensor)

    assert len(learn_threads) == 1
    assert learn_threads[0] != loop_thread
    await _remove(sensor)


@pytest.mark.parametrize(
    ("sample_count", "expected_cap", "capped"), [(19, 6.0, True), (20, 7.0, False)]
)
async def test_runtime_cap_adapts_only_after_complete_evidence(
    hass, freezer, sample_count, expected_cap, capped
) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    sensor = _live_sensor(hass, _window_rates(_local(2026, 3, 1, 20, 0)))
    observations = [
        DailyObservation(
            day=_local(2026, 1, 1).date() + timedelta(days=index),
            weekday=index % 7,
            category="shower",
            runtime_hours=7.0,
            valid=True,
            excluded_reason=None,
            coverage_ratio=1.0,
            max_gap_minutes=5.0,
            active_segments=1,
        )
        for index in range(sample_count)
    ]
    with patch.object(
        waterheaterschedulesensor,
        "_learn_from_samples",
        return_value=(derive_thresholds([]), observations),
    ):
        await _add(hass, sensor)

    assert sensor._plan.category == "shower"
    assert sensor._plan.runtime_capped is capped
    assert sensor.diagnostic_attributes["effective_max_hours"] == expected_cap
    await _remove(sensor)


async def test_humidity_and_plan_history_survive_restart(
    hass, hass_storage, freezer
) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    sensor = _live_sensor(hass, _window_rates(_local(2026, 3, 1, 20, 0)))
    await _add(hass, sensor)
    freezer.move_to(_local(2026, 3, 2, 10, 30))
    hass.states.async_set(HUMIDITY_ENTITY, "65")
    await hass.async_block_till_done()
    freezer.move_to(_local(2026, 3, 2, 10, 35))
    sensor._capture_current_humidity_state()
    expected_samples = list(sensor._humidity_samples)
    await _remove(sensor)
    assert hass_storage[STORE_KEY]["data"]["windows"]

    _restore(hass, {})
    restarted = _live_sensor(hass)
    await _add(hass, restarted)
    assert (
        list(restarted._humidity_samples)[: len(expected_samples)] == expected_samples
    )
    assert _local(2026, 3, 1).date() in restarted._heating_windows
    await _remove(restarted)


async def test_real_history_learns_distinct_shower_runtime(hass, freezer) -> None:
    now = _local(2026, 3, 2, 20, 0)
    freezer.move_to(now)
    sensor = _live_sensor(hass, _window_rates(now))
    await _add(hass, sensor)

    start = now - timedelta(days=25)
    power = []
    humidity = [(start - timedelta(minutes=30 - index * 5), 50.0) for index in range(6)]
    for day in range(25):
        window_start = start + timedelta(days=day)
        shower = day % 2 == 0
        sensor._heating_windows[window_start.date()] = HeatingWindow(
            window_start,
            window_start + timedelta(days=1),
            ((window_start + timedelta(hours=2), window_start + timedelta(hours=6)),),
        )
        for index in range(288):
            ts = window_start + timedelta(minutes=5 * index)
            power.append((ts, 1800.0 if 24 <= index < (60 if shower else 36) else 0.0))
            humidity.append((ts, 65.0 if shower and 12 <= index < 15 else 50.0))
    sensor._power_samples = deque(power)
    sensor._humidity_samples = deque(humidity)

    await sensor._async_generate_plan()

    assert sensor._plan.category == "shower"
    assert 3.0 < sensor._plan.required_runtime_hours < 6.0
    assert sensor._historical_samples >= 10
    assert sum(ob.valid for ob in sensor._observations) >= 20
    await _remove(sensor)


async def test_power_samples_are_stored_outside_the_restore_state(
    hass, hass_storage, freezer
) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    legacy_ts = _local(2026, 3, 1, 12, 0).timestamp()
    _restore(hass, {"power_samples": [[legacy_ts, 2500.0], ["bad", 1.0]]})
    sensor = _live_sensor(hass)
    await _add(hass, sensor)

    # Samples saved by older versions in the restore state are migrated; the
    # invalid row is dropped and the current power is sampled on startup.
    samples = list(sensor._power_samples)
    assert samples[0] == (_local(2026, 3, 1, 12, 0), 2500.0)
    assert all(value == 0.0 for _ts, value in samples[1:])
    assert sensor.diagnostic_attributes["effective_power_w"] == 3000.0
    assert (
        sensor.diagnostic_attributes["power_model_status"]
        == "fallback_insufficient_heating_time"
    )
    assert "power_samples" not in sensor.extra_restore_state_data.as_dict()[RESTORE_KEY]

    await _remove(sensor)
    stored = hass_storage[STORE_KEY]["data"]
    assert stored["t"][0] == legacy_ts
    assert stored["v"] == [value for _ts, value in samples]
    assert stored["power_model_version"] == 2
    assert "peak_power_w" not in stored

    # After a restart the samples are loaded from the store.
    _restore(hass, {})
    restarted = _live_sensor(hass)
    await _add(hass, restarted)
    assert list(restarted._power_samples)[: len(samples)] == samples
    await _remove(restarted)


async def test_insufficient_heating_time_uses_configured_power(hass, freezer) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    sensor = _live_sensor(hass, _window_rates(_local(2026, 3, 1, 20, 0)))
    await _add(hass, sensor)
    original_plan = sensor._plan
    assert sensor.diagnostic_attributes["effective_power_w"] == 3000
    assert sensor.diagnostic_attributes["learned_peak_power_w"] is None

    for value in ("-10", "nan", "0"):
        hass.states.async_set(POWER_ENTITY, value)
        await hass.async_block_till_done()
    assert sensor.diagnostic_attributes["effective_power_w"] == 3000

    for value in ("1800", "1200"):
        hass.states.async_set(POWER_ENTITY, value)
        await hass.async_block_till_done()
    assert sensor.diagnostic_attributes["learned_peak_power_w"] == 1800
    assert sensor.diagnostic_attributes["effective_power_w"] == 3000
    assert sensor._plan is original_plan

    freezer.move_to(_local(2026, 3, 2, 20, 0))
    sensor._price_sensor._rates = _window_rates(_local(2026, 3, 2, 20, 0))
    await sensor._async_generate_plan()
    assert sensor._plan.expected_cost == sum(
        slot.cost * 3.0 * 0.25 for slot in sensor._plan.selected_slots
    )
    await _remove(sensor)


async def test_diagnostic_peak_expires_and_is_not_persisted(
    hass, hass_storage, freezer
) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    sensor = _live_sensor(hass)
    await _add(hass, sensor)
    hass.states.async_set(POWER_ENTITY, "3500")
    await hass.async_block_till_done()

    freezer.move_to(_local(2026, 4, 5, 10, 0))
    sensor._add_power_sample(dt_util.now(), 1200)
    assert all(value != 3500 for _ts, value in sensor._power_samples)
    await _remove(sensor)
    assert "peak_power_w" not in hass_storage[STORE_KEY]["data"]

    _restore(hass, {})
    restarted = _live_sensor(hass)
    await _add(hass, restarted)
    assert restarted.diagnostic_attributes["effective_power_w"] == 3000
    assert restarted.diagnostic_attributes["learned_peak_power_w"] == 1200
    await _remove(restarted)


async def test_changing_power_sensor_discards_previous_history(
    hass, hass_storage, freezer
) -> None:
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    sensor = _live_sensor(hass)
    await _add(hass, sensor)
    hass.states.async_set(POWER_ENTITY, "3500")
    await hass.async_block_till_done()
    await _remove(sensor)

    new_entity = "sensor.replacement_heater_power"
    hass.states.async_set(new_entity, "0")
    _restore(hass, {})
    restarted = _live_sensor(hass)
    restarted._entry.options = {
        **SCHEDULE_OPTIONS,
        CONF_WATER_HEATER_POWER_ENTITY: new_entity,
    }
    await _add(hass, restarted)
    assert restarted.diagnostic_attributes["effective_power_w"] == 3000
    assert all(value == 0 for _ts, value in restarted._power_samples)
    await _remove(restarted)
    assert hass_storage[STORE_KEY]["data"]["power_entity"] == new_entity


async def test_migration_discards_stored_lifetime_peak(hass, hass_storage, freezer):
    freezer.move_to(_local(2026, 3, 2, 10, 0))
    hass_storage[STORE_KEY] = {
        "version": 1,
        "key": STORE_KEY,
        "data": {"power_entity": POWER_ENTITY, "t": [], "v": [], "peak_power_w": 2612},
    }
    _restore(hass, {})
    sensor = _live_sensor(hass)
    await _add(hass, sensor)
    assert sensor.diagnostic_attributes["learned_peak_power_w"] is None
    await _remove(sensor)
    stored = hass_storage[STORE_KEY]["data"]
    assert stored["power_model_version"] == 2
    assert "peak_power_w" not in stored


def test_expired_and_out_of_order_power_samples_are_dropped() -> None:
    sensor, _entry = _schedule_sensor()
    start = _local(2026, 1, 1, 0, 0)
    sensor._add_power_sample(start, 1.0)
    sensor._add_power_sample(start + timedelta(days=1), 2.0)
    sensor._add_power_sample(start + timedelta(hours=1), 3.0)  # clock went back

    sensor._add_power_sample(start + SAMPLE_RETENTION + timedelta(hours=12), 4.0)

    assert [value for _ts, value in sensor._power_samples] == [2.0, 4.0]


async def test_plan_short_of_prices_is_completed_when_later_prices_arrive(
    hass, freezer
) -> None:
    freezer.move_to(_local(2026, 3, 1, 20, 0))
    all_rates = _window_rates(_local(2026, 3, 1, 20, 0))
    sensor = _live_sensor(hass, all_rates[:16])  # 20:00-24:00 only
    await _add(hass, sensor)
    early = sensor._plan
    assert early.incomplete_reason == "insufficient_slots"
    assert len(early.selected_slots) == 16

    freezer.move_to(_local(2026, 3, 1, 21, 5))
    sensor._price_sensor._rates = all_rates
    price_listener = sensor._price_sensor.async_add_update_listener.call_args.args[0]
    price_listener()
    await hass.async_block_till_done()

    plan = sensor._plan
    assert plan is not early
    assert plan.complete
    assert len(plan.selected_slots) == 24
    started = [s for s in early.selected_slots if s.start <= _local(2026, 3, 1, 21, 5)]
    assert len(started) == 5
    assert set(started) <= set(plan.selected_slots)

    # A complete plan stays fixed when prices change again.
    sensor._price_sensor._rates = [{**rate, "cost": 1.0} for rate in all_rates]
    price_listener()
    await hass.async_block_till_done()
    assert sensor._plan is plan
    await _remove(sensor)


async def test_unavailable_learning_sensors_keep_the_plan_and_state(
    hass, freezer
) -> None:
    freezer.move_to(_local(2026, 3, 2, 2, 0))
    sensor = _live_sensor(hass, _window_rates(_local(2026, 3, 1, 20, 0)))
    await _add(hass, sensor)
    plan = sensor._plan
    assert sensor.available and sensor._state == "on"

    hass.states.async_set(POWER_ENTITY, "unavailable")
    hass.states.async_set(HUMIDITY_ENTITY, "unavailable")
    sensor._handle_periodic_refresh(dt_util.now())
    await hass.async_block_till_done()

    assert sensor._plan is plan
    assert sensor.available and sensor._state == "on"
    # Diagnostics still say which learning sensor is down.
    assert (
        f"{CONF_BATHROOM_HUMIDITY_ENTITY}_unavailable"
        in sensor.diagnostic_attributes["missing_config"]
    )
    await _remove(sensor)


def test_diagnostics_sensor_writes_only_when_a_diagnostic_changes(freezer):
    schedule_sensor, entry = _schedule_sensor()
    diagnostics_sensor = WaterHeaterDiagnosticsSensor(entry, None, schedule_sensor)
    diagnostics_sensor.async_write_ha_state = MagicMock()
    schedule_sensor.async_write_ha_state = MagicMock()
    schedule_sensor.async_add_update_listener(diagnostics_sensor._handle_update)

    schedule_sensor._refresh_state_only()
    freezer.tick(60)  # only "updated_at" differs
    schedule_sensor._refresh_state_only()
    assert diagnostics_sensor.async_write_ha_state.call_count == 1

    schedule_sensor._required_runtime_hours = 2.5
    schedule_sensor._refresh_state_only()
    assert diagnostics_sensor.async_write_ha_state.call_count == 2
    assert diagnostics_sensor.extra_state_attributes["required_runtime_hours"] == 2.5
