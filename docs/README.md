# Cable Juice Planner documentation

The [README](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/README.md) gives the short version. These pages go into detail: how Cable Juice Planner
(CJP) plans, what every charging rule does, and how to connect it to your charger and car.

## Start here

| Page | Read it when |
|---|---|
| [Getting started](getting-started.md) | you install CJP for the first time |
| [Set up with an AI assistant](ai-setup.md) | you want an AI chat to guide you through the setup or the charger and car automations, with your own entities |
| [Upgrade from 1.x to 2.x with an AI assistant](ai-upgrade.md) | you run CJP 1.x and want an AI chat to guide you through the upgrade, its repairs and the move to the charger and car blueprints |
| [Ask a conversation agent about the charging](ai-lookup.md) | you want Assist or an AI chat to answer questions about the plan, the charging and its cost, with read-only tools, and, ticked separately, tools that plan or clear a trip |
| [Tested integrations](tested-integrations.md) | which price integrations and solar forecasts are tested, by country |
| [How CJP plans](how-it-works.md) | you want to understand why the car charges when it does |
| [Charger and car control](charger-control.md) | you build the automation that controls the charger and the car, or [test it](charger-control.md#test-your-charger-automation) |
| [Ready-made charger actions](chargers.md) | you want ready-made actions to paste into the blueprint for a KEBA, Wallbox, Easee, Zaptec, go-e, OCPP, myenergi or Ohme charger (examples checked against the source; any charger that can start/stop or set a current works) |

## Charging rules

| Page | Content |
|---|---|
| [Work plan](rules/workplan.md) | km, departure, homecoming and preheating per weekday |
| [Foresighted AI charging](rules/foresighted-ai.md) | the default charging method: what the rules need, in the cheapest hours before each departure |
| [Smart](rules/smart.md) | charge to the max recommended level in the cheapest hours before the next departure |
| [Optimal weekly charging](rules/weekly.md) | the daily need every day, the rest in the week's cheapest hours (with or without a work plan) |
| [Trip](rules/trip.md) | charge to a percentage or a number of km before a departure |
| [Maximum kWh per charge](rules/kwh-per-charge.md) | at most a set number of kWh from plug-in to unplug, whatever the rule |
| [Fewer charging blocks](rules/fewer-blocks.md) | the charging in fewer, longer blocks; you set how much more the plan may cost per charge |
| [Quiet hours and chosen hours](rules/quiet-hours.md) | hours without charging from the grid, and single hours you decide about yourself |
| [Solar surplus charging](rules/solar.md) | charging with the surplus, 1/3 phase switching, the home battery |
| [Cheap power](rules/cheap-power.md) | charge higher when the power is cheap or very cheap |
| [Full charge](rules/full-charge.md) | a full charge every X days for the battery's sake |
| [Manual and forced charging](rules/manual-forced.md) | charge now, solar only, and charging below the daily minimum |

## Features

| Page | Content |
|---|---|
| [Features and charging rules](features.md) | the complete feature list, every charging rule in short, and screenshots |
| [How CJP compares](comparison.md) | CJP against EV Smart Charging, ha-evcc and provider solutions, the daily reserve and battery health, and CJP's trade-offs |
| [Multiple cars (load balancing)](load-balancing.md) | several cars on the same main fuse |
| [Charging loss](charging-loss.md) | measured continuously per charging power |
| [Learn driving distance](learn-distance.md) | km per workday and the typical daily distance from the odometer |
| [Learn departure and homecoming](learn-departure.md) | the departure and homecoming per workday from when the car is unplugged and plugged in |
| [Adjust driving efficiency to temperature](temperature-efficiency.md) | the plan's km/kWh at the forecast outdoor temperature of each drive |
| [Public charging](public-charging.md) | charges away from home in the history and the economy |
| [Dashboard and analysis](dashboard-analysis.md) | every view, and how to read the analysis |

## Reference

| Page | Content |
|---|---|
| [Entities and services](reference.md) | the settings entities, the result sensors and every service |
| [The charging history as CSV](history-csv.md) | export the history to a spreadsheet, and import older charges from another system |
| [Company car](company-car.md) | the monthly report of charging at home that is reimbursed per kWh |
| [Emojis](emojis.md) | what every emoji in the plan, the history and the current rule means |
| [Recipes](cookbook.md) | typical setups: no car integration, solar with a fixed sell price, together with BattMind … |
| [Switching from the PyScript version](migration.md) | import of configuration and databases |
| [FAQ and troubleshooting](faq-troubleshooting.md) | "why doesn't it charge now?", logs and debug info |

## About

| Page | Content |
|---|---|
| [The story behind CJP](history.md) | from a Jython script in openHAB through PyScript to the HACS integration |
