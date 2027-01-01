<img src="custom_components/cable_juice_planner/brand/icon.png" alt="Cable Juice Planner" width="128" align="right">

# 🚗Cable Juice Planner🔋🌞📅 for Home Assistant

[![Version](https://img.shields.io/github/v/release/dezito/Cable-Juice-Planner-Integration?style=flat-square&label=version&color=00B894)](https://github.com/dezito/Cable-Juice-Planner-Integration/releases)
[![Home Assistant 2026.11+](https://img.shields.io/badge/Home%20Assistant-2026.11%2B-18BCF2?style=flat-square&logo=homeassistant&logoColor=white)](https://www.home-assistant.io)
[![Validate](https://img.shields.io/github/actions/workflow/status/dezito/Cable-Juice-Planner-Integration/validate.yml?branch=main&style=flat-square&label=validate)](https://github.com/dezito/Cable-Juice-Planner-Integration/actions/workflows/validate.yml)
[![Tests](https://img.shields.io/github/actions/workflow/status/dezito/Cable-Juice-Planner-Integration/tests.yml?branch=main&style=flat-square&label=tests)](https://github.com/dezito/Cable-Juice-Planner-Integration/actions/workflows/tests.yml)
[![Last commit](https://img.shields.io/github/last-commit/dezito/Cable-Juice-Planner-Integration?style=flat-square)](https://github.com/dezito/Cable-Juice-Planner-Integration/commits)
[![Marketplace](https://img.shields.io/badge/Marketplace-Default-41BDF5?style=flat-square)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=dezito&repository=Cable-Juice-Planner-Integration&category=integration)
[![License](https://img.shields.io/github/license/dezito/Cable-Juice-Planner-Integration?style=flat-square)](LICENSE)
[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20A%20Coffee-support-FFDD00?style=flat-square&logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/dezito)

[![Easy AI setup: paste one prompt into your AI chat](https://img.shields.io/badge/Easy%20AI%20setup-paste%20one%20prompt%20into%20your%20AI%20chat-7C4DFF?style=for-the-badge)](docs/ai-setup.md)

**Charge your EV in the cheapest hours of the whole week – and only as much as you need.**
Cable Juice Planner (CJP) plans the charging from electricity prices, solar surplus, your home battery and the
car's measured consumption.

<p align="center">
  <a href="https://sloth.nu/cjp_video_en_retro.mp4" target="_blank"><img src="docs/images/dashboard-demo.gif" alt="The Cable Juice Planner dashboard in use: battery and charging plan, electricity prices, settings and analysis" width="100%"></a>
</p>

- **Cheapest hours across the week, not just tonight.** CJP can wait for cheaper hours later in the week and avoid buying energy before it is needed.
- **A daily reserve instead of a full battery every day.** You set the level you want when you get home, and CJP adds what your driving needs. See [Daily reserve, cheaper power and battery health](docs/comparison.md#daily-reserve-cheaper-power-and-battery-health).
- **Work plan, trips and preheating.** Set km, departure and arrival per weekday, or a one-off trip, and the analysis shows whether the car was ready at each work plan departure.
- **Fits any charger and car integration.** The blueprint lets you map start/stop, charging current and charge limit to the actions your own integrations provide, so you can set up the control yourself. See [Works with any charger and car](#works-with-any-charger-and-car).
- **Solar, home battery and charging loss in one plan.** The plan uses the surplus now and the forecast ahead, and, if you turn it on, the loss CJP has measured on your charger.
- **Shows the cost against daily charging.** The analysis compares what you paid with daily charging. Actual savings depend on prices, solar production and driving, so this is not a guarantee.

Want to see how CJP compares with EV Smart Charging, ha-evcc and provider solutions? See [How CJP compares](docs/comparison.md).

<!-- ha-marketplace:exclude-start -->

[![Open Cable Juice Planner in the Marketplace in your Home Assistant.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=dezito&repository=Cable-Juice-Planner-Integration&category=integration)

<!-- ha-marketplace:exclude-end -->

**How it works:** prices, solar and car → **plan** → [charger action entities](#how-to-control-the-charger-and-the-car) → the included **blueprints** → your charger and car.
CJP does not send commands to the charger or the car itself: it publishes what should happen, and your automations
apply it. The [blueprints](docs/charger-control.md#the-blueprints) – one for the charger, one for the car, each with a
fail-safe – do that for you.

<p align="center">
  <img src="docs/images/how-cjp-works.svg" alt="How CJP plans a charge in ten steps: reads, prepares the data, learns, plans, dashboard, decides, publishes, blueprints, charger and car, and the safety nets" width="100%">
</p>

> [!NOTE]
> Coming from the [PyScript version](https://github.com/dezito/Cable-Juice-Planner)? Keep it running while the integration is added, so its helpers and sensors can be copied. See [Switching from the PyScript version](docs/migration.md).

🌐 <a href="https://dezito.github.io/Cable-Juice-Planner-Integration/" target="_blank" rel="noopener"><strong>Documentation website</strong></a> – the documentation as a website with a menu.

📖 **[Documentation](docs/README.md)** – [tested integrations by country](docs/tested-integrations.md), [getting started](docs/getting-started.md), [how CJP plans](docs/how-it-works.md),
every charging rule explained with examples, [charger control](docs/charger-control.md) and [FAQ](docs/faq-troubleshooting.md).

---

## Charging rules

- **[☀️ Solar surplus charging](docs/rules/solar.md):** charge with the solar panels' surplus
- **[💬 Ask a conversation agent](docs/ai-lookup.md):** optional tools so Assist or an AI chat can answer what the car is doing, its plan and its cost (read-only), and, ticked separately, plan or clear a car's trip after a clear yes (only when you tick the API for an agent; not Foresighted AI charging)
- **[🏢 Work Plan charging](docs/rules/workplan.md):** km, departure, arrival and preheating per workday, in the cheapest hours
- **[🧠 Foresighted AI charging](docs/rules/foresighted-ai.md):** the default charging method: what the rules need, in the cheapest hours before each departure (price forecasts and statistics from your own data, not a language model)
- **[🎯 Smart](docs/rules/smart.md):** charge to the max recommended level in the cheapest hours before the next departure (the work plan's on work days, 07:00 on days off, or a trip)
- **[📅 Optimal weekly charging](docs/rules/weekly.md):** the daily need in the day's cheapest hours, the rest in the week's cheapest
- **[🧳 Trip](docs/rules/trip.md):** charge to a percentage or a number of km before a departure
- **[⚡ Maximum kWh per charge](docs/rules/kwh-per-charge.md):** an optional limit on the kWh the charger delivers from plug-in to unplug; the plan takes only what is left and every rule stops when it is reached
- **[🔗 Fewer charging blocks](docs/rules/fewer-blocks.md):** optional: fewer starts for the charger and the car; you set how much more the plan may cost per charge
- **[🔕 Quiet hours](docs/rules/quiet-hours.md)** without charging from the grid every day, and **[👆 chosen hours](docs/rules/quiet-hours.md#chosen-hours):** make the car charge in a single hour of the plan, or keep the hour free, and the plan is worked out around it
- **[🔌 Manual charging](docs/rules/manual-forced.md)** and **[🪫 forced charging below the daily battery level](docs/rules/manual-forced.md#-forced-charging-below-the-daily-battery-level)**
- **[💸 Cheap and very cheap power](docs/rules/cheap-power.md):** charge higher when the power is cheap
- **[💯 Full charge every X days](docs/rules/full-charge.md):** for LFP batteries that need a periodic 100 % charge

> [!NOTE]
> With all charging rules turned off, [Foresighted AI charging](docs/rules/foresighted-ai.md) still charges for the typical daily distance, as long as *Driving on days off* is on. To charge nothing, choose the charging method *Do not charge*; *Always charge* charges as soon as the car is plugged in.

## Features

- **Works with or without an EV integration** (a virtual EV needs only the battery level when you plug in)
- **Solar and a home battery** (optional), and **[load balancing](docs/load-balancing.md)** for several cars on one main fuse
- **Solar forecast** (optional) from one of these, and/or own history:
  - [Solcast PV Forecast](https://github.com/BJReplay/ha-solcast-solar): hourly, for the day sensors you enable; the
    only one drawn in the dashboard's price charts
  - [Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar/): built into Home Assistant; adds up the
    roof planes of a solar source in the Energy dashboard; the free plan covers today and tomorrow
  - [Helios Forecast](https://github.com/ReikanYsora/Helios-Forecast): learns your roof from your production
  - Own history: the weather forecast and your stored production per weather type, without a forecast integration and
    for the hours a forecast does not cover
  - So far only Solcast is [confirmed with real data](docs/tested-integrations.md)
- **Price providers** (one or more):
  - **Current prices and forecast:**
    - [Energi Data Service](https://github.com/MTrab/energidataservice): tariffs and sell price; the forecast comes
      with *Carnot*
    - [Strømligning](https://github.com/MTrab/stromligning): tariffs and sell price; the forecast when its price
      forecasts are enabled
    - [Energy Price Forecast](https://github.com/BackupBaTTerY/energypriceforecast-home-assistant): most of Europe
    - [Spot Forecast](https://github.com/cygnusb/ha-spot-forecast): wholesale prices with your VAT and surcharge
    - [Elprisprognos](https://github.com/AlexAsplund/ha-elprognos): wholesale prices with your VAT and surcharge
    - [Wattcast](https://github.com/SectorTll/wattcast-homeassistant): wholesale prices with your VAT and surcharge
  - **Current prices only** (your own published prices, next to a provider with a forecast):
    - [EPEX Spot](https://github.com/mampfes/ha_epex_spot)
    - [GE-Spot](https://github.com/enoch85/ge-spot)
    - [Octopus Energy](https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy)
    - [Nord Pool](https://github.com/custom-components/nordpool)
  - **With all of them:** the sell fee and the *Refund*, and forecast prices corrected with their measured bias.
    What each one needs for a sell price is under [Prices](docs/getting-started.md#prices)
- **[Charging loss](docs/charging-loss.md) measured continuously** and **[learned driving distance](docs/learn-distance.md)**
- **[Public charging](docs/public-charging.md)** detected automatically and added to the history and the economy
- **Departure notifications:** a push when the car will not be ready for the next departure (also at plug-in and while it charges: the car's own limit too low, the car stops early, or charging too slow), and a reminder to plug in when the charging planned for it starts
- **[Analysis](docs/dashboard-analysis.md#analysis):** economy, saved against daily charging, driving against temperature, ready at departure, price forecast accuracy and more
- **[Monthly report for a company car](docs/company-car.md)** (optional): the charges at home, their real cost and the reimbursement per kWh, on the dashboard and as CSV
- **Very detailed charging history**, with what the charge going on has given and cost so far, and kWh charged by solar
- **Fail-safe:** prices in CJP's own database, and the blueprint charges at a fixed current if the integration stops
- **[Ready-made dashboard](docs/dashboard-analysis.md)** per car, and the integration is available in Danish, English, German, Polish, Ukrainian, Dutch, Swedish, Norwegian (Bokmål), French, Finnish, Spanish and Italian

The complete list is in [Features and charging rules](docs/features.md).

| Battery level costs and charging overview | Departure plan | Charging history |
| --- | --- | --- |
| ![Battery level costs and charging overview](docs/images/battery-level-costs-and-charging-overview.png) | ![Departure plan for the workdays](docs/images/departure-plan.png) | ![Charging history](docs/images/charging-history.png) |

## Requirements

- Home Assistant **2026.11** or newer with recorder (default). The [analysis](docs/dashboard-analysis.md#analysis) and the charging loss read
  its history: the longer `purge_keep_days`, the more there is from the first day (e.g. 30 days).
- A charger with **status**, **power** (W) and **kWh** sensors
- Price integration: [Energi Data Service](https://github.com/MTrab/energidataservice), [Strømligning](https://github.com/MTrab/stromligning), [Energy Price Forecast](https://github.com/BackupBaTTerY/energypriceforecast-home-assistant) and/or a spot forecast integration, EPEX Spot, GE-Spot, Octopus Energy or Nord Pool (HACS)
- Optional: an EV integration, solar production and a solar forecast
  ([Solcast PV Forecast](https://github.com/BJReplay/ha-solcast-solar),
  [Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar/) or
  [Helios Forecast](https://github.com/ReikanYsora/Helios-Forecast)), a weather
  integration with `weather.get_forecasts` and a home battery. See [Getting started](docs/getting-started.md#1-check-what-you-need)
- Nothing to install for the dashboard: its cards come with the integration (no HACS frontend cards)

### Works with any charger and car

CJP does not depend on a specific charger or car integration. The [blueprint](docs/charger-control.md#the-blueprints)
lets you pick the actions your own integrations offer for *start/stop*, *charging current*, *charge limit* and
*enable/disable*, so you set up the control yourself in the automation editor – typically with a few
actions:

- **Charger with an integration** (e.g. Easee, Zaptec, Monta, Wallbox, OCPP, KEBA, Ohme, myenergi) – with or without a car integration
- **Car with an integration** (e.g. Tesla, Kia/Hyundai, VW/Cupra/Skoda) on a charger without one, optionally measured with an energy meter
- **Both** – each task is done where it can be done

If neither can set the current, the blueprint only starts and stops charging, and solar surplus charging and
load balancing can't regulate the current. See [Charger and car control](docs/charger-control.md#charger-and-car),
[ready-made charger actions](docs/chargers.md) and the shared
[Blueprint setups](https://github.com/dezito/Cable-Juice-Planner-Integration/discussions/categories/blueprint-setups).

## Installation

### HACS (recommended)

<!-- ha-marketplace:exclude-start -->

[![Open Cable Juice Planner in the Marketplace in your Home Assistant.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=dezito&repository=Cable-Juice-Planner-Integration&category=integration)

<!-- ha-marketplace:exclude-end -->

1. Open **HACS**, search for **Cable Juice Planner**, install it, and restart Home Assistant.
2. Add the integration:

   [![Open your Home Assistant and add Cable Juice Planner.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=cable_juice_planner)

   or **Settings → Devices & services → Add integration → Cable Juice Planner**.
3. Create the automation that controls the charger, e.g. with the [blueprint](docs/charger-control.md#the-blueprints).

<!-- ha-marketplace:exclude-start -->

If **Cable Juice Planner** does not show up in the HACS search, add it as a custom repository first: **HACS** → ⋮ →
**Custom repositories** → `https://github.com/dezito/Cable-Juice-Planner-Integration` with type **Integration**, then search again.

### Manual

Download `cable_juice_planner.zip` from the [latest release](https://github.com/dezito/Cable-Juice-Planner-Integration/releases/latest),
unpack it into `config/custom_components/cable_juice_planner` and restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

## Setup

Setup is done in the UI, split into pages with help texts. [Getting started](docs/getting-started.md) goes through every page and how to set the values. Pick your charger's device, and the sensors that are certain are filled in.

1. **Car** (name, prefix, language), **charger** (status, power, kWh, phases, amps) and **load balancing** (only with a [shared grid connection](docs/load-balancing.md))
2. **EV** (battery level, range, odometer, charge limit, location, climate), skipped without an EV integration
3. **House and home battery**, **price providers** and **solar panels, solar charging and weather**
4. **Notifications, advanced** (interval, dashboard and diagnostic file log) and **databases**

Everything can be changed afterwards under **Configure** on the integration, via a menu.

## How to control the charger and the car

| Entity | Content |
|---|---|
| `sensor.cjp_<prefix>_charger_action` | `charge` or `stop`, with the current per phase, the charge limit and `charger_enabled` as attributes, and the preheating (`preheat`: `on`, `stop`, `off`) and `wake_request` for the car |
| `sensor.cjp_<prefix>_charger_phase_1_amps` … `_3_amps` | desired charging current per phase in A (0 = phase not used) |
| `sensor.cjp_<prefix>_charging_watts` | desired charging power |
| `sensor.cjp_<prefix>_charging_limit` | desired charge limit on the car in % (only with EV integration) |
| `event.cjp_<prefix>_ev_request` | `wake_up`, `preheat_start` (data: `departure`, `departure_at`, `until`, `defrost`) and `preheat_stop` (data: `departure`, `departure_at`) |

The easiest way is the **blueprint** that is installed with the integration
(*Settings → Automations & scenes → Blueprints*): *Cable Juice Planner - charger* (one automation per charger) and
*Cable Juice Planner - car* (one per car, with preheating and wake-up of the car), so it does not matter which charger a
car is plugged in, and a fail-safe that charges at a fixed current if the integration stops. See [Charger and car control](docs/charger-control.md) for every input, typical
setups and examples.

Find a ready-made setup for your charger and car, or share your own, under
[Blueprint setups](https://github.com/dezito/Cable-Juice-Planner-Integration/discussions/categories/blueprint-setups).

The blueprint file is never overwritten on its own. If a new version arrives with a HACS update (or you
have edited the file yourself), a repair shows up after restart under *Settings → System → Repairs*.

## Multiple cars (load balancing)

Several cars on the same grid connection are kept within the main fuse per phase with one **Shared grid connection**, a priority and a phase order per car.
See [Multiple cars](docs/load-balancing.md).

## Dashboard

Each car gets its own dashboard in the sidebar (default on), e.g. `/cjp-planner` (without prefix) or `/cjp-tesla`, with four views:

- **Overview:** battery level forecast, prices with solar and the charging plan, status, what needs your attention, forced charging, this charge so far, plan overview, charging history, trip, manual charging, choosing single hours
- **Settings:** charging rules; car, learning and forecasts; and test, checks and help, each section with "Read more"
- **Analysis:** economy, driving and temperature, ready at departure, planned against charged, price forecast, battery capacity and charging loss
- **What-if:** simulated comparisons that never change the plan, e.g. against the charging methods Smart and Always charge ([details](docs/dashboard-analysis.md#what-if))

Every view is explained in [Dashboard and analysis](docs/dashboard-analysis.md). Once you save your own
changes to the dashboard, your version is kept. Press **Reset dashboard** (on the integration's device,
administrators only) to go back to the generated dashboard.

The settings, results and services are listed in [Entities and services](docs/reference.md).

## Backup: export and import of data

A backup is one JSON file in `/config/cable_juice_planner_backups/` with the databases, the settings (switches, numbers, ...) and the configuration from the setup. The folder is included in Home Assistant's own backups.

- **When you delete a car**, a backup is saved automatically (`…_deleted.json`) before the databases are removed.
- **When you update to a version that migrates a car's stored setup** (for example the one that adds charger entries), each car is backed up first (`…_before_migration.json`). If the backup fails, the migration still goes on and the failure is logged. A repair (Settings → Repairs) then says once what was done and what is new (the cars with their charger and backup, the charger pages, the charger action sensors, how a plugged-in car is found); it is only made for a setup that is upgraded, never for a new car, and it stays, also over a restart, until you ignore it. A notification (the bell) with the same title, the cars and a pointer to the repair is made at the same time; like any notification it is gone after a restart. Restore a car with the import under **Configure → Backup**; the backup holds the car's options, settings and databases. The new charger entries are not removed by that, and 1.x versions older than 1.3.4 can't use them: delete them by hand first if you go back to one of those. 1.3.4 and newer can be installed over them: see *Going back from version 2.0 to version 1.x* in the [troubleshooting](docs/faq-troubleshooting.md) page first.
- **Export** (administrators) with the *Export data* button on the device, under **Configure → Backup** or with `cable_juice_planner.export_data`.
- **Correcting old charges** that were counted from a meter in Wh (a repair, only shown when there are some) saves `…_before_wh_repair.json` first. Without that backup nothing is corrected, and importing it undoes the correction. [Read more](docs/faq-troubleshooting.md#old-charges-are-1000-times-too-high).
- **Import into a new car**: when you create a new one, the setup offers to restore one of the backups. The configuration is pre-filled, and databases and settings are restored on first start.
- **Import into an existing car** under **Configure → Backup** or with `cable_juice_planner.import_data` (`file: cjp_tesla_20261024_120000.json`). Databases and settings are replaced, and the integration is reloaded. The current data is first saved as `…_before_import.json`, so an import can be undone. With `restore_configuration` the configuration is also taken over. Leave it off when the backup comes from another Home Assistant.
- **The charging history alone** can be exported to a CSV file for a spreadsheet, and older charges can be imported from one: see
  [The charging history as CSV](docs/history-csv.md). A backup is saved first (`…_before_history_import.json`).
- **The monthly report of a company car** is a CSV file too, see [Company car](docs/company-car.md).
- A backup in a format this version can't read (for example from a newer version) is not offered, and importing it is refused before anything is changed.

## Switching from the PyScript version

> [!WARNING]
> Keep the PyScript version running while the integration is added. Otherwise its helpers and sensors
> are gone, and their values can't be copied.

If PyScript files exist (`ev_config.yaml`, `ev2_config.yaml`, …), the setup offers to import the
configuration, the databases and the values of the old helpers. The PyScript files are only read, never
changed, and the new entities start with `cjp_`, so both versions can run side by side.
See [Switching from the PyScript version](docs/migration.md) for the steps and what became what.

## Troubleshooting

See [FAQ and troubleshooting](docs/faq-troubleshooting.md). In short:

- Turn on **Diagnostic file log** under **Configure → Advanced** (`cable_juice_planner_<prefix>.log` in the config folder).
- Found a bug? As an administrator, press **Export debug info** on the device (or run `cable_juice_planner.export_debug`) right after it happened, and follow the
  notification: it links to the file and to a prefilled GitHub issue. See [Report a problem](docs/faq-troubleshooting.md#report-a-problem).
- **Settings → Devices & services → Cable Juice Planner → ⋮ → Download diagnostics** gives the same anonymised data without
  the databases.

## Removal

1. **Settings → Devices & services → Cable Juice Planner**: delete each entry with **⋮ → Delete**. Cable Juice Planner first saves the
   entry's data to `cable_juice_planner_backups/<prefix>_<time>_deleted.json`, so it can be imported again in a new entry, and then
   removes its databases, the state of its repairs and its dashboard.
   The load balancing entry has no data of its own.
2. Delete the automations that control the charger, or switch them to other entities: they stop working without
   Cable Juice Planner's entities. If you turned on *Set circuit limit to 0 A when stopped*, turn it off first and
   let the charger be told to charge once, or set the circuit limit in your charger's own app or integration: the
   circuit stays at 0 A otherwise.
3. **HACS** → Cable Juice Planner → ⋮ → **Remove**, then restart Home Assistant.
4. Optional: delete what is left in the config folder: `cable_juice_planner_backups/`, `cable_juice_planner_debug/`, `cable_juice_planner_history/`,
   `blueprints/automation/cable_juice_planner/`, `cable_juice_planner_<prefix>.log` and `cable_juice_planner_<prefix>_blueprint_setup.yaml`.

## Support

Cable Juice Planner is free and open source. If it saves you money or time, you can [buy me a coffee](https://buymeacoffee.com/dezito) to support further development. It is entirely optional: bug reports, feedback and stars on GitHub help just as much.

<a href="https://buymeacoffee.com/dezito" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="50"></a>

## License

GPL-3.0, see [LICENSE](LICENSE).
