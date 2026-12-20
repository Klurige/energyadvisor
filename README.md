# Energy Advisor for Home Assistant

A custom component for Home Assistant that provides Energy Advisor price sensors based on data from the Home Assistant NordPool integration. This integration helps you monitor and automate your home based on real-time and forecasted electricity prices, using the NordPool sensor as a data source. It also provides optional household load and solar production forecasts, and a battery charge schedule that plans when to charge and discharge a home battery from the electricity prices.

This integration works particularly well with the [LevelIndicatorClock](https://github.com/Klurige/LevelIndicatorClock), allowing you to visualize price levels throughout the day in an analogue clock.

[![Buy Me A Coffee](https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png)](https://buymeacoffee.com/klurige)

---

## Features
- Uses electricity prices provided by the Home Assistant NordPool integration.
- Categorizes prices into levels (e.g., low, medium, high).
- Provides price and battery mode sensors with compact diagnostics, a water-heater schedule and diagnostic sensor, an optional household Load forecast sensor, and an optional refined solar forecast sensor.
- Supports multiple languages (English, Swedish).
- Easy configuration via the Home Assistant UI.
  - Adds support for extra fees and taxes from your grid and supplier.
  - Allows for setting thresholds for low and high prices.
  - Adds support for credits when exporting electricity.
- Provides a ranking system for prices to help identify the best times to use electricity.
- Exposes a household Load forecast that falls back to a cold-start shell and
  learns a seasonal baseline from retained slot history.
- Can refine a solar production forecast using your solar's measured output.
- Plans a battery schedule from the prices, the household load forecast and the battery state of charge: `charge` in the cheap hours before a price peak, `discharge` to cover the household load during the peak, `sell` to export battery energy when the credit pays for it and `standby` elsewhere (see [Planner](#planner)).

## Prerequisites
- Home Assistant (2025.0 or newer recommended)
- [NordPool integration](https://www.home-assistant.io/integrations/nordpool/) installed and configured in Home Assistant. This integration supplies the electricity prices that this component depends on.

## Installation

### Option 1: HACS (Recommended)

1. Open Home Assistant and go to HACS.
2. Search for `Energy Advisor` in Integrations.
3. Install the repository.
4. Restart Home Assistant.

Or use the direct link:
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Klurige&repository=energyadvisor&category=integration)

#### Add the integration via the Home Assistant UI
1. Go to `Settings` -> `Devices & Services`
2. Select `+ Add Integration`
3. Search for `Energy Advisor`
4. Select your Nord Pool current-price sensor and press `Submit`
5. Step through the remaining pages (fees, credits, taxes, thresholds, and the optional solar, battery and household inputs; see [Configuration](#configuration)). Only the Nord Pool sensor is required; leave anything you do not need empty.

### Option 2: Manual
1. Copy the `custom_components/energyadvisor` directory into your Home Assistant `custom_components` folder.
2. Restart Home Assistant.
3. Add the integration via the Home Assistant UI.

## Configuration
The integration is configured through the Home Assistant UI. Only the Nord Pool prices sensor is required; every other field is optional and can be left empty. To change the settings later, open `Settings` -> `Devices & Services` -> `Energy Advisor` -> `Configure`. Saving reloads the integration.

The setup pages come in this order: *Price source*, *Supplier fees and credits*, *Grid fees and credits*, *Taxes and VAT*, *Price thresholds*, *Solar forecast*, *Battery hardware*, *Battery optimization*, *Grid metering*, *Household load*, *Household activity filters*, *Water heater* and *Flexible loads*. When you reconfigure, the price source and thresholds share the first page.

There are many extra fees and taxes that can be added to the price. Suppliers and grid owners can have many different types of fees, which may vary by region or contract. You can specify the details of these fees in the `supplier_note` and `grid_note` fields, and add up the actual amounts in the corresponding fee fields. This allows you to document and sum up all relevant charges for your specific situation in the configuration.

I have added to the configuration taxes and fees added by my grid and supplier. They are no doubt
called differently for other grids and suppliers.

Inputs marked *currently not in use* are accepted and stored in the config entry, but they do not change any sensor value. They are kept for later features. Where noted, the household forecast also records their history.

#### Price, fees and thresholds

All amounts are in the currency of the Nord Pool sensor, per kWh. Percentages are entered as whole numbers (`5` means 5 %).

| Key                        | Description                  | Example Value | Status |
|----------------------------|------------------------------|---------------|--------|
| `nordpool_prices_sensor`   | Nord Pool prices sensor entity id (required) | `sensor.nordpool_kwh_se3_sek_3_10_025` | In use |
| `low_threshold`            | Prices with a total cost below this are `Low` | 0.8 | In use |
| `high_threshold`           | Prices with a total cost above this are `High` | 1.5 | In use |
| `supplier_note`            | Free-text note about the supplier fees; not used in any calculation | "My supplier fees" | Note only |
| `supplier_fixed_fee`       | Supplier fee added per imported kWh | 0.12 | In use |
| `supplier_variable_fee`    | Supplier fee in % of the spot price | 5 | In use |
| `supplier_fixed_credit`    | Supplier credit received per exported kWh | 0.00 | In use |
| `supplier_variable_credit` | Supplier credit in % of the spot price | 0 | In use |
| `grid_note`                | Free-text note about the grid fees; not used in any calculation | "My grid fees" | Note only |
| `grid_fixed_fee`           | Grid fee added per imported kWh | 0.20 | In use |
| `grid_variable_fee`        | Grid fee in % of the spot price | 10 | In use |
| `grid_fixed_credit`        | Grid credit received per exported kWh | 0.00 | In use |
| `grid_variable_credit`     | Grid credit in % of the spot price | 0 | In use |
| `grid_energy_tax`          | Energy tax added per imported kWh | 0.45 | In use |
| `electricity_vat`          | VAT in % applied to the import cost after fees and taxes | 25 | In use |
| `exclude_from_recording`   | Not shown in the UI; defaults to `true`. See [Recorder and history](#recorder-and-history) | `true` | currently not in use |
| `debug`                    | Only on the options page (default off). Takes prices from elprisetjustnu.se instead of Nord Pool and enables `energyadvisor.debug_select_date`. See [Debug mode](#debug-mode) | `false` | In use |

#### Solar forecast

| Key                        | Description                  | Example Value | Status |
|----------------------------|------------------------------|---------------|--------|
| `forecast_entity`          | Raw solar forecast sensor for today. Set together with `power_entity` | `sensor.home_energy_production_today` | In use |
| `power_entity`             | Actual PV-only power in watts; may be set without a forecast for the resale ledger | `sensor.solar_active_power` | In use |
| `forecast_tomorrow_entity` | Raw solar forecast sensor for tomorrow; has no effect without the two keys above | `sensor.home_energy_production_tomorrow` | In use |

See [docs/solarforecast.md](docs/solarforecast.md) for details.

#### Battery

Battery capacity and max charge power must be set together. Min SoC must be lower than max SoC. The battery charge mode sensor plans with these options (see [Planner](#planner)); without a capacity and a max charge power it keeps every slot on `standby`. Selling battery energy to the grid is part of the planning whenever a battery is configured; it needs no option of its own.

After setup, the integration's options are grouped into menus for prices and
tariffs, battery settings, forecasts and household inputs, and grid metering.
You can edit one category at a time; select **Done** from the main menu to save.

| Key                        | Description                  | Example Value | Status |
|----------------------------|------------------------------|---------------|--------|
| `battery_capacity_kwh`     | Usable battery capacity; set together with max charge power | `10.0` | In use (battery charge mode sensor) |
| `battery_max_charge_power_w` | Maximum battery charge power; set together with capacity | `5000` | In use (battery charge mode sensor) |
| `battery_max_discharge_power_w` | Maximum battery discharge power; the form pre-fills it with the max charge power, and the planner uses the max charge power when it is unset. It also limits how fast the battery can export (`sell`) | `5000` | In use (battery charge mode sensor) |
| `battery_optimization_horizon_hours` | Look-ahead horizon in hours (1-48, form default 48); the form field and the stored value are kept | `48` | currently not in use (the planner plans every known price slot) |
| `battery_min_soc_pct`      | Lower SoC bound in % (form default 5) | `5` | In use (battery charge mode sensor) |
| `battery_max_soc_pct`      | Upper SoC bound in % (form default 100) | `100` | In use (battery charge mode sensor) |
| `battery_sell_reserve_pct` | Share of usable SoC range protected from grid export; household discharge can still use it (default 30%) | `30` | In use (battery charge mode sensor) |
| `battery_degradation_cost` | Wear cost: cost per kWh delivered by the battery, in the same unit as the price sensor's `cost` (import price with fees, taxes and VAT), not the raw spot price. A cycle must save more than this and the round-trip losses before the planner uses it; no default (unset counts as `0`). Before this planner it was a minimum price spread | `0.7` | In use (battery charge mode sensor) |
| `battery_sell_margin` | Minimum sell margin: the least a sale must gain per exported kWh over keeping the energy, in the same unit as the price sensor's `cost`. Unset counts as `0.5`; `0` lets any profitable sale through | `0.5` | In use (battery charge mode sensor) |
| `battery_soc_entity`       | Battery state-of-charge sensor (percent); the start of every plan | `sensor.home_battery_soc` | In use (battery charge mode sensor; the household forecast also records its history) |
| `battery_charge_power_entity` | Shared signed battery power: positive charging, negative discharging | `sensor.batteries_charge_discharge_power` | In use (grid resale; also captured by household forecast) |

#### Grid metering and household inputs

All of these are optional sensors. Only `power_meter_consumption` enables a feature: the household Load forecast sensor.

| Key                        | Description                  | Example Value | Status |
|----------------------------|------------------------------|---------------|--------|
| `grid_import_entity`       | Grid import power sensor | `sensor.grid_import_power` | currently not in use (history is recorded but not used) |
| `grid_export_entity`       | Grid export power sensor | `sensor.grid_export_power` | currently not in use (history is recorded but not used) |
| `power_meter_consumption`  | Whole-house energy meter (cumulative kWh) or power sensor. Creates the Load forecast sensor | `sensor.household_energy_total` | In use |
| `outdoor_temperature_entity` | Outdoor temperature sensor | `sensor.outdoor_temperature` | In use (heating forecast training; the household forecast only records its history) |
| `weather_entity` | Weather entity with temperature and wind forecast. Together with `central_heating_power_entity` it creates the Heating forecast sensor | `weather.home` | In use (heating forecast) |
| `wind_speed_entity` | Wind speed sensor; used to learn how wind increases the heating need | `sensor.wind_speed` | In use (heating forecast) |
| `water_heater_power_entity` | Water heater power sensor; its measured power is subtracted from the meter, and the water-heater schedule learns the heater's runtime from it | `sensor.water_heater_power` | In use (load forecast, water-heater schedule) |
| `water_heater_power_w`     | Water heater power in W; load forecast fallback and starting value for the schedule's expected cost until a positive power reading is observed | `3500` | In use (load forecast fallback, water-heater schedule) |
| `water_heater_active_entity` | Water heater active sensor; used with the rated power as fallback | `binary_sensor.water_heater_active` | In use (fallback) |
| `water_heater_max_hours`   | Initial refill time in hours and starting safety limit; the limit can increase with enough completed-cycle evidence | `4` | In use (water-heater schedule) |
| `bathroom_humidity_entity` | Bathroom humidity sensor; a sustained rise can indicate a shower | `sensor.bathroom_humidity` | In use (water-heater schedule; the household forecast only records its history) |
| `central_heating_power_entity` | Central heating power or energy sensor; its measured power is subtracted from the meter, and the heating forecast learns from it | `sensor.central_heating_power` | In use (load forecast, heating forecast) |
| `central_heating_power_w`  | Central heating rated power in W; fallback when the power sensor has no history, and the heating forecast's cold-start fallback | `2200` | In use (fallback) |
| `central_heating_active_entity` | Central heating active sensor; used with the rated power as fallback | `binary_sensor.central_heating_active` | In use (fallback) |
| `pool_pump_power_entity`   | Pool pump power sensor; its measured power is subtracted from the meter | `sensor.pool_pump_power` | In use |
| `pool_pump_power_w`        | Pool pump rated power in W | `500` | currently not in use |
| `dehumidifier_power_entity` | Dehumidifier power sensor; its measured power is subtracted from the meter | `sensor.dehumidifier_power` | In use |
| `dehumidifier_power_w`     | Dehumidifier rated power in W | `1500` | currently not in use |

When `power_meter_consumption` is configured, Energy Advisor also creates
`sensor.energy_advisor_load_forecast`, a 48-hour household load forecast in
15-minute slots. See [sensor.energy_advisor_load_forecast](#sensorenergy_advisor_load_forecast)
below and [docs/householdforecast.md](docs/householdforecast.md) for how the
inputs are used, the SQLite history file and the quality warnings.

When both `central_heating_power_entity` and `weather_entity` are configured,
Energy Advisor also creates `sensor.energy_advisor_heating_forecast`, a 48-hour
heating power forecast learned from outdoor temperature and wind. See
[sensor.energy_advisor_heating_forecast](#sensorenergy_advisor_heating_forecast)
below and [docs/heatingforecast.md](docs/heatingforecast.md).

#### Recorder and history

`exclude_from_recording` is currently not in use. It is copied to
`_attr_exclude_from_recording` on every sensor, but Home Assistant does not read
that attribute, so the sensor states are recorded as usual. To keep a sensor out
of the history, use the `exclude` option of the Home Assistant `recorder`
configuration.

Large attributes are always kept out of the recorder, regardless of any option:
- `rates` on `sensor.energy_advisor_price`
- `modes` on `sensor.energy_advisor_battery_charge_mode`
- `forecasts` on `sensor.energy_advisor_solar_forecast` and `sensor.energy_advisor_load_forecast`
- `on_slots` on `binary_sensor.energy_advisor_waterheater`

#### Startup and reloads

Saving options or enabling an entity can make Home Assistant reload the entire
integration, briefly making its sensors unavailable. Household history rebuilding
runs in the background; the load forecast uses its cached forecast (or the
documented cold-start profile) until the rebuild finishes. Price and battery
sensors remain unavailable until a current price or calculated plan is ready,
rather than publishing a temporary zero price or `standby` command. The
water-heater schedule likewise waits for a restored or calculated plan.
Automations should ignore `unavailable` and `unknown` states instead of treating
them as commands to switch equipment.

For a battery-mode state trigger, guard both the mode and its target before
calling a battery control service. This also permits attribute-only updates
when the mode stays the same but `target_soc` changes:

```yaml
conditions:
  - condition: template
    value_template: >-
      {{ trigger.to_state is not none
         and trigger.to_state.state in
           ['charge', 'discharge', 'maxuse', 'pvcharge', 'sell', 'standby']
         and is_number(trigger.to_state.attributes.get('target_soc')) }}
```

## Performance self-evaluation

Performance evaluation is **always on** for every Energy Advisor entry; there is
no enable switch. Review its settings under **Configure -> Performance evaluation
-> Schedule and assumptions** and **Measured inputs and control attribution**,
then choose **Done** to save changes. Evaluation **only observes**: it does not
change any existing entity, battery/heater plan, automation, inverter limit or
switch. Evaluation runs at **00:20 local time** by default,
for the previous local calendar day. About 30 seconds after startup, evaluation
checks the last 30 completed days, newest first, including on a fresh install.
Missing or insufficient-data reports are backfilled from Recorder; yesterday is
always refreshed, while older successful reports are retained.
Spring/autumn DST days contain 92/100 quarter-hours,
not an assumed 96.

### Inputs and settings

All evaluation options have the `performance_` prefix and are separate from
planner settings. Entity options use `performance_<role>_entity`:

| Role | Default entity |
|---|---|
| `import` | `sensor.elmatare_cumulative_active_import` |
| `export` | `sensor.elmatare_cumulative_active_export` |
| `phase_1`, `phase_2`, `phase_3` | `sensor.elmatare_current_phase_1`, `_2`, `_3` |
| `charge`, `discharge` | `sensor.batteries_total_charge`, `sensor.batteries_total_discharge` |
| `soc` | `sensor.batteries_state_of_capacity` |
| `battery_power` | `sensor.batteries_charge_discharge_power` |
| `solar` | `sensor.solenergi` |
| `load` | `sensor.beraknad_energianvandning` |
| `heater_switch` | `switch.teknik_varmvatten_brytare` |
| `heater_power` | `sensor.varmvatten_effekt` |
| `heater_energy` | `sensor.varmvatten_energi` |
| `heater_auto` | `input_boolean.auto_varmvatten` |
| `charge_limit` | `number.batteries_maximum_charging_power` |
| `discharge_limit` | `number.batteries_maximum_discharging_power` |

Energy inputs must be cumulative Wh, kWh or MWh. **Battery energy counters are
AC-side**; battery power is positive while charging and negative while
discharging. House energy must include the heater and exclude battery charging;
solar must exclude battery inverter output. Already-configured shared SoC,
battery-power and heater-power entities prefill the corresponding defaults.
Grid energy options do not replace the integration's existing grid **power**
options.

| Setting (after `performance_`) | Default / interpretation |
|---|---|
| `time` | `00:20:00` (evaluation is always on) |
| `capacity_kwh`, `charge_kw`, `discharge_kw` | Existing battery hardware settings, otherwise 15 kWh / 5 kW / 5 kW |
| `min_soc`, `max_soc` | Existing battery bounds, otherwise 5% / 100% |
| `efficiency`, `step_kwh` | 0.90 round-trip efficiency; approximately 0.25-kWh stored-energy states |
| `main_fuse_a`, `phase_margin_a` | 20 A; 2 A (warning threshold 18 A) |
| `overload_cap_seconds` | 0 seconds above the main fuse before the score is capped |
| `archive_phase_floor_a` | 12 A; phase intervals above this floor are saved for rescoring |
| `battery_score_floor_sek_per_kwh` | 1.0 currency units per usable battery kWh |
| `heating_threshold_w` | Heating when power is greater than 1190 W |
| `heater_kw` | Optional explicit override for both average and maximum heater power; otherwise learned values, then `water_heater_power_w` |
| `power_tolerance_w`, `soc_tolerance_pct` | 200 W deadband; SoC MAE of 10 percentage points gives zero SoC adherence credit |
| `tariff_start`, `tariff_end`, `tariff_weekdays` | 06:00 inclusive to 20:00 exclusive; `[0,1,2,3,4]` (Monday=0) |
| `baseline_start`, `baseline_end` | Fixed heater window 00:00–04:00; crossing midnight is supported |
| `price_weight`, `battery_weight`, `heater_weight`, `control_weight` | 40 / 30 / 15 / 15; normalized to their sum |
| `controller_automations` | Optional list of schedule-controller automation entities |
| `phase_guard_automations`, `phase_guard_entity` | Optional guard automation entities / binary sensor (`on` means guarding) |

Changing these values affects evaluation only. In particular, supplying default
battery hardware here does not configure or enable battery planning.

### Metrics and assumptions

Prices are the integration's **actual import cost and export credit**, including
fees/taxes, normalized to currency/kWh; no approximate spot-price formula is
hard-coded. SEK installations report SEK; other configured currencies are kept.
Let `I[t]`, `c[t]` and `r[t]` be imported kWh, import cost and export credit.

| Metric | Definition |
|---|---|
| Price capture | Compare `sum(I*c)/sum(I)` with the duration-weighted average price. Timing savings are `sum(I)*average - sum(I*c)`. Savings percentage is unavailable if the reference cost is non-positive. |
| Battery value | Discharge serving the house at avoided import price, plus battery export at credit, minus grid-charge cost and the credit forgone by charging from solar. Simultaneous solar/battery flows are allocations, not individually metered provenance. |
| Spread and cycles | Battery value / discharged AC kWh. Equivalent full cycles use average stored-energy charge/discharge throughput divided by the configured usable SoC window. |
| Efficiency estimate | `(discharged + change_in_stored_energy * sqrt(configured_efficiency)) / charged`, where charged and discharged come from the signed battery power entity (both directions of every quarter-hour are counted). It falls back to the battery energy counters when battery power shows no charging; `efficiency_source` says which was used, and the counter-based figure is kept as `counter_round_trip_efficiency_pct`. Counters on some inverters (for example Huawei) are measured at the cells, so a counter-based figure can read close to 100 %. The daily figure includes standby draw; implausible values are flagged, not clamped. |
| Battery losses | `loss_kwh = charged − discharged − change_in_stored_energy`, from battery power and the SoC change at the configured capacity. Days with any quarter-hour without battery power have no loss. |
| Rolling battery efficiency | 30-day least-squares fit of `loss_kwh = b × (charged + discharged) + standby_kw × hours` over days with a measured loss. A kWh charged and discharged again returns `(1 − b)/(1 + b)`: the per-kWh round trip without standby draw, which is the efficiency a battery planner needs. When the days do not vary enough, or the fitted standby is negative, all loss is treated as per-kWh loss (`method: throughput_only`). It is `reliable` with at least 7 days, 2 equivalent full cycles and a value between 50 % and 100 %; only then is `suggested_planner_efficiency_pct` set. It is a suggestion only: evaluation never changes planner settings. |
| Hindsight benchmark | A separate pure-Python DP minimizes net grid cost using actual load, solar and prices, strict AC power/SoC limits, symmetric efficiency, and the same measured midnight start/end inventory. Optimum is on the discretized grid (which also includes both endpoints); it is not a continuous optimum. No scipy or other dependency is added. |
| Battery capture | Inventory-adjusted actual value / inventory-adjusted optimum, reported only when the optimum exceeds the score floor. The battery score instead uses the non-negative hindsight gap divided by the greater of the adjusted optimum and the floor. |
| Baseline / daily savings | Remove battery flows, retain actual non-heater demand and solar, and run the same heater energy in the fixed baseline window at average heater power. `battery_contribution` is battery value including inventory; `savings` is baseline net cost minus actual net cost plus inventory value; `savings_without_battery_contribution` is `savings - battery_contribution`. Daily-savings aggregates use `savings`. An energy amount that cannot fit is flagged. |
| Adherence | Fraction of observed slots whose average signed battery power matches the mode within its direction/deadband and hardware limits. Being at the target/floor or having no net demand permits idle operation. Modes contain no watt setpoint, so exact commanded-power tracking is not asserted. End-slot SoC MAE uses the published target. |
| Heater | Actual cost/kWh versus day average and the cheapest feasible slots for the same energy; required, scheduled, enabled and actively heating runtime; `runtime_capped`; pauses and overrides. |
| Heater runs | Contiguous planned slots form a run, including pauses/resumes. Midnight–midnight energy accounting is separate from required/delivered runtime for **20:00–20:00 planning windows ending on that day**. A power drop while the switch stays on is a *probable* thermostat cut-out, not proof of tank temperature. |
| Safety | Max current per phase; minutes above fuse-minus-margin and above the fuse; union of overloaded phase intervals so simultaneous overloads are not counted twice. Hourly statistics maxima can recover extrema, but not overload duration. |
| Tariff peak | Highest clock-hour average grid import in the tariff window. Counterfactual subtracts grid-supplied battery charging in that same hour, not solar charging. |
| Export loss | Battery exports matched once to higher-priced later imports at the SoC floor, prioritizing the highest later prices and respecting retained-energy capacity and discharge limits. It is a counterfactual estimate; do not add it to the overlapping battery hindsight gap. |
| Control churn | Observed `number.set_value` requests to the configured inverter limits, actual limit-state changes, repeated requests and requests reversed within 15 minutes (including across midnight). A service request is **not proof** of a successful hardware write. |

Production-planner heuristics (charge top-ups, sell margins/reserves, forecast-solar
discount and terminal valuation) are deliberately absent from the physical
hindsight optimum. The benchmark excludes wear; it measures the requested
energy-cost value, not net economic return after battery replacement.

The integration itself does not control hardware. A switch transition with
automatic mode off, or a recorded user context, is counted as a manual override.
Configured automation contexts distinguish controller and phase-guard changes;
an active configured guard can also identify a pause. Other changes remain
unattributed. Absence of attribution is never presented as proof of manual
intervention, a phase-guard trip, or a full tank.

### Overall energy-use efficiency sensor

Evaluation exposes `sensor.energy_advisor_performance`, named
**Overall energy-use efficiency**. Its state is an overall 0–100 score, displayed
as a percentage, combining price capture, battery value, water heating and control
quality. It is a **diagnostic entity**. It is **not the battery's round-trip efficiency** or a physical
energy-conversion efficiency measurement. Its
`yesterday`, `rolling_7_days`, `rolling_30_days`, `data_quality`, `evaluated_date`,
`status`, `missing_required` and `top_losses` attributes contain the report,
missing-score reasons and the three largest
identified costs/risks. Overlapping loss categories are not summed.
The detailed `yesterday`/`data_quality` attributes remain available live and in
integration storage, but are excluded from Recorder to avoid its attribute-size
limit; the overall score retains long-term statistics (`state_class: measurement`).

The default score consists of:

- **40% price capture:** 50 at day-average import cost. Positive savings are
  scaled by the sum of non-negative battery and heater opportunities, with a
  1-unit floor. Negative savings retain the previous most-expensive-price
  denominator. If the opportunities are unavailable, the old formula is used
  and `price_score_fallback` is flagged.
- **30% battery:** `100 * (1 - gap / max(inventory_adjusted_optimum, floor))`,
  clipped to 0–100. The floor is usable battery kWh times the configured floor.
  Inventory gain is valued at the grid-charge price after discharge losses;
  inventory loss is valued at the day-average price including charge losses.
- **15% heater:** 100 at the cheapest feasible same-energy schedule, 0 at the
  most expensive, multiplied by required-runtime fulfilment. Probable thermostat
  satisfaction avoids penalizing thermostat-limited runtime.
- **15% control:** adherence 50% (equal direction/SoC contributions),
  churn quality 25%, and export-loss quality 25%. Churn penalizes reversals
  and half of repeated requests. Export quality
  is `100 * (1 - export_loss / abs(gross_battery_discharge_value))`, clipped to
  0–100, with zero loss giving full credit.

**More than `overload_cap_seconds` above the main fuse caps the daily score at 50.**
Genuinely inapplicable components are excluded and remaining weights normalized;
missing required evidence is never treated as inapplicable or neutral.

Seven enabled diagnostic sensors expose yesterday's daily savings, battery score,
price score, maximum phase current, tariff-window peak, export loss and inverter
writes for long-term statistics. An eighth, *Battery round-trip efficiency
(30 days)*, shows the rolling per-kWh round trip from `rolling_30_days.battery_efficiency`,
with `reliable`, `suggested_planner_efficiency_pct`, `standby_w`,
`loss_share_per_kwh`, `method`, `days`, `equivalent_full_cycles`,
`throughput_kwh`, `loss_kwh` and `residual_kwh` as attributes. Statistics start when those sensors exist;
historical statistics are not imported. The overall sensor keeps its identity
and existing planner/heater entities are unchanged. Seven-/30-day
figures show included/excluded calendar days. Scored-day money, energy and counts
are summed, ratios are recomputed from their denominators, scores are averaged,
and peaks use maxima. Independently recoverable Recorder totals are also exposed
for historical days that cannot be scored.

### Recorder, retention and backfill

The sensor is initially unknown (`status: not_evaluated`) until startup evaluation
finishes. It remains unknown with `status: insufficient_data` when required
evidence is missing; inspect `missing_required` and `data_quality` for the exact
inputs. Historical energy/current totals can still appear in the report and
rolling attributes even when a day cannot be scored. Backfill cannot recover
unrecorded service calls or excluded plan attributes, and hourly totals cannot
replace quarter-hour evidence. In particular, observed inverter-write coverage
requires the observer to have run for at least 90% of the applicable period.
For days before the observer first ran, churn is excluded and the remaining
control weights are renormalized. On the first partial day, coverage and churn
start at first capture and `partial_write_capture` is flagged. Other required
inputs remain mandatory.

Recorder reads and calculations run off the event loop. Reports and bounded
observer evidence survive restarts in
`.storage/energyadvisor.performance.<entry_id>`: 400 days of daily results and
35 days of prices/plans/write evidence. Compact per-day evidence is also saved
for 400 days in `.storage/energyadvisor.performance_evidence.<entry_id>`,
with delayed saves and a final save on stop. Both stores are included in Home
Assistant backups. Re-evaluating a date replaces that date,
never adds another copy. Historical evaluations update stored reports and rolling
figures without replacing yesterday's sensor values or backdating Recorder states.

Recorder must include the input entities, price sensor, battery mode, heater
schedule and heater diagnostics. Retain raw history for at least 31 days if you
want detailed 30-day re-evaluation for days not already archived. Five-minute statistics can recover interval
energy after counter resets; raw cumulative readings use bounded interpolation
(positive-energy gaps over 45 minutes are rejected). Current/power/switch histories
are interpreted as states persisting until changed or explicitly unavailable.
Coverage measures valid intervals, not a heartbeat guarantee from the hardware.

Coverage/source/resolution are reported per input. Below **90%** for a required
input, or inadequate resolution for required scoring, gives
`status: insufficient_data` and an unknown score. Some metrics need complete
quarter-hour inputs and midnight endpoints, particularly the DP and fixed-energy
baseline; partial metrics remain explicitly subject to the reported coverage.
Unavailable write-capture history is not interpreted as zero historical writes.

**Hourly long-term statistics cannot reconstruct a complete 15-minute day.**
They can recover energy totals, current maxima and hourly import peaks, but not
quarter-hour price capture, exact overload minutes, plan adherence, heater causes
or inverter requests. Those metrics cannot honestly be backfilled after their
evidence has been purged unless the day was archived. Existing large schedule arrays are excluded from
Recorder; the new observer retains the necessary evidence going forward without
changing those existing sensors.

Run an evaluation from **Developer Tools -> Actions**:

```yaml
action: energyadvisor.evaluate
data:
  date: "2026-11-27"
  # entry_id: your_config_entry_id  # only needed with multiple loaded entries
```

Tick **Return response**. Omit `date` for yesterday. To re-score without
Recorder, add `rescore_only: true`; add `all_archived: true` to queue every
archived date. Results record their source, formula and evidence schema versions.
Outdated formulas with supported archives are rescored in the background after
startup catch-up; unsupported archives are flagged and left unchanged. Rolling
aggregates report `formula_versions` and flag `mixed_formula_versions`.

The overall sensor's `day_status_summary` classifies the last 30 days as
`scored_from_recorder`, `scored_from_archive`, `insufficient_data`, or
`unrecoverable`. `exclusions` lists the reasons for excluded dates. An
unrecoverable day has neither usable Recorder data nor an archive; the reason
distinguishes `outside_recorder_retention` from `not_recorded`. If a new fuse or
margin threshold falls below the archived phase floor, the previous phase
metrics are retained and `phase_threshold_below_archive_floor` is flagged.
Heater-power evidence is stored as intervals classified against the evaluation's
heating threshold, not as the original power readings. If a rescore uses a
different threshold, the previous heater-run metrics are retained and
`heater_threshold_archive_mismatch` is flagged; heater energy and cost are still
rescored from the archived slot data.

## Usage
- The integration adds the price sensor, the compact levels sensor, one battery charge mode sensor and its compact diagnostic sensor, one water-heater schedule binary sensor and its diagnostic sensor, one optional household Load forecast sensor, one optional Heating forecast sensor, one optional solar forecast sensor, and one service. The default entity ids for the first config entry are `sensor.energy_advisor_price`, `sensor.energy_advisor_compact_levels`, `sensor.energy_advisor_battery_charge_mode`, `sensor.energy_advisor_compact_battery_modes`, `binary_sensor.energy_advisor_waterheater`, `sensor.energy_advisor_water_heater_diagnostics`, `sensor.energy_advisor_load_forecast` when the household meter is configured, `sensor.energy_advisor_heating_forecast` when the heating power sensor and the weather entity are configured, and `sensor.energy_advisor_solar_forecast` when both solar forecast inputs are configured. Additional config entries receive numeric suffixes such as `sensor.energy_advisor_price_2`.
  - `sensor.energy_advisor_price` provides the current electricity price with all fees and taxes included, and a list of all known upcoming prices. (Nordpool gets the next day prices around 14:00 CET)
  - `sensor.energy_advisor_compact_levels` provides a compact level string intended for integrations such as Level Indicator Clock.
  - `sensor.energy_advisor_compact_battery_modes` provides the equivalent compact battery-mode string as a diagnostic sensor, disabled by default.
  - `sensor.energy_advisor_battery_charge_mode` provides a battery schedule with one entry per price slot: `charge` in the cheap slots before a price peak, `discharge` over the peak, `sell` when exporting pays, `standby` elsewhere, with the slot's `cost` and `credit` and the planned battery state of charge as `target_soc`. Its state is the mode of the current slot.
  - `binary_sensor.energy_advisor_waterheater` provides a fixed daily 20:00→20:00 ON schedule for the water heater, using full-precision price costs and learned runtime demand (`no_shower` vs `shower` day classes). Its state is `on` when now is in a scheduled ON slot, else `off`; `on_slots` lists the scheduled intervals.
  - `sensor.energy_advisor_water_heater_diagnostics` exposes the water-heater planner's diagnostic attributes.
  - `sensor.energy_advisor_load_forecast` provides a learned household load forecast in 15-minute slots for today and tomorrow. It publishes a fixed `0.60 kW` profile until enough meter history has been collected.
  - `sensor.energy_advisor_solar_forecast` provides a bias-corrected 15-minute solar production forecast based on your configured forecast and solar power sensors. The forecast inputs must be the raw 15-minute forecast sensors with `watts`, `wh_period`, or `forecasts` data; when a tomorrow forecast sensor is configured, updates from either forecast sensor rebuild the solar forecast.
  - `energyadvisor.get_levels` provides a string containing one character for each price level. (Level clock pattern. See https://github.com/Klurige/LevelIndicatorClock)
- Use these sensors in automations to optimize energy usage (e.g., run appliances when prices are low).

### `sensor.energy_advisor_price`
- **Description:** The current electricity price, including all configured fees and taxes.
- **State:** The total cost of the current price slot, rounded to 5 decimals, in `currency/kWh`.
- **Attributes:**
  - `spot_price`: The raw price from the NordPool sensor (before fees/taxes), normalised to currency per kWh.
  - `cost`: The total cost including all fees and taxes.
  - `credit`: The total credit received when exporting electricity.
  - `unit`: The energy unit from the selected Nord Pool prices sensor, for example `kWh` or `MWh`.
  - `currency`: The currency of the price, for example `SEK` or `EUR`. Sourced from the NordPool sensor.
  - `level`: Current price level as a string (`Low`, `Medium`, `High`, or `Unknown` when no price covers the current time).
  - `rank`: The current rank of the price compared to other prices for the current day. See the [Ranking](#ranking) section for details.
  - `low_threshold`: The threshold cost for low prices.
  - `high_threshold`: The threshold cost for high prices.
  - `rates`: A compact list of today's (and possibly tomorrow's) prices, each with:
    - `from`: The start time of the price period in local time (`YYYY-MM-DDTHH:MM`).
    - `cost`: The total cost for the period, including all fees and taxes (3 decimals).
    - `credit`: The total credit for the period (3 decimals).
    - `level`: The price level for the period as `L`, `M`, `H`, or `U`.
    - `rank`: The rank of the price for the period compared to other prices for the same day.
- **Update Frequency:** Updated when new Nord Pool data is processed and when the selected Nord Pool source sensor changes state.

See [docs/energyadvisor.md](docs/energyadvisor.md) for the price calculation and the data flow.

### `sensor.energy_advisor_compact_levels`
The integration also provides `sensor.energy_advisor_compact_levels`, which exposes electricity price levels in a compact format. It is intended for the Level Indicator Clock (https://github.com/Klurige/LevelIndicatorClock) and similar ESPHome-based clocks.
- **Default visibility:** Disabled by default in the entity registry.
- **Entity ID:** `sensor.energy_advisor_compact_levels`
- **State:** Minutes since midnight.
- **Attributes:**
  - `compact`: String containing `minutes_since_midnight:level_length:history:future` where `level_length` is in minutes and `history` and `future` are strings with one char per level, where:
    * `L` for Low
    * `M` for Medium
    * `H` for High
    * `U` for Unknown (if no price is available for that period)

    `history` covers up to one hour and `future` twelve hours, padded with `U` where no price is known.

### `sensor.energy_advisor_compact_battery_modes`

Diagnostic sensor, disabled by default in the entity registry, following the same
format as the compact price levels sensor.

- **State:** Minutes since local midnight.
- **Attribute `compact`:** `minutes_since_midnight:slot_length:history:future`,
  with slot length in minutes, one hour of history and twelve hours starting at
  the current slot. Missing slots are padded with `U`; before a schedule is
  available the format is `minutes_since_midnight:0::`.
- **Mode characters:** `S` = standby, `C` = charge, `P` = pvcharge,
  `D` = discharge, `E` = sell (export), `M` = maxuse, `U` = unknown.
- **Updates:** Follows every published battery plan, including SoC and forecast
  changes, independently of price updates. Rapid updates are coalesced to the
  latest plan and identical compact values are not written again. A single
  rescheduled timer advances the window at slot boundaries.

### Grid resale tax ledger

Configure the shared sources under **Energy Advisor > Configure**: import and
export power in **Grid metering**, signed battery power in **Battery > Battery
hardware**, and actual PV-only power in **Forecasts and household > Solar
forecast**. The PV source can be configured without a forecast.
Select **Done** to save. The tax ledger is always enabled, with no enable switch
or separate source selectors. It creates
`sensor.energy_advisor_grid_energy_reexported` (kWh, year to date).
It does not control the battery or change existing forecasts.

The accounting rule is an annual allowance: grid energy actually charged into
the battery creates an allowance; later battery-to-grid exports consume it.
Household use does **not** consume the allowance, and solar can replenish the
battery before an eligible export. Solar charging itself creates no allowance,
and direct solar exports do not qualify. Unused allowance expires at
**January 1, 00:00 Europe/Stockholm**; it never carries into another tax year.
The sensor total resets too, but past years remain in the database.
This implements the configured accounting rule, not certification of tax eligibility.

Inputs must be in W or kW: separate grid import and export, signed battery
charge/discharge power, and PV-only power. Battery power must be positive while
charging and negative while discharging; do not use separate charge-only and
discharge-only templates. Do not select inverter output containing battery discharge as PV.
For example, suitable candidates on a Huawei installation are
`sensor.elmatare_momentary_active_import`,
`sensor.elmatare_momentary_active_export`,
`sensor.batteries_charge_discharge_power` and `sensor.inverter_input_power`;
verify their definitions and AC/DC boundaries for your installation.
The existing option key `battery_charge_power_entity` is retained for compatibility,
but its UI label now describes both charging and discharging. Existing resale-only
selections migrate to unused shared settings. If they conflict with existing
shared settings or used reversed polarity, crediting is paused with a Repairs
notification until you verify the shared sources and save **Done**. The sensor
remains present but unavailable while sources are missing, duplicated or awaiting
review, and no energy is credited. Other settings can still be saved without
configuring these sources. Existing ledger data is never deleted by this migration.

Measurements are integrated using the preceding reading, on state changes and
30-second checkpoints. Only positive battery charging beyond the measured PV
power, capped by grid import, creates allowance. Battery export is bounded by
battery discharge and grid export minus PV. Allocating ambiguous PV first is
conservative and can undercount simultaneous flows. No guessed efficiency or
loss compensation is added. HA holds each source's value until it changes or
becomes unavailable; an unchanged zero (such as PV at night) is not stale simply
because its timestamp is old. Invalid or unavailable readings do not earn credit.
Capture gaps longer than 120 seconds are not integrated. Restarts are recorded
as gaps rather than integrating through downtime. Sensor attributes show the
selected `source_entities`, `quality_status` and `history_import_count`.
`interval_count`, `last_recorded_utc`, `grid_charged_kwh`, `allowance_kwh`,
`estimated_interval_count` and `flagged_intervals` change with every capture or
grid-charging interval, so a change to only those is written at most every 15
minutes and they are not recorded in history.

A live interval with neither grid charging nor battery export is extended by
the next reading that has none either, if it follows directly, is of the same
quality and configuration and in the same tax year, up to 15 minutes. Such
intervals change no allowance or total. Only the reading at the start of each
interval is stored as its evidence; the readings that extended it are not.
Historical imports are never merged.

The independent SQLite ledger is
`/config/energyadvisor/grid_resale_<entry_id>.sqlite3` (relative to your HA
configuration directory). It retains original source evidence, configurations,
interval calculations, annual totals and import records, with no automatic
purge or deletion on disable/unload. Schema 3 stores live source evidence in a
compact form (`[1, [state, unit, reported offset in µs] per role]`) only when it
decodes back to exactly the original JSON, and identifies evidence by a hash
instead of indexing the full text. Opening a schema-2 ledger converts every
sample once, verifies that each decodes to the original and that the row count
is unchanged (or changes nothing), then runs `VACUUM`. CSV exports always
contain the original JSON evidence. Back up this directory using a
SQLite-consistent backup or with HA stopped; copying an active database without
its WAL can omit recent transactions. Exported CSVs are snapshots, not a
replacement for a database backup.

**Historical import:** use `energyadvisor.import_grid_resale_history` with
explicit timezone-aware timestamps. Run `source: raw` first for retained
detailed recorder history. There is no automatic backfill or assumption that
old battery contents qualify.

```yaml
action: energyadvisor.import_grid_resale_history
data:
  start: "2024-01-01T00:00:00+01:00"
  end: "2026-01-01T00:00:00+01:00"
  source: raw
```

For older periods, explicitly select `source: hourly_estimate` to import
available hourly mean-power statistics. Hourly imports require whole UTC-hour
boundaries and mean-power statistics for all four configured sensors.
They cannot recover within-hour ordering, bidirectional battery cycles or
missing measurements; incomplete hours receive no credit. Estimates are
labelled in the ledger and counted in `estimated_interval_count`. An estimated
charging allowance can also affect later live export totals, so review any year
containing estimates before using it as tax evidence.
Imports commit in bounded chunks, can be rerun without double-counting, and
never overwrite valid intervals. Raw imports can recover rejected
`missing_or_stale` intervals that credited no energy; their original calculations
are retained in `interval_revisions` and their source evidence remains in
`samples`, both included in CSV exports. Repeating an import never counts the
same energy twice. Hourly estimates cannot replace these placeholders.
Other overlapping intervals are skipped entirely, not partially added over
detailed measurements. Raw reconstruction holds unchanged source values but
requires recorder activity from the selected sources at least every 120 seconds;
longer gaps remain uncredited. Uncovered raw-history periods and downtime may
therefore remain unreconstructable. Earlier imports
recalculate later eligibility in the same year, but never across a year boundary.
Responses report inserted/overlapping intervals and chunks with no usable data.

**Complete CSV export:** call `energyadvisor.export_grid_resale` at any time.
The response contains the private filesystem `path` and an authenticated
`download_url`. Download using an HA-authenticated client with its bearer token.
Files are not exposed through `/local/`. Every database table is included in
one CSV, distinguished by `record_type`; source evidence and configuration
mappings are JSON fields. Filter `record_type: intervals` for interval details
or `record_type: year_totals` for annual totals. Collection continues while a
consistent read-transaction snapshot is exported.
Snapshots remain in `/config/energyadvisor/exports/` until manually removed.
Both actions accept `entry_id`, required when multiple resale ledgers are enabled.

Sensor attributes include `tax_year`, `grid_charged_kwh`, `allowance_kwh`,
`coverage_start`, `last_recorded_utc`, current capture `quality_status`,
`flagged_intervals`, `estimated_interval_count` and `recorded_restart_gaps`.
Coverage endpoints do not imply continuous coverage. Recorder may still record
the displayed sensor, but that history is not the accounting database.

### `sensor.energy_advisor_solar_forecast`
- **Description:** Optional refined solar production forecast learned from the difference between your forecast source and the solar's measured output. Created when both `forecast_entity` and `power_entity` are configured.
- **Default Entity ID:** `sensor.energy_advisor_solar_forecast` for the first config entry.
- **State:** Corrected power estimate in `kW` for the current 15-minute slot.
- **Attributes:**
  - `forecasts`: 192 entries (188 or 196 on days the clocks change) covering today and tomorrow in 15-minute steps, each with:
    - `end`: Slot end time in local time (`YYYY-MM-DDTHH:MM`).
    - `pow`: Corrected forecast power in `kW`.
    - `raw`: Uncorrected source forecast power in `kW`.
  - `energy_today_kwh`: Corrected energy estimate for today.
  - `energy_tomorrow_kwh`: Corrected energy estimate for tomorrow.
  - `total_samples`: Number of learned `(forecast, actual)` samples stored.
  - `data_since`: Oldest learned sample date.
  - `intraday_scaling`: Real-time scaling factor applied to today's remaining forecast.

See [docs/solarforecast.md](docs/solarforecast.md) for the full solar forecast description, correction model, and database behavior.

### `sensor.energy_advisor_load_forecast`
- **Description:** Optional household load forecast, learned from the history of your whole-house meter. Appliance power sensors that you configure (water heater, central heating, pool pump, dehumidifier) are subtracted first, so the forecast is the base load of the house. Created when `power_meter_consumption` is configured.
- **Default Entity ID:** `sensor.energy_advisor_load_forecast` for the first config entry.
- **State:** Forecast load in `kW` for the current 15-minute slot.
- **Attributes:**
  - `forecasts`: 192 entries (188 or 196 on days the clocks change) covering today and tomorrow in 15-minute steps, each with `from` (slot start in local time, `YYYY-MM-DDTHH:MM`) and `load` (average power in `kW`). Slots that have already started keep their published values.
  - `last_forecast_generation`: Local time of the latest quarter-hour refresh.
  - `quality_status`: `ok`, `degraded`, `stale` or `fallback`.
  - `quality_warnings`: Warning codes that explain a status other than `ok`.
  - `last_valid_required_sample`: Local time of the latest stored meter sample.
  - `household_load_forecast_w` and `household_base_load_w`: Current-slot forecast in W.
  - `learning_nights`, `data_since`, `last_sample_date`, `last_sample_kw` and `reason`: Learning progress and a readable status message.
- **Cold start:** Until enough usable history exists (24 slots) the sensor publishes a fixed `0.60 kW` profile with `quality_status` `fallback`. After a week of history it uses a seasonal profile per slot of day and day type (workday, Saturday, Sunday).
- **Update Frequency:** Refreshed on every quarter-hour boundary. History is kept in `.storage/energyadvisor_household_forecast_<entry_id>.db`.

See [docs/householdforecast.md](docs/householdforecast.md) for the model, quality warnings and database tables.

### `sensor.energy_advisor_heating_forecast`
- **Description:** Optional space-heating power forecast. A change-point regression on outdoor temperature and wind, with a second slope for direct-electric backup, is trained on the recorder statistics and applied to the weather forecast. Created when `central_heating_power_entity` and `weather_entity` are configured.
- **State:** Forecast heating power in `kW` for the current 15-minute slot.
- **Attributes:** `forecasts` (192 slots with `from` and `load`), `energy_today_kwh`, `energy_tomorrow_kwh`, `quality_status`, `quality_warnings`, `reason`, `model` and calibration diagnostics.

See [docs/heatingforecast.md](docs/heatingforecast.md) for the model, the inputs and the quality warnings.

### `sensor.energy_advisor_battery_charge_mode`
- **Description:** Battery schedule built from the linked `sensor.energy_advisor_price` entry. A planner decides for every price slot whether the battery should charge from the grid, discharge into the household, sell to the grid or stand by, from the prices, the household load forecast and the battery state of charge (see [Planner](#planner)).
- **Default Entity ID:** `sensor.energy_advisor_battery_charge_mode` for the first config entry.
- **State:** The mode of the slot that contains the current time (`standby`, `charge`, `discharge`, `sell`, or `maxuse` in place of daytime `discharge` when solar storage beats export); `standby` when no slot contains it. The icon follows the mode: `mdi:battery-off`, `mdi:battery-arrow-up`, `mdi:battery-arrow-down`, `mdi:transmission-tower-export` or `mdi:battery-sync`.
- **Attributes:**
  - `modes`: One entry per price slot, in the same order and with the same start and end times as the `rates` attribute of `sensor.energy_advisor_price`. Each entry has the local slot start `from`, the slot end `to`, `mode` (one of the [modes](#battery-charge-modes) below; `maxuse` replaces daytime `discharge` only when solar storage beats export), `target_soc` (the planned battery state of charge at the end of the slot in whole percent, always rounded up so the battery keeps the higher level; `50` for every slot while the battery is not configured), and `cost` and `credit` copied from the same price slot (rounded to 2 decimals).
  - `target_soc`: The `target_soc` of the slot that contains the current time, in whole percent (rounded up): the planned battery state of charge at the end of the current slot (`50` while the battery is not configured). It is always present, and `null` only when no slot contains the current time. It is not the measured state of charge; that stays available from the `battery_soc_entity` itself.

### `binary_sensor.energy_advisor_waterheater`
- **Description:** Fixed plan generated once per day at local 20:00 for the next 24 hours (to next 20:00), minimizing expected electricity cost from valid 15-minute price slots. When there is no plan for the current window (first start, or Home Assistant was not running at 20:00), a plan for the time left in the window is made right away. A plan that found no prices is retried every 5 minutes; a plan with slots is never changed before the window ends.
- **State:** `on` if now falls in a planned ON slot, otherwise `off`.
- **Required config:** `water_heater_power_entity`, `bathroom_humidity_entity`, `water_heater_power_w` (rated power), `water_heater_max_hours`.
- **Learning model:** Separate shower/no-shower models use the 95th percentile of complete 20:00-to-20:00 windows over 30 days. The configured initial hours are used below 10 matching windows, blended from 10 to 20, and replaced by the learned estimate at 20. The larger category estimate is used because showers can occur after planning.
- **Shower detection:** A humidity rise of at least 10 percentage points over a one-hour baseline, sustained for 5 minutes. Missing or poorly covered humidity is unknown, not no-shower.
- **Safety:** A completed cycle is inferred when power remains low for at least 5 minutes during a recommended ON period. Truncated or poorly covered windows do not train the model. The initial safety limit can rise after 20 complete matching windows, up to 24 hours unless configured higher. An external interruption during an ON period can resemble a thermostat stop.
- **Power learning:** The time-weighted average of sustained heating is used for future plan costs after at least three hours of heating, with the first 30 seconds of each segment excluded. A duration-weighted 95th percentile supplies the maximum.
- **Threshold detection:** Deterministic histogram+Otsu split over the rolling window power distribution; non-heating and active-heating thresholds are derived from cluster means with hysteresis. If confidence is insufficient (samples, cluster balance, or separation), affected observations are excluded and diagnostics expose the reason.
- **Observation quality:** Max gap 45 minutes and min coverage 90% for each sensor; invalid/incomplete windows are excluded and counted diagnostically.
- **Storage:** Power and humidity samples and recent ON-slot history are kept in `.storage/energyadvisor.water_heater_samples.<entry_id>` and written at most every 10 minutes and on shutdown. The current plan and window observations are kept in the restore state.
- **Future improvements (not implemented):** solar-production forecasts, weather adjustments, seasonal models, advanced occupancy prediction, and Saturday afternoon replenishment planning.

### `sensor.energy_advisor_water_heater_diagnostics`
- **Description:** Diagnostic-category sensor for the water-heater planner. Its state is `complete` or `incomplete`; the diagnostic attributes update whenever the schedule sensor updates.
- **Default Entity ID:** `sensor.energy_advisor_water_heater_diagnostics` for the first config entry.
- **Attributes:**

| Attribute | Description |
|-----------|-------------|
| `current_recommended_state` | Current recommendation, `on` or `off`. |
| `required_runtime_hours` | Estimated runtime demand used to create the plan. |
| `required_slot_count` | Number of price slots required for the runtime estimate. |
| `selected_runtime_category` | Learning category used, such as `shower` or `no_shower`. |
| `shower_detected_today` | Whether a shower was detected in the previous completed planning window. |
| `total_expected_schedule_cost` | Expected electricity cost of the selected schedule. |
| `learned_peak_power_w` | Raw maximum within the retained 32-day sample window; deprecated, to be removed in the next minor version. |
| `average_heating_power_w` / `max_heating_power_w` | Duration-weighted heating average and 95th-percentile power, or the configured fallback. |
| `power_model_status` | `learned` or `fallback_insufficient_heating_time`. |
| `low_stage_below_threshold` | More than 10% of model heating time is below the Otsu active threshold used for runtime learning. |
| `effective_power_w` | Same as `average_heating_power_w`, used for future plan costs. |
| `historical_sample_count` | Number of historical runtime samples used by the estimate. |
| `runtime_percentile` | Runtime percentile used for the demand estimate. |
| `last_calculation_time` | Local time of the latest planning calculation. |
| `runtime_capped` | Whether the requested runtime was capped by the effective safety limit. |
| `effective_max_hours` | Safety limit used for the current plan, including any learned increase. |
| `previous_window_shower_category` | Shower classification of the last completed window: `shower`, `no_shower`, or `unknown`. |
| `max_hours_adequacy` | Evidence-based assessment of the configured maximum runtime. |
| `plan_status` | `complete` or `incomplete`. |
| `plan_incomplete_reason` | Reason the plan could not meet runtime demand, if any. |
| `valid_daily_count` | Number of valid days in the learning window. |
| `excluded_daily_count` | Number of invalid or incomplete days excluded from learning. |
| `learning_source_level` | Fallback level used to select historical runtime samples. |
| `heater_state_source` | Source used to determine heater activity: active entity, power-derived, or unknown. |
| `threshold_confidence` | Confidence status for the power-based heating thresholds. |
| `threshold_active_heating_w` / `threshold_non_heating_w` | Derived power thresholds in watts. |
| `threshold_sample_count` | Number of power samples used to derive thresholds. |
| `max_gap_minutes_limit` | Maximum allowed gap between samples for a valid day. |
| `min_daily_coverage_ratio` | Minimum daily sample coverage required for a valid observation. |
| `max_hours_adequacy_evidence` | Valid and exceeding day counts used for the maximum-runtime assessment. |
| `window_start` / `window_end` | Local start and end of the planned 24-hour window. |
| `missing_config` | Required configuration values that are missing. |
| `plan_available` | Whether a schedule plan is available. |
| `updated_at` | Local time when a diagnostic value last changed; the sensor is not rewritten when nothing changed. |

The schedule binary sensor itself retains only `on_slots`, the selected slots with local
`start` and `end`, expected `cost`, and `duration` in minutes. This table is the
complete attribute reference for both water-heater sensors.

See [docs/waterheater.md](docs/waterheater.md) for how the plan is made and
learned.

The battery options in the configuration (capacity, power limits, SoC bounds,
wear cost and SoC sensor) are described in the [Battery](#battery)
configuration table. Without a battery capacity and a max charge power, or with
a min SoC that is not below the max SoC, the sensor stays on `standby` with a
`target_soc` of `50` in every slot.

#### Planner

The planner optimizes the battery over all known price slots, then increases the
charge margin to protect against underestimated household demand. It uses a
dynamic programme over the battery state of charge, written in plain Python
without a solver or extra package. It runs in an executor job, so it never
blocks Home Assistant.

How far ahead it plans:
- Every price slot of the price sensor that has not ended is planned. There is no
  look-ahead limit and the configuration option
  `battery_optimization_horizon_hours` is not used (see the [Battery](#battery)
  table).
- The price sensor holds today's prices, and tomorrow's as well once they are
  published. Nord Pool does that in the afternoon, usually around 13:30. The
  plan therefore covers the rest of today (about 10 to 24 hours) until tomorrow's
  prices arrive, and the rest of today plus tomorrow (about 24 to 35 hours)
  after that. It follows the number of price slots, whatever it is.
- Energy still in the battery after the last known price slot is worth something
  to the plan: `η × the median cost of the planned slots − the wear cost` per
  stored kWh (`η` is the efficiency of one direction, `√0.9`), but never less
  than 0. That is roughly what the energy saves once new prices arrive, and
  without it the battery would be sold off at the end of the known prices at any
  positive credit. The battery is therefore not necessarily empty at the end of
  the plan. It is used in the slots that cost more than the typical price of the
  slots left and kept in the others. The next plan looks further ahead when new
  prices arrive.

What it works with:
- **Prices:** The `cost` of each price slot (import price with all fees and
  taxes) and its `credit` (the price received for exported energy, with all fees
  and taxes of selling included in the same way). Slots can be 15 or 60 minutes
  long, and a day with a clock change can have 92 or 100 slots.
- **Household load:** The base load from the household Load forecast, matched to
  the price slots by start time (a longer price slot averages the forecast slots
  it covers). Slots without a forecast, or without the household inputs
  configured, use 1.0 kW. The load forecast leaves out the water heater. It runs
  in the day's cheapest hours regardless, and a simulation showed that planning
  for it does not change the savings, so the heater is not modelled.
- **Battery:** Usable window between min and max SoC, max charge and discharge
  power (discharge defaults to the charge power; `sell` uses the discharge
  power, since there is no export limit), and a round-trip efficiency of
  90 % split evenly between charging and discharging. The wear cost
  (`battery_degradation_cost`) is added for every kWh the battery delivers,
  whether it goes to the household or to the grid.
  It is in the same unit as the price sensor's `cost` (see **Prices** above),
  with fees, taxes and VAT included. It does not apply to the raw spot price
  (for example from elprisetjustnu.se), which is much lower.
- **State of charge:** The current value of `battery_soc_entity`, limited to
  the min and max SoC. When it is unknown or unavailable the planner continues
  from the end-of-slot `target_soc` of the previous plan for the slot before the
  current one, or from the min SoC when there is no such plan.

How it decides:
- `charge` buys energy from the grid for the battery, on top of the household
  load. `discharge` covers the household load from the battery and never
  exports. `sell` discharges for more than the household uses, so that the rest
  is exported to the grid, and nothing is imported in the slot. `standby` leaves
  the battery alone. `charge` and `sell` never share a slot.
- The initial plan moves the battery when the price difference pays for the
  losses and wear cost. It then fills more aggressively in selected grid-charge
  periods, so the extra energy may cost more than its forecast savings.
- Selling is part of the same optimisation, with the slot's `credit` as the
  revenue for every exported kWh. The `credit` already includes all taxes and
  fees of selling. Only the battery limits
  the export: there is no export limit to the grid, so a `sell` slot can export
  at the max discharge power. Selling retains the configured
  `battery_sell_reserve_pct` (default 30%) of the usable capacity between
  configured min and max SoC; household discharge can use that reserve.
  A slot whose `credit` is unknown, `0` or negative never sells.
- A kWh is worth selling when the `credit` is higher than the cost it was
  charged at, adjusted for the round-trip losses, plus the wear cost. With the
  90 % round-trip efficiency that is `credit > cost at charge / 0.9 + wear
  cost`. Energy charged at 1.00 with a wear cost of 0.70 is therefore sold at a
  `credit` above 1.81. In a `sell` slot the battery covers the household load
  first, which saves the slot's `cost`, and exports the rest.
- Every sale must also gain `battery_sell_margin` (default 0.5) per exported
  kWh over keeping the energy, which covers forecast errors such as a colder
  day with a higher household load than forecast.
- A sale must pay off within the known prices: a plan that sells may never end
  with less energy in the battery than the cheapest plan without sales. Every
  sold kWh is therefore bought back, or saved, before the known prices end, and
  the guessed worth of the energy left for tomorrow never pays for a sale. In
  practice the battery sells only into a clear peak with cheaper slots after it.
- Once the cost-optimized plan selects grid charging, the planner also uses
  immediately preceding standby slots at the same or a lower price and charges
  at the maximum available power, aiming for the configured max SoC. A short
  window or limited power may prevent a full charge. An ongoing charge period
  continues across replans and restarts unless its price increases. Discharging
  is limited by forecast household use; selling is limited by discharge power
  and the reserve. The extra energy of such a fill is a reserve, not stock for
  export: only slots where the cost-optimized plan sells may sell.
- A slot is only a `sell` when it exports at least one whole SoC step beyond
  the household load. The small remainder of a discharge that covers the load
  stays a `discharge`, so a `sell` never just covers the household.
- The plan is made from now. The current slot is planned as a whole slot from
  the state of charge now, so its mode stays the same until the slot ends; its
  `target_soc` is the state of charge expected at the end of the slot. Slots
  that have ended keep the mode and `target_soc` they had while they ran. They
  are remembered for two days, also across a restart. A slot that never ran
  since the integration started is `standby`, with the state of charge the plan
  started from as `target_soc`.
- A planned `discharge` in daylight (the middle of the slot lies between
  sunrise and sunset, from Home Assistant's location) is published as `maxuse`
  only when storing an extra solar energy step at the planned end SoC is worth
  at least its export credit, discounted by 20% for forecast uncertainty.
  The storage value comes from the remaining plan, including future prices,
  charging opportunities, losses, wear and the value after the known prices.
  Otherwise it stays `discharge`, so surplus solar can be exported rather than
  stored. This also applies when no surplus is forecast but unexpected solar
  arrives. At night it stays `discharge`. `sell` is never changed to `maxuse`.
- Forecast solar offsets household load and can charge the battery or be
  exported. There is no export limit, so selling is allowed in daylight.

#### When it is calculated

A single worker plans for the sensor. A plan is requested by these triggers:

| Trigger | When it fires |
|---------|---------------|
| Prices | Every time the price sensor has new rates. That is when the configured Nord Pool entity changes state (normally once per price period, so every 15 minutes) and when the Nord Pool coordinator publishes data. The coordinator publishes once a day when tomorrow's prices are fetched. Until then it asks again every 2 minutes from 13:00 and publishes each time, so expect about 15 extra plans before the prices arrive around 13:30. |
| Household load forecast | Twice every quarter hour: at :00, :15, :30 and :45 when the forecast shell is republished, and again when the rebuilt forecast is ready. Only when the household meter is configured. |
| Battery state of charge | Whenever the `battery_soc_entity` differs by 2 percentage points or more from the state of charge the last plan started from. A 5 kW charge of a 15 kWh battery moves it about 33 points per hour, so this fires about every 3.6 minutes while charging at full power, and about every 12 minutes when discharging into a 1.5 kW load. |
| Quarter hour | At :00, :15, :30 and :45, so that the state and the targets roll forward. 96 times per day. |

At every quarter hour the triggers above arrive within a second or so of each
other. Only one plan runs at a time. Triggers that arrive while a plan is being
calculated are merged into one more plan with the latest inputs, and the plan
that was being calculated is discarded because it is outdated. Typically this
means two plans per quarter hour (the first for the quarter-hour trigger, the
second when the rebuilt household forecast arrives), about 190 plans per day
with an idle battery. State of charge changes add to this while the battery is
charging or discharging: three hours of full-power charging and nine hours of
discharging in a day add up to roughly 100 plans. Charging at full power all day
would give about 24 plans per hour. At 15 to 25 ms per plan this is a few seconds
of calculation per day.

#### Battery charge modes

Each slot in `modes` has exactly one of these six modes. They are mutually
exclusive within a slot. Only `maxuse`, `discharge`, `charge`, `sell` and
`standby` are assigned so far, by the [planner](#planner); `pvcharge` is not
used yet because solar is not part of the planning. `maxuse` is used in place of
`discharge` during daylight when solar storage beats export, never in place of
`sell`.

| Mode | Meaning |
|------|---------|
| `maxuse` | Self-consumption. Solar serves the household first and surplus solar charges the battery. If solar is not enough, the battery serves the household, and if that is still not enough, energy is imported from the grid. The battery never charges from the grid and never exports. This is the default fallback when no other mode is clearly better. |
| `charge` | The battery is charged from the grid, possibly alongside solar. Pure solar charging belongs to `maxuse` or `pvcharge`, not `charge`. |
| `discharge` | The battery discharges to serve the household load, which reduces grid import. The battery does not charge from solar in this mode. |
| `pvcharge` | The battery is charged from surplus solar only. Solar serves the household first and any surplus charges the battery; remaining household demand is imported from the grid. The battery never charges from the grid and never discharges. |
| `standby` | The battery is idle: it neither charges nor discharges. Unlike `maxuse` it does not absorb surplus solar or cover household demand. |
| `sell` | The battery discharges to export at a favourable price. It serves the household load first and exports the surplus, and nothing is imported from the grid while exporting. The planner picks it when the slot's `credit` pays for the energy (see [Planner](#planner)). It never charges in the same slot. |

`target_soc` is the battery state of charge, in whole percent (always rounded
up), planned for the end of the slot. It follows from the plan: it rises in `charge` slots, falls in
`discharge`, `sell` and `maxuse` slots and stays the same in `standby` slots. It is a
fixed `50` while the battery is not configured. In a `sell` slot whatever
controls the battery should export until the measured state of charge reaches
`target_soc`, and not below it.

### `energyadvisor.get_levels`
- **Description:** The price levels for today and tomorrow as a string with one char per time period. Main purpose is to provide data for the Level Indicator Clock (https://github.com/Klurige/LevelIndicatorClock)
- **Input parameters:**
 - `entity_id`: Optional `sensor.energy_advisor_price` entity id. Required when multiple Energy Advisor entries are loaded.
 - `level_length`: The length of each level in minutes. Default `0` means the same length as the Nord Pool price periods.
- **Output:**
 - `level_length`: The length of each level in minutes.
 - `levels`: A string representing the price level pattern, where each character corresponds to one `level_length` slot in minutes, starting at midnight today and covering today and tomorrow. Trailing unknown slots are left out. Each character is:
   - `L` for Low
   - `M` for Medium
   - `H` for High
   - `U` for Unknown (if no price is available for that period)
 - `low_threshold`: The threshold cost for low prices.
 - `high_threshold`: The threshold cost for high prices.

The service and the compact sensor use the main sensor's internal rate data directly, so they follow the same threshold decisions as `sensor.energy_advisor_price` without recomputing from rounded state attributes.

### `energyadvisor.debug_select_date`
- **Description:** Only available while the `debug` option is on (see [Debug mode](#debug-mode)). Fetches the prices of one date from elprisetjustnu.se and makes `sensor.energy_advisor_price` and the battery charge mode schedule use them as today's prices.
- **Input parameters:**
 - `date`: The date to show, for example `2026-10-24`. Required.
 - `area`: Optional price area, `SE1` to `SE4`. Defaults to the area found in the Nord Pool prices sensor entity id (for example `sensor.nord_pool_se4_current_price` is `SE4`). It is remembered for later calls.
 - `entity_id`: Optional `sensor.energy_advisor_price` entity id. Required when several entries are in debug mode.
- **Output:** None. The action fails with an error when the area is unknown, the date has no published prices, or elprisetjustnu.se cannot be reached.

## Ranking
The `sensor.energy_advisor_price` sensor provides a `rank` attribute that indicates the current price's rank compared to other prices for the current day. The rank is expressed on a minute scale across a 1440-minute day.
- `0` is the lowest-price slot for the day.
- The highest rank is the start minute of the most expensive slot. For 24 hourly prices this is `1380`, and for 96 quarter-hour prices this is `1425`.

For example, to find the three cheapest hours of the day, look for ranks between 0 and 179. (3 hours × 60 minutes = 180 minutes, so ranks 0–179).
Note that this will find non-consecutive time slots.

#### Notes
- The sensors rely on the NordPool integration for price updates. If the NordPool sensor is delayed or unavailable, these sensors will reflect the latest available data.
- The `rates` attribute in the price sensor provides a forecast of upcoming prices and levels, which can be used for advanced automations or visualizations.

## Visualisation
The data can be visualized using the ApexCharts card.
Here is an example of how the data can be visualized in Home Assistant.
Also needed is the ´config-template-card´.

```yaml
type: custom:config-template-card
variables:
  thresholdLow: states["sensor.energy_advisor_price"].attributes.low_threshold
  thresholdHigh: states["sensor.energy_advisor_price"].attributes.high_threshold
entities:
  - sensor.energy_advisor_price
card:
  type: custom:apexcharts-card
  graph_span: 48h
  span:
    start: day
  experimental:
    color_threshold: true
  series:
    - entity: sensor.energy_advisor_price
      name: Electricity Price
      type: column
      color: green
      float_precision: 2
      extend_to: end
      data_generator: |
        return entity.attributes.rates.map((rate, index) => {
          return [new Date(rate["from"]).getTime(), rate["cost"]];
        });
      color_threshold:
        - value: -1000000
          color: green
        - value: ${vars.thresholdLow}
          color: yellow
        - value: ${vars.thresholdHigh}
          color: red
```

Or if you prefer one graph for today and one for tomorrow (These graphs also sets min and max values for the y-axis):

```yaml
type: custom:config-template-card
variables:
  thresholdLow: states["sensor.energy_advisor_price"].attributes.low_threshold
  thresholdHigh: states["sensor.energy_advisor_price"].attributes.high_threshold
entities:
  - sensor.energy_advisor_price
card:
  type: custom:apexcharts-card
  header:
    title: Prices today
    show: true
    show_states: true
  graph_span: 24h
  span:
    start: day
  now:
    show: true
    label: Nu
  experimental:
    color_threshold: true
  apex_config:
    yaxis:
      min: 0
      max: 7
  series:
    - entity: sensor.energy_advisor_price
      name: Import
      type: column
      color: green
      float_precision: 2
      extend_to: end
      show:
        in_header: before_now
        extremas: true
      data_generator: |
        return entity.attributes.rates.map((rate, index) => {
          return [new Date(rate["from"]).getTime(), rate["cost"]];
        });
      color_threshold:
        - value: -1000000
          color: green
        - value: ${vars.thresholdLow}
          color: yellow
        - value: ${vars.thresholdHigh}
          color: red
```

```yaml
type: custom:config-template-card
variables:
  thresholdLow: states["sensor.energy_advisor_price"].attributes.low_threshold
  thresholdHigh: states["sensor.energy_advisor_price"].attributes.high_threshold
entities:
  - sensor.energy_advisor_price
card:
  type: custom:apexcharts-card
  header:
    title: Prices tomorrow
    show: true
    show_states: true
  graph_span: 24h
  span:
    start: day
    offset: +24h
  experimental:
    color_threshold: true
  apex_config:
    yaxis:
      min: 0
      max: 7
  series:
    - entity: sensor.energy_advisor_price
      name: Import
      type: column
      color: green
      float_precision: 2
      extend_to: end
      data_generator: |
        return entity.attributes.rates.map((rate, index) => {
          return [new Date(rate["from"]).getTime(), rate["cost"]];
        });
      color_threshold:
        - value: -1000000
          color: green
        - value: ${vars.thresholdLow}
          color: yellow
        - value: ${vars.thresholdHigh}
          color: red
      show:
        extremas: true
```

## Troubleshooting
- Ensure the NordPool integration is working and provides price data.
- Restart Home Assistant after installation or configuration changes.
- Check logs for errors related to `energyadvisor`.

### Debug mode
For development only. Turn on `Debug mode` on the first options page (`Settings` -> `Devices & Services` -> `Energy Advisor` -> `Configure`). Saving reloads the integration, and then:

- The prices come from `https://www.elprisetjustnu.se/api/v1/prices/<year>/<MM-DD>_<area>.json` instead of the Nord Pool integration, one date at a time. The Nord Pool sensor is only used to find the area (`SE1` to `SE4`) in its entity id. At start-up today's prices are fetched. The currency is the configured one when it is `SEK` or `EUR`, otherwise `SEK`.
- The `energyadvisor.debug_select_date` action exists. The prices are collected for the chosen date (any date with published prices, past or future), but they are moved to **today** with the same time of day: 19:00 on the chosen date becomes 19:00 today. So everything that only looks at the current time, such as the current price, level and rank of `sensor.energy_advisor_price`, the compact levels and the dashboard graphs, uses them as today's prices. `sensor.energy_advisor_battery_charge_mode` (its `modes` attribute) follows immediately. The chosen date stays active, and when the local day changes at midnight it is moved to the new day.
- The Nord Pool sensor's units and `price_divisor` are ignored. Other sensors may show odd values, but the integration keeps running. Fetch errors are logged or returned by the action; they never stop the integration.

Example button card for a dev dashboard:

```yaml
type: button
name: Show 2026-10-24
tap_action:
  action: perform-action
  perform_action: energyadvisor.debug_select_date
  data:
    date: "2026-10-24"
```

To pick the date from a date helper (`input_datetime` with only the date enabled), call the action from a script and let the button run the script:

```yaml
script:
  energyadvisor_show_date:
    alias: Show the selected date
    sequence:
      - action: energyadvisor.debug_select_date
        data:
          date: "{{ states('input_datetime.energyadvisor_debug_date') }}"
```

### Debug logging
Add this to your `configuration.yaml` and restart Home Assistant to debug the component.

```yaml
logger:
  default: info
  logs:
    custom_components.energyadvisor: debug
    custom_components.energyadvisor.sensor.price: info
    custom_components.energyadvisor.sensor.compactlevels: info
    custom_components.energyadvisor.util: debug
```

## Contributing
Contributions are welcome! Please open issues or pull requests on GitHub.

### Development

#### Unit tests
To run the unit tests from command line, you should first setup a virtual environment and install the required dependencies:

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.test.txt
```

Then you can run the tests with:

```bash
pytest -v --cov=custom_components.energyadvisor tests/
```

Or without coverage:

```bash
pytest -v tests/
```

To enable the tracked pre-commit hook in this clone, set the repository hook
path once:

```bash
git config --local core.hooksPath .githooks
```

The hook runs the same unit-test and formatting checks used in CI:
`black --check .` and `pytest --maxfail=1 --disable-warnings -q`.
After those pass, it updates and stages the integration manifest version to one
patch above the nearest reachable numeric release tag. For example, commits after
tag `0.0.17` all use `0.0.18` until the next release is tagged. Fetch release tags
with `git fetch --tags` before committing if they are missing from your clone.
If a manifest needs updating but has unstaged edits, stage or stash those edits
first; the hook will not overwrite them.

To publish, push your commits and run **Actions -> Release -> Run workflow** on
the desired branch. No version input is needed: the workflow tags the selected
commit with its manifest version and creates a GitHub release with generated
notes. It does not change the manifest or create a version-bump commit. The next
local commit after fetching that tag starts the next patch version.

## License

This project is licensed under the GNU General Public License (GPL). See the [LICENSE](LICENSE) file for details.

## Say Thanks
If you like this project, please consider supporting me.

[![Buy Me A Coffee](https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png)](https://buymeacoffee.com/klurige)
