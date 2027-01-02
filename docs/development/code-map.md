# Code map

For contributors and coding agents. Linked from `AGENTS.md`.

```text
custom_components/cable_juice_planner/  The HA integration (HACS payload)
├── __init__.py                          Integration setup and platform forwarding (`services.py`: the actions; `migration.py`: old entry versions)
├── llm_tools/                           Read-only tools for conversation agents (Home Assistant's LLM API): status, plan and costs, from the published lookup and the economy figures only; never calls a service (`docs/ai-lookup.md`)
├── llm_control/                         Changing AI tools (a second Home Assistant LLM API, "may make changes"): create or clear a trip in two calls (preview, then a code); written only through the coordinator (`docs/ai-lookup.md`)
├── llm_state.py                         In-memory state of the AI control tools: codes (5 min, single use), the rate limit (10 per hour per car) and the change log; it does not import the Home Assistant LLM helpers (local time comes from the Home Assistant dt helper)
├── coordinator/                         Shared data, refresh (`refresh_economy.py`, `refresh_loss.py`), events, and lifecycle
├── site/                                The shared grid connection (`CJPSite` in `site.py`): `measurements.py` (phases, house, what the cars draw), `allocation.py` (each car's share), `overload.py`, `phase_meter.py`, `forecast.py`, `issues.py` (repairs)
├── charger_unit/                        Charger entries (`ChargerUnit` in `unit.py`): `detection.py` (which car is plugged in), `questions.py` (notifications and answers), `guest.py`, `links.py` (cars and chargers), `state.py` (what the charger's automation reads)
├── config_flow.py / flow/               Setup/options flow, pages (`pages.py`, and `pages_prices.py`, `pages_solar.py`, `pages_charger.py`), and schemas
│   ├── charger_device.py                The charger's sensors suggested from its device: the table of charger integrations, the rule for unknown ones (a status sensor with a charger's states), and what is left empty (steps `charger_device`, `charger_suggested`; used by the first car, a new charger and a charger's own pages)
│   └── grid_meter.py                    The suggested phase sensors of the shared grid connection: the table of integrations that read the utility meter itself, and every doubt that gives no suggestion (steps `site_suggested`: filled in on a new site, only named in the options)
├── const/                               Configuration, settings, and site constants
├── engine/                              Charging plans, calculations, and current actions
│   ├── engine.py / planning.py          Calculation orchestration
│   ├── planner/                         Charge plan and price-level decisions
│   │   ├── lookup.py                    The plan lookup for the AI tools: one attribute (`lookup`) of current_charging_rule, made at the end of each plan job from the plan's own prices and shortfalls; a failed or unplanned run is published as such; changes no plan, hash or notification (rules in `docs/ai-lookup.md`)
│   │   ├── comparison.py                The comparison under the departure plan: the shadow plan of the other charging method, its totals against the live plan, the price source of each hour (forecast, price history) and the markdown
│   │   ├── kwh_limit.py                 The maximum kWh per charge while the plan is made: what each connection may take, the cheapest hours for it (from a trial plan without the limit), the sun cut to it (`docs/rules/kwh-per-charge.md`)
│   │   ├── blocks.py                    Fewer charging blocks (`ev_car.fewer_starts_max_cost`): moves what the rules booked before the next departure into fewer, longer blocks (a search over the price periods), and the count of what it has cost so far (runtime record `blocks_ledger`) (`docs/rules/fewer-blocks.md`)
│   │   ├── hour_rules.py                The quiet hours and the hours the user chose: `HourRules.at` is the one decision (nothing, charge, no_charge, quiet) that the plan (`add_to_charge_hours`), the live control and the trial charge ask; the booking of the chosen hours before every rule (`docs/rules/quiet-hours.md`)
│   │   ├── shadow.py                    A shadow plan: the plan other settings would give, run on a clone of the engine (nothing is published or changed)
│   │   └── future/                      Departure, scheduled, Smart (smart.py: the cheapest hours before the next departure), solar, and unscheduled plans
│   ├── control/                         Current charger actions, schedule, triggers, preheat, and charging-loss measurement
│   │   ├── readiness.py                 Departure notifications: not ready (the shortfall scheduled_planner records; while charging the car's limit, a car that stops, slow charging; the car's limit at plug-in when the automation has no limit step: `car_limit_steps` from `coordinator/status_states.py`), plug in; sent once per departure (runtime state). The notices themselves are in `readiness_notices.py`
│   │   ├── connection_kwh.py            The maximum kWh per charge (`ev_car.max_kwh_per_charge`): the count from the charger meter per connection (runtime record `connection_kwh`; `counted_look`: a rise counts when the charger's power explains it or a later look confirms it; `note_charging_offered`: a charge between two looks, set after every job) and what is left; `schedule.py` stops every rule on it, `planner/kwh_limit.py` is the plan's side
│   │   ├── hour_choices.py              The same rules now: the job of the action `choose_hours`, the choices kept in the runtime record (`hour_choices`, UTC hours), and the sun alone in an hour without grid power (`sun_alone_amps`)
│   │   ├── curtailment.py               The test for solar power the inverter holds back (zero export or an export cap): the lowest step as a test, then one step up at a time; state machine in memory, judged by what the sun does not cover, 0.5 kWh a day at most; rules in `docs/rules/solar.md`
│   │   ├── live_status.py               The live notification of the charging (`notify_live_status`): with the next departure of the plan; started, updated in place for a new kind of rule, target, departure or 5 points of level, removed when done or unplugged; sent to the `mobile_app_*` services only (`coordinator.py`)
│   │   ├── notices.py                   More notifications: charger offline before a departure, cheap power unplugged, manual charging in an expensive hour, monthly summary (from `economy_update`), load balancing (from `_apply_site_limit`), battery full, charging loss rise; sent once per event (`sent_notices`, runtime state)
│   │   ├── fail_safe.py                 The fail-safe of a failed plan (charge at max): `run_step` (a step that fails is logged once and does not stop the next), and the simple way to publish the action and the current when the usual one fails, never above the load balancing's share (a raise the site could not be told of is held back in `coordinator/coordinator.py` `_tell_site`)
│   │   └── charger_test.py              Test of the user's charger automation: steps, held current, markdown result
│   │                                    (the runner is `coordinator/charger_test.py`; the seams are in `actions.py`, `schedule.py`, `events.py`)
│   ├── energy/                          Prices, solar, forecasts, and power inputs (`meter_check.py`: does the house sensor include the charger?; `phase_meter_watch.py`: does the phase current sensor include it, judged from the charger's steps; the site feeds it, `site/phase_meter.py` `_meter_sample`; `grid_power_watch.py`: do the phase sensors show all of the total grid power)
│   ├── history/                         Charging sessions, consumption, cost, and efficiency (`unbooked.py`: charging no session booked, booked at its own time and price; `this_charge.py`: the charge going on or the last one (`sensor.cjp_<prefix>_this_charge`), the sum of its entries and the open session, when it starts and ends, and the unplugs it is split at; `deviations.py`: the month's charges that were not the usual ones, for the monthly summary; `guest_move.py`: a guest's charge that cars handed over is folded into the last car's guest entry; `imported.py`: charges imported from a CSV file, in a store of their own in the analysis database that only the history table, the monthly economy, the export and the import's checks read; from when they can be placed, and the rows of the export; `company_car.py`: the monthly report of a company car, its charges at home, the rate kept per month and the sensor; `wh_repair.py`: old charges counted from a meter in Wh, which ones are certainly wrong, and the correction of them and of everything stored that was calculated from them)
│   ├── analysis/                        Economy/forecast analysis and published results (`backtest.py`: the consumption forecast replayed on the stored history, once a day, display only; `departures.py`: why a departure was not ready and the level at homecoming, display only)
│   ├── economy.py                       Monthly charging economy comparison
│   ├── pricing.py / state.py            Price helpers (incl. `buy_value()`, `sell_value()`) and engine state
│   ├── debug.py                         Engine debug information
│   ├── site.py / battery.py / loss/     Site, battery, and charging-loss models (charger entries: `charger_unit/` at the package root, finding the plugged-in car: `car_detection.py`)
│   ├── charger_meter/                   The charger kWh meter the history counts from: a changed entity restarts the count (runtime record `charger_meter`). `charger_meter_kwh()` is the one reader of the meter, in kWh whatever its unit (`utils/energy.py`; the unit it was read in: runtime record `charger_meter_unit`; until when a meter in Wh was surely counted as kWh: `charger_meter_raw`, the proof `history/wh_repair.py` uses)
│   ├── soc_power.py                     Charging power by battery level: the learner for a car with its integration, and the virtual EV's own (levels counted back from a done, the done check, the planning average)
│   ├── workplan.py                      Learned departure and homecoming per weekday, and the times the plan uses
│   ├── temperature_efficiency.py        km/kWh line against the outdoor temperature, moving the learned drives to the forecast
│   │                                    (pure functions; the engine side and the planner's `*_for()` helpers are in `battery.py`)
│   └── public_charging.py / distance.py Public sessions and driving-distance calculations
├── prices/                              Price providers; CombinedPriceProvider (`combined.py`) is the only entry point, `base.py` what the providers share
│   ├── energypriceforecast.py           Energy Price Forecast: buy = its retail sensor, sell = its wholesale sensor
│   ├── intervals.py                     The common price interval of the providers (hourly, 15 minutes) and the slots on it
│   ├── spotprices.py                    Spot Forecast, Elprisprognos, Wattcast: wholesale prices, buy = spot × (1 + VAT) + surcharge
│   ├── spot_rows.py                     Pure row parsers of the three (the same file in both repositories)
│   ├── publishedprices.py               EPEX Spot, GE-Spot, Octopus Energy, Nord Pool: the user's own published prices, no forecast
│   ├── published_rows.py                Pure row parsers of the first three (the same file in both repositories)
│   ├── verification.py                  The self test of each price provider on its own prices (the same file in both repositories)
│   └── chart_rows.py                    The prices of the plan per price period for the price chart of every provider (the same file in both repositories)
├── management/                          Storage, backups, dashboard, and blueprint setup
│   ├── health_checks/                   The repairs of a car (`HealthWatcher` in `watcher.py`): `units.py`, `consumption.py`, `automation.py`
│   ├── dashboard_build/                 The dashboard of an instance: `template.py`, `prune.py` (what does not apply), `render.py`, `setup.py` (registration, the saved copy)
│   ├── debug_export/                    The debug export: `recorder.py`, `redactor.py`, `export.py`
│   ├── automation_inputs.py             Reads the inputs of the blueprint automations in automations.yaml (the three blueprint paths)
│   ├── blueprint_recipe.py              The setup of the earlier blueprint split in the charger and car blueprint, as YAML (never written to automations.yaml)
│   ├── frontend.py                      The bundled dashboard cards: served from the integration and loaded on every page, one URL for every car (no Lovelace resource)
│   ├── downloads.py                     The download view and the signed link shared by the debug export and the history as CSV (the same structure as BattMind's; only `admin_only` is CJP's own)
│   ├── company_car.py                   The report of a company car as a CSV file, for the button, the action and Configure (`docs/company-car.md`); folder, link and lock are those of `history_transfer.py`
│   ├── history_transfer.py              The charging history as CSV: export (free file name, the 5 newest kept) and import (check first, all or nothing, a backup first), the hash of the checked file, the currency of the price sensors, one at a time per entry (`docs/history-csv.md`); how an import is stored, or taken back, and the closing at an unload are in `coordinator/history_import.py`
│   ├── problems.py                      Pure: the list of problems of the problem sensor (keys, delays, what a restart keeps; the same way as BattMind's); fed by `coordinator/problems.py`, which asks the repairs, what the engine says (`JobResult.conditions`, `fail_safe.py` `report_conditions`), the last calculation, the charger, the sensors and the load balancing
│   ├── voltage_issue.py                 Fixable repair for a grid voltage still at the old 240 V default (sets 230 V)
│   └── wh_history.py                    Fixable repair for old charges counted in Wh: the list of them, the backup that is read back, the confirmation of exactly what was shown (`coordinator/wh_repair.py` stores it, or takes it back)
├── utils/                               Shared utilities and datetime/time platform implementations
│   ├── battmind.py                      BattMind's main fuse read from its entry's options by key (no import of BattMind): the values the site uses while it protects the main fuse, else None
│   ├── consumption_history.py           The rows of a consumption history the forecast reads: the same weekday once there are 4, else every day (the same file in both repositories)
│   ├── company_car_csv.py               The CSV format of the company car report, pure
│   ├── history_csv.py                   The CSV format of the charging history, pure: the columns, writing, and reading with a problem per wrong line
│   ├── forecast_metrics.py              The consumption forecast measures (MAE, RMSE, bias, the naive baselines d-1 and d-7, skill) and the backtest (`backtest()`, used by engine/analysis/backtest.py), stdlib only (the same file in both repositories)
│   ├── energy_dashboard.py              The Energy dashboard's sources in the format before Home Assistant 2027.1, also from the newer one (byte-identical with BattMind, test `tests/test_energy_dashboard.py` too)
│   ├── solar_forecast.py                Forecast.Solar / Helios Forecast energy platform -> hourly solar rows (shared with BattMind)
│   └── solar_sources.py                 The solar forecast sources, which are confirmed, and the facts of the dashboard's check (shared)
├── sensor.py / number.py / switch.py    Main HA entity platforms
├── select.py / button.py / binary_sensor.py  Other HA entity platforms
├── datetime.py / time.py / event.py / entity.py  Platform entry points, event platform, and shared entity base
├── repairs.py                           Repair flows
├── translations/ texts/                 HA strings and user-facing descriptions
├── dashboard/ blueprints/               Bundled dashboard and the automation blueprints (control_charger.yaml, control_car.yaml, and the earlier charger_control.yaml)
│   └── dashboard/price_chart.yaml       The one price chart, the same for every price integration
├── frontend/                            cjp-cards.js: the dashboard cards (each repository has its own copy)
└── manifest.json                        HA integration metadata

tests/                                   Pytest suite
├── conftest.py                          Shared fixtures and simulated HA entities
├── *_helpers.py                         What several test files of one subject share (engine, health, site, charger_test, dashboard); one that asserts is registered in conftest.py
├── test_engine.py / test_engine_*.py / test_economy.py  Engine (control, planner, trips, battery, prices, solar, solar damping, site, public charging) and cost/economy behavior
├── test_reference_scenarios.py          Charge plans of realistic days locked to their result (action, periods with kWh and price, limit): a planner change shows here and is taken over on purpose
├── test_shadow_plan.py                  The shadow plan: the same plan as a real run with those settings, and no trace on the engine, the job result or what the job publishes
├── test_charging_method.py              The charging method select: start from an older version with the removed fill_up switch (the repair), backup or PyScript helper, every method with the work plan, what the engine reads
├── test_charging_always_off.py          The methods Always charge and Do not charge: no planned hours or notifications, the control, manual charging
├── test_typical_distance.py             The typical daily distance in every method (days without work, a trip, today), the drive before a work day, a trip charged to its target, the solar forecast in every method, the learned distance per weekday on days off, the switch Driving on days off
├── test_method_comparison.py            The comparison under the departure plan: which method is shown, the numbers of both sides, the price marks, a shadow plan that fails, the log of a shadow plan, the texts in every language
├── test_smart_charging.py               The Smart method: the deadline (work, trip, 07:00), the buffer, the hours it books, the car away, price forecast, clock changes
├── test_departure_totals.py             The departure plan's bought kWh: each row's, counted to a day, and a total that is what the plan buys
├── test_future_support.py               The shared helpers of the future-charging rules: where a booked charge counts in the days' battery levels
├── test_site.py / test_site_measurements.py / test_site_allocation.py / test_site_overload.py / test_charging_loss_model.py  Site and charging-loss calculations
├── test_site_sensor_lag.py / site_sensor_lag.py  Chargers and phase sensors that report at different times: the held raise, what the cars draw for BattMind, and simulated houses (the real site and engine, simulated time, loads and sensors)
├── test_site_entities.py                The site's entities: status, load of the busiest phase, cars behind the fuse, what they are given, island operation, the device linked via BattMind's main fuse, names and icons in every language
├── test_battmind_site.py                BattMind's main fuse: when the site uses its values, the reload and repair on its changes, the site's page without its fields
├── test_charger_device_suggestion.py    The charger's device: the table against the installed Home Assistant, what is suggested, each doubt that gives none, disabled entities, the pages and their texts
├── test_grid_meter_suggestion.py        The suggested phase sensors: the table against the installed Home Assistant, each doubt that gives none, saved and cleared sensors, BattMind's main fuse, the pages and their texts
├── test_plan_failures.py                A plan that fails is the error mode, never the old or a partial plan
├── test_fail_safe.py                    Steps of the fail-safe that fail too: the car still gets its current, never above the load balancing, and the next interval tries again
├── test_unknown_prices.py               A price that can't be calculated is never booked or valued as free
├── test_privacy_and_permissions.py      What the debug export removes and keeps; who may run the exports
├── test_recorder_attributes.py          The recorder's 16384-byte attribute limit: every entity class that publishes attributes is MATCH_ALL or listed as small, subclasses keep `description`/`help` out, the UNRECORDED sensors are MATCH_ALL, size through the recorder's own function
├── test_analysis.py / test_config_flow.py      Analysis and setup/options
├── test_departure_reasons.py                   Ready at departure: the reasons and the level at homecoming
├── test_init.py / test_migration.py / test_backup.py / test_debug_export.py  Lifecycle, old entry versions and persistence
├── test_refresh_recorder.py             What the coordinator reads from the recorder
├── test_health_checks.py / test_health_units.py / test_health_consumption.py / test_health_automation.py / test_value_checks.py / test_value_checks_recorder.py / test_site_fuse_check.py  Repairs: health checks, scale of values, main fuse
├── test_company_car.py                  The monthly report of a company car: which kWh and month, unknown prices, merged days, the rate per month, the file, rights, Configure and the dashboard card
├── test_history_csv.py                  The CSV format of the history: every column and value, the hour that comes twice and the one that is skipped, formulas, dates and numbers that can be read two ways, parts that do not fit, what is wrong in a file
├── test_history_transfer.py             The history as CSV in Home Assistant: file, link, rights, import and backup, the examples of docs/history-csv.md, the currency, a file that changed, a disk that is full, an unload meanwhile, and that imported charges change only the table and the months
├── test_problems.py                    The problem sensor: delays, restart, every repair classified, what the engine says, the entity, the texts, the dashboard card
├── test_voltage_issue.py                The old-default voltage repair and its fix flow
├── test_wh_repair.py                    Old charges counted in Wh: which ones are corrected or doubtful, everything calculated from them as if they were counted right, and the repair with its preview, backup, failed saves and undo
├── test_charger_meter.py                A charger on its own meter (house consumption) and the repair for a wrong setting
├── test_phase_meter_watch.py / test_site_phase_meter.py  The phase current check from the charger's steps (pure), and its repairs at the site
├── test_price_missing.py                The repair for no price for the current hour (grace, one per outage, restart, provider's buy_price_missing_at)
├── test_workplan_learning.py            Learned departure and homecoming: samples, percentiles, the times the plan uses
├── test_temperature_efficiency.py       The plan's km/kWh at the forecast temperature: the line, the forecast, the plan, the callers
├── test_charger_test.py / test_charger_test_*.py  Charger automation test: judging, voltage, runner, held current, charge limit step
├── test_this_charge.py                 This charge so far: agreement with the history, its start and end (pauses, midnight, DST, unplugs, 12 hours), unknown prices, a lost meter, guests, restarts
├── test_unbooked_charging.py            Charging no session booked: a burst, the tail of a slow meter, the highest-price fallback, the meter chain
├── test_charger_meter_change.py         A changed charger kWh meter: the count starts again from its reading, restarts and reloads, the missing record
├── test_charger_meter_units.py          The charger's kWh meter in Wh, kWh, MWh or no unit: every reader in kWh, a unit that changes, is lost or corrected, the last value of an unavailable meter, history counted without the unit
├── test_quiet_hours.py                    Quiet hours: the window, the plan without them, the hours a departure needs, the live control and the sun
├── test_chosen_hours.py                   Chosen hours: the plan around them, the order of what decides, why one is not charged, daylight saving, restart, the action and the entities
├── test_kwh_per_charge.py                 The maximum kWh per charge: the count from the meter (glitch, jump, reset, unit, another meter, guest, restart, a charge between two looks, and a simulation of faulty meters and chargers), the stop of every rule and after a failed plan, one consistent plan in every method, the departure's shortage, the texts
├── test_deviations.py                   The month's charges that were not the usual ones: the kind of a charge, the ledger, the line of the monthly summary
├── test_virtual_soc_power.py            The virtual EV's charging curve: model, counting back, done check, slow notice, and the trip hours above the max level
├── test_llm_tools.py                    The read-only AI tools: status, plan and costs, the planner's own trip answers, the connected and car-not-home answers, the currency, the converted schema
├── test_llm_control.py                  The changing AI tools: the two APIs, preview and code (single use, 5 min, bound to values, agent and user), the limits, clearing, cars and users, the rate limit, the change log
├── test_dashboard.py / test_dashboard_prune.py / test_dashboard_render.py / test_dashboard_setup.py  Dashboard generation and content
├── test_dashboard_bundled_cards.py   The generated dashboard uses only the bundled cards and built-in types; the status card in the charging rule's place, the debug tab, the live sensors
├── test_dashboard_repair.py          The repair for a saved copy of the dashboard that still uses cards of an earlier version
├── test_frontend_cards.py               The bundled cards: one URL for every car, unload and reload, the served file, the content hash, the general regions and the text tables in every language
├── test_frontend_js.py                  Runs the JavaScript tests in `tests/frontend/` with Node (skipped without Node; `CARDS_JS_RUNTIME`)
├── frontend/                            JavaScript tests of the dashboard cards (`README.md` there)
├── test_fewer_starts.py                 Fewer charging blocks: the search against every plan, the plan and what it never moves, the amount over a whole night, the ledger, restart and broken values
├── test_solar_curtailment.py            The test for held-back solar power: start gates, judging, ride and step up, cooldowns, the daily cap, BattMind's export gate, the rule texts
├── test_solar_forecast.py               utils/solar_forecast.py (the same file as in BattMind)
├── test_consumption_history.py          utils/consumption_history.py (the same file as in BattMind)
├── test_forecast_metrics.py             utils/forecast_metrics.py (the same file as in BattMind)
├── test_forecast_backtest.py            The consumption forecast replayed on the stored history: the planner's forecasters, the sanitized stored result, once a day, the autumn and spring hours, display only
├── test_consumption_backfill.py         The consumption history filled from the long-term statistics at start, and read by weekday by the solar surplus and the forecast analysis
├── test_refresh_power_units.py          Power sensors in any unit read from the statistics and states: the charging loss, the What-if, the consumption history's start fill on the real recorder
├── test_solar_forecast_sources.py       The solar forecast of the snapshot: Solcast, Forecast.Solar, Helios Forecast, debug replay
├── test_weather_forecast_fetch.py       The weather forecast of the snapshot: also without solar with a weather entity, never without one
├── test_forecast_timezone.py            Times with an offset in local time: the weather forecast in UTC, the car's last update
├── test_departure_readiness.py          Departure notifications: the planner's shortfall, once per departure and across a restart, plug in, the checks while charging and at plug-in, the virtual EV's level from the charger meter
├── test_trip_away.py                    A trip remembered after its reset: nothing booked while away, forgotten when the car is home again, by the reset button or a new departure, across a restart
├── test_night_shift.py                  Night shifts: away from the departure to the next morning, yesterday’s shift only while the car is away, a virtual car plugged in is home
├── test_live_status.py                  The live notification of the charging: start, update, removal, restart, the services it goes to
├── test_notices.py                      More notifications: each fires once, not after a restart, not from missing or stale data, not with its switch off
├── test_blueprint_control.py / test_blueprint_install.py  The earlier blueprint's charger actions and installation
├── test_blueprint_charger.py / test_blueprint_car.py  The charger blueprint and the car blueprint
├── test_blueprint_paths.py / test_blueprint_recipe.py / test_old_blueprint_repair.py  The readers of the three blueprints, the split setup, the repair
├── test_preheat.py                      Preheating: one start per departure, kept over a restart, forgotten the next day, ended by an unplug, published on the charger action; the wake-up counter
├── test_blueprint_preheat.py            The blueprint's preheating and wake-up: never the charging, start only on a real change, stop, max duration, lost stop
├── fixtures/                            Legacy PyScript config for the import tests
└── debug_replay.py                      Debug/replay helper

docs/                                    User documentation and behavior details
docs/development/                        Contributor and agent reference (this folder)
.github/workflows/validate.yml           CI: hassfest and HACS validation
.github/workflows/release.yml            Attaches cable_juice_planner.zip to published releases
.github/workflows/release-notes.yml      Draft release with notes written by Claude
.github/dependabot.yml                   Weekly pull requests (to develop) for newer pinned actions
SECURITY.md                              How to report a vulnerability privately
pytest.ini / requirements_test.txt       Pytest configuration and pinned test deps
```

Use this as a map, not an exhaustive inventory; check the current files before
editing.
