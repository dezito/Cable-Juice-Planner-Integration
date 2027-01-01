# FAQ and troubleshooting

<!-- {% raw %} -->

Start with the overview on the dashboard. What [needs your attention](#one-sensor-for-everything-that-needs-attention) is listed
right below the status card. The rest of it says why the car is or isn't charged: the plan shows a reason for every charge hour, and
`sensor.cjp_<prefix>_current_charging_rule` tells why the charger does what it does right now.

## Why doesn't it charge now?

Check in this order:

- **Is the car ready to charge?** Plugged in, at home (location, or the charger's status), and the charger
  status is one CJP knows (`awaiting_start`, `ready_to_charge`, `charging` …).
- **Is this a planned hour?** The plan charges in the cheapest hours before the departure – not necessarily now.
- **Is the car already above what the rules need?** E.g. the work plan only charges what the next workday
  needs, optimal weekly charging only tops up in the week's cheapest hours, and Smart charges to the max recommended level
  in the cheapest hours before the next departure.
- **Solar:** the surplus may be too small for the min. current (6 A on 1 phase), or the home battery is below
  *Charge EV after home battery minimum level*, or it is one of the 4 expensive hours where the surplus is sold.
- **Is the action `charge`, but the car doesn't charge?** Then it is the automation: check the blueprint's
  trace (*Automations → ⋮ → Traces*) and its *Charging state* inputs.
- **⚠️ Charging without a rule, e.g. right after plugging in?** The car or charger started by itself while the
  action was `stop`. CJP asks for stop again at every plug-in and when it sees the charging (`stop_request`), and
  the blueprint sends stop and 0 A once more: a ⚠️ after a plug-in means that the stop did not reach the charger –
  update the blueprint when Repairs offers it, and check that *Stop charging* or *Set charging current* really
  stops your charger. See [Charging state](charger-control.md#charging-state).

## It planned to charge tonight, but the car wasn't charged in the morning

Usually the plan changed during the night. CJP recalculates the plan every few minutes, and it moves the
charging when something it depends on changes:

- **The prices changed.** Forecast prices (e.g. Carnot) and hours filled from the price database are
  replaced by the real prices when they are published, and a cheaper time before the departure may turn up.
  The [price forecast analysis](dashboard-analysis.md#price-forecast) shows how far off the forecast usually is.
- **The need changed.** The battery level, the departure or the km needed are different from when you looked.
- **The solar forecast changed.** More expected sun means less grid charging.

As long as the car is ready at the departure, the plan has done its job. To see what actually happened:

- open the history of `sensor.cjp_<prefix>_charger_action` (*History* or the entity's dialog): it shows
  when the action was `charge` and `stop` during the night
- `sensor.cjp_<prefix>_current_charging_rule` and its history tell why
- the overview shows the plan as it is now, with the charge hours that are left
- [Planned against actually charged](dashboard-analysis.md#planned-against-actually-charged) in the analysis
  compares the plan from the evening before with what was charged

If the action was `charge` but the car didn't charge, the automation or the charger is the problem – see
[Why doesn't it charge now?](#why-doesnt-it-charge-now).

## Why does it say that no charging rules are active?

All charging rules are off – then CJP does not charge. Turn on at least one rule, or
[manual charging](rules/manual-forced.md#-manual-charging) to charge at once.

## The car's consumption / range looks wrong

The driving efficiency is measured from the drives. A few drives with a wrong battery level or odometer
(e.g. a car integration that reports old values) can skew it. It gets better as more drives are stored.

## What happens when prices are missing?

Single hours without a price (e.g. the rest of the week without a price forecast) are filled from CJP's own
price database – the stored prices of the same hour and weekday. They are listed under *Using offline
prices for some hours* in the overview.

If the price integration is down completely, CJP keeps the last prices for 2 hours, then plans the next 7
days with the database. The database fills up over time, so right after the first installation it has
little to go on – unless it was imported from the PyScript version or a backup.

## The solar forecast from Forecast.Solar or Helios Forecast is not used

CJP reads the forecast that the integration gives the Energy dashboard. When it gets none, the log has a warning
*No solar forecast from forecast_solar (…)* (or `helios_forecast`) with the reason, once until the reason changes,
and the solar surplus is planned from the weather forecast and the stored solar history only (an hour with neither
counts as no sun). Usual reasons:

- the integration's config entry is not loaded (still starting, or its setup failed): check it under
  **Settings → Devices & services**
- Forecast.Solar with several roof planes: one plane listed with the selected one in the Energy dashboard's solar
  source is not loaded. CJP never uses half a forecast, so it waits for every plane
- the forecast covers no whole hour yet
- *the times of the forecast can't be told for this version of Home Assistant*: the Forecast.Solar integration does
  not give its forecast the way your version of Home Assistant should (for example a custom copy of it), and CJP
  would rather use none than one shifted by an hour. Update CJP, or remove the custom copy

Hours after the end of the forecast (the free plan of Forecast.Solar covers today and tomorrow) are always planned
from the weather forecast and the history. CJP does not check how old the forecast is: if the integration stops
updating but still answers, its last forecast is used for the hours ahead it covers (as with Solcast), and values more
than a day old are ignored. Check the integration itself when the forecast looks stale. See
[Forecast.Solar or Helios Forecast](getting-started.md#forecastsolar-or-helios-forecast).

## The plan isn't recalculated

It is only recalculated when something it depends on has changed. Press **Force planning** (or call
`cable_juice_planner.enforce_planning`).

## The charging loss measurement doesn't start or finish

See [Charging loss](charging-loss.md#one-time-measurement): the charge has to add at least 30 percentage
points, and the car has to report when it is full.

## The dashboard shows errors, or a repair says the saved dashboard uses old cards

The dashboard uses only the cards that come with the integration. A dashboard you edit in the UI is shown as you
saved it. If that saved copy still uses cards of an earlier version (ApexCharts Card, Config Template Card or
Timer Bar), the repair *Saved dashboard uses old cards* lists it. Reset the dashboard with the
**Reset dashboard** button of the integration to get the new cards, or edit the saved copy so that it no longer
uses those cards. The repair goes away when the copy is clean or the dashboard is reset.

## Going back from version 2.0 to version 1.x

Version 2.0 adds a *charger* entry for each charger. A 1.x version that has this support (1.3.4 or newer, see the end of this section) can be
installed over a setup that was upgraded to 2.0, and 1.x then does this:

- Your cars keep working. Each car has the settings of its charger in its own options, including the charger's limits
  (maximum amps and phases), which 1.x applies as well.
- The charger entries stay in place but are not set up: they show *Failed to set up* with a text that says they were made by
  a newer version. Do not delete them if you plan to update again. Deleting one deletes nothing else.
- A new car cannot be given a prefix like `charger_1`, as 2.0 uses these names for its chargers.

Before you go back:

- **Several cars on one charger:** 1.x does not know that a charger is shared. Each of these cars sees the charger's
  plug status and energy meter as its own, plans for it, and counts the same energy twice. Turn off all but one of them
  (disable the others) while you are on 1.x.
- **Automations from the blueprint *Cable Juice Planner - charger* (2.0):** they read the action sensor of a charger, which 1.x
  does not have. When a sensor is unavailable, the fail-safe starts charging after its delay, outside the plan and
  without load balancing. Switch these automations back to the 1.x blueprint *Cable Juice Planner - charger control*,
  or turn them off, before you go back. The blueprint *car* of 2.0 reads the car's own action sensor and keeps working, but
  without a charger status or power sensor: it does not wait for the charger. When an automation from *charger control*
  controls the car too, turn the *car* automation off as well, or the car gets every command twice.
- **After the downgrade** a repair *New version of the blueprint* may be raised for *charger control*, because the file of 2.0 is not
  the one of 1.x. It is harmless and goes away when you update the blueprint.

**Back to the state before the upgrade (optional).** When 2.0 upgraded a car it saved its settings and databases in
`/config/cable_juice_planner_backups/` (a file ending in `_before_migration.json`). As long as that file is there, 1.x
shows a repair for the car. Its title is the car's name followed by *was upgraded by Cable Juice Planner 2.0*. Select **Submit** in it to restore that file: the car
has the settings and the history it had before 2.0, and what was recorded since, also by 1.x, is lost (the current state is saved first in a
`before_import` file in the same folder). What 2.0 added to the car's options (the limits of its charger) is removed. The car's entry is put back to the version 1.x knows, so it is upgraded again
if you update to 2.0, and it finds its charger entry again when the charger sensors are the same as before (otherwise 2.0 makes a new one). Nothing is restored unless you submit. Ignore the repair to keep the
car as it is, which is the better choice when you only go back for a while. The charger entries made by 2.0 are never deleted
by the repair.

Only 1.x versions that have this support (1.3.4 or newer) can be installed over 2.0. Older ones load a charger entry as a car. To go back
to one of those, delete the charger entries first, then import the backup file with the `import_data` service (restore configuration on), and install the older version.

## A database file was corrupt

Before Cable Juice Planner saves a database, it checks the current file in `/config/.storage/` and copies it
to `/config/cable_juice_planner_backups/storage/`. It makes one copy a day per database (a restart doesn't
make an extra one) and keeps the newest 3. A damaged file is never copied, so it can't replace the good
copies.

If a database file is empty, isn't valid JSON or can't be read at startup (e.g. after a power cut), it is
moved aside as `….corrupt.<time>` and the newest good copy is restored. The log then has an error naming
both files. Data saved after that copy was made is lost, at most about a day. Without a good copy the database is treated as missing, as on a new install. You can then import
a full backup (see [Backup](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/README.md#backup-export-and-import-of-data)).

## Old charges are 1000 times too high

Some chargers count their energy in Wh. Versions of Cable Juice Planner before the one that reads the meter's unit took that number as
kWh, so a charge of 8 kWh was booked as 8000 kWh, with a cost 1000 times too high. New charges are right. When CJP finds such old
charges, a repair appears under *Settings → System → Repairs*. Nothing is changed until you confirm it.

1. **The list.** The repair shows how many charges it is about, from when to when, and every one of them with its kWh and cost now and
   after the correction.
2. **The backup.** When you select *Submit*, CJP saves a backup (`…_before_wh_repair.json`) and reads it back. If that fails, nothing
   is corrected.
3. **The correction.** All the charges in the list are corrected, or none. If the history has changed since you opened the list, you get
   the new list first.

Only charges that are certainly wrong are corrected: more energy than any home charger can give in that time or than the battery can
hold, while a thousandth of it fits. One or two such charges are only corrected when CJP knows that they were counted from a meter in
Wh. Otherwise it takes three in a row, and the meter has to go on from each of them to the next, because a meter that jumped for a
moment or began again at 0 gives the same picture. Charges that look wrong but are not certain are listed with the reason and left as
they are:

- a day that holds charging from both before and after the update
- a day with public charging whose kWh were not written separately, as the first versions did
- an entry that holds clearly less than the charger's meter counted from its start to its end
- a charge with solar or home battery energy when it can't be told how much that part was. It has been stored in different ways: 1000 times
  too high too, right, or, in earlier versions, as a power instead of an energy. CJP compares it with the hourly statistics of the sun,
  the house and the charger that it keeps, and without them it often can't tell

The list is only shown when there is at least one charge to correct. One thing CJP can't see: on a shared charger a charge whose meter
reading was missing was booked in real kWh. When that was the last charge of its day, it becomes too low with the others of that day.
Small ones can also stay: 50 Wh booked as 50 kWh is possible as it is when the car was plugged in for hours. Public charging and
imported charges have their own kWh and are not touched.

Everything CJP calculates from the charges is corrected with them: the history table and its monthly totals, the distance per kWh and the
price per distance, the economy and its comparisons, the solar share, the What-if of the solar energy, the price of the energy in the
battery and the monthly summary. What you should know:

- Saved results of *What-if* that used the old charges are removed. Calculate them again with the button.
- A connection whose hourly prices are no longer stored can't be compared again. It is left out of the saving, and the message afterwards
  says how many there are.
- In the month of the update the charges outside the plan can't be told apart, so the monthly summary leaves out that line for it.
- Notifications that were already sent are not sent again.

If the charges can't be saved, everything is put back as it was. Should that fail too, the message names the backup to import.

**To undo it**, import the backup under **Configure → Backup (export / import)**. It has all of the car's data and settings, so what was
recorded or changed after the correction is undone too. The repair then appears again. Ignore it to keep the charges as they are.

**Home Assistant's own long-term statistics are not changed.** The charger's energy sensor is right there, and so is the Energy dashboard,
because Home Assistant knows the unit. Two sensors can have old values that are wrong:

- A sensor you made yourself from a number of CJP, such as a template sensor or a utility meter. Open *Developer tools → Statistics*, find
  the sensor, select the icon for adjusting a sum, go to the day of the jump, and enter the right amount.
- `sensor.cjp_<prefix>_solar_charged_percentage`, when the charger's lifetime meter counts in Wh: its old values are 1000 times too low.
  It is an average, and Home Assistant has no way to adjust an average by hand, so they stay until you delete the statistics of the sensor.

## One sensor for everything that needs attention

`binary_sensor.cjp_<prefix>_problem` (*Needs attention*) is on while something is wrong that you have to do something about.
The same list is on the dashboard's overview, right below the status card, only while there is something in it. Every car has
its own sensor; the chargers and the shared grid connection have none, their problems are on the sensor of the cars that use
them.

| Attribute | Contents |
|---|---|
| `count` | how many problems there are |
| `keys` | their keys, e.g. `["prices_missing"]` (they stay the same in every language) |
| `problems` | one item per problem, the oldest first: `key`, `text` (in the car's language) and `since` |

| Key | On when |
|---|---|
| `start_failed` | Cable Juice Planner could not start (at once). When it runs on after a start that failed, this is over with the first plan that gets through, and becomes `plan_failed` when none does |
| `plan_failed` | the last calculation failed, or none has come through for 20 minutes (three intervals when that is longer). Meanwhile a car that is plugged in is charged with the highest current it may get, or by the fail-safe of your automation |
| `load_balancing_failed` | load balancing can't work with this car, so its current is held back |
| `fuse_no_measurement` | the phase sensors of the [shared grid connection](load-balancing.md) give no number |
| `charger_offline` | the charger's status sensor has been unavailable or unknown for more than 30 minutes |
| `charger_fault` | the charger's status is an error |
| `battery_level_lost` | the car is plugged in at home and its battery level sensor has given no number for a day. A car that sleeps keeps its last level, so that is no problem. When nothing tells whether the car is plugged in, being at home is enough |
| `sensors_unavailable` | the house consumption, the home battery's power or the charger's power has been unavailable or unknown for more than 30 minutes, or the charger's kWh meter unavailable. The charger's power only counts as gone while it is unknown when the charger is charging, and neither of the charger's two sensors is counted while the charger itself is gone. With solar panels and no home battery the house sensor has 24 hours: many inverters are off at night. The time goes on over a restart of Home Assistant |
| `prices_missing` | no price source gives prices, so the plan uses the price history. The last prices are used for 2 hours first, so it is normally shown after about 2½ hours, and after half an hour when there were no prices since the start |
| `sell_prices_missing` | you have solar panels and a sell price sensor, but there are no sell prices. Shown after the same time. Not counted while the buy prices are missing too |
| `history_failed` | the charging history or something the car has learned can't be saved |
| `charger_status_unknown`, `sensors_missing`, `consumption_frozen`, `sensor_units`, `price_sensors`, `solar_sensors`, `plan_not_followed`, `automation_off`, `automation_conflict`, `meter_settings`, `fuse_exceeded` | there is a [repair](#repairs-from-the-health-checks) about it, which says what to do |

- **No false alarms.** A problem has to last 5 minutes before it counts and has to be gone for 5 minutes before it is over (10
  minutes before it counts for a charger with an error and for the phase sensors, 30 for missing prices).
- **Unknown after a start** until the checks and the first plan have run, when there was no problem before it. A problem that was
  on the list before the restart stays there with its time until it has been judged again. One that had not lasted long enough to
  count goes on from there when it is still there; the time nothing ran is not counted.
- **A repair you ignore** under *Settings → System → Repairs* is not counted, and neither is the same problem when CJP sees it in
  another way, such as the missing prices: you have decided that it is no problem. A phase sensor that is gone still counts.
- **Not counted:** a car that is away or not plugged in, a charging method or a limit you chose, a car that will not be ready
  for its departure (that has its own notification), and repairs that are news or a hint, such as an updated blueprint or old charges to correct.

An automation that sends a message when a problem comes up, with the text of every problem there is now. Add the sensor of every car
you have to `entity_id`. Each car has a tag of its own, so a new message replaces the old one of the same car:

```yaml
alias: Cable Juice Planner needs attention
triggers:
  - trigger: state
    entity_id:
      - binary_sensor.cjp_problem
conditions:
  # a problem that was not there a moment ago
  - condition: template
    value_template: >-
      {% set before, now = trigger.from_state, trigger.to_state %}
      {{ before is not none and now is not none
         and before.state != 'unavailable' and now.state == 'on'
         and now.attributes.get('keys', [])
             | reject('in', before.attributes.get('keys', []))
             | list | count > 0 }}
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: Cable Juice Planner needs attention
      message: >-
        {{ trigger.to_state.attributes.problems
           | map(attribute='text') | join('\n') }}
      data:
        tag: "{{ trigger.entity_id }}"
mode: queued
```

The condition compares the `keys` before and after the change. So you get a message when a problem comes up, also when it takes the
place of another one, but not when one is solved. A change from `unavailable` is left out: the sensor is unavailable for a moment while
Home Assistant restarts or the integration loads itself again, and you have been told about what is on the list then.

## Repairs from the health checks

Cable Juice Planner checks its setup and its charger once after Home Assistant has started, every hour, and when a related
entity or its charger automation changes. A problem is shown as a repair on the Repairs page of Home Assistant. A repair never
changes anything: it doesn't control the charger or the car, and it doesn't change your automations. It disappears by
itself when the problem is fixed. **Ignore** is kept while the repair stays; a repair that goes away and comes back is
shown again.

| Repair | Appears when | Disappears when |
|---|---|---|
| Entities … are disabled or missing | A configured entity is disabled, or it is neither in the entity registry nor in the states (renamed or deleted). An entity that is only unavailable is not listed: the planner's notification covers that, but only for an entity with an entity registry entry (for example from an integration, made in the UI, or YAML with a unique ID), and only once it has had no number for a day and stays unavailable for over 30 minutes at the planner's reads. | The entities are enabled or found again. |
| Sensors with a unit … | A power sensor has a unit the code can't read (accepted: mW, W, kW, MW, GW; a unit with an h, such as Wh or kWh, is read as the unit without it, so kWh is read as kW, and one without a unit is read as W), the charger power sensor has a unit other than W or kW while the repair to update the charger blueprint is open (the older blueprint reads only those), a battery level sensor has a unit other than %, or a kWh meter has a unit that is no energy (accepted: Wh, kWh, MWh and the other energy units of Home Assistant, all converted to kWh; no unit is read as kWh). A meter in any other unit is not read, so nothing is booked from it. A kWh meter that had another unit, such as Wh, and lost it is listed as *Wh?*: it is still read in Wh. | Every such sensor has an accepted unit again. An unavailable sensor is not judged and keeps its last result. |
| Power sensors without a unit are read as W | A power sensor has no unit, its values over the last 3 days never went above 50, and some of them are decimal numbers. It is then most likely in kW, and read as W it is 1000 times too small. | Each flagged sensor has a unit, or its values show watts (a value above 50). The rule for the power and battery repairs is in the section below. |
| Battery levels that look like a share, not a percentage | A battery level sensor (in % or without a unit) has only values between 0 and 1 over the last 3 days, with some decimal numbers: 0.85 is meant as 85 %, but it is read as 0.85 %. | Each flagged sensor reports another unit, or reports 0 to 100 (a value above 1). |
| Price sensors in a subunit, per MWh or per Wh | A price sensor's unit is a subunit of its currency (øre, cent), per MWh or per Wh. No price is converted, so the prices are 100 or 1000 times too large, or 1000 times too small (per Wh). A sensor of Energi Data Service, Energy Price Forecast, the spot forecast or the published-price integrations in such a unit is not used. | No price sensor is in a subunit, per MWh or per Wh any more. |
| The house and the cars draw more than the main fuse (load balancing) | On a phase of the shared grid connection, the hourly mean current of the house and the cars was more than 1.25 × the main fuse for 3 hours or more in the last 7 days. | The next forecast no longer finds it. |
| A Cable Juice Planner automation … is disabled or gone | The automation made from the charger blueprint or the car blueprint was on, and is now off or no longer in `automations.yaml`. Each of the two is judged on its own: a car automation that is on does not hide a charger automation that is off. The repair lists the disabled automations by name and one that was deleted from `automations.yaml` by its action sensor with a dash after it. An automation of the earlier blueprint that is on counts for both (for a car with several chargers also for the chargers that are not its default one). The repair is only raised after the automation was seen on, so an automation you wrote yourself, a blueprint you don't use, or an automation kept in another file (packages, YAML mode) or an automation without an `id` is never reported. | The automation is on again, or an automation of the earlier blueprint is, or the charger is no longer the car's. |
| The charger status is a value … | The charger's status is a value Cable Juice Planner doesn't know (its ready, plugged in but not charging, not ready, charging, completed and error statuses are known, see [Chargers](chargers.md)), and it has been held for 10 minutes. | No such value has been seen for 7 days. |
| The charger did not follow the plan … | The restarts of the charger gave up, or the charger charged without a rule, 3 times within 7 days. Each of these also has its own notification. Events within 60 minutes after a charger test, and while a test holds the charger, are not counted. A car that charges by itself right after it is plugged in (some chargers, such as Easee, reset their own current limit at every plug-in) is one of them when CJP's stop, which it asks for at every plug-in, does not reach the charger: see [Set the circuit limit to 0 A when stopped](charger-control.md#set-the-circuit-limit-to-0-a-when-stopped). | Fewer than 3 such events are left in the last 7 days. |
| The circuit limit is set to 0 A when the car is stopped | **Set circuit limit to 0 A when stopped** is on for the car. It is only right while the charger is alone on its circuit: a charger added to the circuit later, and not linked under *Load balancing*, gets no current while the car's plan says stop. CJP cannot see such a charger, so the repair stays while the option is on (choose **Ignore** when the charger is alone). | The option is turned off. Turn it off before you remove the integration or its automation, or the circuit stays at 0 A. |
| The house consumption does not seem to include the charger | **House consumption includes this car's charger** is on, but in at least 3 hours of the last 7 days the house consumption was under half of what the charger alone drew (the hourly means the planner stores; only hours in which the charger drew at least 1 kW, with less than 100 W of solar and of home battery charging and discharging, and a house above 0). A sensor that includes the charger can never be lower than the charger, so the charger is probably on its own meter, and subtracting it makes the house too small. Judged at each hour end and at start. | The setting is turned off (the charger is on its own meter), no house consumption sensor or charger power sensor is set any more, or at least 3 judged hours of the last 7 days show the house at 90 % of the charger or more and none below. An hour between half and 90 % of the charger (a large house load next to a small charger) points neither way and keeps the repair as it is, as do fewer judged hours or one or two low hours. With the chargers of cars ahead on their own meter added to the house, the hours can't show that the house includes this charger: the repair then goes only with the settings above. |
| The house consumption sensor shows the same value for 6 hours | The house consumption sensor (the power sensor you selected for the house, not the solar, battery or charger sensors, which can be 0 for hours) has shown the same number for at least 6 hours. The check runs every hour, so the repair appears 6 to 7 hours after the last change. The plan uses it for the house, so a sensor that stays the same gives a wrong house consumption. The repair shows the sensor, the value and since when. Unavailable or text is not a value to judge, and an unavailable sensor keeps the repair. The planner's notification about an unavailable house sensor only covers a sensor with an entity registry entry (for example from an integration, made in the UI, or YAML with a unique ID; a YAML template without a unique ID gets none), and only once it has had no number for a day and has stayed unavailable for over 30 minutes at the planner's reads: each hour at minute 59, with solar also at each charge-hour calculation (every planner cron, `min(cron_interval, 15)` minutes), and when a charger charges without a rule. | The sensor reports a different number after the startup grace (after a start or reload: until the first check at least 30 minutes later, in practice up to about an hour), or it is no longer the house consumption sensor. The repair is removed at the next check, up to an hour after the change; a change to another number that the state listener sees after the grace is decided by that check too. A value that changes and comes back between two checks counts as a change. During the grace nothing is removed: the stored value and time are kept, and an open repair stays with its **Ignore**. A restart does not remove it: the stored value is kept, and the 6 hours are not counted again. Check the integration or device that delivers the sensor; if the value really is constant, choose **Ignore**. Changing the house sensor in the settings removes the repair of the old sensor, so an **Ignore** is not carried over to a new one.
| No electricity price for the current hour | No price (real or forecast) from any configured price provider covers the current hour, for 3 hours or more. The hourly checks judge it, so it appears 3 to 4 hours after the first missing hour. It is not raised for a restart or a short outage, and not while Energi Data Service holds back an hour's price because its tariffs are lost (its own case). Tomorrow's prices are not part of this repair. Meanwhile CJP plans and books these hours with the price history (the average seen for the same hour and weekday); an hour without any history is not planned. A charge CJP books in such an hour keeps its kWh without a price: it is not counted as free, and its cost and price per kWh are left out. With no price and no history at all, CJP charges at the maximum current until a price is back. | The current hour has a price again (checked hourly). |
| The phase sensors do not show the charger of a car | **Phase sensors include this car's charger** is on, but the charger's steps (at least 1 kW) were not seen in the phase currents in 3 clean steps. Load balancing then counts the house too low by the charger's current. The repair only informs: the setting is not changed. Details in [A charger outside the phase sensors](load-balancing.md#a-charger-outside-the-phase-sensors). | The setting is changed, or later steps show the phase currents following the charger. |
| The phase sensors also show the charger of a car | **Phase sensors include this car's charger** is off, but the charger's steps were seen in the phase currents in 3 clean steps, so the charger is counted twice. Information only, as above. | The setting is changed, or later steps no longer show the charger in the phase currents. |

If two car or battery entries use the same house consumption sensor, each entry has its own check, so the same
house repair can appear twice (one per entry) and both go when the value changes.

After a repair, run the charger test to check the charger's part: turn on **Test my charger automation** under *Settings* on the
dashboard (see [Test your charger automation](charger-control.md#test-your-charger-automation)).

The state of the checks is kept in a file of its own in `.storage` (`cable_juice_planner.<entry>.health`). It is not part of
the backups, and it is deleted when the entry is removed.

### Repair of the shared grid connection: phase sensors in an energy or reactive power unit

The shared grid connection (load balancing) checks its phase sensors when it starts and at each reading of them. A
phase sensor that reports an energy (Wh, kWh …) or a reactive power (var, kvar, kvarh …) instead of a current or a power
is not read: an energy meter can't tell the current right now, and a reactive power is only part of it. The house's
consumption is then counted as its last measurement or the forecast, or as the whole budget without either (then the
cars get no current until the sensors are fixed), and the house forecast is not updated. The last measurement and the
forecast are only an estimate, so the repair *Phase sensors in an energy or reactive power unit* names the sensors. It
disappears by itself when no phase sensor reports an energy or a reactive power any more, or the connection has no phase
sensors. An unavailable sensor is not judged and keeps its last result. Removing the shared grid
connection deletes the repair. If the house forecast still isn't updated after the fix, the statistics of the sensor are
still kept as an energy or a reactive power: fix the recorder's own repair for them (Developer tools → Statistics); the log says so once.

### Repair of the shared grid connection: the phase sensors show less than the total grid power

Shown when you have set **Total grid power** and the three phase sensors together have shown clearly less than it three
times in a row (10 minutes each). See
[Phase sensors that show too little](load-balancing.md#phase-sensors-that-show-too-little).

### Sensor values in the wrong scale: how the power and battery repairs work

The power and battery repairs below judge the values of a sensor, not only its unit (the price repair judges the unit only).
The verdict uses the state now and the states of the last 3 days. That history is read at most every 6 hours, and only while the current value could be
in the wrong scale. A sensor is flagged only with at least 10 readings in those days, with at least two different values: whole numbers only
(or only 0 and 1 for a battery level) tell nothing. One value above the limit (50 for a power sensor, 1 for a battery level)
in the current state clears the flag at the next hourly check; a value above it in the history is seen at the next read (about 6 to 7 hours later).
Each repair names the sensors it flags, with their highest value (the number after ≤: the highest value seen, without sign,
rounded up).

The list of flagged sensors is known once it was read intact from the stored state, or once one check judged every sensor
of the repair (each one fine or flagged), or while the repair has not been raised yet (a fresh start). Only a known list is kept in the state of the checks, so a restart keeps the
repair until the flagged sensors are judged fine.

The repair disappears when no sensor is flagged any more and the list is known. A sensor that can't be judged, for example
a meter in whole watts that stays below 50, or one that is unavailable, does not keep the repair of a known list. While the
list is not known (the stored state was lost while the repair was open), the repair
goes only when every sensor is judged fine, so a sensor that is unavailable or can't be judged keeps it. An unavailable
sensor is not judged. When the history can't be read (no recorder, or an error), the verdicts stay; an error is logged once
as a warning, and the history is not read again for 6 hours.

### Power sensors without a unit are read as W

A power sensor without a unit is read in watts. If its values over the last 3 days never went above 50 and some of them are
decimal numbers, it most likely reports kilowatts (a template sensor that lost its unit, for example). Read as W it is 1000
times too small, and the plan uses far too little power. Give the sensor its unit: `unit_of_measurement: kW` on a template
sensor, or the unit its integration provides. If the values really are watts, choose **Ignore** on the repair.

Possible false positive: a sensor in W without a unit that stays under 50 W with decimal numbers for 3 days (for example a
small consumer that never reaches 50 W). The repair then appears; choose **Ignore**.

### Battery levels that look like a share, not a percentage

A battery level is read in percent. If every value of the sensor over the last 3 days lay between 0 and 1 (with some decimal
numbers), the sensor reports a share: 0.85 means 85 %, but read as percent it is 0.85 %, so the plan works with a battery
level that is 100 times too low. Make the sensor report 0 to 100, for example by multiplying by 100 in a template sensor, and
select that sensor in the settings. If the values really are percent, choose **Ignore**.

Possible false positive: a battery level in % that stays between 0 and 1 for 3 days (a battery that is at 0 to 1 %). Choose
**Ignore** then.

### Price sensors in a subunit, per MWh or per Wh

Cable Juice Planner reads prices per kWh in the currency (kr, DKK, EUR). A price whose unit is a subunit of the currency (øre,
cent) or per MWh is 100 or 1000 times too large, and a price per Wh is 1000 times too small. No price is converted. A price sensor of
Energi Data Service, Energy Price Forecast, Spot Forecast, Elprisprognos, Wattcast, EPEX Spot, GE-Spot or Nord Pool in such a unit is
not used: the next provider's prices or the stored prices are used instead (Energy Price Forecast converts a price per MWh itself, and
Wattcast's price sensor must give ct/kWh). A Strømligning, Octopus Energy or tariff sensor is read as it is, so for those the plan is wrong. Only the
unit of each configured price sensor is judged, not the size of the prices.

In Energi Data Service turn off *Show prices in cent* and set *Price calculated in* to kWh (the Danish labels are *Vis priser
i øre* and *Pris beregnes i*, the German ones *Preise in Cent anzeigen* and *Preis wird berechnet in*; the interface in the
other languages has only the English labels). Or select a sensor whose unit is the currency per kWh, for example kr/kWh.
The repair disappears once every price sensor is in the currency per kWh. While the price provider is not set up yet, or a
price sensor is unavailable without a unit, the repair is not judged.

### The house and the cars draw more than the main fuse (load balancing)

The house forecast of the shared grid connection is built from the hourly mean current of each phase sensor, and the house
and the cars together have to stay under the main fuse. If a phase's hourly mean was more than 1.25 × its raw main fuse (the
safety margin is not taken off) for at least 3 hours in the last 7 days, the repair gets one line per such phase, for example
`- L1: 25 A → 32.0 A (3 h > 31.25 A)`. Each line reads: the phase, its main fuse → the highest hourly mean current (the hours
above the limit > the limit, which is 1.25 × the fuse). Numbers use a decimal comma in languages other than English.

A fuse of that size is unlikely to carry that for an hour. So either the main fuse on the shared grid connection page is set
too low (the cars then get less current than they could: correct it there), or a charger that the phase sensors do measure is
set as outside them (*Phase sensors include this car's charger* turned off, see
[load balancing](load-balancing.md#a-charger-outside-the-phase-sensors): the draw of a charger set as outside is added to the
phases here, so one that is already in them counts twice), or a phase sensor measures something else: the
phases in the wrong order, a sensor that is not the grid phase, or a wrong unit. Check the fuse size and the phase sensors.
If the fuse really is that large and the values are right, choose **Ignore**.

The repair disappears by itself when the next forecast no longer finds such hours. Every phase needs 24 hours of data before
the forecast can say that nothing is over: a phase with less data can still raise the repair, but it can't clear it. A phase
without a fuse (0) is not judged, and nothing changes while it is not judged. The forecast is not judged while it can't be
read either.

## Report a problem

When Cable Juice Planner does something wrong, create a debug file **as soon as possible** after it happened: it holds
the latest calculations, the inputs they ran with and the latest log messages.

1. As an administrator, press the button **Export debug info** at the bottom of the dashboard's **Settings** view (under *Problem or
   error?*) or on the Cable Juice Planner device (Settings → Devices & services → Cable Juice Planner),
   or run the action `cable_juice_planner.export_debug` under **Developer tools → Actions**.
2. A notification appears with a download link (valid for 24 hours) and a link that opens a GitHub issue with
   the version and time filled in. The file is also saved in `cable_juice_planner_debug/` in the config folder (the
   newest 5 per instance are kept).
3. Describe what happened, when it happened and what you expected, and drag the `.json.gz` file into the
   field *Debug file*.

<p align="center">
  <img src="images/problem-or-error.png" alt="The Problem or error? section with the Export debug info button" width="380">
</p>

### What is in the debug file

What's in the file is there so the problem can be found and the calculation replayed:

- the configuration and the settings (switches, numbers, selects)
- the state of the entities Cable Juice Planner uses and of its own entities, including the plans and the
  overview
- the last 50 calculations with the charging rule, errors and tracebacks
- the automations made from the bundled blueprints (*Cable Juice Planner - charger*, *- car*, and the earlier *- charger control*): their inputs (the actions you set up for your charger and car),
  whether they are on and when they last ran, and the installed blueprint file when it differs from the
  bundled one
- for the entities Cable Juice Planner and the blueprint automations use: the integration (e.g. `huawei_solar`,
  `fronius`, `zaptec`), the device's manufacturer, model and firmware, the integration's version and whether
  it is loaded
- the inputs of the last 2 calculations and of the last calculation that failed (states, history, prices,
  weather/solar forecast)
- the internal state and the databases (charging history, power values, price history, analysis)
- the last 1000 log messages of Cable Juice Planner, and the end of the diagnostic file log when it is turned
  on
- the Cable Juice Planner and Home Assistant versions and the time zone

### What is not in the debug file

Everything is anonymised before the file is written:

- **Passwords, API keys, tokens and secrets**: Cable Juice Planner doesn't use any, and every value under a
  key with `password`, `token`, `secret`, `api_key` or `webhook` in its name is removed. `secrets.yaml` is
  never read.
- **Names**: names of people, Home Assistant users, the home (its name in Home Assistant), the car name and
  notify services become `<redacted>`, also inside log messages and texts.
- **Entity names**: entity ids of other integrations are replaced by the setting or blueprint input they are used for, e.g.
  `sensor.power_consumption` instead of `sensor.my_house_consumption`; other entities become `sensor.entity_1`
  and so on. Cable Juice Planner's own entities (`sensor.<prefix>_...`) are kept. Friendly names are removed.
- **Location**: Coordinates (the home and the car's location) are rounded to whole degrees (about 100 × 60
  km). The names of zones and other places a car or person tracker shows become `zone_1`, `zone_2` … (`home` and
  `not_home` stay). Addresses, streets, cities, postal codes, locations and Wi-Fi names are removed where they are
  stored as such. The time zone is kept.
- **Contact and network details**: e-mail addresses, web addresses (and any address with a user name in it), IP
  and MAC addresses, `.local` host names and Bearer and JWT access tokens are removed in their usual forms, also in
  log messages. Phone numbers and other host names are removed from entity attributes.
- **Device identifiers**: VINs written in capitals are removed also from log messages, VIN and serial numbers from
  entity attributes. Of devices only the manufacturer, model and firmware are exported: not their names, serial
  numbers or identifiers, and not the names of integration entries.
- **Services**: service names such as `number.set_value` or `zaptec.limit_current` are kept, so the blueprint
  actions can be read; notify services and scripts are named after your things and are replaced.

What remains is your energy data (consumption, prices, plans and history) and how your setup is built
(blueprint actions, integrations and device models). A log message or a text can hold something the
anonymisation doesn't recognise, so open the file (it is gzip compressed JSON) and check it before you upload it.
Cable Juice Planner never sends anything by itself; the file only leaves your Home Assistant when you upload it.

## Logs and debug info

- Turn on **Diagnostic file log** under **Configure → Advanced**. The log is written to
  `cable_juice_planner_<prefix>.log` in the config folder (2 MB, 3 rotated files).
- Or enable debug logging in `configuration.yaml`:
  ```yaml
  logger:
    logs:
      custom_components.cable_juice_planner: debug
  ```
- Call `cable_juice_planner.debug_info` under **Developer tools → Actions** (administrators) to see the internal
  state as a notification, which every user of Home Assistant can read. It is **not** anonymised, so don't post it;
  use the debug file from [Report a problem](#report-a-problem) for issues.

<!-- {% endraw %} -->
