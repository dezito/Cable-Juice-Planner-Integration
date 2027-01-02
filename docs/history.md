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
  checkout Integration
  commit id: "2026-12-13 island operation" tag: "v1.4.0"
  commit id: "2026-12-20" tag: "v1.4.3"
  merge charger-units id: "2026-12-21 charger units" tag: "v2.0.0"
  commit id: "2026-12-22" tag: "v2.0.1"
```

| | openHAB | PyScript | Integration |
| --- | --- | --- | --- |
| Period | June 2022 to summer 2024 | August 2024 to October 2026 | October 2026 onwards |
| Runs as | Jython rule in openHAB | `pyscript/ev.py` in Home Assistant | `custom_components/cable_juice_planner` |
| Install and update | Self-update from GitHub | Shell scripts and an `update_repo` service | HACS |
| Configuration | In the script | `ev_config.yaml` and `input_*` helpers | Config flow in the UI |
| Commits | Code no longer exists | 1,194 | 690 (by v2.0.1, 22 December 2026) |
| Size | Not known | From 6,913 to 17,404 lines (`ev.py` and its modules) | About 46,000 lines of Python and 153 test files |

## Chapter 1: openHAB and Jython (2022–2024)

CJP started as a Jython script in openHAB. The first code was written on 18 June 2022. That code no longer exists, so there are no commits or versions from this period.

Features were added one at a time, as the ideas came. The script also got the ability to update itself from GitHub, so the copy my older brother ran could be kept up to date the same way.

openHAB's Jython required the main script to live in a single file. That is why CJP became one large file, and that structure carried over into the PyScript version.

Work on moving CJP to Home Assistant started around July 2024, about a month before the first commit.

## Chapter 2: PyScript in Home Assistant (2024–2026)

The PyScript version lives in [Cable-Juice-Planner-PyScript](https://github.com/dezito/Cable-Juice-Planner-PyScript), originally named Cable-Juice-Planner. It was CJP's home for 26 months, from the first commit on 11 August 2024 to v1.5.1 on 7 October 2026.

The first commit was not a skeleton. It was the planner carried over from openHAB, with the same features the openHAB version had at that point: a 5,286-line `ev.py` and its helper modules in `pyscript/modules`, 6,913 lines in total. The modules grew alongside the planner, and from April 2025 the PyScript version of [BattMind](https://github.com/dezito/BattMind-PyScript), the home battery planner, used them too: it required CJP to be installed.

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

By the last release, `ev.py` had grown to 13,710 lines, and the PyScript code with its modules to 17,404 lines.

### Why it had to change

The PyScript version had limits. It was heavy: calculating the charging plan could take several minutes. It still ran as one large file, the inheritance from Jython. It needed `input_*` helpers, YAML files and shell scripts. It also sent commands to the charger and the car itself. That made it hard for the growing group of users to install and update, and hard to test and maintain.

## Chapter 3: A native integration (October 2026 onwards)

[Cable-Juice-Planner-Integration](https://github.com/dezito/Cable-Juice-Planner-Integration) was released as v1.0.0 on 23 October 2026, two weeks after the last PyScript release. In its first two months it had 690 commits and 27 releases, not counting the betas, up to v2.0.1 on 22 December 2026. November 2026 alone had 283 commits.

The rewrite changed the foundation:

- **HACS and the UI.** CJP is installed through HACS and [set up in a config flow](getting-started.md), instead of YAML files, `input_*` helpers and shell scripts.
- **No direct commands to the charger or car.** CJP exposes action entities, and [blueprints](charger-control.md) turn them into commands. [Ready-made actions](chargers.md) for common chargers were added later.
- **A real code structure.** The single file became packages: `engine` (planner, pricing, energy, history, analysis, what-if), `coordinator`, `prices` (one module per provider), `flow` (setup) and `management` (blueprint install, dashboard build, health checks, backup and downgrade).
- **Its own worker thread.** Where the PyScript version could spend several minutes on a plan, the integration plans in its own thread without blocking Home Assistant, and reads history from an in-memory buffer instead of more than 70 recorder queries per planning run.
- **[Migration from PyScript](migration.md).** The setup reads the old configuration and database files but never changes them. The new entities are named `cjp_*`, so they do not collide with the old `ev_*`.
- **Tests and CI.** 153 test files, Ruff checks, and test runs against the latest Home Assistant release.
- **[A ready-made dashboard](dashboard-analysis.md)** in the sidebar. With v1.0.2, a day after the first release, it got Overview, Settings and Analysis, in Danish, English, German, Polish and Ukrainian.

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

### v1.3.5 – v1.4.3 (11 – 20 December 2026)

- [Set up with an AI assistant](ai-setup.md): a prompt to paste into an AI chat of your own, which then guides you through the setup.
- [Island operation](load-balancing.md#island-operation): a lower limit for the cars while the grid is gone and the inverter keeps the house running.
- One main fuse for the house together with [BattMind](load-balancing.md#home-battery-battmind), with a choice of whether the home battery or the cars come first.
- A test for [solar power the inverter holds back](rules/solar.md#looking-for-solar-power-the-inverter-holds-back), for systems that limit their export.
- One live notification on the phone that follows the charging, and a warning when the car's battery level does not move while it charges.
- The dashboard's cards can be used [on your own dashboard](dashboard-analysis.md#using-the-cards-on-your-own-dashboard).
- The forecast of the house consumption is replayed on the stored history, to show how good it is.

### v2.0.0 – v2.0.1 (21 – 22 December 2026)

Version 2.0 was built on a branch of its own, `feature/charger-units`, while 1.x continued. It had 13 betas, from 9 to 20 December 2026.

- **The charger became a unit of its own.** Until 2.0 the charger was a part of the car's setup. Now every charger has its own entry and device, and the upgrade makes them from the setup each car already had.
- **Any car on any charger.** [Several cars can share a charger](charger-control.md#several-cars-on-one-charger), and [a car can use several chargers](charger-control.md#several-chargers-for-one-car). The plan follows the car to the charger it is on.
- **CJP finds the car.** It works out [which car is plugged in](charger-control.md#finding-the-car-automatically) from the cars' own sensors. When it cannot tell, it asks on the phone, and the charger waits for the answer.
- **Guest cars.** A guest can charge without ending up in the economy and statistics of your own cars.
- **[Two blueprints](charger-control.md#the-blueprints)** instead of one: one for the charger and one for the car. The earlier blueprint still works.
- **A way forward and a way back.** Each car is backed up before the upgrade, there is a [guide for upgrading with an AI assistant](ai-upgrade.md), and it is possible to [go back to 1.x](faq-troubleshooting.md).

### Next version

- **Seven more languages.** CJP is now also available in Dutch, Swedish, Norwegian (Bokmål), French, Finnish, Spanish and Italian.
- **Ready-made actions for Zaptec, go-e and OCPP.** They can be copied into the charger's blueprint, like those for the other chargers. [Read more](chargers.md).
- **Old charges counted from a meter in Wh can be corrected.** Charges from before the meter's unit was read stand 1000 times too high. A repair lists them with what they become, saves a backup, and corrects them and everything calculated from them when you confirm it. [Read more](faq-troubleshooting.md#old-charges-are-1000-times-too-high).
- **A maximum kWh per charge.** Each car can have a limit on the energy the charger delivers from the plug-in to the unplug. The planner takes only what is left of it, the cheapest hours first, and the charging stops when it is reached, for every charging method. [Read more](rules/kwh-per-charge.md). It is off by default.
- **Fewer charging blocks.** With an amount per charge the plan collects the charging in fewer, longer blocks, which spares the charger and the car many starts, as long as the plan costs at most that much more. The car gets what it needs before it drives. [Read more](rules/fewer-blocks.md). It is off by default.
- **Quiet hours and chosen hours.** Quiet hours keep a part of every day free of charging from the grid, and a departure uses as few of them as it takes. A single hour of the plan can be chosen for charging, or kept free, and the rest of the plan is worked out around it. [Read more](rules/quiet-hours.md). Quiet hours are off by default.
- **Suggested phase sensors.** The setup of the shared grid connection finds the L1, L2 and L3 sensors of the house's electricity meter and suggests them, but only when it is clear that they measure the whole house. [Read more](load-balancing.md#which-fuse-and-which-sensors).
- **The phase sensors can be checked against the total grid power.** A repair tells when they show too little to protect the main fuse. [Read more](load-balancing.md#phase-sensors-that-show-too-little).
- **A conversation agent can read the charging.** [Ask an agent](ai-lookup.md) what the car is doing, when it charges, whether it is expected to be ready, and what the charging has cost. The read-only tools change nothing.
- **A conversation agent can plan a trip.** A second, separately ticked API creates or clears the car's trip, after a preview; the assistant is told to wait for a clear yes in a new message before it applies it. It is off unless you tick it.
- **The charging history as CSV.** Export the history of a car to a file for a spreadsheet, and import older charges from another system. The import checks the file and shows the result before anything is changed, and it only adds. [Read more](history-csv.md).
- **A monthly report for a company car.** With a reimbursement per kWh, CJP adds up the charging at home: every charge, the real cost, the reimbursement and the difference, on the dashboard and as a CSV file. Months that are over keep the amount they had. [Read more](company-car.md). It is off by default.
- **Why the car was not ready, and the level it came home with.** The table *Ready at departure* tells why something was missing at a departure, and shows the level at homecoming against the daily minimum. [Read more](dashboard-analysis.md#ready-at-departure).
- **One sensor for everything that needs attention.** It is on while something is wrong, with a list of what it is and since when, for one notification automation and a card on the overview. [Read more](faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention).
- **The charger's sensors from its device.** Pick the charger's device in the setup, and the sensors CJP is certain of are filled in. What is in doubt stays empty, and nothing is saved until you submit the page. [Read more](getting-started.md#charger).
- **This charge so far.** A sensor and a card on the overview show what the charge going on has given and cost, with the average price, the solar share and the expected end. The numbers are those of the charging history. [Read more](how-it-works.md#this-charge-so-far).
