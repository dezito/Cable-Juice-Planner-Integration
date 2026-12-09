# The story behind Cable Juice Planner

Cable Juice Planner (CJP) plans home charging of an electric car. It has lived in three generations: a Jython script in openHAB (2022), a PyScript in Home Assistant (2024) and, since October 2026, a native Home Assistant integration installed through HACS.

The goal has never changed: the car must be ready for its next departure, and the energy should come from the cheapest hours or from the sun. What has changed is how much the planner knows, and how easy it is for other people to use it.

```mermaid
%%{init: {'gitGraph': {'mainBranchName': 'openHAB', 'showCommitLabel': true}}}%%
gitGraph
  commit id: "2022-06-18 Jython script"
  commit id: "self-update from GitHub"
  branch PyScript
  commit id: "2024-08-11 first commit"
  commit id: "2025-03 Solcast, tariffs"
  commit id: "2025-07 Powerwall"
  commit id: "2025-09 public charging"
  commit id: "2025-10-02" tag: "v1.0.0"
  commit id: "2025-10-15 multiple EVs" tag: "v1.1.0"
  commit id: "2026-01-26" tag: "v1.2.0"
  commit id: "2026-07 forecasts, sun" tag: "v1.4"
  commit id: "2026-09-30 Stromligning" tag: "v1.5"
  commit id: "2026-10-07" tag: "v1.5.1"
  branch Integration
  commit id: "2026-10-23 HACS" tag: "v1.0.0"
  commit id: "2026-11-18 What-if" tag: "v1.1.0"
  commit id: "2026-11-26 charger test" tag: "v1.2.0"
  commit id: "2026-12-06 Foresighted AI" tag: "v1.3.0"
  commit id: "2026-12-09" tag: "v1.3.4"
  branch charger-units
  commit id: "2026-12-09 any charger" tag: "v2.0.0-beta.1"
```

| | openHAB | PyScript | Integration |
| --- | --- | --- | --- |
| Period | June 2022 to summer 2024 | August 2024 to October 2026 | October 2026 onwards |
| Runs as | Jython rule in openHAB | `pyscript/ev.py` in Home Assistant | `custom_components/cable_juice_planner` |
| Install and update | Self-update from GitHub | Shell scripts and an `update_repo` service | HACS |
| Configuration | In the script | `ev_config.yaml` and `input_*` helpers | Config flow in the UI |
| Commits | Code no longer exists | 1,194 | 482 (by 9 December 2026) |
| Size | Not known | `ev.py` grew from 5,286 to 13,710 lines | About 39,000 lines of Python and 121 test files |

## Chapter 1: openHAB and Jython (2022–2024)

CJP started as a Jython script in openHAB. The first code was written on 18 June 2022. That code no longer exists, so there are no commits or versions from this period.

Features were added one at a time, as the ideas came. The script also got the ability to update itself from GitHub, so the copy my older brother ran could be kept up to date the same way.

openHAB's Jython required the main script to live in a single file. That is why CJP became one large file, and that structure carried over into the PyScript version.

Work on moving CJP to Home Assistant started around July 2024, about a month before the first commit.

## Chapter 2: PyScript in Home Assistant (2024–2026)

