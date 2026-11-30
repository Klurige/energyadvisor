# Water-Heater Schedule Binary Sensor

## Purpose

`binary_sensor.energy_advisor_waterheater` tells you when to run the water
heater. Once a day it picks the cheapest 15-minute price slots for the next 24
hours and keeps that plan fixed. Its state is `on` during a planned slot and
`off` otherwise. It only recommends; an automation has to switch the heater.

`sensor.energy_advisor_water_heater_diagnostics` shows how the plan was made
(see the attribute table in the [README](../README.md#sensorenergy_advisor_water_heater_diagnostics)).

---

## Input

| Option | Key | Used for |
|---|---|---|
| Water heater power sensor | `water_heater_power_entity` | Learning how long the heater runs each day |
| Bathroom humidity sensor | `bathroom_humidity_entity` | Detects sustained humidity rises associated with showers |
| Water heater rated power (W) | `water_heater_power_w` | Fallback power for expected plan cost until enough heating time is observed |
| Power model ON threshold (W) | `power_model_on_threshold_w` | Heating detection for the power model; default 300 W |
| Initial refill hours | `water_heater_max_hours` | Starting runtime estimate and safety cap |
| Water heater active sensor (optional) | `water_heater_active_entity` | Refreshes the state when the heater switches |

All four required options must be set and both sensors must have a value;
otherwise the sensor is unavailable and `missing_config` lists what is missing.
Prices come from the linked `sensor.energy_advisor_price` (the `cost` of each
slot, at full precision).

---

## The plan

- **Window:** 20:00 to 20:00 the next day, local time.
- **When it is made:** at 20:00. If there is no plan for the current window
  (first start, or Home Assistant was not running at 20:00), a plan is made
  right away for the time that is left. Slots that have already ended are never
  selected.
- **Fixed:** a plan with selected slots is not changed until its window ends,
  so new prices or a restart never make the heater run twice. A plan that
  selected nothing because no prices were known is retried every 5 minutes.
- **Selection:** the required runtime is rounded up to whole 15-minute slots,
  capped at the effective safety limit, and the cheapest slots in the window are
  chosen. `plan_incomplete_reason` is `runtime_capped` when the cap applied and
  `insufficient_slots` when there were not enough prices.
- **Power:** the time-weighted average of heating power estimates expected plan
  cost. Samples above `power_model_on_threshold_w` are held until the next
  sample only when the gap is at most 45 minutes. The first 30 seconds of each
  heating segment are excluded. At least three hours of remaining heating time
  are required; otherwise the configured power is used. The maximum is the
  duration-weighted 95th percentile, without interpolation.
  `average_heating_power_w`, `max_heating_power_w` and `power_model_status` are
  diagnostic attributes; `effective_power_w` equals the average.
  `learned_peak_power_w` is the raw 32-day maximum, deprecated and scheduled for
  removal in the next minor version. A `low_stage_below_threshold` diagnostic
  warns when more than 10% of heating time falls below the separate Otsu runtime
  threshold. Recalculation does not alter an already fixed plan.

---

## Learning the runtime

1. **Samples.** Every change of the power and humidity sensors (and a reading
   every 5 minutes) is kept for 32 days. Unavailable readings and gaps are
   recorded as missing rather than interpreted as no shower.
2. **Thresholds.** The power values are split into "heating" and "not heating"
   with a 40-bin histogram and Otsu's method. Without enough samples or a clear
   split, `threshold_confidence` explains why, and no window is learned.
3. **Showers.** A rise of at least 10 percentage points over the lowest humidity
   of the past hour, sustained for 5 minutes, indicates a shower. At least
   30 minutes of baseline history are required, with a one-hour cooldown.
   Windows with less than 90% sensor coverage or a gap over 45 minutes are
   classified as unknown, not no-shower. A no-shower classification also
   requires a usable baseline throughout the window.
4. **Window runtime.** The last 30 local 20:00-to-20:00 windows are examined.
   A window must have adequate power and humidity coverage and a completed
   heating cycle. Completion is inferred from power falling below the
   non-heating threshold and remaining there for at least 5 minutes while the
   recorded recommendation remains on. A cutoff at a scheduled boundary or
   an unobserved schedule cannot demonstrate completion, so the window is
   excluded. This is a heuristic: an external power interruption during an ON
   slot may look like a thermostat stop.
5. **Estimate.** Separate shower and no-shower models use the 95th percentile
   of complete windows: same weekday and category if at least 10 are available,
   otherwise all weekdays of the same category. Below 10 windows the configured
   initial hours are used; between 10 and 20, the initial and learned values
   are blended. Because showers can occur after the fixed plan is made, the
   larger of the two category estimates is used. Sparse data for either
   category therefore keeps the initial runtime as a conservative fallback.
6. **Safety limit.** The configured initial hours remain the limit until the
   selected category has 20 complete windows. The limit can then increase to
   its learned estimate rounded up to a quarter hour, never above 24 hours
   unless the configured limit itself is higher. It never falls below the
   configured limit. If heating is always cut off before it completes, there
   is no evidence for raising the limit automatically; review the setting
   and the exclusion diagnostics.
7. **Max hours check.** `max_hours_adequacy` becomes `insufficient` when at
   least 3 of 10 or more valid days needed more than `water_heater_max_hours`.

Shower detection does not directly measure hot-water use, and an event after a
plan is made does not change that fixed plan. The larger estimate is a
precaution, not a guarantee of hot water after an unusually heavy shower.

---

## Performance and storage

- Learning (thresholds and 30 daily observations) runs in the executor once per
  plan. Each day only looks at the samples near it, so the work grows linearly
  with the number of samples. Only the slot selection runs on the event loop.
- Samples are kept in time order, so dropping old ones costs nothing per new
  sample.
- Samples and the recent ON-slot history are saved in `.storage/energyadvisor.water_heater_samples.<entry_id>`,
  at most every 10 minutes and when Home Assistant stops. Older versions kept
  them in the restore state; they are moved to the store on the first start.
- The current plan and window observations are kept in
  the restore state.

## Graph
The following graph shows the water heater schedule and power consumption:

    type: custom:apexcharts-card
    header:
      show: true
      title: Varmvattenberedare idag
    graph_span: 24h
    span:
      start: day
    yaxis:
      - id: percent
        opposite: true
        min: 0
        max: 100
        decimals: 0
      - id: power
        min: 0
        max: 2500
        decimals: 0
        apex_config:
          tickAmount: 10
    series:
        - entity: binary_sensor.energy_advisor_waterheater
          yaxis_id: percent
          type: line
          curve: stepline
          stroke_width: 2
          data_generator: |
            const slots = entity.attributes.on_slots || [];
    
            const startOfDay = new Date();
            startOfDay.setHours(0, 0, 0, 0);
    
            const data = [];
    
            for (let i = 0; i < 96; i++) {
              const ts = startOfDay.getTime() + i * 15 * 60 * 1000;
    
              const on = slots.some(slot =>
                ts >= new Date(slot.start).getTime() &&
                ts < new Date(slot.end).getTime()
              );
    
              data.push([ts, on ? 100 : 0]);
            }
    
            return data;
        - entity: sensor.varmvatten_effekt
          yaxis_id: power
          stroke_width: 2
          float_precision: 0
          transform: return Math.round(x);
        - entity: sensor.badrum_klimat_humidity
          yaxis_id: percent
          type: line
          stroke_width: 2


## Automation
This automation can be used to control the water heater switch. Replace the
entity IDs with those in your installation. It also synchronizes the switch
when Home Assistant starts or automations are reloaded. After enabling it
manually, use **Run actions** once to apply the current schedule immediately.
If the schedule is unknown or unavailable, the switch is turned off.

        alias: Styr varmvattenbrytare från Energy Advisor
        description: ''
        triggers:
            - trigger: state
              entity_id: binary_sensor.energy_advisor_waterheater
            - trigger: homeassistant
              event: start
            - trigger: event
              event_type: automation_reloaded
        conditions: []
        actions:
            - choose:
                - conditions:
                    - condition: state
                      entity_id: binary_sensor.energy_advisor_waterheater
                      state:
                        - 'on'
                  sequence:
                    - action: switch.turn_on
                      target:
                        entity_id: switch.teknik_varmvatten_brytare
              default:
                - action: switch.turn_off
                  target:
                    entity_id: switch.teknik_varmvatten_brytare
        mode: single
