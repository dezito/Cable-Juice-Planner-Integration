# Features and charging rules

[← Back to the README](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/README.md). The README has the short list; this page has all of it. For what is behind each rule, see the pages under *Charging rules* in the [documentation index](README.md).

## Charging rules

- **[☀️ Solar surplus charging](rules/solar.md)**
  - The car is charged with the solar panels' surplus production. It can use the whole hour's surplus, even if
    charging only starts later in the hour.
  - Can also be set to X minutes back. With e.g. 15 min the hour is split into four
    (13:00, 13:15, 13:30 and 13:45), and the surplus is used in those intervals.
  - [Limits the switching between 1 and 3 phases](rules/solar.md#limiting-the-switching-between-1-and-3-phases),
    which can strain the charger and the car: 3 phases only when the surplus lasts, back to 1 phase at once
    (a switch, on by default).
  - [Limits solar starts and stops](rules/solar.md#limiting-starts-and-stops): waits before a stop (which can
    buy a little grid power) and before the start after it (a switch, on by default).
  - [Looks for solar power the inverter holds back](rules/solar.md#looking-for-solar-power-the-inverter-holds-back):
    for a system that limits its export (zero export or a cap). It lets the car charge at the lowest step to see
    whether the production follows, and then tries one step higher at a time. A failed test buys a little power, at
    most 0.5 kWh a day (a setup option, off by default; with BattMind installed its option decides).
- **[🏢 Work Plan charging](rules/workplan.md)**
  - Set the number of kilometres, departure, arrival and preheating per workday. The integration finds the
    cheapest times to charge and preheats the car for departure, if selected.
  - When the car is away on a workday and hasn't come home yet, only the way back (half the distance) is
    left for that day.
  - The km per weekday can be [learned](learn-distance.md) from the odometer.
- **[🧠 Foresighted AI charging](rules/foresighted-ai.md)** (the default charging method)
  - Charges what the rules you have switched on need, in the cheapest hours before each departure, and looks several
    days ahead. "AI" here means price forecasts and statistics from your own data: it is not a language model, and
    nothing is sent out.
- **[🎯 Smart](rules/smart.md)**
  - Charges to the **EV max recommended charging limit** in the cheapest hours with a price before the next departure:
    the work plan's departure on work days, 07:00 on days without work, or an earlier trip. Tomorrow's hours not yet published come from the price
    provider's forecast.
- **[📅 Optimal weekly charging](rules/weekly.md)**
  - Set how many kilometres you typically drive per day. Every day, enough is always charged for that
    distance plus the daily minimum, in the day's cheapest hours. The rest up to the **EV max
    recommended charging limit** (e.g. 90 %) is only charged in the week's cheapest hours (the cheapest 30 %), and
    only if the next 24 hours aren't clearly cheaper.
- **[🧳 Trip](rules/trip.md):** charge to a percentage or to a number of km before a departure, optionally with preheating
- **[🔗 Fewer charging blocks](rules/fewer-blocks.md)** (off by default): collects the charging in fewer, longer blocks;
  you set how much more the plan may cost per charge
- **[🔕 Quiet hours](rules/quiet-hours.md)** (off by default): nothing is charged from the grid between two times of day. A departure
  that would be missed may use as few of them as it takes, the cheapest first (a switch, on by default)
- **[👆 Chosen hours](rules/quiet-hours.md#chosen-hours):** charge in a single hour of the plan whatever the price, or keep it free of
  charging from the grid, on the dashboard or with the action `choose_hours`; the rest of the plan is worked out around it
- **[🔌 Manual charging](rules/manual-forced.md)** (e.g. guests), optionally on solar surplus only
- **[🪫 Forced charging below the daily battery level](rules/manual-forced.md#-forced-charging-below-the-daily-battery-level)** (up to e.g. 30 %), but not in the most expensive hours
- **[💸 Cheap and very cheap power](rules/cheap-power.md):** charge higher (e.g. 70 % / 90 %) when the power is cheap or extra cheap –
  together with Optimal weekly charging, or on its own with **Charge on cheap power**
- **[💯 Full charge every X days](rules/full-charge.md):** for LFP batteries that need a periodic 100% charge for battery-management-system calibration, following the car maker's guidance. CJP targets 100%. If charging stops at 99% and remains inactive for 30 minutes, CJP counts it as complete and stops retrying the final percentage.

> [!NOTE]
> With all charging rules turned off, [Foresighted AI charging](rules/foresighted-ai.md) still charges for the typical daily distance, as long as *Driving on days off* is on. To charge nothing, choose the charging method *Do not charge*; *Always charge* charges as soon as the car is plugged in.

## Features

- **EV integration or virtual EV:** without a car in Home Assistant you enter the
  battery level yourself when the cable is plugged in. For a car integration that updates the battery level
  slowly, it can be [simulated from the charger's meter](cookbook.md#car-integration-that-updates-slowly)
  while charging
- **Solar and a solar forecast (optional):** surplus now, and the forecast ahead from one of these, and/or own history:
  - [Solcast PV Forecast](https://github.com/BJReplay/ha-solcast-solar): hourly, for the day sensors you enable; the
    only one drawn in the dashboard's price charts
  - [Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar/): built into Home Assistant; adds up the
    roof planes of a solar source in the Energy dashboard; the free plan covers today and tomorrow
  - [Helios Forecast](https://github.com/ReikanYsora/Helios-Forecast): learns your roof from your production
  - Own history: the weather forecast and your stored production per weather type, without a forecast integration and
    for the hours a forecast does not cover
  - So far only Solcast is [confirmed with real data](tested-integrations.md)
- **Home battery (optional):** charge the home battery to a certain level first, and charge the car from
  the home battery above a minimum
- **Multiple cars on the same main fuse:** [load balancing](load-balancing.md) with priority and phase order,
  and chargers sharing one circuit limit (e.g. an Easee master); an optional lower limit while the grid is gone
  ([island operation](load-balancing.md#island-operation)); the setup suggests the main meter's L1/L2/L3 sensors when it is clear
  [which ones they are](load-balancing.md#which-fuse-and-which-sensors)
- **House consumption** is estimated from own history (excluding car, home battery and ignored consumers)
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
    What each one needs for a sell price is under [Prices](getting-started.md#prices)
- **Realistic consumption** based on the driving pattern: driving efficiency, km/kWh, Wh/km and estimated range
- **[Public charging](public-charging.md)** (with EV integration and location)
  - a charge away from home is detected automatically: time, battery level at start and end, and percentage added
  - you get a notification, enter the total price, and the charge is added to the history and the economy
  - waiting sessions are remembered across restarts, and charges can also be added with a service
- **Departure notifications:** a push notification when the car will not be ready for the next departure (too few
  hours left, the need is above the charge limit, or [quiet or skipped hours](rules/quiet-hours.md) keep the car short), and also while it charges: the car's own charge limit is too
  low (already at plug-in when the charger automation does not set it), the car stops charging below the need (with
  a car integration), or it charges so slowly that the departure is missed (for a virtual EV only when it is clearly slower than its learned charging curve and its usual end). And a reminder to plug in when the charging planned for the departure starts while the car is home and
  unplugged. Each departure gets each notification once, also across a restart; it can be turned off under
  *Notifications*
- **More push notifications**, each with its own switch under *Notifications*: the charger does not respond before a
  departure, cheap power while the car is home and not plugged in, manual charging in one of the day's most
  expensive hours, a monthly summary (kWh, cost, the saving compared with daily charging and the charges that were not the usual ones: trip, manual, without a rule ...), load balancing that
  stopped or lowered the charging, a battery that has stood full for long, a car level that does not move while the charger gives energy, one live notification of the charging that is removed when it is done or the cable is unplugged (iPhone Live Activity, Android Live Update), and a charging loss that rose against 3–6
  months back (and against the same months a year earlier, when they have enough measurements). Each is sent once per event, also across a restart (the live notification of the charging is updated in place and sent again after a restart)
- **[Charging loss](charging-loss.md)**
  - **measured continuously** from the charger's kWh meter and the car's battery level, also back in Home
    Assistant's history – no full charge needed
  - per charging power (< 2,5 kW, 2,5-4 kW, 4-7 kW, > 7 kW), so the model can tell the car's fixed use from the
    charger's loss – a low power (solar on 1 phase) loses the most
  - **Use measured charging loss:** the plan uses the measured loss per hour at that hour's power instead of the
    configured one
  - a one-time measurement from low to full is still possible
- **Learned charging power by battery level:** the plan can use stable measurements by battery level and phase to account for
  lower charging power at higher battery levels, also without a car integration (from finished charges, with a 10 % safety
  margin on the power); see [Analysis](dashboard-analysis.md#charging-power-by-battery-level)
- **[Learn driving distance](learn-distance.md)**
  - the odometer is read every evening (missed evenings come from Home Assistant's statistics or history),
    and from the last 8 weeks CJP suggests the **km per workday** in the work plan
    (the median per weekday) and the **typical daily distance** (75th percentile of all days)
  - the suggestions are always shown, and with **Learn driving distance** on, the plan uses the higher of the
    entered and the learned km – the entered numbers are not changed
  - a **day without work** uses the learned distance of its own weekday, so weekends are not planned like
    work days
  - *Driving on days off* can be turned off, so no driving is counted on days without work
  - the analysis shows entered against learned distance per weekday
- **[Learn departure and homecoming](learn-departure.md)**
  - from when the car is unplugged and plugged in at the charger, CJP suggests the **departure** (25th percentile of the first
    unplug on a workday between 04:00 and 12:00, rounded down to 15 minutes) and the **homecoming** (75th percentile of the
    plug-in the same day, rounded up) per weekday from the last 8 weeks, at least 3 days per weekday
  - the suggestions are always shown, and with **Learn departure and homecoming** on, the plan uses the earlier of the
    entered and the learned departure and the later of the entered and the learned homecoming – the entered times are not changed
- **[Adjust driving efficiency to temperature](temperature-efficiency.md)**
  - from the drives against the outdoor temperature, the plan uses the km/kWh at the forecast temperature of each planned
    drive (work day, trip, the rest of the day), based on the learned km/kWh and never above it
- **[Analysis](dashboard-analysis.md#analysis)**
  - economy per month: kWh per source (grid, solar, home battery, public), cost and price/km
  - saved compared with daily charging, and a score for how close the price came to the lowest possible (connections charged from the grid alone)
  - recorded charging cost compared with an optional fixed monthly all-inclusive charging price
  - driving efficiency against the outdoor temperature (how much more the car uses at 0 °C)
  - whether the car was ready at each work plan departure
  - planned the evening before against actually charged
  - the price forecast against the real prices per day ahead: the error, and how often it found the cheapest hours
  - the error of each forecast type (EMA, trend, average) for the house consumption and the car's km/kWh, against the actual values, and why another type is suggested when it is more accurate; optionally the most accurate type is chosen automatically
  - battery capacity over time, charging loss by power and learned charging power by battery level
- **kWh charged by solar**
- **Very detailed charging history**, which can be [exported to a spreadsheet, and older charges imported from another system](history-csv.md)
  - each charge: time, charging reason, percentage, kWh, price and price/kWh
  - for a company car, [a monthly report](company-car.md) of the charges at home with the reimbursement per kWh
  - the charge going on: kWh, cost, average price, solar share and expected end [so far](how-it-works.md#this-charge-so-far)
  - per month: km, kWh, share from solar, price and price/kWh
  - split between day and night
  - public charging
- **One sensor for everything that needs attention:** on while something is wrong (a plan that fails, a charger or a sensor that is gone,
  missing prices, a repair), with what it is and since when, for the dashboard and your own notification. See
  [the list](faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention)
- **Overviews:** last drive's efficiency, costs for the current battery level,
  charging overview, departure plan with an estimate of what the other charging method would plan, and solar surplus forecast
- **Fail-safe:** CJP stores the prices in its own [price database](how-it-works.md#prices) and fills hours
  without a price from it, and the blueprint charges at a fixed current if the integration stops. See
  [When something goes wrong](how-it-works.md#when-something-goes-wrong)
- **The charger's sensors filled in from its device:** pick the charger in the setup, and the sensors that are [certain](getting-started.md#charger)
  are suggested (Easee, Peblar, Tesla Wall Connector, OpenEVSE, Wallbox, Ohme and others)
- **[Ready-made dashboard](dashboard-analysis.md)** in the sidebar, one per car, built from your setup
  - **Overview:** battery level forecast, prices with solar and the charging plan, status, this charge so far, trip, manual charging and history
  - **Settings:** grouped as charging rules; car, learning and forecasts; and test, checks and help – one section per topic, each with "Read more"
  - **Analysis:** the analysis above plus the history of battery, charge limit, driving efficiency and solar
- **Languages:** Danish, English, German, Polish, Ukrainian, Dutch, Swedish, Norwegian (Bokmål), French, Finnish, Spanish and Italian
- **Does not run in Home Assistant's main thread:** all calculations run in the integration's own
  worker thread, so Home Assistant isn't blocked while the plan is calculated

## Screenshots

| Battery level costs and charging overview | Departure plan | Charging history |
| --- | --- | --- |
| ![Battery level costs and charging overview](images/battery-level-costs-and-charging-overview.png) | ![Departure plan for the workdays](images/departure-plan.png) | ![Charging history](images/charging-history.png) |

| Economy | Driving and temperature |
| --- | --- |
| ![Economy per month compared with daily charging](images/economy.png) | ![km/kWh against the outdoor temperature](images/driving-and-temperature.png) |