The PyScript version lives in [Cable-Juice-Planner-PyScript](https://github.com/dezito/Cable-Juice-Planner-PyScript), originally named Cable-Juice-Planner. It was CJP's home for 26 months, from the first commit on 11 August 2024 to v1.5.1 on 7 October 2026.

The first commit was not a skeleton. It was the planner carried over from openHAB, with the same features the openHAB version had at that point: a 5,286-line `ev.py` and a set of helper modules (`benchmark`, `entity_updated`, `filesystem`, `hass_manager`, `history`, `mynotify`, `mytime`, `power_convert`, `utils` and `weather`), 6,913 lines in total.

### The helper modules

`ev.py` held the planner, but much of the groundwork sat in `pyscript/modules`. These helpers came over from openHAB with the first commit and grew alongside the planner, from about 1,600 lines at the start to about 3,700 lines by v1.5.1:

| Module | What it does | Added |
| --- | --- | --- |
| `mytime` | Time without the boilerplate: `getTime()`, `getTimePlusDays()`, `getTimeMinusHours()` and so on, `daysBetween()`/`hoursBetween()`/`minutesBetween()`, start and end of day, day of week, `reset_time_to_hour()`, `is_day()`, `add_months()` and `hourIn()` | First commit |
| `history` | Reads Home Assistant's recorder and long-term statistics, corrects timestamps, interpolates between readings (also for non-numeric states), and returns min, max, average, delta, last and previous values, with a cache | First commit |
| `hass_manager` | Cached `get_state`/`set_state` and attribute access, manufacturer, identifiers and integration of an entity, sunrise and sunset, and reloading an integration | First commit |
| `filesystem` | The config folder, atomic writes with file locks, JSON and YAML load and save, YAML saved with comments injected, `secrets.yaml` lookup and file modification times | First commit |
| `utils` | `calculate_ema()`, `calculate_trend()`, `average()`, `round_up()`, `get_closest_key()`, nested dict tools (path get/set/delete, rename keys, recursive merge with `update_dict_with_new_keys()`, flatten), `limit_dict_size()`, `check_next_24_hours_diff()` and time-window weights (linear, parabolic, Gaussian) for spreading energy within an hour | First commit |
| `mynotify` | Persistent and push notifications, and cleanup of old notification history | First commit |
| `power_convert` | Reads a power sensor in whatever unit it reports and converts it, so the planner always works in the same unit | First commit |
| `entity_updated` | Watches entities for updates, and reloads the integration behind one that looks stuck, with a notification | First commit |
| `benchmark` | Timing of functions with a decorator, used to find slow parts of the planning run | First commit |
| `weather` | Weather lookups; removed on 11 September 2024 | First commit |
| `i18n` | A translation catalogue loaded from YAML, so CJP could speak more than Danish | 31 August 2025 |
| `dual_logger` | Non-blocking logging to a rotating file as well as Home Assistant's log, for diagnostics | 2 February 2026 |

The EMA and trend functions in `utils` are the same building blocks that the integration later uses for its forecast types (EMA, trend and average). In the integration, the helpers live on as the `utils` package (`datetime`, `time`, `power`, `formatting`, `helpers` and more).

### Settling in (August–September 2024)

The first two months had 264 commits, mostly making the ported code at home in Home Assistant:

- History reads were moved to Home Assistant's time handling and gained interpolation, also for non-numeric sensors.
- A `no_rule` fallback was added for hours where no charging rule applies.
- The configuration file was written back with a description for every setting.
- Trip reminders and Lovelace cards for trips and overviews were added.
- The files were reorganised, with hardlinks and an update script.

### Smarter planning (October 2024 – January 2025)

- Prices started to account for summer and winter time.
- The overview gained the cost of the current battery level and an estimate of what the other charging method would plan.
- Preheating of the car was reworked to check that its entities are available.
- A configuration example for a Cupra Born without a charger integration was added.
- A `debug_info` service, an error log file on critical errors, an uninstall script and a history of the commands sent to the car and charger made it easier to support other users.

### Measuring the car (February – April 2025)

- Driving efficiency was tracked from the odometer and the battery level.
- Grid prices got price levels and colours in the overview.
- An `update_repo` service let users update CJP from Home Assistant.
- The charging current was capped at the charger's configured maximum.
- Power tariffs were added, and on 6 March 2025 support for the Solcast PV Forecast integration.
- Charging loss measurements reported their results in a notification.
- Offline price handling improved, and house consumption moved to an exponential moving average (EMA).

### The Powerwall summer (May – August 2025)

July and August 2025 were the busiest months of the PyScript era, with 249 commits.

- A home battery (Powerwall) became an energy source: its maximum charging power, charging the car only above a minimum battery level, and control of its discharge.
- Local energy was calculated per time window instead of per hour.
- YAML files were saved with comments and line wrapping.
- Background tasks got proper management, with timeouts and progress on shutdown.

### Version 1.0 (September 2025 – January 2026)

- September 2025 brought public charging: a charge away from home is detected, and a notification asks for the price.
- v1.0.0 was tagged on 2 October 2025, with configuration validation and localised messages. With 1.0, CJP was announced in the Danish Home Assistant group on Facebook, and several users started using it. From then on, CJP was no longer planning one car in one home.
- v1.1.0 on 15 October 2025 allowed several cars to share the same charger.
- November 2025 added dynamic limits, support for several chargers and the use of Home Assistant's long-term statistics.

### Forecasts and new price providers (2026)

- February 2026: diagnostic file logging.
- March 2026: a buffer before the last charging hour, and sensors for the charger's phases and power for custom automations.
- July 2026 (v1.3 and v1.4): a choice of forecast type, a hash-based snapshot of prices and the charging plan, a service for adding public charging sessions by hand, and sunrise and sunset times.
- August 2026: actionable notifications.
- September 2026 (v1.5): support for Strømligning, a price cache, prices in intervals shorter than an hour, and a combined price provider.

By the last release, `ev.py` had grown to 13,710 lines.

### Why it had to change

The PyScript version had limits. It was heavy: calculating the charging plan could take several minutes. It still ran as one large file, the inheritance from Jython. It needed `input_*` helpers, YAML files and shell scripts. It also sent commands to the charger and the car itself. That made it hard for the growing group of users to install and update, and hard to test and maintain.

## Chapter 3: A native integration (October 2026 onwards)

[Cable-Juice-Planner-Integration](https://github.com/dezito/Cable-Juice-Planner-Integration) was released as v1.0.0 on 23 October 2026, two weeks after the last PyScript release. In seven weeks it has had 482 commits and 20 releases, up to v1.3.4 on 9 December 2026. November 2026 alone had 283 commits.

The rewrite changed the foundation:

- **HACS and the UI.** CJP is installed through HACS and [set up in a config flow](getting-started.md), instead of YAML files, `input_*` helpers and shell scripts.
- **No direct commands to the charger or car.** CJP exposes action entities, and [a blueprint](charger-control.md) turns them into commands. [Ready-made actions](chargers.md) exist for KEBA, Wallbox, Easee, myenergi and Ohme.
- **A real code structure.** The single file became packages: `engine` (planner, pricing, energy, history, analysis, what-if), `coordinator`, `prices` (one module per provider), `flow` (setup) and `management` (blueprint install, dashboard build, health checks, backup and downgrade).
- **Its own worker thread.** Where the PyScript version could spend several minutes on a plan, the integration plans in its own thread without blocking Home Assistant, and reads history from an in-memory buffer instead of more than 70 recorder queries per planning run.
- **[Migration from PyScript](migration.md).** The setup reads the old configuration and database files but never changes them. The new entities are named `cjp_*`, so they do not collide with the old `ev_*`.
- **Tests and CI.** 121 test files, Ruff checks, and test runs against the latest Home Assistant release.
- **[A ready-made dashboard](dashboard-analysis.md)** in the sidebar with Overview, Settings and Analysis, in Danish, English, German, Polish and Ukrainian.

### Built together with Claude

The integration was built together with Claude, Anthropic's AI assistant, which won out over ChatGPT as the partner for the rewrite. Claude helped write the code; it is not part of what runs in Home Assistant, and CJP itself does not use a language model.

### v1.0.0 – v1.0.8 (23 October – 6 November 2026)

- A repair flow keeps the charger blueprint up to date.
- The [charging loss model](charging-loss.md) uses non-negative weighted least squares with outlier detection, split by charging power.
- [Load balancing](load-balancing.md) between cars on the same main fuse, with circuit management.
- [Learned driving distance](learn-distance.md) from the odometer, with backfill for missed readings.
- [Public charging](public-charging.md), a combined price provider (Strømligning and Energi Data Service), a simulated battery level for slow car integrations, and versioned migration of the price database.

### v1.1.0 (18 November 2026)

- A What-if view replays your own history to compare charging methods and subscriptions.
- Charging power that depends on the battery level.
- Price intervals shorter than an hour, and an "ultra cheap" price limit.
- Departure buffers, and charging timed close to departure to protect the battery.

### v1.2.0 (26 November 2026)

- A [charger test](charger-control.md#test-your-charger-automation), and [ready-made actions](chargers.md) for KEBA, Wallbox, Easee, myenergi and Ohme.
- Health checks for frozen house consumption and voltage problems, with repairs.
- [Learned departure and homecoming times](learn-departure.md) per weekday.
- A Strømligning price chart and suggestions from Home Assistant's Energy dashboard.

### v1.3.0 – v1.3.4 (6 – 9 December 2026)

- The way CJP has always charged got a name: **[Foresighted AI charging](rules/foresighted-ai.md)**, still the default. It charges what the car is expected to need, based on the charging rules you have switched on, and uses price forecasts and statistics from your own data to find the cheapest hours before each departure, several days ahead. "AI" here means forecasts and statistics, not a language model, and nothing is sent out.
- Plain [Smart](rules/smart.md) charging was added as a choice for those who would rather charge that way: the battery filled to the max recommended level in the cheapest hours before the next departure, the way most smart chargers work.
- Driving on days off.
- Seven new price providers: EPEX Spot, GE-Spot, Octopus Energy, Nord Pool, Spot Forecast, Elprisprognos and Wattcast (see [Tested integrations](tested-integrations.md)).
- Damping of phase switching and of start and stop during solar charging.
- Monthly deviations for charges outside the usual rules, and the option to set the circuit limit to 0 A when stopped.
- Forecast.Solar support, an analysis of forecast errors for house consumption, and a downgrade flow.

## What comes next: version 2.0

v2.0.0-beta.1 was released on 9 December 2026 on the `feature/charger-units` branch, while 1.x continues on `develop`.

In 2.0 the car can be charged on any charger you have, and CJP works out by itself which charger the car is plugged into. Together with Foresighted AI charging, CJP then predicts from price forecasts when it is cheapest to charge, based on the criteria you have set, whichever charger the car is on.
