# Dashboard and analysis

With **Dashboard in the sidebar** on (default), each car gets its own dashboard, e.g. `/cjp-planner`
(without prefix) or `/cjp-tesla`. It is built on every startup from your setup: cards for things you
haven't set up are removed. You choose the **Sidebar icon** of each car when you add it (default
`mdi:ev-station`) and can change it under **Configure → General**.

Its cards come with the integration, so no HACS card is needed. A dashboard you edit in the UI keeps your edits; a saved
copy with cards of an earlier version gets a repair, see [the dashboard shows errors](faq-troubleshooting.md#the-dashboard-shows-errors-or-a-repair-says-the-saved-dashboard-uses-old-cards).

## Overview

<details markdown="1">
<summary>Screenshot of the whole Overview page</summary>

<p align="center"><img src="images/dashboard-overview.png" alt="The whole Overview page of the Cable Juice Planner dashboard" width="100%"></p>

</details>

| Card | Shows |
|---|---|
| **Battery level** | the forecast battery level with the planned charging hours |
| **Electricity prices** | the prices with the solar forecast and the charging plan |
| **Manual / forced charging** | the switches – forced charging only while it is relevant |
| **Choose an hour** | charge in a single hour of the plan, or keep it free of charging from the grid, and the hours that are chosen ([details](rules/quiet-hours.md#chosen-hours)) |
| **Status** | the battery level as a gauge: the car's, the [simulated one](cookbook.md#car-integration-that-updates-slowly) while the simulation is on, or without a car integration the virtual one. Under it the charger's action and the charging rule, and the charger's power as a chip. With a car integration, the tiles show the other battery level (the one the plan uses, or the car's own while the gauge shows the simulated one) and the charge limit, and also the charger's status, the kWh cost price, the estimated range, the next departure with the level expected at it and the share of departures that were ready in time. The plan boxes (next charge, next trip, the level at departure and the cheapest three hours of the real prices, none when only forecast prices lie ahead) are under the battery chart |
| **Needs your attention** | right below the status, only while something is wrong: what it is and since when ([details](faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention)) |
| **Trip** | departure, arrival, target and preheating |
| **Public charging** | only while a charge waits for its price |
| **This charge so far** | above the plan: kWh, cost and average price, solar share, start and expected end of the charge going on, or the last charge, marked as finished ([when a charge starts and ends](how-it-works.md#this-charge-so-far)) |
| **Charging history** | after the overview, above the trip: each charge with time, reason, %, kWh, price and price/kWh, and per month km, kWh, share from solar and price |
| **Company car: charging at home** | only with a [reimbursement per kWh](company-car.md): this month and last month with kWh, cost, reimbursement and difference |
| **Overview** | the plan with a reason for each hour, the departure plan (each row's price and the kWh bought for it, with their own cost when the row's price is a share or counts stored energy or solar, and a total of what the plan buys), the cost of the current battery level, the last drive's efficiency and the solar surplus forecast. The tables have no visible borders and every other row is shaded, starting with the first row (not in a table with one row); the solar steps table under *Settings → Solar → Read more* has the same style |

| Battery and charging plan | Electricity prices |
| --- | --- |
| ![Battery level forecast with planned driving and planned charging](images/battery-and-charging-plan.png) | ![Electricity prices with solar forecast and planned charging](images/electricity-prices-per-hour.png) |

| Status | Battery level costs and charging overview | Charging history |
| --- | --- | --- |
| ![The status card with the battery level gauge, the charger's power and the tiles](images/overview-status.png) | ![Battery level costs and charging overview](images/battery-level-costs-and-charging-overview.png) | ![Charging history](images/charging-history.png) |

At the top: **Force planning** recalculates the plan now. The overview also has the emoji explanation – see [Emojis](emojis.md).

## Settings

<details markdown="1">
<summary>Screenshot of the whole Settings page</summary>

<p align="center"><img src="images/dashboard-settings.png" alt="The whole Settings page of the Cable Juice Planner dashboard" width="100%"></p>

</details>

All settings, in three groups under a heading of their own like the analysis, the most important first, each section with a
**Read more** from the entities' help texts:

| Group | Section | Contents |
|---|---|---|
| Charging rules | Work plan | [the work plan switch and, per weekday](rules/workplan.md): workday, departure, homecoming, distance and preheating |
|  | Charging method | the [charging method](how-it-works.md), driving on days off and the typical daily distance |
|  | Quiet hours | hours of the day [without charging from the grid](rules/quiet-hours.md), and whether a departure may use them |
|  | Preheating | [how many minutes before departure the preheating starts](rules/workplan.md#preheating) |
|  | Cheap power | [charge on cheap power, the levels for very and ultra cheap power and the targets in use](rules/cheap-power.md) |
|  | Solar | [solar surplus charging, the limits on phase changes and on start and stop, the surplus now](rules/solar.md) |
|  | Home battery | [the home battery level for the car and charging from the home battery](rules/solar.md#home-battery) |
|  | Full charge | [recommended full charge every X days, last full charge](rules/full-charge.md) |
| Car, learning and forecasts | Battery levels | min. daily and trip level, min. and max. recommended charge limit |
|  | Virtual EV (*Simulated battery level* with a car integration and the simulation on) | battery level; without a car integration also the completed level and the estimated range |
|  | Charging loss | [calculate charging loss, use the measured loss](charging-loss.md) |
|  | Learning | [learn driving distance](learn-distance.md), [learn departure and homecoming](learn-departure.md), [adjust efficiency to temperature](temperature-efficiency.md), learn charge power by battery level |
|  | Forecasts | [choose the forecast type automatically](#forecast-accuracy), forecast type, [correct the price forecast](how-it-works.md#prices) |
| Test, checks and help | Test my charger automation | [a switch that runs the test, its status and the result](charger-control.md) |
|  | Price check, Solar forecast check, Problem or error? | the checks of the price providers and the solar forecast (the latter only with a solar forecast chosen), the debug export, [the charging history as CSV](history-csv.md) and, with a reimbursement per kWh, the [company car report](company-car.md) |

A setting is only shown when it can be used, and a section without settings is left out: *Preheating* and the preheat
switches need a car integration with a climate entity, *Solar* solar panels, *Home battery* a configured home battery,
*Solar forecast check* a solar forecast, the min. charge limit the car's charge limit entity, and *Learn driving distance*,
*Adjust efficiency to temperature* and *Use measured charging loss* a car integration. A group whose sections are all hidden
is hidden with its heading.

The plan is recalculated 5 seconds after a change.

## Analysis

<details markdown="1">
<summary>Screenshot of the whole Analysis page</summary>

<p align="center"><img src="images/dashboard-analysis.png" alt="The whole Analysis page of the Cable Juice Planner dashboard" width="100%"></p>

</details>

Most analysis data is calculated from Home Assistant's history and CJP's own data, and refreshed every night.
Charging-loss and battery-level power learning update hourly. The comparisons need plug-in times and hourly prices,
which the recorder has for its `purge_keep_days` – the longer, the more there is from the first day (e.g. 30
days). After that CJP saves the prices every hour itself.

The page is organised in groups, each with its own heading: **Results and plan**, **Driving and learning**,
**Forecasts** and **Car battery**, and last the [history graphs](#history), without a heading of their own.

**Click a column.** On the analysis charts with columns, click a column to see its numbers: the other columns fade and a panel
above the chart shows the value of every series for that column (a series you have hidden in the legend is left out), the
change from the column before it and, in a stacked chart, the total (the net sum). A month or day that is still running says so
instead of a change, and the weekday chart, whose columns stand for weekdays and not dates, shows no change. Click the same
column again to see them all. A chart's card configuration can turn this off with `detail: false`, or on for a chart that is not
an analysis chart with `detail: true`.

Without a car integration, *Driving and temperature*, *Ready at departure*, *Learned driving distance*,
*Battery capacity* and *Charging loss per power* are left out (the **Car battery** group keeps only *Charging power by
battery level*, learned [from finished charges](how-it-works.md#without-a-car-integration)), and *Forecast accuracy*
shows only the house consumption.

### Economy

Per month: kWh per source (grid, solar, home battery, public), what it cost and kr/km. And what the same kWh
would have cost at:

| Comparison | Meaning |
|---|---|
| Average price | the month's average price |
| **Daily charging** | charging in the cheapest hours until the next departure, like most smart chargers |
| **Lowest possible** | the cheapest hours while the car was plugged in, found in hindsight: it knows every price. Only for grid-only connections, see below |

All of them have the *Refund* of the setup taken off the price, like the cost of the charging. Comparisons stored
by an earlier version are corrected with the refund set now; if you have changed it, older months are approximate.

- **Saved** is the saving compared with daily charging.
- **Score** is how close the price came to the lowest possible, measured from the average: 100 % = the
  cheapest hours, 0 % = the average price.
- **Lowest possible** and **Score** only count connections charged from the grid alone (up to 0.01 kWh of solar or
  home battery energy). The lowest price is a grid price, while solar and home battery energy are booked at their own
  value, so cheap solar could give 100 % for the dearest hour. The table and the total show how many connections are
  left out; with solar panels or a home battery that can be many or all, and the score is then `–`. The other
  figures count every connection, so in such a month *Lowest possible* can be above *Daily charging* or above what
  was paid. A comparison stored by an earlier version is counted only when the charging history still holds exactly
  its charging (older charging is merged per day); else it is left out too.

Older months (before the recorder's history) only show kWh per source, cost and kr/km. *Daily charging* uses
the work plan as it is set now. `sensor.cjp_<prefix>_economy` holds this month's saving, the months in the
attributes.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/economy.png" alt="Economy per month compared with daily charging" width="760"></p>

</details>

### Planned against actually charged

The kWh planned the evening before against what was charged, and how much was charged outside the plan
(manual, forced charging …). Saved every evening from the first start.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/planned-against-actually-charged.png" alt="Planned against actually charged kWh per day" width="760"></p>

</details>

### Ready at departure

Whether the car had the battery level it needed at each work plan departure, saved at every departure from
the first start. `sensor.cjp_<prefix>_analysis` is the share of the last 30 departures that were ready.

The table shows the last 14:

| Column | What it shows |
| --- | --- |
| Battery | the level the car left with |
| Plan's target | the level the plan aimed for; missing it is no fault when the requirement was met |
| Required | the day's driving plus the daily minimum level, and whether the car had it |
| Home | the level the car came home with, and whether it was at least the daily minimum valid then |
| Reason | why something was missing, otherwise empty |

What a departure is judged on follows the charging method that was chosen then, which is saved with it:

- **Foresighted AI charging and Optimal weekly charging:** the requirement alone.
- **Smart and Always charge:** the requirement, and the maximum recommended level (with Smart a trip that needs more raises it),
  because that is the level both promise. Up to 1 % below it is fine.
- **Do not charge:** nothing. You chose not to charge, so no reason is given for missing charge.

The percentage above the table counts the requirement only, for every method.

A reason must explain at least half of the energy that was missing. When several do, the first in this table is shown:

| Reason | When |
| --- | --- |
| Not plugged in in time | the car was not plugged in for the departure, or so late that full power all the time could not reach the level |
| Charger/car stopped | current was offered, and the car took no power |
| Unplugged too early | it was unplugged in the last 3 hours before the departure, with charging still planned. Only what the car could be expected to get counts: nothing, if it had stopped |
| Main fuse | [load balancing](load-balancing.md) gave the car less current than it asked for |
| Charged too slowly | the car charged at less than 80 % of the power it was offered |
| Plan fell short | the plan said so itself, before anything else went wrong: too few hours, the charge limit, quiet hours or the [kWh per charge limit](rules/kwh-per-charge.md) |
| Unknown | the measurements do not show why, for example because Home Assistant was off, or the charger's power or the car's level was not reported. CJP does not guess |

*Drove/used more* is different: the car was ready, but came home below the daily minimum because it drove further or used more than
the day was expected to. That is not a charging fault. A charging reason that is already there is kept, and it is not shown when
a planned trip came before the homecoming: the requirement is the work day's alone.

The level at home is read when the car is plugged in at home for the first time after the departure, or in the half hour after it for a car
that reports late, until the charging begins. The car must have reported it at home, or at most 5 minutes before the plug-in. It stays empty when it would mislead: the car charged on the way, its level can't be read or is from before it came
home, or it was not plugged in before the next departure. Departures saved before these columns were added have neither.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/ready-at-departure.png" alt="Battery level at each work plan departure" width="760"></p>

</details>

### Driving and temperature

km/kWh against the outdoor temperature, from the drives (unplugging to plugging in) and the outdoor
temperature's statistics – and how much more energy per km the car uses at 0 °C than at 20 °C. Below it: with
[*Adjust driving efficiency to temperature*](temperature-efficiency.md) on, the km/kWh the plan uses for each planned
drive at its forecast temperature next to the learned one, or why the learned one is used.
The tables and the chart show the efficiency both as km/kWh and as Wh/km (mi/kWh and Wh/mi when Home Assistant uses
miles): in the chart the average per 5 °C is also drawn in Wh/km, lighter and on the axis to the right, and the tooltip
of a drive gives both.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/driving-and-temperature.png" alt="km/kWh against the outdoor temperature" width="760"></p>

</details>

### Learned driving distance

Per weekday (Monday to Sunday) and for the typical daily distance: what is entered in the settings against
what CJP has [learned](learn-distance.md) from the odometer.

| Column | Meaning |
|---|---|
| Workday | ✅ when the weekday is a workday in the work plan |
| Entered | the number in the settings (with learning on, the plan uses the higher of this and *Learned*; on a day without work see below) |
| Learned | the suggestion: the median of the weekday, or the 75th percentile of all days for the typical daily distance |
| Days | measured days the last 8 weeks. ⏳ = too few to be used (3 of the weekday, 14 in total) |

Above the table it says whether *Learn driving distance* is on, so the plan uses the higher of the entered and
the learned distance (the entered numbers are not changed). On a day without work the plan compares the *Typical daily
distance* entered with the learned distance of that weekday; see [Learn driving distance](learn-distance.md#how-it-works).
With *Driving on days off* turned off, no driving is counted on a day without work.
The first distance comes the evening after the first start.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/learned-driving-distance.png" alt="Entered against learned driving distance per weekday" width="760"></p>

</details>

### Learned departure and homecoming

Per weekday (Monday to Sunday): the departure and homecoming entered in the work plan against what CJP has
[learned](learn-departure.md) from when the car is unplugged from and plugged in to the charger.

| Column | Meaning |
|---|---|
| Workday | ✅ when the weekday is a workday in the work plan (only workdays are learned) |
| Entered | departure–homecoming in the settings |
| Learned | the suggestion: the 25th percentile of the departures rounded down and the 75th percentile of the homecomings rounded up, both to 15 minutes, from the last 8 weeks |
| Used by the plan | with *Learn departure and homecoming* on and at least 3 days: the earlier departure and the later homecoming of *Entered* and *Learned*; otherwise *Entered* |
| Days | days the times are learned from. ⏳ = fewer than 3, so the learned times are not used yet |

Above the table it says whether *Learn departure and homecoming* is on. The section is empty until the car has been
unplugged between 04:00 and 12:00 and plugged in again the same day on a workday; CJP records the connections from the
start and keeps them as far back as its charging history reaches. The switch is under *Settings → Learning*.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/learned-departure-and-homecoming.png" alt="Entered against learned departure and homecoming per weekday" width="760"></p>

</details>

### Price forecast

How well the price integration's forecast (e.g. Carnot in Energi Data Service, or Strømligning) hit the
real buy price. Every hour CJP saves the forecast for the coming days, without its own small adder per day
ahead. When the real prices of a day are published (around 13:00 the day before), they are compared with
what the forecast said 1, 2, 3 … days before.

| Column | Meaning |
|---|---|
| Days ahead | how many days before the forecast was made. 1 = the day before, before the real prices came |
| Days | days compared the last 30 days |
| Error 7 / 30 days | the average error per hour in kr/kWh |
| Bias | > 0: the forecast was too high on average |
| Worst hour | the biggest error in a single hour |
| Cheapest found | how many of the day's 4 cheapest hours by the forecast really were among the 4 cheapest – the hours the plan prefers to charge in. In brackets the extra price per kWh of picking them by the forecast |
| Correction | what the plan adds to the forecast prices for that day ahead: minus the bias, after 7 days of measurements and at most ±0.50 kr. (converted for another currency, see [how it works](how-it-works.md)) – while there are too few days, or when *Correct the price forecast* (*Settings → Forecasts*) is off |

The level of the forecast matters less than the order of the hours: a forecast that is 0.30 kr too high but
finds the right cheap hours plans almost as well as the real prices. The charts show the real price against
the forecast 1 to 7 days before per hour (from 2 days ago to 4 days ahead), the corrected forecast the
plan uses for the coming hours, and the error per day for the last 31 days.

Only the buy price is measured, and only hours with a forecast from the price integration – hours CJP fills
from its own price database are not included. The measurements always use the forecast as the price
integration published it, never the corrected one. The first numbers come at 13:00 the day after the first
start, "3 days ahead" after 3 days.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/price-forecast.png" alt="The price forecast against the real price per day ahead" width="760"></p>

</details>

### Forecast accuracy

How well each forecast type (EMA, trend, average) predicts the two things CJP forecasts from its own
history:

- **House consumption per hour** – used for the solar surplus the car can charge from
- **The car's km/kWh per drive** – used for how much trips and workdays need

Just before a new measurement is added to the history (the house consumption at the end of every hour, the
km/kWh when a drive is saved), CJP calculates what each type would have predicted from the same history
and compares it with the measurement. ✅ marks the type in use, ⭐ the most accurate. The house consumption of an
hour is predicted from the same weekday once the history has at least 4 measurements of that hour on that weekday,
until then from every day, and it is judged with the same rows. Below the house consumption table the same error
**by weekday**, the last 8 weeks: a row per weekday with the days with a measurement, the actual consumption per hour
and each type's error, ⭐ the most accurate type on that weekday; shown also when the last 30 days have no
measurement. Days recorded before the forecast read the same weekday were judged against the forecast from every day,
so for up to 8 weeks after that update the figures mix both. Two charts follow: the house consumption's error per hour
of each type for each of the last 30 days, and the same per weekday the last 8 weeks (a column per type and weekday,
Monday first; its dashed average line is the average of the first type shown: EMA unless it is hidden).

| Column | Meaning |
|---|---|
| Avg. kWh/hour, Avg. km/kWh | what each type expected on average. The 📏 **Actual** row at the top is the measured value |
| Error | the average error per hour (house: 7 and 30 days) or per drive (car: the last 10 and 30 drives) |
| Relative | the error as a share of the measured value |
| Bias | > 0: the forecast was too high on average |

The error is counted hour by hour and drive by drive, so a type can hit the average and still miss a lot
each time. When another type is more accurate, a warning shows the numbers behind the suggestion: both
types' error, how much smaller it is, and what each expected against the actual value.

**Replay on the stored history** (the table under the house consumption, once a day): the plan's own consumption
forecast is replayed for every stored hour from the days before it and compared with what was measured
(`engine/analysis/backtest.py`, measures from `utils/forecast_metrics.py`). Display only: it changes neither the
forecast type nor the plan.

| Row or column | Meaning |
|---|---|
| MAE, RMSE | the average error in kWh per hour; RMSE counts large misses more |
| Skill vs yesterday, Skill vs 7 days ago | 1 − MAE(type) / MAE(naive): 0.30 is 30 % less error than the naive forecast, below 0 worse; a dash when there are fewer than 30 hours or the naive error is 0 |
| Same hour yesterday, Same hour 7 days ago | the naive forecasts the skills are measured against, with their own error |

The replay is not the live table: it uses every stored day (as many as the settings keep, 56 by default) instead of the last 7 and 30 days, a target hour needs at least 7 earlier days and both naive values, and it also scores hours from the backfill (the statistics imported at start), which the live table does not. The forecast is measured as if it had been made the day before. The oldest targets are forecast from fewer earlier days, and a target with fewer than 28 earlier days has fewer than 4 days of its weekday, so every day is used: about half of the targets. Nothing is corrected, because the plan has no correction for the house consumption. A target with no usable history is skipped, never scored as 0. Few target hours give noisy figures.

One forecast type (*Settings → Forecasts → Forecast type*) is used for the house consumption, km/kWh and the
fallback prices alike, so the two tables can point at different types. Pick the one that is most accurate
where it matters most to you: without solar, the house consumption is not used.

With **Choose the forecast type automatically** on (on by default; the switch is in this section and under
*Settings → Forecasts*), the house consumption and km/kWh each use their own most accurate type instead, as
which type is best can change over time (e.g. into winter):

- the house consumption is judged over the last 30 days, from 7 days of measurements
- km/kWh over the last 30 drives, from 10 drives
- each starts at the selected type and only switches when another type has at least 5 % less error, so it
  does not swap back and forth between nearly equal types
- until there are enough measurements, and always for the fallback prices and the solar history, the
  selected type is used

An info line under each table shows which type is used, or how many measurements it is still waiting for. The numbers are collected
from the first start: the house consumption after the first whole day, km/kWh after the first drive.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/forecast-accuracy.png" alt="Forecast accuracy for the house consumption and the car's km/kWh" width="760"></p>

</details>

### Charging loss per power

- **Loss by charging power:** the measured loss per charge part (dots) and the model per phase count (lines).
- **What the loss is made of:** the model's loss split into the **charger's loss** and the car's **fixed
  use** per power – the fixed use is what makes a low power (solar on 1 phase) expensive.

See [Charging loss](charging-loss.md).

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/charging-loss-per-power.png" alt="Measured charging loss per power group" width="760"></p>

</details>

### Charging power by battery level

The graph and table show stable, phase-specific charging-power observations by 10% SOC band. A learned limit
appears only when at least 3 separate sessions show a drop of at least 10% from a lower-SOC band in the same
session. This comparison helps separate vehicle taper from charger, solar, or site limits, but cannot rule out
changes in those external limits. Unstable data, unconfirmed phases, and bands without enough evidence do not
change the plan's existing capacity assumption.

The line above the table says where the learning stands, *learning, no limit yet* or *at least one limit is learned*,
followed by the most slower sessions found in one band so far, for example `2 / 3` (3 are needed; with a limit already
learned the count can be 3 or more). Without any usable measurement the table says so instead. The table's *Typical
power* column and the light points in the graph show what the car typically drew in each band (the median of its stable
measurements, per phase count, so a long session with several measurements in one band weighs more), also where a limit is
learned, so the section is not empty while it learns. For a band that takes its start value from the statistics (📊) these
figures come from the hourly statistics. The points are for reading only: the plan uses a band's *Learned limit* and
nothing else. A learned limit is a point in the graph as well as a line, so a single learned band is visible.

With *Learn charge power by battery level* enabled, the planner applies the learned limit to price intervals that cross a
trained band, while keeping the existing charger and site limits. The switch is on by default, and this
estimate does not control the charger. Until a band has its own measurements, stable hourly long-term
statistics give start values, marked 📊 in the table. They have no phase data, so they only count where the
phase count is certain (a 1-phase charger, or above 3.8 kW on a 3-phase charger). Own measurements always win.
On a wide screen it stands next to *Charging loss per power*, with *Battery capacity* below it.

Without a car integration the same table and graph show the curve learned
[from finished charges](how-it-works.md#without-a-car-integration), with the *Reset charging curve* button above the
table. The columns are phases, level, charges measured there, how many count (the newest 5; 3 are needed), the typical
power and the limit, which is 10 % under what was measured. A limit marked ↘️ was not learned in the level itself: it is
the car's own top power or the limit of a lower level.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/charging-power-by-battery-level.png" alt="Learned and measured charging power by battery level with the table per band" width="760"></p>

</details>

### Battery capacity

kWh from the charger per 1 % per month and power group, from the [charging loss](charging-loss.md)
measurements. Falling over the years = less capacity (fewer kWh fill 1 %) or a lower charging loss; rising = a higher
charging loss. Compare the same month year by year – winter is higher.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/battery-capacity.png" alt="kWh from the charger per 1 % per month and power group" width="760"></p>

</details>

### History

The driving efficiency, the battery level (and the simulated one when it is on), with a car integration the wanted
charge limit, and the solar charging over time. On a wide screen the driving efficiency is on the left and the other two
graphs are on the right.

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/analysis-history.png" alt="The history graphs: driving efficiency, battery level and charge limit, and charged by solar" width="100%"></p>

</details>

## What-if

<details markdown="1">
<summary>Screenshot of the whole What-if page</summary>

<p align="center"><img src="images/dashboard-what-if.png" alt="The whole What-if page of the Cable Juice Planner dashboard" width="100%"></p>

</details>

The What-if view collects simulated comparisons based on the history CJP has recorded. They never change the
live plan, the settings, the car or the charger, and they are estimates, not guaranteed or actual savings.
Each comparison states which data it uses and when it is unavailable; missing or invalid data is never
replaced with a favourable value. The view holds the comparison of what CJP charged with Smart and Always charge, the comparison of the daily reserve and maximum level, the charging planned from the grid only (*Without solar:
planned from the grid*), the EV's solar energy replaced by grid energy, and the comparison with a fixed monthly
charging price; more are added as they are built.

*CJP against Smart and Always charge*, *Reserve and maximum level* and *Without solar: planned from the grid* replay the
drives between the connections, so they need the car integration (the car's odometer, range and battery level).
With a virtual EV (no car integration) no drive is ever recorded, so the dashboard leaves these three out.
*EV solar energy replaced by grid energy* and the fixed monthly price do not use drives and stay.

### CJP against Smart and Always charge

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/what-if-cjp-against-price-optimized.png" alt="CJP against Smart and Always charge: the inputs, the latest result per month and the cost per month" width="760"></p>

</details>

Compares what CJP charged with the charging methods [Smart](rules/smart.md) and *Always charge*, replayed at home over the connections CJP has recorded (its measured plug-ins and unplugs at home). Smart and Always charge are calculations for the comparison, not what the car did. Smart here is a simplified replay of the method, not what Smart would have done: it knows every price in advance (hindsight), keeps no time in reserve before the departure and uses the grid only, which all make it look cheaper than the method itself. The CJP column is named after the charging method chosen now: *Foresighted AI charging* or *Optimal weekly charging*; with *Smart*, *Always charge* or *Do not charge* it is *CJP (Smart)* and so on, because the first two are columns of their own and the last books nothing itself; *CJP* while the method is unknown. Whatever its name, the column shows what CJP actually charged, also under methods chosen earlier in the period:

- **CJP:** what CJP actually charged in each connection, as CJP booked it in its charging history: kWh, battery percent and
  cost, without public charging (a public charge merged into a day is taken out). It is not replayed. The booked cost is one
  price per session, the price at the time CJP booked it (normally when the session ends), so it can differ from the hourly prices it
  was charged at; with solar and the home battery at CJP's own value, while Smart and Always charge are grid only: part
  of a difference to them can therefore be solar, which only CJP uses. The card shows how much of what CJP charged came from
  solar or the home battery. Every entry of the charging history is laid over the connections by time: an entry inside one
  connection gives all of its figures to it. Sessions of the same calendar day are merged in the history (the first start to the last end, the hours between are lost;
  within the last week only the newest few are kept apart), so a merged day can hold the end of one connection and the start of
  the next: its figures are then split between the connections by the time it overlaps each, so the figures
  per connection are estimates (the total over all connections is right; a merged day whose newest session runs past midnight is
  read as ending the same day, so it can be given wholly to the connection of its first session). Grid energy booked at 0 is a
  missing price (CJP writes it when it could not calculate the price and had none for that time): that connection cannot be read, it is never a free night. Charging that overlaps no connection (charging at another place, or a
  missing connection) is missing from CJP's column; its kWh is in the coverage data (`recorded_outside_kwh`) but the card does not show it.
- **Smart:** replayed from the battery level the car came home with. It charges in the cheapest hours before the
  *planned* departure (the departure of the work plan on the day the car leaves, or 07:00 with *Smart* or *Optimal weekly charging* as the charging method; otherwise
  the real unplug) up to the target level (the *What-if max recommended charging limit*; 0 uses the live maximum recommended level). A charger that is told
  a departure time does not know when the car really leaves, so the real unplug is not used.
- **Always charge:** replayed the same way, charging from the plug-in to the same target, the way most chargers do.

Smart and Always charge fill up to the target after every drive. CJP may charge a lot one day (when it is cheapest) and
little or nothing on other days, so the three end at different battery levels, on purpose: that is what makes the comparison
interesting. They use exactly the same connections, drives, public charges, charging loss, learned charging power by battery
level and hourly grid prices.

**Hours without a price.** An hour of a connection without a price gets one estimated (flat) price for Smart and Always charge,
because they have nothing to choose between then, while CJP keeps the hourly prices it really charged at. Such connections lean
towards CJP.

**The same energy.** Over a long time the energy CJP buys is the energy the car uses. The recorded drives are only the
accepted ones (long and large enough), so small trips and standby drain are missing, and the replayed calculations would not
need that energy. The battery level is therefore read at the first plug-in and at the last unplug (from the recorder, like the
starting level): what CJP charged minus the recorded drives minus the change in the battery level is the energy that no drive
explains, and it is added as driving, spread over the gaps between the connections, in all three. The card shows how much it is.
If the level at the last unplug cannot be read, the three are not known to deliver the same energy: the card says so and gives no
adjusted difference. If the car holds more than the record and the drives explain, there was charging CJP did not record, and
that is shown too. The monthly odometer is not used for this: only the monthly total is stored, not the days.

**Comparing them.** The three aim at different levels, so only what must be delivered is compared: the driving. If one of them
could not cover the driving of the others, the cost differences are only an indication (see below). The *adjusted difference* values a difference in the battery
level at the end at what the calculation that holds more energy actually paid per kWh, so one calculation cannot look cheaper
by ending with less energy. Three differences are shown. The table has the columns *Smart vs CJP* and *Always charge vs CJP*, with *CJP* replaced by the name of the CJP column (the other minus CJP, so
a positive number means CJP was cheaper), and the lines under it also give Smart minus Always charge; a negative number means the first was cheaper. The attributes of the sensor hold the pairs the other way
around (`differences.cjp_smart` is CJP minus Smart): the card turns the sign.

**Price per kWh.** The table also shows the average price per kWh of each (its cost divided by the energy from the
charger) and, in the two difference columns, the price per kWh of the other minus that of CJP. When the three do not deliver the same (one of them could not
cover the driving) the cost differences of the table are these figures (CJP's kWh at the price per kWh of each, minus what
CJP booked), marked with an approximately-equal sign; no adjusted difference or year is shown, and the table per month shows the same indication for each month (the two charts
of the differences are hidden). It is an indication, never a saving: the price per kWh says *when* the
energy was bought, not *how much*, and it takes no account of the battery level at the end, so a calculation that tops up a
lot in the cheap hours gets a low price per kWh. A calculation that bought no energy has no price. CJP's price per kWh includes
its solar and home battery energy at CJP's own value, so it is lower the more solar CJP used.

**Decimals.** Money, also the price per kWh, is shown with two decimals and energy with one decimal in the tables of the comparison (the charts use
whole numbers).

**Per year.** The card shows the adjusted differences per year (Smart against CJP, Always charge against CJP; the attribute
`annual` holds CJP minus the other, and also Smart minus Always charge); the raw costs are not scaled, because they end at different battery levels. The adjusted
differences are scaled to 365 days by the days the connections span. With a year (360 days) or more of data that is shown as a
year of data; with less (at least 30 days) it is an **estimate**, and is labelled so, and say nothing about the seasons the data does not cover
(the card shows the days and the months the estimate rests on). Below 30 days, or without the battery level at the last unplug,
no year is estimated. The table per month and the charts use the same adjustment per month (the change of the battery level in
the month valued at what the calculation holding more energy paid per kWh over the period), so the months of a pair add up to its
adjusted difference. A battery level taken from the hourly mean of the statistics (the hour of a plug-in or unplug also holds
driving or charging) is approximate.

**The period.** Every connection of the period that the charging history of CJP reaches and that can be read is compared, back to the
start of the period asked for. A connection cannot be read when it ended before the first entry of the history (nothing is known
about it, never "charged nothing"), when an entry that touches it has a missing or invalid figure (a missing cost is not a zero),
or, for an estimated connection, when an hour of it has no stored price (no price is made up for something that is itself an
estimate). A connection that is not settled yet (a session is still running, or it ended less than two hours ago) is only left
aside: the next run has it. A night in which CJP charged nothing is a connection with no charging, where the history reaches it.

**Gaps in the recorded data.** What Home Assistant's recorder holds is read the way BattMind's what-if reads it: the hourly
long-term statistics first (the mean, else the state), and every hour they lack from the recorder's own states (a day at a time,
only the days that have a missing hour and only as far back as the recorder keeps raw states; the mean of an hour is
time-weighted and an hour is only filled when its states cover it completely: nothing is made up). That is done for the buy and sell
price entities of every price provider (Energi Data Service, Strømligning, Energy Price Forecast, EPEX Spot, Nord Pool and GE-Spot's buy sensor, each hour from the first provider that has it; the spot forecast integrations have none, their recorded state is a wholesale price, and Octopus Energy has none either, its state is a time), the
battery level and the charger power of the estimated connections, and the solar, house and charger power of the comparison without
solar (power in whatever unit the entity has, brought to W). An hour taken from the statistics always wins. Hours
from the recorded history of a price entity are an ordinary source.

**Gaps.** A connection that cannot be read is a gap, and the comparison goes on after it, like BattMind's replay does after a gap in
its history: the connections form *stretches* without a gap, and each stretch is replayed on its own, from its own battery level at
the start and its own level at the end (read from the history like the first and the last level; a level is never carried over a
gap). The costs, energy and differences of the stretches are added up, the adjusted differences stretch by stretch, so the months
of a pair still add up to its adjusted difference. When the level at the start of a later stretch cannot be read, its first connection
only brings the three to a common level and what CJP charged in it is not counted (a warning says so); without a start level for
the first stretch there is no result. A stretch of one connection (no driving in it) or with too few prices cannot be compared and
is left out and counted (also said). A stretch that has no level at its end cannot be balanced, so the adjusted difference, the
year and the adjusted months are not given then. CJP's reconstructed level is not held at 0 %: it is the path (start level plus what
the history says CJP charged minus the drives), and a path may go below 0 %; its end level and months are the
path's own. The card says how many connections were left out and
why, how many stretches there are, and, where the comparison begins, why it does not reach further back (the history does not go
back, an entry is invalid) and when. The year counts only the days the stretches cover.

**Estimated connections.** Before the measured connections the comparison adds the connections estimated from the battery level
statistics or modelled from the work plan (the same ones the settings comparison and the comparison without solar use): the
history is laid over them the same way, with two hours of room at their edges (never into a neighbouring connection), because
their times are estimates. They are marked ESTIMATE (the card says how many of the connections they are and from when the
connections are measured, marks them in the table per month and shows their own cost line), and a year made of them is an
estimate however long it is. They are only used when not much of what CJP charged lies outside them (more than a tenth of its kWh
in that time, and more than 1 kWh: that energy would be missing from CJP's column and make CJP look cheaper); otherwise the measured
connections are compared alone, and the card says why. Without any estimated connection (no statistics, the method not checked
against the measured connections, no work plan) the card says why not. The level at the start of a stretch that begins with an
estimated connection is the one of the statistics; for a connection modelled from the work plan the level is unknown, so the first
connection of the stretch only brings all three to a common level. The estimates give way to measured connections as CJP records
them.

**What CJP charged in the estimated connections before its history.** CJP's charging history only reaches back as far as the
integration has been running, so an estimated connection that ends before the first history entry has no booked charging. Its
CJP side is estimated from the recorder's hourly statistics (`economy_db["power_hours"]`: solar production, house consumption
and charger power; the hours are only stored when all three entities are set, so without a solar installation every connection is
left out as `no_power_history`; the same hours the comparison of the EV's solar energy uses, `engine/whatif/estimated_booking.py`): the
energy from the charger is the charger power of the hours of the connection (the part of an hour that lies inside it), the
solar share of it is what the production left after the rest of the house (never more than the EV charged), valued the way
CJP values solar (`sell_value()`: the hourly sell price, or the difference to the fixed production price that applied, else
the one set now, counted), and the rest is priced at the hourly grid price net of the refund that the replay uses. The
battery percent is the rise of the battery level over the connection. Nothing is filled in: a connection is left out, and
counted by reason, when an hour has no reading (`no_power_history`, also every connection modelled from the work plan), no
grid price (`no_prices`), no sell price in an hour with solar (`no_sell_prices`: the sell price history only holds hours of a
day whose tariffs CJP has stored), no battery levels (`no_levels`), when the charger energy and the battery levels do not
agree (`implausible`: the charger energy over what the rise of the battery level needs, with the charging loss, must be within 0.9-1.3; for a rise under 3 % the two may differ by 1 kWh) or when a lot
of charging lies outside the connections (`outside_charging`, the same limit as above: more than a tenth and more than
1 kWh). A connection that straddles the start of the history is not estimated: its booked entries are used. It is an ESTIMATE
that leans two ways: hourly means cannot tell a short burst of charging from slow charging, so the solar share is an upper
bound and the cost a lower bound (it leans CJP's way), and the home battery is not separated and counts as grid energy (it
leans the other way). The card says how many connections this concerns, their kWh and what was left out and why. The
comparison without solar uses the same estimate for the table per month: a month gets a CJP figure and a difference only when
every connection in it has one, and the table and the estimate line stay on the measured span.

Charts under the results (drawn by the integration's own charts, like the other charts) show the cost per month of the three, the
difference per month of Smart and of Always charge against CJP (positive: CJP cheaper), and a line chart of the cumulative saving of CJP per
month. The settings comparison
has a monthly cost chart and a cumulative difference line, the comparison without solar monthly cost, price per kWh
and energy charts (planned and recorded), the solar comparison monthly grid cost against sale value and the
cumulative solar advantage, and the fixed monthly price a chart of the recorded cost against the price per month.
The time axis of every chart follows the months in its result, from the first month to the end of the current
month (at least two months), so a short *What-if period* is not drawn on a year-long axis. A chart without a value in a
month shows nothing for that month. A chart with no point to draw is not shown at all: every chart of the view sits in a
conditional card that counts the points its sensor publishes for it (`chart_cost_points`, `chart_difference_points`,
`chart_unit_points`, `chart_energy_points`, `chart_value_points`, `chart_cumulative_points`, and `subscription_chart_points` on
the economy sensor). The charts of the differences and the cumulative lines of the comparisons that need equal energy have no
points when the result is not comparable, and without the battery level at the last unplug.

Settings on the What-if view (they never change the live plan or settings):

| Setting | Meaning |
|---|---|
| *What-if period* | how many days back to compare, from 7 up to all the data CJP keeps: the months of charging history set in the setup (default 12) plus one month (at least 400 days), so 403 days by default and 775 with 24 months. The extra month keeps the whole month of a year ago in reach while the current month runs, so a month can be compared with the same month last year. Only completed connections inside it are used, and of those the ones with a complete record of what CJP charged, in stretches without a gap |
| *What-if EV max recommended charging limit* | 0 uses the live *max recommended charge limit* and never changes it. It is the target level of Smart and Always charge here, and the alternative maximum in *Reserve and maximum level* (the same setting) |
| *What-if battery level at first plug-in* | the battery level when the first compared connection began. 0 reads it from Home Assistant's history; enter a value if that is missing. Without it there is no result. The level at the last unplug, and the levels at the start and end of every later stretch after a gap, are read the same way and are never entered. An entered level is not used when estimated connections come before the first measured one |
| *What-if Smart days* | all days, the work plan's days, Monday to Friday, the weekend, or *Selected days* (then switch on the *What-if Monday ... Sunday* switches you want). Days count by the day the car leaves (the end of the connection). The work plan's days are the days as they are set now, not as they were in the past. On the other days Smart charges at once, like Always charge, so only the selected days differ; what CJP charged never changes. A selection with no days gives no result |
| *Run what-if* (button) | calculates. It never changes the plan, the settings, the car or the charger |

The latest successful result is kept across restarts and shown on the view, and on
`sensor.<prefix>_what_if` (its state is the adjusted cost difference of CJP minus Always charge, the details are in the
attributes: `cjp`, `smart` and `asap` hold the cost of the three, `differences` the three
differences, `energy` the battery levels at both ends, `annual` the estimate per year and `chart_cost_points` and
`chart_difference_points` how many points the charts have: the view hides a chart without points). A calculation that gives no result (for example without recorded drives, without a
starting level or with a charging history that does not reach the connections) leaves the previous result in place and says why; one that is
labelled *estimated* (prices estimated for Smart and Always charge) is a result and replaces it. If a connection ends while the
levels are being read, the calculation is refused (the level would belong to another connection) and can simply be run again. A
result saved by an earlier model of this comparison is not shown any more: run the calculation again.

**Where the data comes from.**

| Data | Source | Limit |
|---|---|---|
| Connections | CJP's recorded plug-in and unplug times at home | every completed, settled connection of the period that the charging history of CJP reaches and that can be read, in stretches without a gap (see *Gaps*). Before the measured ones, estimated or modelled connections (marked ESTIMATE) under the conditions of *Estimated connections* |
| CJP's charging | CJP's charging history (without public charging): kWh, battery percent, kWh from solar or the home battery, booked cost and start and end of each entry | laid over the connections by time; a merged day (older than a week) reaching into two connections is split by time; a missing cost is a gap |
| Prices | the hourly buy prices CJP stored itself (incl. fees), as many days as the history is kept (months set in the setup plus one month, at least 400), and for the hours it did not store the recorded history of the price entities (statistics first, the recorder's states for what they lack, see *Gaps in the recorded data*) | an hour is the duration-weighted average of its quarter-hour prices, only when every price was published and it was a real price (not a forecast or an estimate from the price history); hours stored before this was introduced are not told apart. The repeated hour when the clocks go back has one published price: it is kept in a separate copy for the second real hour, used only by this comparison, and never replaces a real price in the monthly economy comparison |
| Driving | the drives CJP accepted: the battery level when the car left minus the level at the next plug-in | small drives and standby drain are not recorded: the energy they use is found from the levels at both ends and added (see *The same energy*). Without any recorded drive the demand is unknown and there is no result. CJP keeps up to two drives a day for the days kept (at least the newest 400): connections older than the oldest kept drive are left out |
| Public charges | CJP's charging history | counted and shown, but not added to the battery level again, because the drive they belong to is already net of them. A public charge in a gap with no recorded drive changes the level by an unknown amount |
| Levels at both ends | entered, or the recorder state, or the hourly mean from the long-term statistics | never defaulted: an unknown starting level gives no result; an unknown end level gives a result without the energy balance and without an adjusted difference |
| Loss and charging power | the configured or measured charging loss, and the learned power by battery level when learning of charging power is switched on | |

**What stops or limits a result.** An hour without a price in a connection where CJP did not charge is not a stop for Smart and Always charge: it uses the price sensor's recorded history, else an estimated price (the average of the priced hours, the same
for every calculation), and the connection is counted and the result labelled *estimated*. With fewer than half of the
connections priced there is no result. Public charges are not replayed as events (see the table above), so they never stop the
replay. Entries that had to be left out (an invalid drive) are counted and shown as a warning.
If the energy balance of Smart or Always charge does not add up the result is withheld. Where CJP's record
charges past 100 %, its reconstructed level is cut at 100 %.

**Not included:** it is a hindsight comparison, not a forecast and not a guaranteed or actual saving:
Smart knows every price of the connection in advance, CJP's column is only as complete as its charging history, charging at
another charger cannot be seen, and CJP's cost includes solar and the home battery at CJP's own value while Smart and Always charge are grid only.

### Reserve and maximum level

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/what-if-reserve-and-maximum-level.png" alt="Reserve and maximum level: the inputs, the latest result per month and the cost per month for the current and the alternative settings" width="760"></p>

</details>

Compares your **current settings** with an **alternative daily reserve** (*min daily battery level*, the level the
car should still have when it comes home) and/or an **alternative maximum recommended level** over a past
period. Neither the live settings nor the plan are changed, and the current settings are replayed as they are
now: earlier settings are not stored, so this is never the plan CJP actually made at the time.

This is a deliberately simple, modelled policy, not CJP's planner (the comparison above uses what CJP really charged;
this one and *Without solar* model the daily charging rule). In every connection the car is charged, in the
cheapest hours of the connection, to the level that the next recorded drive needs plus the reserve, never above
the maximum level. A drive that needs more than the maximum is still covered, as CJP lifts the limit for a trip.
The reserve can therefore have no effect when the maximum already decides the level (for example a drive plus the
reserve above the maximum). Always charge, in the comparison above, always charges to a fixed target and does
not use the reserve at all.

| Setting | Meaning |
|---|---|
| *What-if period* and *What-if battery level at first plug-in* | the same two settings as the calculation above |
| *What-if alternative daily arrival battery level* | the reserve to try. 0 uses the current setting and never changes it, so a reserve of exactly 0 % cannot be tried (use 1) |
| *What-if EV max recommended charging limit* | the maximum recommended level to try. 0 uses the current setting and never changes it. The same setting is the target level of Smart and Always charge in the calculation above |
| *Run what-if settings* (button) | calculates. It never changes the plan, the settings, the car or the charger. Both values at 0 (or equal to the current settings) give nothing to compare |

The latest successful result is kept across restarts and shown on `sensor.<prefix>_what_if_settings` (its
state is the adjusted cost difference). It is saved separately from the calculation above and the two buttons
never run at the same time. Because each connection's demand is the *next* recorded drive, the latest connection is left
out (the drive after it is unknown), and at least two completed connections with a recorded drive are needed.

**Reading the result.** *Difference* is the alternative minus the current settings, so a negative number means the
alternative was cheaper. The two settings aim at different levels by design, so they are not compared on the
target: they are compared on the driving they cover. If the two settings leave a different amount of driving uncovered, only the plain
differences are shown, marked ≈ (also in the monthly table), and no adjusted difference. The *adjusted difference* values any battery level difference at the
end (a lower reserve ends lower) at the price per kWh from the charger that the settings holding that energy actually
paid. The period average price is not used here: the extra energy of a higher reserve is bought once, in the cheap
hours, and valuing it at the average would turn that cheap purchase into a gain.

**Data and limits.** The data, the handling of missing prices and an unknown starting level (estimated or
calibrated, for both settings alike, and labelled) and the warnings are those of the calculation above. Not modelled: cheap-hour top-ups above the
maximum, forced charging when plugged in below the reserve and solar. The next drive is known in advance (hindsight), which flatters a low reserve: a real plan has to
guess it. It is an estimate, not a guaranteed or actual saving.

### Without solar: planned from the grid

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/what-if-without-solar.png" alt="Without solar: planned from the grid: the inputs, the latest result per month and the graphs of cost, price per kWh and energy per month" width="760"></p>

</details>

Takes the solar charging out completely and plans the period you choose (the *What-if period*) again with the
grid only, using the current reserve and maximum recommended level and the recorded driving. It is the same
modelled policy as the reserve and maximum level comparison above for one set of settings: every connection is
charged in the cheapest hours to the level the next recorded drive needs plus the reserve, capped at the maximum,
and all the energy is bought at the hourly grid price. Nothing live is changed. It needs no recorded solar
session. The button is *Run what-if without solar*, the result is on `sensor.<prefix>_what_if_no_solar` (its
state is the *difference vs plan* below, empty without a recorded comparison).

The card shows the planned grid-only charging (cost, price per kWh and solar energy) next to what CJP recorded in the
same span, with the solar energy in it (valued the way CJP values it). The **estimate** line prices the recorded
energy at the price per kWh the planned charging paid (over the measured connections) and shows the
**difference vs plan**:

`difference vs plan = recorded cost - recorded kWh x planned price per kWh`

A positive number means the recorded charging cost more than the same energy at the plan's price per kWh, a
negative one that it cost less. It is **not the value of the solar energy**: it also holds the difference in
charging times and price choices between the plan (hindsight, the cheapest hours) and what actually happened. For
example, 100 kWh of which 10 kWh solar valued at 0.5 and 90 kWh bought at 2.5 cost 230; against a plan price of
1.5 per kWh the difference vs plan is +80, although the solar was worth 20 against the grid price paid. It is an
estimate, not an actual or guaranteed saving: the recorded energy also holds small drives and standby drain that
the replay does not have. The line is only shown with recorded solar energy. Sessions that started before the
solar energy was stored as energy (the marker of the solar comparison below) count with their energy and cost, but
their solar energy is not counted (it was stored wrongly). A table per month follows.

**Missing data is estimated or skipped, and labelled** (the same for every what-if on this view, like BattMind's):
an hour without a price CJP stored itself uses the price sensor's recorded hourly statistics (kept by the daily
economy update; a stored price always wins), else an estimated price: the time-weighted average of the priced
hours, the same for every calculation, so no setting gets cheaper energy from an estimate. A connection that
needed an estimate is counted. With fewer than half of the connections priced there is no result. If the battery
level at the first plug-in is unknown, the first connection only brings the car to a common level (the target, or
the current setting's level) and nothing in it is charged or counted, and the replay runs from the drives after it.
The result then has the method *estimated*; with measured data only it is
*strict*.

**Connections from before CJP began recording.** CJP measures the connections itself (plug-in to unplug), and
the first time it also reads the charger status back as far as the recorder keeps raw history (10 days by default),
so without more they only reach back as far as CJP has been running. The long-term hourly statistics of the
battery level and of the charger power reach much further, so the older connections are *estimated* from them
(`economy_db["derived_windows"]`, updated by the daily economy update; the price statistics are read as far back as
the prices are kept: the months of charging history set in the setup plus one month, at least 400 days):

- an hour is *away* when the battery level moved by at least 1.5 % (more than a whole-percent tick or standby
  drain) while the charger delivered no power (under 500 W), or when it started lower than the hour before ended
  (the car left in an hour that was still charging): the car was driving. A run of consecutive hours that are not
  away and contain home charging is a parked period at the charger. An hour without a battery level or without a
  power reading ends the period; it is never taken as parked;
- the connection is that period, anchored at its end (the departure) with the short typical length (the 25th
  percentile of the measured lengths), moved earlier only as far as needed to include the first observed charging,
  and never longer than the long typical length (the 75th percentile, in whole hours), because parked is not the
  same as plugged in. A parked period with charging far apart (a long stay, or a level sensor that stood still) is
  several connections, none longer than that;
- the battery level at the start and end of a connection comes from the same statistics, so the drive between two
  connections is the net battery use between them (public charging, small drives and standby drain inside it, which
  the recorded drives lack). A recorded drive in the gap before the first measured connection wins over it; a
  recorded drive inside the estimated period is not counted again. The battery level at the first estimated
  connection comes from the statistics too (an entered or read level belongs to the first measured connection and
  is not used then). Without the level at the first measured connection no estimated connection is used, because
  the use in the gap before it would be missing.

The estimate is checked before it is used: the same method is run over the period CJP measured. It has to find at
least 70 % of the measured connections that had home charging (at least 10 of them, which is also what the typical
lengths are taken from), at least 70 % of the estimated connections must overlap a measured one, at least 80 % of
the time it calls a connection must lie inside measured connections (a window that is too long or on the wrong
hours claims time the car was not plugged in), and the median error of the departure time must be at most
2 hours. If it fails, or without the statistics, or with fewer than 10 measured connections, no older connection
is used (the reason is in the coverage of the result sensor, and the card warns when the check failed). The
estimated connections come first in the calculation (the others are unchanged), the connections are marked as
estimates, and the comparison without solar shows what they contributed on its own line. The
same connections are used by the reserve and maximum level comparison and by the comparison without solar; there
the recorded energy is valued at the price per kWh of the measured connections only, because CJP's recorded
sessions only exist from when it began recording. A smart charger that was used in the past already charged in
cheap hours, so the estimate of the connection length matters: an estimate that is too short understates the
difference, one that is too long overstates it. An estimated connection (from the statistics or the plan) is itself an estimate, so its prices are not estimated on
top of that: only the estimated connections after the last one with an hour without a price are used, and the
earlier ones are left out with a warning. Otherwise a stretch of the past that no price reaches back to would pull the
share of connections with a price under the limit of the replay (half) and cost the whole result, also for the
measured connections. The check does not prove the estimate: it shows that the method
reproduces the connections that are known.

**The work plan.** The plan (per weekday: workday or not, departure, homecoming and the distance needed, as it is
set now, not as it was in the past) is used in two ways:

- *as a bound* on the estimated connections: a connection is not allowed to begin before the planned homecoming of
  its first day or end after the planned departure of its last one, as long as it keeps the observed charging. The
  plan can only shorten a connection. It is used only when the connections with and without the plan both pass the
  check against the measured connections (today's plan never rescues an estimate that did not hold up without it),
  otherwise the connections are used as the statistics show them (the coverage says which). A later start set by the
  plan also moves where immediate charging begins, which can change the comparison: the check looks at the departure
  time, not at the start;
- *as a model* for the time before any record: before the first estimated or measured connection, and before the
  battery level statistics begin, the car is home from the homecoming time until the next workday's departure (a
  weekend in one stay, kept within the length of the longer measured connections), and the battery use between two
  connections is the distance of the days in the gap (a workday's when it leaves in the gap, a day off's when its
  noon is in it; none for a day off with *Driving on days off* turned off) times the battery percent per km of the recorded drives (the median, at least 10 drives; never a
  default). Nothing records the battery level at a modelled connection, and a level entered or read for the period
  belongs to the first measured connection, so with modelled connections the first one only brings the car to a
  common level (nothing in it is counted), like any unknown start, and the card says so. The model never covers a
  time in which a measured connection exists, also one that is left out of the replay. It is only used when, run over
  the period CJP measured, it passes the same check as the statistics (it finds the measured connections, does not
  claim time the car was away, ends them at about the right time) and its battery use, counted in the gaps between
  the modelled connections, is between 0.6 and 1.6 times the recorded drives' in those same gaps. It is a model of
  what the plan says today, not a record: the card says so and shows how many of the estimated
  connections were modelled. The comparison without solar compares the recorded charging with the plan over the
  measured connections only (the energy charged, cost, price per kWh and solar energy rows); the monthly table covers the
  whole period.

Every result table also shows the settings it used: the target battery level and the days with Smart for the comparison of CJP with Smart and Always charge, the current and
the alternative daily reserve and maximum level for the settings comparison, and the daily reserve and maximum
level for the comparison without solar.

### EV solar energy replaced by grid energy

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/what-if-solar-replaced-by-grid.png" alt="EV solar energy replaced by grid energy: the table per month, the grid cost against the sale value and the cumulative solar advantage" width="760"></p>

</details>

Shows what the energy your EV took from solar would have cost if the EV had charged **at the same times from
the grid** instead, and the solar had been exported. It is calculated continuously from the sessions CJP
recorded (no button, no starting level) and shown on `sensor.<prefix>_what_if_solar` (its state is the solar
advantage of the completed months). Each session is priced once, in the hour after it ended, and kept (see the
table below).

For every finished private charging session with solar energy *S* (kWh) the same kWh are priced twice:

- **at the grid:** the hourly buy price minus the refund (the basis CJP prices its own grid energy at);
- **at the sale it replaced:** the opportunity cost of the solar energy, valued exactly the way CJP values it
  (the hourly sell price, or the difference to a fixed production price). Solar is never treated as free.

The *solar advantage* is the first minus the second, so a positive number means solar was cheaper than the
grid. The grid part of a session is the same in both cases and cancels, and the recorded cost of a session is
not used (it is one snapshot price times the whole session). Both prices are the time-weighted average over
the session, which assumes the solar energy was spread evenly over it. Per month the card shows the number of
sessions, the solar energy, the two values and the advantage; the total adds only completed months and the
current month is shown but not added.

**Only the first no-solar mode.** This is "no EV use of solar, the surplus exported". It is not "physically no
solar production" and not a charging replanned without solar: both need the hourly solar availability, which is
not stored, so they are not offered. The home battery is kept as recorded (its energy is shown, neither
replaced nor valued) and no whole-house result is claimed.

**From the recorder's statistics, like the other what-ifs.** The daily economy update reads the long-term
statistics of the solar production, the house consumption (the EV included; a charger on its own meter, *House
consumption includes this car's charger* off, is added when the hours are stored; an hour already stored keeps its
value until it is read again; the chargers of other cars on their own meter are not added here), the charger power and, for providers
that have one sensor for it (Energi Data Service), the sell price, and keeps as many days of them as the history is kept (months set in the setup plus one month, at least 400). With those the
comparison is calculated **hour by hour for every hour with a known buy and sell price**, for the time no
recorded session covers (the sell price of an hour comes from CJP's own stored prices or from the recorder's sell
price converted with the tariffs CJP kept for that day, so older hours without either are left out and counted): in each hour the EV charged (at least 0.05 kWh) the solar it could use is what the
production leaves after the rest of the house, `max(solar - (house - EV), 0)` (CJP's own formula), never more than
the EV charged.

**The hours are an upper bound, the sessions are preferred.** Hourly means cannot tell a short burst of charging
from slow, solar-following charging: with 4 kW of solar, 0.5 kW for the rest of the house and the charger at 11 kW
for 20 minutes the formula gives 3.5 kWh, while at most 20 minutes x 3.5 kW = 1.17 kWh can have come from the solar.
A duty-cycle correction would instead under-estimate charging that follows the solar all hour, so it is not used.
Instead:

- a priced session in the ledger (counted or left out, with its start and end), a session still charging and a
  session that is still waiting to be priced cover their time: an hour that shares any time with them is not
  estimated at all (also an hour only partly covered), so nothing is counted twice and the session wins;
- the other charging hours are estimated and marked: per month and in the total `hours` and `estimated_kwh` (part
  of `solar_kwh`) with `upper_bound`, and in the result `source` (`sessions`, `power_history` or `mixed`),
  `upper_bound`, `ledger` (sessions, solar kWh, months) and `estimated` (hours, solar kWh, months and the hours left
  out for a missing price or covered by a session), plus the assumption note. The card marks those months and the
  total with an asterisk, warns that their solar energy is an upper bound (the money amounts of those hours scale
  with it, so an advantage that is negative per kWh is overstated in size too). The sensor state stays the total of the completed months, estimated hours included;
  `upper_bound` in the result says when it holds them;
- a session that was never priced in time but whose hours the statistics reach is estimated from them and is no
  longer counted as *not priced in time*.

The production price that applied in an old hour is not recorded, so the one set now is used for hours
without a stored one (the card says so). The recorded sell sensor is converted to CJP's sell price (the same
formula as the live sell price) once per hour, with the **tariffs of the hour's own local day**: every hour CJP
keeps today's tariffs of the sell price (`economy_db["sell_tariff_days"]`, per price sensor (sell, and buy when it is another sensor) and day, as long as the
sell prices: the hourly distribution tariff, net tariff, system tariff and electricity tax in the price, the net and
system tariff paid for selling, from the buy sensor when the sell sensor is a raw price, and the sell fee). A day is
kept only when the sell sensor's prices are that day's and every value is a number. Energi Data Service does not
record its `tariffs` attribute in the recorder, so this record is the only source: an hour of a day CJP did not keep
(before this comparison first ran, or a day Home Assistant was not running) is never converted with another day's
tariffs or with none. It is left out and counts as a missing sell price. Sell prices that earlier versions converted with the
tariffs of the day of the conversion are dropped when the data is loaded (also from a restored backup) and converted
again where the day's tariffs are known. Hours CJP stored itself (below) are not affected. The provider's notes of
the live sell prices are not changed. The home battery is not modelled in this path.
Without those statistics (an entity or its history is missing) only CJP's own recorded sessions below are used.

**What the session records need, and why they start empty.**

| Data | Source | Limit |
|---|---|---|
| Solar energy of a session | CJP's charging history | the average power from local energy over the session times the session length, capped at the energy the EV charged (the sources are scaled down together when they would exceed it). Entries written by earlier versions stored the power as if it were kWh, which is only right for exactly 60 minutes, and cannot be told apart from correct ones: only sessions that started after the marker (stored when the integration first ran this calculation) are used |
| Ledger | `economy_db["solar_ledger"]`, as many days as the history is kept | a session is priced once while it ended less than 5 days ago, because CJP merges its charging history per day after a week (a session would become a day-long span with pauses) and a price or the refund can change later. A session whose stored price is still missing 48 hours after it ended is left out. One that was never priced in time (for example after a long outage) is counted as *not priced in time* |
| Buy prices | the hourly prices CJP stores (see above) | an hour uses the stored price, else the price sensor's recorded statistics, else an estimate; the refund is subtracted (every replay prices energy net of the refund, like CJP's own cost) |
| Sell prices | the raw hourly sell price, stored from the first run of this calculation, together with the fixed production price in effect | the raw price and the production price are stored once per hour and the sell value (CJP's `sell_value()` rule) is applied when a session is priced, so a later change of the production price never rewrites an earlier hour. Only measured prices of complete hours are stored, like the buy prices. CJP has no sell price history to read back, so existing sessions cannot be priced |

A session whose span lacks a stored buy or sell price for any hour is left out and counted; no price is ever
filled in (the buy price may come from the price sensor's recorded statistics). The card shows how many sessions were left out and why (public charging, still charging, an
unreadable data such as an end time, no solar energy, no stored solar energy (an older session, recorded before the solar energy was stored as energy), not
priced in time, a missing buy or sell price). Because sessions and prices are only recorded from the first run, an
existing installation shows no result at first: it fills as new solar sessions are recorded. It is an estimate,
not a guaranteed or actual saving.

### Fixed monthly charging price

<details markdown="1">
<summary>Screenshot</summary>

<p align="center"><img src="images/what-if-fixed-monthly-price.png" alt="Fixed monthly charging price: the price, the recorded cost against the subscription per month and the graph" width="760"></p>

</details>

Enter a fixed monthly charging price on the What-if view to compare it with the cost recorded in CJP's
charging history. A value of 0 disables the comparison. Only completed calendar months with recorded costs
are compared; the current month is shown as incomplete and is not extrapolated.

The difference is **recorded charging cost minus the fixed price**, so a positive difference means the
subscription would have been cheaper. Solar and home-battery energy keep the same economic value used by
CJP's charging history. This is therefore a comparison with CJP's recorded charging cost, not necessarily
the cash amount on the electricity bill. Missing months are not treated as zero-cost months, and the total
states exactly how many recorded, completed months it covers. The price belongs to this CJP car entry; do
not set the full price on several cars when one subscription covers them together.
Only sessions present in CJP's charging history are included, also [older charges you imported](history-csv.md). Missing older or public-charging history can
therefore understate a month's recorded cost.

## Editing the dashboard

You can edit the dashboard like any other (**Edit**, or **⋮ → Raw configuration editor** to copy it). Once
you save your changes, your version is kept, and dashboard changes in later updates of the integration no
longer show up. Press **Reset dashboard** (on the integration's device, administrators only) to throw your changes
away and go back to the generated dashboard.

## Using the cards on your own dashboard

The cards of the generated dashboard can be added to any dashboard of your own. The chart card and the status card are in the card
picker (**Edit → Add card**, search for "Cable Juice Planner"); the others are added with their type (`custom:cjp-heading-card` and so on). Every card has a
visual editor, so no YAML is needed.

- **Chart card** (`custom:cjp-chart-card`): choose the chart under **Chart**. It finds the integration's sensor by itself; with
  several cars choose the sensor of the one you want. **Title**, **Period** (for example `24h`, `7d`, `400d`), **Height**,
  **Numbers on a click on a column**, **Zoom buttons** and **Effects** are optional. A chart that is the same as on the generated
  dashboard differs in a few things: the texts follow the language of Home Assistant, the plan charts reach as far as the plan does,
  and the price unit is Home Assistant's currency until you give one. Some charts take extra settings, each only for the charts that use it:
  **Price sensor** (the buy price of your price integration; the price chart cannot be drawn without it), **Price unit** (for
  example `kr`; empty uses Home Assistant's currency),
  **Solar forecast** (Solcast's sensor for today; empty uses Solcast's default names, if they exist), **Battery level** (a sensor, or the simulated or virtual battery level number), **Charger power** and **Outdoor temperature** (the "you are here"
  markers; empty leaves the marker out) and **With refund** (turn it on when the integration has a refund: the chart then says the buy prices are less the refund; the card cannot see it itself).
  A chart that cannot be drawn says in the card what is missing.
  Some charts also come in parts for a page that needs one: **Electricity prices only**, **Solar forecast** and **Prices and charging plan** (the price chart without the solar forecast), and the battery chart as **Battery level and charging** and **Driving per day**.
- **status card**, **heading card**, **markdown card** and **progress card** have visual editors too.
- In YAML a chart card is `type: custom:cjp-chart-card` with `preset: <name>` and, if you want, `entity:` and the options above. Open
  **Show code editor** after choosing a chart in the visual editor to see its name. A chart card with `series` of its own (the
  ApexCharts-style config) still works and is edited in YAML.

Your own dashboard and a saved copy of the generated dashboard are not changed by this: the generated dashboard keeps using its own
full chart configs.
