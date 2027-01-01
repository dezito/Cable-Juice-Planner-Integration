# How CJP plans

This page explains the model behind the decisions. Read it when the car charges at a time you didn't expect.

## The loop

Every few minutes (the **interval**, default 5 min) CJP:

1. reads the car's battery level, the charger, the prices, the consumption history, the solar forecast
   and the settings
2. recalculates the plan for today and the next 7 days – only when something it depends on has changed
3. decides what the charger should do **right now** and publishes it on the
   [action entities](charger-control.md#the-action-entities)

The plan is shown on the dashboard, with a reason for every charge hour and the expected battery level at
each departure.

<p align="center">
  <img src="images/how-cjp-works.svg" alt="How CJP plans a charge in ten steps: reads, prepares the data, learns, plans, dashboard, decides, publishes, blueprints, charger and car, and the safety nets" width="100%">
</p>

CJP never controls the charger itself: the included [blueprints](charger-control.md#the-blueprints) (one for the
charger, one for the car), or your own automations, do what the [action entities](charger-control.md#the-action-entities)
say. The order in which the action for right now is chosen is under [From plan to action](#from-plan-to-action).

## What goes into the plan

### The car's need

- **Work plan:** the km per workday, converted to battery % with the car's real consumption, plus the
  **min. daily battery level** at homecoming. See [Work plan](rules/workplan.md).
- **Days without work (every day without a work plan):** the **typical daily distance**, in every charging method, or no
  driving at all with *Driving on days off* turned off. See
  [Smart](rules/smart.md) and [Optimal weekly charging](rules/weekly.md).
- **Trips:** a percentage or a number of km. See [Trip](rules/trip.md).

### The charging method

The *Charging method* (**Settings → Charging method**) decides how the plan charges:
[Foresighted AI charging](rules/foresighted-ai.md) (the default: what the rules need, in the cheapest hours before each
departure), [Smart](rules/smart.md) (to the max recommended level before the next departure) or
[Optimal weekly charging](rules/weekly.md) (the daily need every day, the rest in the week's cheapest hours). The
departure plan on the dashboard compares it with another method as an estimate.

### Real consumption

CJP measures every drive (from unplugging to plugging in): km, battery % used and the outdoor temperature.
From that it knows the car's **driving efficiency**, km/kWh and the realistic range – so "50 km" means the
battery % the car really uses, also in winter. With [*Adjust driving efficiency to temperature*](temperature-efficiency.md)
on, the plan also moves the learned km/kWh to the forecast outdoor temperature of each planned drive when that is
colder – never above the learned value.

### Solar surplus

With solar panels, the plan uses the forecast **surplus** (production minus the house's consumption) from
the solar forecast integration (Solcast, Forecast.Solar or Helios Forecast) and/or CJP's own history per weather
type. With both, the forecast integration counts 75 % and the history 25 %; when the history has no measurement for
the hour and weather type (e.g. on a new installation), the forecast integration is used alone. An hour with neither
counts as no sun. The surplus the car can use is subtracted from what has to be bought, and in a planned hour with a
surplus the plan books only what the surplus leaves of the charger's power. See
[Solar surplus charging](rules/solar.md#in-the-plan).

The house's consumption per hour comes from CJP's own history of measured hours (the *power values*, 56 days = 8 weeks
by default) with the selected forecast type. An hour is predicted from the same weekday (a Saturday from earlier
Saturdays) once the history has at least 4 measurements of that hour on that weekday; until then from every day. At
every start the days the history lacks are filled from Home Assistant's long-term statistics: the hourly mean of the
house consumption, the ignored consumers, the home battery flow, the charger, the chargers of the cars ahead on their
own meter and the solar production, read in W by the unit they were recorded in. An hour where one of them has no
statistics is not filled (a charger of another car that CJP leaves out by itself is skipped when it has no statistics
at all), a charger's most never stands in for a missing mean, and the hour now is never filled. So a new installation
uses the house's own consumption at once. Not filled either: an hour where the house without the ignored consumers and
the car comes out below 0 (the settings do not fit the sensors), and, when the house sensor includes neither the home
battery's charging nor its discharging, an hour the battery both charged and discharged (its hourly mean is only the
difference). The forecast of an hour is never below 0, also when a falling trend points there.

Solcast gives the production per hour in the `detailedHourly` attribute of its day sensors. Forecast.Solar and Helios
Forecast are read from the forecast they give the Energy dashboard (energy per period, keyed by time), turned into
the same hourly rows:

- Helios Forecast keys a value by the **start** of its hour. Forecast.Solar (its periods run between the sunrise, the
  whole hours and the sunset) keys a value by the **end** of its period before Home Assistant 2026.11 and by the
  **start** from 2026.11; CJP reads it the way your Home Assistant gives it. The first value (before 2026.11) or
  the last one (from 2026.11) has no known start or end and is not used.
- The energy of a period is spread over the time it covers and added up per hour of the Home Assistant time zone. On
  the day the clocks go back, the hour that occurs twice gets the energy of both; the hour skipped in spring gets none.
- Only hours the forecast covers completely are used. A missing hour, a value that is not a number or is negative,
  and a partly covered hour at either end of the forecast are not counted as a forecast of 0: they are planned from
  the weather forecast and the stored solar history, and an hour with neither counts as no sun. The hours are kept by
  their time, so a missing hour never moves another one. Values more than a day old or more than 16 days ahead are
  ignored.
- Forecast.Solar has one entry per roof plane. The planes listed together with the selected one as the forecast of a
  solar source in the Energy dashboard are added up, only for the hours every plane covers; a plane that is not
  loaded means no forecast until it is.
- How old the forecast is, is not checked (as with Solcast). See
  [Forecast.Solar or Helios Forecast](getting-started.md#forecastsolar-or-helios-forecast).

### Prices

Buy prices per hour (or 15 minutes) from Energi Data Service, Strømligning, Energy Price Forecast and/or a spot forecast
integration, and sell prices for the solar surplus.

**Two price integrations with different intervals.** The providers can have different interval lengths
(Strømligning's buy price is hourly, Energi Data Service's is every 15 minutes). CJP puts all prices on one common
interval: the finest one they all fit on (the greatest common divisor of the interval lengths, for example 15 minutes
for hourly plus 15 minute prices, 5 minutes for 10 plus 15 minute prices). A price that covers a longer interval is
repeated over every slot of it, and each slot gets the price of the first provider that has one (Strømligning before
Energi Data Service, real prices before forecasts). So an hourly price covers its whole hour: it is never mixed with
the other provider's quarters inside that hour. The plan is made per slot, but the overview and the charging history
still show hours or longer stretches as one window (for example 03:00-03:52).
A price missing from a feed (for example one that is not a number) is a gap in the combined prices: the price before
it is not repeated over it, and the next price integration fills it. The price history only fills an hour that has no
price at all, and the planner reads a slot without a price as running to the next one.

**Refund:** every bought kWh gets the *Refund*, a sold kWh never does. The plan, its price limits and planned costs, the
notifications, the price chart and the table of hours filled from the price history all use the **buy price less the
*Refund***, on both sides of every comparison. It can be below 0. The prices of your price integration stay as they are.
The history keeps buy prices without the *Refund*; a price read from it as a price of a future hour gets the *Refund* set
now added back first, so it is treated like the other prices. After you change the *Refund* such a price is off by the
difference until newer days have replaced the kept ones.

**Booking per slot:** when the prices differ within the booked time, the charging history prices what the car charged
in every price slot at that slot's price, weighted by how much it charged in it: grid energy at the buy price less the
*Refund*, solar at what it could have been sold for. The kWh from the grid, the sun and the home battery are split the
same way. A slot without a price in the price list (like the minute before midnight) takes the price of its hour from
the price history. With one price in that time, or when a slot lacks a sensor reading or any price, the whole of it is
priced as one, at the price of the moment of booking. The sensor *kwh_cost_price* shows the price of now.

**A changed kWh meter:** when the charger's kWh meter setting names another sensor (a new charger, a replaced meter), counting starts again from the first reading of that sensor, once CJP can read it. Until then (the new sensor has neither a state nor a value in its history) nothing is booked and no session is completed; a state, or else the last value in its history, is the first reading. The change is noticed when CJP starts (after the reload that follows the setting, or a restart), and it is kept, so a restart before the first new charge does not lose it. Renaming the sensor's entity id and choosing the new id is not a change, as long as Home Assistant knows it as the same sensor (it has a unique id): the count goes on. Choosing another sensor of the same charger is a change: the energy between the last entry and the change is not counted. Entries already in the history are not changed, and no value of the old meter is subtracted from the new one. A charging session that is open at the change counts from the new reading. A running charging-loss measurement is stopped and switched off (turn it on again to measure), the virtual battery level counted from the old meter starts again, and the waiting measurements of a virtual EV's charging curve are dropped. Another device that takes exactly the same entity id is not detected.

**The unit of the kWh meter:** the charger's kWh meter and its lifetime meter are read in the unit Home Assistant gives them (Wh, kWh, MWh or another energy unit) and counted in kWh. Without a unit they are read as kWh, and other ways to write kWh and Wh (kW·h, кВт·ч) are known too; a meter in a unit that is no energy is not read, nothing is booked from it, and a repair names it. When its unit is right again within a day, what it counted meanwhile is booked. After more than a day the count starts again from its reading: when that energy was charged, and at what price, is not known any more. When the meter changes its unit and its value changes with it (10000 Wh becomes 10 kWh), the count goes on, also during a charge. A meter that loses its unit is still read in the unit it had, unless its value shows that it is in kWh now. A repair lists it (as *Wh?*) until it has a unit again, because a meter that starts over in kWh at the same time cannot be told apart and would be counted 1000 times too low. When the unit changes but the number goes on as it was (a unit that was wrong or missing and is corrected), counting starts again from that reading, as for a changed kWh meter: the difference is no charging. If the meter is unavailable or shows 0 when its unit has changed, nothing is booked until it gives another value.

Earlier versions read the meter as kWh whatever its unit, so a meter in Wh was booked 1000 times too high. After the update the count goes on in kWh from the end of the newest closed entry, and a charge that is open goes on. Entries already in the history are not changed by themselves: a repair under *Settings → System → Repairs* shows them and corrects them, with everything calculated from them, when you confirm it. [Read more](faq-troubleshooting.md#old-charges-are-1000-times-too-high). When and how much the plan charges, and the measured charging loss, do not depend on them.

**Charging that no session booked:** a car or charger that starts charging by itself (for example at the plug-in) and is
stopped within minutes has no session of its own, and the charger's kWh meter can lag behind the last session. What the
meter shows after the newest entry of the history is booked as an entry of its own, at the time and at the price of the
slots it was charged in (found from the charger's power, as in *Booking per slot*), once the charger's power has been
idle for a few minutes, at the start of a session (not when it starts within 2 minutes of the last entry, like the next
planned hour: those seconds stay in that session) and at the unplug. It is marked ⚠️ (charging without a rule),
and it is placed in the connection it belongs to, so the monthly economy counts it. Charging that goes on from the last
entry (its stop reached the charger late) keeps the type of that entry. So it is no longer booked inside the next session,
often at a cheaper price. Exceptions, so that nothing is booked on a guess:
- the power shows no charging (a charger's standby, under its voltage in W, is none) in the time since the last entry: the
  energy is the tail of that entry (the meter was behind), has its type and costs what that entry cost per kWh, only when
  it is at most 3 kWh, the entry ended within the hour, and it is no public charge and was not booked at 0;
- the power or a price can't be read: the highest buy price of that time (the price list, and the price history for the
  hours the list does not have), less the *Refund*; no price at all books nothing. A stretch the price list does not cover is
  priced hour by hour from the price history, never the whole of it at the price of the first hour;
- the meter shows much more than the power explains, or went back: nothing is booked, and the energy stays in the next
  session as before;
- a [charger test](charger-control.md#test-your-charger-automation) and the hour after it: what the test charged is never
  booked, neither as an entry of its own nor inside the next session (it is missing from the history, as the test's result
  says); charging after it is booked from where the test left the meter. This is kept in memory only, so a restart of Home
  Assistant in that hour books it as charging without a rule.

Earlier history and the comparisons already made are not changed. A meter that updates slowly (for example Easee's) lets
the last kWh of an hour be booked in the next hour: make a *Riemann sum integral* of the power sensor and use it as the
kWh meter (see [Getting started](getting-started.md)).

Price timestamps mark the start of each interval. CJP supports different interval lengths in the same hour:
each price applies until the next timestamp, up to the end of that hour. After a longer gap, CJP limits the
last interval to the previous interval's duration (at most one hour), leaving the rest uncovered rather than
extending a price. A partially covered hour remains usable, and its charging capacity is limited to the time
covered by prices. The four most expensive hours and the average of the 15 cheapest hours are still calculated
per hour; interval prices are combined into duration-weighted hourly averages for those comparisons.

**Sell price:** the spot price less what selling a kWh costs. Every tariff, tax and surcharge in the sell
price is subtracted first, then the *Sell fee* (*Refund and fees* in the settings: what the buyer of your electricity charges for buying it) plus Energinet's net tariff
and system tariff. A sell sensor from Energi Data Service without tariffs is already the spot price, so its
net and system tariff come from the buy sensor. Energy Price Forecast has no tariffs in its prices: the sell price is
the price of its sell sensor (the wholesale price, required: the retail price is higher than what a sale pays) less the sell fee.

**Energi Data Service tariffs that are lost.** Each price sensor is compared with its last good read: the published prices of today and
tomorrow of the last read whose tariffs were complete and not judged lost. The good read is kept in memory only: it is never stored,
and a price trial never writes it. A sensor without the tariffs attribute is read as before. Then:

- Hourly tariffs empty (the grid tariff is missing): EDS adds no tariffs to the price at all, whatever the additional tariffs show. The
  prices of the good read are used; without one, the last complete tariffs kept for the sensor (up to 31 days old) are added.
- Hourly tariffs there, additional tariffs missing, no good read: the hours have no price, because nothing tells which tariffs are in it.
- A read whose prices lack a category of tariffs (all, only the grid tariff, or only the fixed tariffs) compared with the good read: the
  hours are corrected by the good read's amount of that category. Every compared hour of today must fit it. The tolerance follows the
  decimals the prices are rounded to (4 units of the last decimal); the amount must be at least twice the tolerance on average, and at
  least 4 hours must be compared.
- A drop of a complete read that lasts more than 24 hours is accepted as the real price, with one log line. A lost read older than 24
  hours is no longer judged: the kept day (or no price, as above) applies.
- Tariffs back: the next read uses them.
- A corrected hour is never stored as a published price. The good read's own prices are real prices, not corrected ones.

Limits: while Energi Data Service is fetching, its tariffs can look complete although the prices lack them. CJP then uses the too low
prices until the fetch ends if it has no good read to compare with: after a reload of CJP during the fetch, or when a new day has no hour
in common with the good read. The same can happen on a day when the tariffs change (1 January, for example), because the new prices are then
compared with the old tariffs. An own EDS cost template that uses the tariffs is not covered either.

**Spot forecast integrations** (Spot Forecast, Elprisprognos, Wattcast) give a wholesale price: the buy price is the spot price ×
(1 + VAT) + surcharge, both from the fee page with no default (without them there are no prices), and the sell price is the
spot price less the sell fee (Wattcast's ct/kWh is read as euro). The published prices are real; the forecast follows them
from tomorrow on, and today's hours without a published price are not planned. The recorded state of these sensors is not used.

**Providers of your own published prices** (EPEX Spot, GE-Spot, Octopus Energy, Nord Pool) give the buy price of the sensor as it is (the
VAT, surcharge and fees are the user's, set in the integration); the sell price is the wholesale price of a second sensor, a field of the
same sensor (GE-Spot) or the export rates (Octopus Energy), less the sell fee, and 0 less the fee for Octopus without an export tariff.
They give today and tomorrow, no forecast, and stand before the estimating providers: a provider with a forecast fills the days after. An hourly
price is repeated over the quarters of the hour when another provider has 15-minute prices (one common interval for the whole plan), so the
quarters of a later provider never fill a slot of it.

**A market without published prices** (Energy Price Forecast in Finland, Great Britain, SE1/SE2 and others) needs
the own price source of Energy Price Forecast (a Nord Pool or ENTSO-e sensor), which gives it published prices from
midnight: with only a forecast, today has no price before the present, so the price page refuses the sensor, and an existing setup gets a repair when a sensor has had only a forecast for at least an hour (it goes by itself when published prices are back). A
forecast never fills a slot that has a real price, also not one of another provider with other periods, and only
real prices are stored in the price history.

**Forecast prices** (e.g. Carnot) get a small adder of 0.033 kr per day ahead, so the plan prefers known
prices: a forecast buy price is raised and a forecast sell price lowered (a sale is worth less; with a
[fixed solar sell price](rules/solar.md#fixed-solar-sell-price) the hourly price is raised instead, as the
sale is worth fixed price − hourly price). With the switch *Correct the price forecast* on (default, *Settings → Forecasts*), they are also corrected with how far off the
forecast was the last 30 days for that day ahead: if the forecast 2 days ahead was 0.15 kr too high on
average, the plan subtracts 0.15 kr. A day ahead is only corrected after 7 days of measurements, and by at
most ±0.50 kr. The [price forecast analysis](dashboard-analysis.md#price-forecast) shows the measurements
and the correction used.

**Prices in another currency.** The amounts above (and a few small limits, such as the smallest saving that
gives a score) are chosen for Danish kroner. When a car is set up, and again each time its options are saved,
CJP reads the unit of the price sensor (e.g. `EUR/kWh`) and stores a *price scale*, so these amounts follow the
currency: with euro prices the adder is about 0.0045 € per day and the correction limit about ±0.07 €, and
prices are rounded to 3 decimals instead of 2. Your own settings are never changed: only the *Sell fee*
suggested for a new car follows the currency (an import or a restored backup keeps its fee), so after changing
to prices in another currency, check the *Sell fee*. A sensor without a known unit
leaves the scale as it is (kroner for a new car), and Home Assistant's own currency setting is not used for
this. The price pages of Energi Data Service, Energy Price Forecast and the spot forecast integrations refuse a sensor in cents or pence (Wattcast gives ct/kWh and is read as euro) (and Energi Data Service, Spot Forecast, Elprisprognos, EPEX Spot, GE-Spot and Nord Pool one per MWh or Wh, Energy Price Forecast one per Wh; Energy Price Forecast converts a price per MWh to kWh). A sensor that gets such a unit after the setup gives no prices (the planner uses the stored prices instead and the charging is booked at the stored price of the hour, not at 0, a repair names the sensor, and its recorded history is left out of the what-if). The forecast sensor of Wattcast says its unit too (`forecast_unit`): in another unit than ct/kWh it gives no prices, with a warning in the log and no repair. Every
price sensor must be in the same currency (a backup provider in another currency is refused). The rates are rough: they only set the size of the limits, no price is ever converted between currencies. Currencies worth
much less than a krone (CZK, HUF, ISK, UAH) are recognised by their code or symbol (`HUF/kWh`, `Ft/kWh`); `kr/kWh` is always kroner (DKK), also in Iceland, so ISK needs its code (`ISK/kWh`). The amounts you
enter yourself (fees, the fixed sell price, *Cost of public charging*, the monthly price) are never scaled and their limits are high
enough for them. JPY, KRW, IDR, VND, RSD, MKD, ALL, TRY and MDL are recognised too (by their code, and ₩, ₫, ₺ by their symbol),
with rough scales of 2.6 to 3600. Other currencies not in the table keep the scale of kroner (1.0): the planner's money limits are
then those of kroner, but the amounts you enter yourself still work. An entry made before keeps its scale (1.0) until its options are saved once.

<p align="center">
  <img src="images/settings-advanced.png" alt="The forecast settings: forecast type, choose the forecast type automatically and correct the price forecast" width="380">
</p>

CJP also keeps its **own price database**: every day the prices from the price integration are stored per
hour of the day and weekday (only real prices – never the estimates below). It is used when prices are
missing:

- **Hours without a price:** every hour of the plan (today + 7 days) that the price integration has no
  price for gets the forecast of the same hour and weekday from the database. Without a price forecast
  (e.g. Carnot), the published prices usually end tomorrow at midnight, and the rest of the week uses the
  database.
- **The price integration is offline:** the last prices are kept for 2 hours. After that CJP plans the next
  7 days with prices from the database, so charging keeps working until the integration is back.

The hours with prices from the database are listed under *Using offline prices for some hours* in the
overview. The database is part of the [backup](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/README.md#backup-export-and-import-of-data).

### This charge so far

`sensor.cjp_<prefix>_this_charge` shows the kWh of the charge that is going on, with its cost, average
price, solar share and battery percent as attributes, and the overview shows it above the plan.

- **It starts** with the first power after the plug-in (the history leaves out 0.1 kWh or less, and so does the sensor). Waiting
  for a cheap hour with the cable in is not a charge yet.
- **It goes on** over pauses, midnight and a restart of Home Assistant. `status` is `charging`, or `waiting` in a pause.
- **It ends** when the cable is taken out, when another car takes a shared charger over, or when nothing was charged for 12 hours
  with the cable in: what is charged after that is a new charge. A guest's charge and the car's own are never one.
- **How the unplug is seen:** from the charger's status. Some chargers do not say it for certain (OCPP `Available`, go-e `idle`), so
  while the status does not show a car plugged in, CJP also uses the cable or charge port sensor, and the car's location when it is
  not at home. With none of them set up for such a charger, two charges less than 12 hours apart are shown as one, also with a drive
  between them. The odometer is not used: it is often updated late, in the middle of a charge.
- **After it** the numbers stay, with the status `finished` and the time it ended, until the next charge starts. The status is
  `finished` with the cable in too, once the car is done and nothing more is planned within 12 hours.

The numbers are the sum of the charge's entries in the charging history, and of the session going on, counted from the kWh meter
and priced in the same way as when it is booked. So they agree with the history when the charge ends. Kilowatt-hours without a
known price are shown by themselves (`kwh_without_price`) and are not in the cost or the average price, never counted as free. When
the kWh meter cannot be read, the last numbers stay and `incomplete` is on; without any, the sensor is unknown. `expected_end` is
the last planned hour of this charge; in the hour that runs it follows what is left of the planned kWh. It is empty when the plan
does not decide (*Always charge* or manual charging), and when the planned kWh are in. The sensor is
updated with every calculation (*Interval*), and when the charger, the cable or a setting changes. The history merges a day's entries
after 7 days, so a last charge that is older than that is shown as its whole day. Public charging is not included.

Right after the update to the version with this sensor, two charges within the same clock hour are shown as one, until the next
charge: the kWh meter at the earlier unplugs is not known. In the hour that is repeated when summer time ends, the start or end of a
charge can be shown an hour too early, and a charge ended in that hour can be shown together with the next one.

### Vehicle charging power by battery level

The planner normally uses the charger and site capacity. With *Learn charge power by battery level* enabled, it can
also cap a planned price interval to a measured vehicle-power limit for the SOC bands that interval crosses.
The cap is learned only from stable raw-history segments with confirmed phase counts: in the same session,
power must be at least 10% lower in the higher-SOC band, and the drop must appear in at least 3 separate
sessions for that phase and band. Unstable segments, uncertain phases, and under-sampled bands leave the
existing capacity assumption unchanged. The learned cap never raises the charger or site limit.

The comparison within a session reduces, but cannot eliminate, the effect of solar, charger, or site limits on
the observed power. Phase grouping uses CJP's recorded per-phase amp settings, not separate measurements of
current on each physical phase. The measured power must agree with them: a segment whose power is more than 15 % above
what the commanded current on the commanded phases can give (the charger charged by itself, or on more phases or current
than CJP commanded) has no confirmed phase count and is not used. Power below the commanded power is a taper and is kept.
The same phase count feeds the charging-loss model: a segment without a confirmed count takes the count the power implies
(above 3.8 kW on a 3-phase charger it is 3 phases). Segments stored earlier are not judged again, they age out of the
history. This is a planning estimate only; the integration does not send a lower-power
command to the charger. The [battery-level power analysis](dashboard-analysis.md#charging-power-by-battery-level) shows the learned
bands.

For every car, the part of a [trip](rules/trip.md) above the max recommended charge limit is booked in price periods
(an hour or shorter) by what each can really give: what load balancing leaves, what is not booked already and, with the
switch on, the learned limit. The periods just before the buffer (*Hours before departure*) are taken first, going back,
and those inside the buffer only when they are needed: as many as the energy needs, never a period without a price and
never before the car is home from an earlier day's work. For a trip after the same day's work, the periods between the
homecoming and the departure come before any period before work, also those of the departure hour that end by the
departure; the period the car comes home in counts only with the time at home. What does not fit there is charged
before work, up to 100 % there if the trip needs it.

#### Without a car integration

The rules above need the car's own battery level. A virtual EV has only the level CJP counts from the charger's kWh
meter, which is only as good as the level you entered. So its curve does not use that level. It is learned its own way:

- **When it measures:** every planning interval, from the charger's power in the interval that just ended. Only while
  CJP asked for full current (all configured phases at the maximum amps) and the charger reported charging, both since
  2 minutes before the interval (the car's ramp), no reading was under 0.3 kW and no charger test ran. Charges from
  before the integration measured them are not used, and neither are statistics.
- **When a done counts:** a charger can report done without the car being full, for example a few seconds after the
  start. A done counts only when the charger had been charging for at least a minute since it last started, the car
  drew power (0.05 kW or more) for 5 minutes within the last 30 minutes, and the average over the last 5 such minutes
  fits how the car usually ends a charge: within half and double the middle of the last 5 ends. Until 3 ends are known,
  any such charging counts. The power is read from when the car last drew, so a charger that reports done some minutes
  late counts too. A charger that flips in and out of charging in the last minute before done has that done rejected. A done that does not count teaches nothing
  and does **not** set the virtual battery level to *Completed charging battery level*. When the power can't be read,
  the level is set as before and nothing is learned. A car that ends its charges in very different ways (one that does
  not slow down near full, finishing some charges at a low solar current and others at full power) can have some of its
  dones rejected.
- **Which level a measurement had:** it waits for such a done while CJP asks for charge. Then the car is at
  *Completed charging battery level*, and each measurement's level is that level minus what the charger's kWh meter
  counted after it (converted with the battery size and charging loss). So the entered level does not matter for what
  is learned, also when it was far off or never entered. Nothing is learned from a charge that is unplugged before the
  charger is done, or when the meter was behind (it counted under 70 % of what the later measurements drew). When the
  meter starts over, the measurements before that are dropped. So are the measurements before a gap of more than
  12 hours to the next one or to the done: an unplug may have been missed there. A measurement waits at most 72 hours.
  Dones less than 12 hours apart count as one charge.
- **What it relies on:** *Completed charging battery level* must be where the car really stops. The levels come out too
  high if the car stops by itself earlier in a way that looks like its usual end, or if the kWh meter is behind when
  the charger reports done. An error in the battery size or charging loss grows with the distance to the end: it is
  small near full and larger far below.
- **A limit per level:** a charge counts in a 10 % level where at least 10 minutes were measured, with its average
  power there. A level gets its own limit after **3** such charges: the **lowest of the newest 5**. A throttled or cold
  charge stops counting when 5 newer ones have measured that level; until then it also holds every level above it
  (*Reset charging curve* forgets it at once). Taking all of a lower current than CJP asks for now is no limit of the
  car.
- **The car's own top power:** what 3 of its newest charges have reached. A level without its own limit has this. A charge counts for it only when its measurements reach at least 20 %
  back from full (one that only tops up never shows the top), and only charges measured at the current CJP asks for
  now: after you change the maximum current it is learned again. A higher level is never faster than a lower one. A
  limit not learned in the level itself is marked ↘️.
- **Safety margin:** the plan counts on **10 % less power** than measured, so it rather books a little too much
  charging time.
- **In the plan:** each level takes the time its own limit needs within a price interval (a time-weighted average).
  The plan starts from the virtual level: when that is lower than the car's, it books more than the car needs.
- **The slow charging notification** of a car without its integration is only sent when the power is clearly under
  both the curve and the usual ends of its earlier charges, once the 90-100 % level has 3 charges of its own. A higher power
  is one the car has somewhere on the way to full, and the entered level may be wrong.
- **Whose charge:** a car charged with manual charging on is measured too, also a guest's car on this charger.
- **Forgetting it:** turning the switch off stops the plan from using the limits. *Reset charging curve* (button, only
  without a car integration) forgets the measurements and what was learned about how the car ends a charge.
  Measurements are kept for 180 days.

### What a solar kWh costs

Charging the car with solar is not free: the kWh could have been sold. So a solar kWh costs what it would
have been sold for – the hourly sell price, or with a
[fixed solar sell price](rules/solar.md#fixed-solar-sell-price) `fixed price − hourly sell price`. That
price is used in the charging history, the economy and the cost of the current battery level.

## From plan to action

Every interval the current situation is checked in this order. The first that applies decides:

| Priority | When | The charger |
|---|---|---|
| 1 | [all charging rules are off](rules/manual-forced.md#no-rules-at-all) and the hour is not one you have chosen | stops |
| 2 | the [charging loss](charging-loss.md#one-time-measurement) is being measured and the charger is not reported unplugged | charges at max. current to the car's limit |
| 3 | [manual charging](rules/manual-forced.md#-manual-charging) is on and the charger is not reported unplugged | charges at max. current – or with the solar surplus only |
| 4 | the car isn't ready to charge (not plugged in at home) | stops |
| 5 | the hour is one [you have chosen](rules/quiet-hours.md#chosen-hours) to charge in | charges at max. current, up to the max. recommended charge limit (or higher when the plan has a full charge or a trip in the hour) |
| 6 | the hour is a planned charge hour | charges at max. current up to the planned level |
| 7 | [forced charging](rules/manual-forced.md#-forced-charging-below-the-daily-battery-level) is on and the battery is below the daily minimum | charges to the daily minimum – except in the 4 most expensive hours of the day |
| 8 | solar charging is on and there is a surplus | charges with the surplus, up to the max. recommended charge limit |
| 9 | none of the above | stops |

In [quiet hours](rules/quiet-hours.md), and in an hour you have chosen to keep free, only the sun charges after priority 4: with what it covers
alone, without grid power. A quiet hour the plan had to take for a departure is a planned charge hour as usual.

The charge limit published for the car follows the rule: the planned level, the cheap power levels, the
daily minimum, or the max. recommended limit.

## When something goes wrong

- **Prices missing:** single hours are filled from the [price database](#prices). If all prices are gone,
  CJP keeps the last prices for 2 hours, then plans entirely with the database. An hour that has no price
  at all (not published and not in the database either) is never planned at a made-up price, so a need can
  stay uncovered until prices are available again.
- **A price that is not a number** (empty, text, `nan`, `inf`): the hour counts as having no price and gets
  the price of another price integration, otherwise the price from the database, like any missing hour.
- **The car's battery level is not usable:** when the car is `unavailable` or `unknown` (for example asleep),
  the plan starts from the last level it reported in the last 24 hours. When the value is broken (`nan`,
  `inf`, text), it only looks 6 hours back. Without a level in that time the plan starts from 0 %, so it plans
  more charging, never less.
- **The home battery level is not usable:** the last level counts in the same way (24 hours when `unavailable`,
  `unknown` or missing, 6 hours when the value is broken). Without a level in that time,
  `switch.cjp_<prefix>_powerwall_discharge_above_needed` decides. With the switch **on**, CJP counts the home battery
  as full (100 %) and plans as if it may supply the car, even if it really is below your reserved level, until the
  sensor is back. Whether it actually discharges is up to your own automation and inverter. With the switch **off**,
  CJP counts it as empty (0 %) and treats it like any home battery below the reserved level (nothing changes with a
  reserve of 0 %): the solar forecast sets solar power aside for it, but outside the hours planned for its charging
  the car can still take the surplus it is charging with. Without a home battery level sensor in the setup, none of
  this applies.
- **The solar forecast integration missing** (Solcast, Forecast.Solar or Helios Forecast, or an hour it does not
  cover): the solar forecast uses CJP's own history with the weather forecast; an hour with neither counts as no sun.
- **The calculation fails,** also in a charging rule (a departure's charging, the *Smart* method, the typical daily
  distance on days off, weekly, cheap or full charging): `mode: error`, and the action becomes `charge` with max.
  current and the max. recommended charge limit; CJP does not carry on with the old plan. The exception is a
  [maximum kWh per charge](rules/kwh-per-charge.md) that is known to be reached: the charger stays stopped. Some errors inside a single
  hour are only notified, and the plan goes on. At the 4th failure in a row, the integration is reloaded. When a part of this
  fail-safe fails too (the text, the history, the current's usual calculation), the rest is still done, the current is set in a
  simpler way, and all of it is tried again at the next calculation; the notification and the log name what failed. With
  [load balancing](load-balancing.md#fail-safe), max. current is still only what is available for the car. The attribute
  `plan_failed` of `charger_action` is `true` as long as the calculation fails.
- **The price of a charge can't be calculated:** the session is booked at the highest buy price of its time (less the
  *Refund*). The hourly recalculation keeps the price already booked, and it fills in a price that comes later only for
  the current hour's charge. Only when there is no price at all is the charge kept with its kWh and no price (marked as
  unpriced): it is not counted as free, its cost and price per kWh are left out of the economy and the price figures, and
  its kWh stay in the totals. A charge without a price stays unpriced after the hour has passed. A real price of 0 is still a
  price. The limit: an entry written before this change has no marker, and after a merge of entries of one day the marker is
  kept only where a part of the day has it, so a 0 inside a merged day can be a free charge or an unpriced one.
- **The sell price is missing** (the value of the solar power the car takes now): the cached sell price, then the price
  history. Without either, a fixed sell price counts as it is, and without a fixed price the solar power is valued at
  what a bought kWh costs now (the buy price less the *Refund*), and at 0 only when that is unknown too. In the solar
  forecast of the coming days, an hour the price history has nothing of takes its sell price from the price list; without
  one, a fixed sell price as it is, and without a fixed price what a bought kWh costs in that hour (less the *Refund*),
  0 only when that is unknown too.
- **The charger doesn't charge although it should:** it is stopped and started again (or `charger_enabled`
  toggled off and on), up to 3 times, with notifications along the way. Then, as a fail-safe, the action is
  `charge` at max. current in every hour until it charges, is done or the cable is unplugged, unless every
  charging rule is off or the [maximum kWh per charge](rules/kwh-per-charge.md) is reached ([details](charger-control.md)).
- **It is not known which car is plugged in** (only when several cars use one charger): the charger stays stopped,
  but for a short trial charge, until the car is found or you choose it
  ([details](charger-control.md#several-cars-on-one-charger)).
- **The integration stops or hangs:** covered by the [blueprints' fail-safe](charger-control.md#fail-safe).
