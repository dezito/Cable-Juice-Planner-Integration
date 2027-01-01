# Multiple cars (load balancing)

If several cars charge on the same grid connection, together they can exceed the main fuse. A **Shared
grid connection** plans them together and keeps them within the fuse per phase; if a phase still goes above
it (a car ahead that starts after all, the house), the last car with current on that phase is limited at once.

## Setup

**Add integration → Cable Juice Planner → Shared grid connection:**

| Field | Meaning |
|---|---|
| Main fuse L1/L2/L3 | the limit per phase (or the share the cars may use together) – default 25 A |
| Safety margin | subtracted from the fuse for short peaks (default 1 A) |
| Current/power L1/L2/L3 (optional) | the house's measured current (A, mA), power (W, kW, mW, MW, GW) or apparent power (VA, kVA, mVA) per phase, e.g. from a HAN/P1 meter; not an energy (Wh, kWh) or a reactive power (var, kvar). An apparent power is the current itself; a power counts the phase at a power factor of 1, so with large motor or heat pump loads a current or apparent power sensor is the safer choice. Any other unit is read as amps. See [Which fuse and which sensors](#which-fuse-and-which-sensors) |
| Total grid power (optional) | the total power at the main meter (W, kW …; positive when the house draws from the grid), only to check the phase sensors with: see [Phase sensors that show too little](#phase-sensors-that-show-too-little) |
| Grid voltage | converts W and VA to A |
| Trip soon | a trip within this many hours gives the car precedence (default 12) |
| Grid available (island operation) (optional) | a binary sensor that is on while the grid is there and off when it is gone: see [Island operation](#island-operation) |
| Island limit | the most current per phase (A) the cars may draw while the grid is gone, 0 = none (default): see [Island operation](#island-operation) |

While [BattMind's main fuse](#home-battery-battmind) protects the main fuse, the page has only *Trip soon* and *Total grid power*: the main fuse,
the margin, the voltage, the phase sensors and the two island fields are BattMind's (change them on BattMind's main fuse), and a repair says
so. The site keeps values of its own for them, also while they are hidden, and uses them again when BattMind's main
fuse is turned off, disabled or deleted. A site added while BattMind protects the main fuse takes BattMind's values of
that moment as its own. A BattMind main fuse saved before it had the island fields leaves the site's own island sensor and limit as they are.

Then, for each car (under **Configure → Charger**, the *Load balancing* page):

| Field | Meaning |
|---|---|
| Priority | 1 = charges first |
| Phase order | which grid phases the charger's L1/L2/L3 are connected to: L1-L2-L3, L2-L3-L1 or L3-L1-L2. 1-phase charging uses the charger's L1, so the right grid phase is loaded |
| Phase sensors include this car's charger | on by default. Turn it off when the charger is on its own meter that the phase sensors above do not include (but behind the same main fuse): see [A charger outside the phase sensors](#a-charger-outside-the-phase-sensors) |
| Chargers on the same circuit (optional) | the chargers (HA devices) sharing one circuit limit, e.g. Easee chargers behind a master – see [Shared circuit](#shared-circuit-eg-easee-master) |

### Which fuse and which sensors

The **main fuse** here is the supply fuse of the house: the one between the grid and everything in the house, often in a cabinet by
the road or where the cable enters the house. It is not a breaker in your own panel, such as the charger's. If it blows, the
whole house is without power, and you usually can't replace it yourself: an electrician or the grid company has to come. The size
is on your grid agreement or on the fuse itself; ask an electrician if you are not sure, and don't open a sealed cabinet.

So the phase sensors must measure **everything behind that fuse**: the electricity meter itself (its HAN or P1 port) or a meter
right after it. A sensor for one circuit, the charger, the heat pump or the inverter shows only part of the current, and load
balancing then gives the cars more than there is room for. The one exception is a charger on its own meter: see
[A charger outside the phase sensors](#a-charger-outside-the-phase-sensors).

**Suggested sensors.** When Home Assistant has one meter that clearly reads the electricity meter of the house, the page of a new
grid connection is filled in with its L1, L2 and L3 and names the device they come from. Nothing is saved until you submit the
page, and you can change or clear them. On an existing grid connection saved sensors are never touched. With none saved, the page
only names the sensors it found; you choose them yourself. While BattMind's main fuse protects the main fuse, its sensors are used and nothing is suggested.

A set is only suggested when all of this holds:

- It comes from one of these integrations: Bitvis Power Hub, DSMR Smart Meter, EARN-E P1 Meter, HomeWizard (only the P1 meter), P1 Monitor or Tibber (Pulse).
- L1, L2 and L3 are on the same device, enabled, not hidden, and show a number now in the same unit. Current (A) is preferred to
  power (W, kW). Some of these integrations have the current sensors disabled until you enable them on the device's page.
- None of the meter's phase sensors shows exactly 0 at that moment: see [Grids without neutral](#grids-without-neutral). A phase
  that just happens to use nothing also gives no suggestion; open the page again later.
- There is only one such meter in Home Assistant, and no name, entity id or title of its integration points to a heat pump, a
  charger or another single load.
- The grid consumption in the Energy dashboard, if you have set it up, comes from the same meter (the same integration entry).
  When it comes from another one, a template or a helper, the meter found may be a sub-meter. Without grid consumption in the
  dashboard, its export and its whole-home meter count instead. Home Assistant's Energy integration must be loaded (it is
  part of the default configuration).
- Tibber has no other home, and BattMind's main fuse has no other sensor on any of the phases.

No suggestion does not mean that something is wrong: your meter may be read by another integration (Zigbee, MQTT, ESPHome, YouLess, DSMR
Reader, a clamp meter or an inverter's meter), where Home Assistant can't tell what it measures. Choose the sensors yourself then.

**Check them, suggested or not.** Turn on a large load, such as an oven or a kettle, and see that the sensor of the phase it is on
rises by about what it draws (2300 W is 10 A at 230 V). Do it on **each** phase, and in each part of the house (the garage, an annex), so you
know that nothing is left out. Never use a sensor that stays at 0.

**Current or power.** Choose current (A) when the meter has it. A power (W, kW) counts at a power factor of 1, so it shows too little for
motors and heat pumps.

**With solar.** Load balancing can't tell export from use: a current without a sign, and a power that is negative during export,
both count as use. That is safe for the fuse, but while you export a lot, the car gets less current or none. Sensors with only the power taken from the
grid (import) avoid that, but they are power, with the drawback above.

**Tibber.** When a measurement from the Pulse lacks the current of a phase, Home Assistant keeps the last value and reports it again.
Load balancing then takes an old value for a new one and can't see a rise on that phase. Don't use the sensors if one of them often stands still
while the load changes.

**One-phase house.** The meter has no L2 and L3, so nothing is suggested. The house is only measured with all three fields
filled in: with fewer, the fuse is a fixed budget for the cars, as without phase sensors.

### Grids without neutral

In some grids there is no neutral, and the loads are connected between two phases (3x230 V, such as the IT grids in Norway and some
older grids in Belgium). Some meters there measure only two of the three conductors, and some of them report a constant 0 for the
third, often L2. Load balancing would believe that nothing uses that phase and give the cars the whole fuse on it. So:

- Test every phase as above. A sensor that stays at 0, or doesn't follow the load, must not be used.
- If one phase isn't measured, leave all three fields empty and set *Main fuse* to the share the cars may use together (see below), or
  use a meter that measures all three conductors.
- Use current sensors (A). A power per phase is not the current of a conductor there.

### Without phase sensors

Without phase sensors, the fuse is a fixed budget for the cars, and the chargers' *Charging power* sensors
show what each car really draws. With all three, the house's consumption is subtracted too. Either way, an
overloaded phase limits the last car with current on it at once.

## How it works

- **Order:** the cars are ordered by priority. A car below the daily minimum, or with a trip within *Trip
  soon*, goes first.
- **Always charge** (the [charging method](rules/foresighted-ai.md#always-charge-and-do-not-charge)): the car asks for
  full current while it is plugged in and not full, within the same limits and priority. It books no hours, so it
  reserves nothing ahead for the cars behind it; the live limit still holds for all of them.
- **Planning:** each car gets a capacity per hour: the fuse minus the margin, minus the house's expected
  consumption (the average of the same hour over the last week, only with phase sensors), minus what the cars
  ahead have reserved. If there isn't room for full current, the car charges with fewer amps, and the rest
  is planned in other cheap hours. An hour of the day without a forecast counts the forecast's highest hour; without
  any forecast the plan counts what the meter last showed, and no room at all before the meter has reported. It never
  plans as if the house used nothing for lack of data.
- **Changing a setting of load balancing** reloads it: the new one starts from what each car had been given, and the
  reload itself does not calculate the cars without load balancing. When load balancing is removed or disabled, the
  cars are calculated without it after 30 seconds (or at their next calculation).
- **Without data of the house** (phase sensors that have not reported and no forecast) the plan has no room (right after a restart without a
  forecast it may have too little, until the phase sensors surely show the cars' draw), and no
  *not ready* notice is sent for a departure: it is missing data, not a lack of hours. A departure that needs more
  than a full battery is still told.
- **1 or 3 phases:** the highest power that fits within the available current per phase is chosen. So a car
  can switch to 1 phase when a phase is full.
- **Live:** the amps are always limited to what is available right now. A car ahead counts with what it
  really draws, not with what it was given, so current it doesn't use (a car that doesn't start, a full
  battery) goes to the next car in line – but not at once: see the next point. If a car ahead
  changes its plan or its current, the cars behind are recalculated after 15 seconds, and else at their next calculation (their
  interval, at most 15 minutes).
- **Current that was just given waits 2 minutes:** a car takes a moment to start. Current that a car ahead was just given and does
  not draw yet counts as used for the cars behind for 2 minutes. If it is still not drawn then, the cars behind are calculated
  again and may get it. Only the part the car was raised by waits: what it had before and doesn't use stays with the cars behind. The
  current a car behind already has is not lowered by this, but it is as soon as the car ahead draws what it was given. Only a
  charger whose status says that no car is plugged in holds nothing back: a full car that is given current may start again (its charge
  limit was raised). A car that is given new values again and again (charging on solar) without drawing any more holds back the last raises
  only, and no raise to a current that it was first given 5 minutes ago or more, so one and the same current is held back for 7 minutes at
  most. A current it has not been given before always gets its 2 minutes. This starts over when the car draws more or has not been raised
  for 4 minutes. This is with phase sensors; without them, on a charger on its own meter and in island
  operation all that the car ahead was given counts for at least those 2 minutes, as described below. The home battery has
  [its own rule](#home-battery-battmind).
- **With phase sensors** a sensor that has not reported for 5 minutes (also an unchanged value counts) is no
  reading: a meter that hangs at a low value would free current and hide an overload. Then the cars are
  counted as without phase sensors, below, and the house counts with the higher of its last measured
  consumption and the hour's forecast (the forecast's highest hour when this hour has none) – in the cars'
  amps and in the overload check. With none of them (after a restart, before the meter reported, without a
  forecast) the cars get no current until the meter reports (they are recalculated then). While only one sensor gives
  nothing, the other phases also go on with what their own sensors show, when that is more, also in the overload check. A car's *Charging
  power* sensor that has not reported for 5 minutes, or has no reading in a power unit (mW, W, kW, MW, GW; an
  energy unit such as Wh or kWh is no reading here: it may be a meter picked by mistake), counts
  for the cars behind
  with what the car was given, and a stale reading is taken from the house
  with at most that – and not at all when the car's status says it is not charging (a full car can't hide the
  house, and a car that charges steadily doesn't count its own charging as the house). One without a reading
  in a power unit is not taken from the house, and a fresh reading is taken at most as what the charger can
  draw (its maximum current plus 10 %), also in the house forecast. A phase sensor in an energy unit (Wh,
  kWh …) or a reactive power (var, kvar, kvarh …) is no measurement: an energy meter can't tell the current right
  now, and a reactive power is only part of it. The house then counts as above
  without a measurement (the whole budget without a last measurement or forecast, so no current for the cars;
  otherwise only an estimate: the fuse is not protected by a measurement), the house forecast is not updated, and a repair names the sensors until no
  phase sensor reports an energy or a reactive power any more. The forecast reads the unit the statistics were recorded
  in: after a fix it is updated again once the recorder's own repair for the statistics is fixed (the log says so
  once). A phase sensor in an apparent power unit (VA, kVA, mVA) is VA on the grid voltage; one in any other unit that
  is neither a power nor an apparent power unit is read as amps.
- **Sensors that report at different times:** the house is what the phase sensors show less what the chargers show. A charger
  that reports faster or slower than the phase sensors would make the house look smaller than it is for a moment. A car
  is therefore given more current only when there is room for it whichever of the two is ahead:
  - what a car began to draw counts as part of what the phase sensors show from a phase reading taken 20 seconds later,
  - when a car's current was lowered, or its status says that it stopped, its *Charging power* from before that counts at most
    as what it has now, until the sensor has reported again (at least 20 seconds later) or the number is more than 5 minutes old.
    Until then it does not count more either when the car is given current again.

  The current a car already has is not lowered by this, only by what the phase sensors show, and a change of up to 0.5 A (standby) does
  not count. A raise that is held back is calculated again when the draw of all the cars has been steady for those 20 seconds (while one
  phase sensor gives nothing, at the car's next calculation, at most 15 minutes later). While a
  car's draw keeps swinging there may be no such moment: the held car then waits for its next calculation, and gets the raise only
  if the draw is steady just then. Changing a setting of load balancing keeps what is known of the cars' draw. After a
  restart a charging car keeps its current, and a raise waits those 20 seconds. What can't be seen: a car that stops or draws less
  by itself while both its status and its *Charging power* are late looks like a house that uses less, and a car can then get too
  much until one of them reports. And when the house rises again right after a car was lowered, a *Charging power* from before that may
  hide it until the charger reports, so the car is lowered again later. Choose sensors that report at least every 30 seconds if the charger has them.
- **Without phase sensors** the *Charging power* sensor (in a power unit) of each car is the measurement, so the
  cars ahead are counted carefully. A car ahead counts with what it was given, unless **all** of these hold:
  - its current was raised more than 2 minutes ago (the charger needs a moment to start),
  - its charger status surely means not charging – *completed*, *complete*, *charge_complete*, *finished* (and the
    other built in completed and not ready states, e.g. *charging_finished*, *unplugged*), *off*,
    *disconnected*, *ready_to_charge*, *awaiting_start* or *awaiting_authorization*, in any case (*Complete* is
    *complete*), and a state that the charger blueprint's *States that mean done* names for this status entity
    (see [the charging state](charger-control.md#charging-state)). *Charging*, a status that may also mean
    charging (*on*, *connected*, *ready* …), an unknown one or none counts as charging (a power sensor that
    hangs at 0 W must not give its current away),
    A plugged-in status that does not say why (*connected_finished*, *wait_for_car*, *SuspendedEV*, *SuspendedEVSE*,
    *Finishing*) counts as not charging only while its power sensor reads below 500 W (fresh, see below); at 500 W or more it
    counts as charging. OCPP *Preparing* is never counted as not charging (OCPP 2.0.1 shows it while the car charges),
  - its power sensor has a reading in a power unit,
  - both its status and its power sensor reported within the last 5 minutes (also an unchanged value: a lost
    cloud connection keeps the last values, and a car that starts would not be seen). A sensor that only
    reports when its value changes therefore frees current for at most 5 minutes after its last change,
  - and no other car uses the same power sensor (one charger for two cars shows both).

  Then all its measured power may be on one phase – a car can charge on fewer phases than it was given – so
  only what no phase can draw is freed: a car given 3 × 16 A that still draws 2.3 kW (10 A) after its charger
  stopped (e.g. preconditioning) frees 6 A per phase, one that draws 0 W frees all of it. In practice current
  is freed mostly by a car that doesn't start or is full. A car ahead that charges without having been given
  current (charging without a rule) counts with all of its power on each of its phases.

  *ready_to_charge* and *awaiting_start* are also what a car waiting for its own timer shows: when it starts
  by itself, the overload check below limits the car behind, as fast as the status or power sensor reports.
  If the sensors stop reporting, the car ahead counts with its current again after 5 minutes: CJP checks every
  30 seconds and limits the car behind when that is too much for the fuse.
- **Overload:** if a phase exceeds the fuse less the margin (the same limit the cars' budget uses) – measured by the phase sensors, or without them the sum of the
  chargers' power (counted the same careful way) – a charging car is limited at
  once: the one with the lowest priority of those that have current on that phase (when none of them has, the one with the lowest
  priority of all, since a car may draw on another phase than it was given), and checked again every 21 seconds while it is still too much. Without phase sensors (or when one has
  no number or has not reported for 5 minutes; the house then counts as above), the reaction comes when a charger's power or status changes or a car ahead gets more current,
  so a car ahead whose status says it charges, or that gets more current, limits the car behind at once,
  even with a slow power sensor. A charger whose power is more than 10 % above all it was given (it did not
  follow a limit yet, or did not switch to one phase) counts with its power spread over the phases it can use,
  so that is seen – an overdraw on fewer phases than it was given is not (only the phase sensors see that), and
  one on a power sensor that two cars share is seen by the overload check but not by the budget. A car that charges
  without having been given current counts with its power spread over its phases here, so another car is not
  limited for a draw that may not be there.

- **Main fuse check:** the house forecast's hourly mean current of each phase is compared with the raw main fuse (the
  margin is not taken off here). A phase with a mean of more than 1.25 × its fuse for 3 hours or more in the last 7 days
  raises the repair *The house and the cars draw more than the main fuse (load balancing)*, which names the phase: either the
  main fuse is set too low, or a phase sensor measures something else. It is a warning only, nothing is limited by it, and it
  goes when the next forecast no longer finds it. See
  [Repairs from the health checks](faq-troubleshooting.md#repairs-from-the-health-checks).

**Example:** a 25 A fuse with 1 A margin, two cars with 3 × 16 A. Car 1 (priority 1) charges at 16 A. The
house uses 5 A on L1. Car 2 gets 25 − 1 − 5 − 16 = 3 A on L1 – too little, so it is planned in other hours
(or with fewer amps once car 1 is done).

## Island operation

For an inverter that keeps the house running when the grid is gone, the main fuse is no longer the limit: the inverter's
backup output is, and it can be far lower. Set **Grid available** to a binary sensor that is *on* while the grid is there, and
**Island limit** to the most current per phase (A) the cars may draw without it: what the backup output can give, **less what
the house itself needs**. While the sensor is *off*, that is the limit for the cars when it is lower than the main fuse (less the margin). A sensor that reports a fault or "off-grid" instead can be turned around with a template binary sensor.

- **Only an explicit *off* counts.** *Unavailable* and *unknown* change nothing: the last explicit state stays (an inverter's
  integration often goes unavailable during the very outage this is for), also over a reload of load balancing (an option saved,
  BattMind's main fuse changed). A sensor that has not said *on* or *off* since the start gives no limit, and so does an island
  limit of 0 or one that is not a number.
- **The house is not counted while islanded.** The phase sensors sit on the grid side and show a valid 0 A without the grid,
  and the house's last measurement and forecast are net grid import, which a home battery or solar hides. So the island limit is
  what the cars may draw, and the house is already taken off it by you: set it too high and the inverter's output is overloaded.
  The cars are counted from the chargers' *Charging power* sensors (as without phase sensors), and a charging car above the
  limit is limited at once, the last charging car first.
- **Only what the cars draw now is limited.** The plan for the coming hours is the same with and without it, since an outage
  has no known length; the charging rule shows *Island operation: … A on … phase(s)* (or *waiting for available current*) while
  the island limit is below the main fuse and a car is limited. The sensor *Available L1* and its *fuse* attribute show the
  island limit while islanded, and *islanded* says so; the house sensors show 0 A then, and the house forecast learns the hours
  without the grid as hours with a low house (the live limit does not use it).
- **A limit, not a command.** CJP never commands the inverter. A car that can't have its minimum current within the island
  limit is stopped through the charger action like in any load balancing, and it starts again when the grid is back.
- **One value for every phase.** A backup output on one phase only is not told apart: the limit applies to each phase.
- **BattMind:** while [BattMind's main fuse](#home-battery-battmind) protects the main fuse, the sensor and the limit are set
  there (BattMind itself changes nothing because of them); otherwise on this page. A charger that is not on the inverter's backup
  output has nothing to limit.

## Phase sensors that show too little

With a **Total grid power** sensor and all three phase sensors, CJP compares them over 10 minutes at a time. The current of the phases
times the grid voltage can never be below the real power, so when they show clearly less (the total is more than 20 % plus 300 W above them) three
times in a row, the repair *The phase sensors show less than the total grid power* says so: a phase has a wrong sensor or unit, or
one sensor is used twice. Load balancing would otherwise believe that there is room under the fuse that is not there.

It is a warning only: it changes no current. Periods with less than 1 kW from the grid (and export) are not judged. Phases that show **more** than the total are
normal (reactive power, or one phase that exports while another imports) and are not reported. It goes by itself when the sensors have
agreed three times in a row.

## A charger outside the phase sensors

If a car's charger is on its own meter that the phase sensors of the shared grid connection do not include (but is behind
the same main fuse), turn off **Phase sensors include this car's charger** on that car. This is separate from *House
consumption includes this car's charger* on the house page, which is about the house consumption sensor used for the solar
surplus; set each one to what that sensor measures.

Nothing is protected less because of it, the charger's draw is only added where the sensors can't see it:

- **Overload:** its draw (from its *Charging power* sensor, counted the same careful way as without phase sensors, and with
  what the car was given when there is no fresh reading) is added to the measured phase current, and the check also runs
  when its power or status changes or its current is raised. The last charging car on the phase is limited at once if the sum is above the fuse less the margin.
- **House:** the car's draw is no longer taken off the measured phase current to get the house, since the sensors never
  held it. The house forecast does the same (it is updated when a car joins, e.g. after you changed the setting). If
  an inside and an outside car share one power sensor, nothing is taken off for either (the house counts higher).
- **Cars behind:** a car ahead on its own meter counts the way a car ahead counts without phase sensors: with what it was
  given until its power sensor and status show that it does not draw (a fresh 0 W right after a raise frees nothing).
- **Main fuse check:** the car's draw is added to the phases before the repair compares them with the fuse. When the
  charger's statistics don't cover every hour (no or a wrong unit, missing hours) nothing is judged and the repair stays
  as it is.

Without phase sensors the setting changes nothing: the chargers' power sensors are the measurement. While the phase sensors
measure nothing, the cars are counted from their power sensors and the house from its last measured value or the forecast,
which were calculated with the setting.

Both wrong ways cost something. With the setting on for a charger that the sensors do not include, the house looks too small
by its own draw and an overload from the charger is not seen: this is the unsafe one. With it off for a charger that the
sensors do include, its draw is counted twice: the car itself is limited more than needed (its own budget sees its draw as the
house), the other cars get less current, and the repair *The house and the cars draw more than the main fuse* may appear.
To check, let the car charge and watch the phase sensors: if they rise by what it draws, they include it. If you can't
check, off is the safe side for the fuse.

**The check that tells you.** Cable Juice Planner also watches the charger's own steps. When the charger's power clearly
rises or falls by at least 1 kW, the phase currents should follow by the same current (the power divided by the voltage,
summed over the three phases, so one phase and three phases count the same). Each step is judged 5 minutes after it, because a cloud charger and a slow sensor report late; a
step is counted once per 5 minutes, however many samples a ramp gives. It judges a step only when the phase sensors
report after it, the charger's own power reports within 5 minutes after the step (a power reading that comes later leaves
the step unjudged), the charger holds its new power, and no other charger, solar or home battery change in the window can
hide it. A step that says *no change* needs a phase reading from before the 5-minute window, and every solar and home battery
sensor must have reported after the step settled; a sensor that did not report is no evidence either way.
While solar or a home battery is active, a phase sensor without a sign can hide a step (an export that turns into an import reads the
same), so such a step may be left unjudged. If the solar or battery sensor is unavailable, for example an inverter that is off at
night, no step is judged meanwhile: with charging only at those times the check never answers.
Three clean steps that agree make a verdict; a single unclear step makes none. It never changes the setting or the
load balancing. It shows one repair per car:

- ***The phase sensors do not show the charger of …*** (the setting is on): the phase currents did not follow the
  charger's steps. Load balancing then takes the charger's current off a house that the sensors do not show it in, so the
  house looks smaller than it is and the cars can be given more current than the main fuse allows. Check whether the charger
  has its own meter; if so, turn **Phase sensors include this car's charger** off for that car. A home battery that CJP does
  not know can cover the car's current the same way: then the sensors do not change either.
- ***The phase sensors also show the charger of …*** (the setting is off): the phase currents followed the
  steps. The charger's current is then counted twice, so the car is limited earlier than it needs to be. If the sensors do
  measure the charger, turn the setting on.

The repair goes away when the setting is changed, or when three clean steps in a row show that the phase currents agree with
the setting: they follow the charger's steps with the setting on, and they do not with it off. Unclear steps keep it as it is. Changing the setting removes the repair that does not fit it.
After a restart the repair is not shown again until three new steps have been judged, so an old verdict is not shown as current.
When the phase sensors were moved to other clamps, an old disagreement is cleared only when the charger reports before the
phases, or when the setting changes.

## Home battery (BattMind)

[BattMind](https://github.com/dezito/BattMind-Integration) can keep the home battery's charging from the grid within the
main fuse with its own **Main fuse** entry ([Main fuse](https://github.com/dezito/BattMind-Integration/blob/main/docs/main-fuse.md)).
The main fuse belongs to the house, so while BattMind protects it, the shared grid connection uses BattMind's main fuse,
margin, voltage and phase sensors instead of its own, and BattMind asks it how much of the cars' current the batteries
may use. **Home battery priority** on BattMind's main fuse decides that:

| Choice | The battery's grid charging … |
|---|---|
| Home battery first (default) | may take the current that charging cars draw now, up to what they were given, but not the current a car was given a moment ago (under 2 minutes) and does not draw yet. The phase can then go above the fuse less the margin, and the overload check above limits the last charging car; at its next calculation it gets only what the battery left |
| Urgent cars first, then the home battery | leaves room for an urgent car (under its daily minimum or with a trip soon), and may take the current of the other cars (not what they were just given and do not draw yet, as above; and none of it on a phase where more than 0.5 A is kept free for an urgent car) |
| Cars first | gets only what the house and the cars leave, and keeps free what a car's plan asks for but does not draw yet (it was limited or stopped for lack of room, or is starting) |

A car counts with what its own *Charging power* sensor shows, and only with a reading from the last 5 minutes. Without one,
or with a sensor the cars of two chargers share (it shows both), a car behind the battery gives it nothing (during the first 2 minutes after
it was given current, all it was given is kept free), and a car ahead of it keeps all it asks for free. Current that is kept free
for one car (more than 0.5 A, a charger draws a little under its setpoint) is never offset by what another car draws: while it is kept free on a phase, the battery gets no current from the cars on that phase. That holds for a battery that is already charging too: it is cut for the overload instead of the car being limited, until the car draws what it was given (at most 2 minutes after a raise). A car gives at most what it was given: what it draws above that (e.g. charging without a rule) gives
nothing, the overload check can't take it back. A car outside the phase sensors (*Phase sensors include this car's charger* off) is not in what BattMind
measures: ahead of the battery all it asks for or draws is kept free, behind it what it draws above what it was given is.
A shared charger counts once: only the car on it asks for current, the others ask for nothing and keep nothing free (while
none is known, none does). Its *Charging power* sensor shows the car on it, so that car counts with it as above, but
only where its phases are sure: a charger that cars charging on different numbers of phases can use (the car chosen may
not be the one plugged in, also when one of them is on another charger now), a guest's car (on any charger), or cars of one charger that don't agree whether the phase sensors include it,
give the battery nothing. Outside the phase sensors what the charger draws is counted once.
While the phase sensors measure nothing, BattMind does not charge from the grid.

With *Home battery first* (and for the cars that are not urgent with *Urgent cars first*), the battery takes the cars'
current by at most 2 A per phase a minute (also when it starts), so a phase can briefly be above the main fuse less the margin, until the overload check has limited the car (at once when the phase
sensors report, at most 21 seconds after an earlier limit of the same car). The protection is reactive: it can't promise that a phase never goes above the limit. The
margin is what absorbs that, so a margin of a few amps is wise when the home battery charges from the grid.

CJP limits a car to the same amps on all of the phases it charges on (the busiest phase decides), so it never hands a
3-phase car 16/16/5 A. Different amps per phase would not help with the chargers tested: an Easee Home with a 3-phase Tesla
given 16/10/6 A per phase (`set_circuit_dynamic_limit`) reported an output limit of 6 A and the car drew about 6 A on all three phases,
so the lowest phase decides. Other chargers and cars are not tested.
CJP does not move a 1-phase car to another phase: it charges on the charger's L1 (see *Phase order*).

The cars' calculation does not change: the battery's charging is part of the house's consumption, as before. With *Home
battery first* that matters more, though: the house forecast learns the hours the battery filled the phases, so the cars
are planned with less room in those hours of the day.

## Solar surplus between cars

The priority also decides who gets the solar surplus. The car with priority 1 has the first right to it, then
priority 2, and so on. Each car calculates its surplus as the solar production minus the house's consumption, and
the house's consumption includes the other cars' charging **only for the cars ahead of it**: car 2 sees what car 1
charges with as consumption and only gets what is left, while car 1 doesn't count car 2's charging (see
*Ignore chargers of cars with lower priority* on the house page). If every car left
out every other car's charging, they would each count the same surplus as theirs. Cars with the same priority
count each other's charging as consumption, so the default (everyone priority 1) is the careful choice. A charger
you added yourself under *Ignored consumers* is always subtracted, so don't add the charger of a car ahead of this
one there. Turn the setting off if the house consumption sensor doesn't include the chargers. A car whose charger
has its own meter (*House consumption includes this car's charger* off on that car) is never subtracted by the others:
the house sensor doesn't include it, so the cars behind it and those with the same priority add its charging to their
house instead, and the order above holds as with one meter (without a reading from that charger it counts with its
most).

The right is by priority only, also when the car behind charges from the grid at that moment (a trip soon or a
car below its daily minimum goes first in the *current* limit, but not in the solar surplus): the car ahead then
counts the surplus as its own, and the car behind pays the grid price for its charging. The priority only exists
with a shared grid connection (the *Load balancing* page); without one every car has priority 1.

## Shared circuit (e.g. Easee master)

With [charger entries](getting-started.md#charger) the circuit is chosen on the charger's *Load balancing* page.
When a charger's *sensors* page replaces the circuit's device with one that is in no circuit, the circuit
follows. In every other case the circuits stay as chosen here: check them after changing a charger's sensors.

Some chargers share one circuit limit: with Easee, the circuit (set on the master) limits the current per phase
for all its chargers, and each charger has its own charging current. If every automation set the
circuit, they would overwrite each other.

**Setup:** on a charger's *Load balancing* page, select the charger itself and the other chargers of the circuit
under **Chargers on the same circuit**. The page shows each charger of the circuit and the cars using it. The
circuit is stored once in the shared grid connection, so the other cars of the circuit show the same selection;
a change made from one car (adding or removing a charger, or clearing the field) applies to all of them. A car
belongs to the circuit through the device of its charger entities (status, power, energy …), so a car whose
charger entities have no device cannot be linked. A charger can be on one circuit only.

**What happens:**

- Every car of the circuit gets the same `circuit_phase_1_amps` … `_3_amps` on its charger action: the **sum**
  per grid phase of what the circuit's cars charge with (0 when none of them charges), at most the fuse minus
  the margin – so when a car behind got current a car ahead doesn't use, the circuit still keeps both within the
  fuse if the car ahead starts after all. This cap knows only the fuse: the house and cars outside the circuit
  are not subtracted from it (they are in each car's own amps and in the overload check). The sum, not the
  highest value, because the circuit limit is shared – two cars at 16 A need 32 A on the circuit. The values
  are grid phases (the cars' phase order is applied); without a shared circuit they are the car's own circuit
  limit, as before.
- The circuit limit decides 1 or 3 phases for all its chargers. The first charging car in the order (priority,
  urgent first) decides; a car behind it on the circuit only charges on the same number of phases, or waits
  when that doesn't fit (e.g. 1-phase solar charging while the car ahead charges on 3 phases). A car whose
  charger only charges on 1 phase is not switched and doesn't decide it.
- In the [blueprint](charger-control.md#shared-circuit), fill in **Set circuit current** only in the automation
  of the charger that is the master; leave it empty in the others.
- A linked circuit is never changed by
  [Set circuit limit to 0 A when stopped](charger-control.md#set-the-circuit-limit-to-0-a-when-stopped) (the option for
  a charger that is alone on its circuit): its limit is the sum above.

## Fail-safe

When only a car's calculation fails, CJP still runs, and so does load balancing: the car charges at max. current, but never
with more than is available for it. The charging rule and the notification say what it got. If there is not enough for its minimum,
the charger is stopped until there is (`mode` is `normal` then, because the blueprints start the charger on `error`; `plan_failed` is
still `true`). If load balancing itself fails for a car, what is available for it is not known: the car gets no current until it is,
and the log says why. The charging rule can then only say that the car waits for available current, so from the second failure in a row the repair
*Load balancing can't work out the current for the car* names the error. It disappears when load balancing works for the car
again. If load balancing can't be told what a car was given, that car's current is not raised until it can.

Load balancing runs inside Cable Juice Planner. When CJP stops calculating (or its action is unavailable) for
**Fail-safe after** minutes (default 20), the [blueprints](charger-control.md#fail-safe) take over: the charger's
automation charges with its **Fail-safe charging current** on **Fail-safe phases** (default 16 A on 3 phases), whatever
the plan says, and the car's automation starts its car with the car's own fail-safe current (*Start the car in fail-safe*). Every charger's
automation does that on its own, and nothing keeps the chargers within the main fuse any more: the fail-safe currents
of all the chargers with a car plugged in, together with the house, must fit within the fuse on every phase. Set
**Fail-safe charging current** and **Fail-safe phases** in each charger's and each car's automation so that they do:
a lower current, or fewer phases, the more chargers share the fuse. A charger and a car that cannot set the
current give no fail-safe current to count: the car charges with what the charger gives, which also counts against the fuse.

On a [shared circuit](#shared-circuit-eg-easee-master) the circuit limit in fail-safe is the fail-safe current of the
charger automation that sets it (the master's), which the circuit's chargers share. Each charger's own limit is still
its automation's fail-safe current.

## Sensors

| Sensor | Content |
|---|---|
| `sensor.cjp_site_available_l1` … `_l3` | current per phase not given to any car (the `cars` attribute shows the order, each car's request, what is available to it now – where unused current of the cars ahead counts, with phase sensors 2 minutes after they were given it – and the cars sharing its circuit) |
| `sensor.cjp_site_house_l1` … `_l3` | the house's current per phase, excluding the cars |
| `sensor.cjp_site_grid_l1` … `_l3` | the current per phase at the main meter: the phase sensors as they are, the house and the cars together, which is what the main fuse carries. **Unavailable** without phase sensors, without a fresh reading on every phase and during island operation: never 0 and never the whole fuse |
| `sensor.cjp_site_chargers` | the [charger entries](getting-started.md#charger) behind the grid connection |
| `sensor.cjp_site_status` | **Protecting the fuse** (`active`: the phase sensors measure), **No phase sensors** (`no_sensors`: the chargers' power sensors are the measurement), **No measurement** (`no_measurement`: a phase sensor has no fresh number, or is in an energy or reactive power unit, which is no measurement), **Over the fuse** (`overloaded`: a phase shows more than its main fuse) or **Island operation** (`islanded`). The fuse (the island limit during island operation), the margin and whether BattMind's main fuse is used as attributes |
| `sensor.cjp_site_load` | how much of the main fuse the busiest phase uses (%), above 100 when it is over. **Unavailable** without a fresh reading on every phase, without phase sensors when a phase's main fuse is 0 and during island operation: never 0 and never the whole fuse |
| `sensor.cjp_site_members` | how many cars are behind the main fuse, their prefixes in order as the `cars` attribute |
| `sensor.cjp_site_allocated` | what the cars are given now together (W): their requests on every phase at the voltage |
| `sensor.cjp_site_batteries_allocated` | what BattMind's batteries that charge from the grid may take together now (W), read from BattMind's main fuse (its *Allocated*). **Unavailable** without BattMind's main fuse, or while one of the batteries has no limit yet |
| `binary_sensor.cjp_site_islanded` | on while the grid is gone and an [island limit](#island-operation) is set; off otherwise, also without a grid-available sensor |

BattMind's [main fuse](https://github.com/dezito/BattMind-Integration/blob/main/docs/main-fuse.md#the-main-fuses-own-sensors) has the
same keys (`sensor.battmind_site_…`, `binary_sensor.battmind_site_islanded`), but not the same meaning in every detail:
- Its `site_grid_l1` … `l3` is the same as here: the current at the main meter, the house, the cars and the batteries together.
- Its `site_house_l1` … `l3` is the house's own current: the meter less the cars (from this site) **and less the batteries** (their power sensors), unavailable without a fresh number for all of them. It is net of solar and only right while every phase imports (a phase sensor has no sign: an export reads like an import). While BattMind's protection is off this site uses its own phase sensors, so the numbers can differ. Here `site_house_…` is the house without the cars, a home battery that charges from the grid is still in it, with a forecast as a fallback when the meter has no number.
- Its statuses are `active`, `off`, `no_sensors`, `no_measurement`, `overloaded` and `islanded`: it has `off` (the protection is off) where this site has no such status; both say *Island operation* when the grid is gone and an island limit is set (BattMind only while its *Protect the main fuse* is on, and after a reload it starts from *not islanded*; this site keeps the state through a reload).
- Its `site_allocated` is what the batteries that charge from the grid may take; here it is what the cars have been given. Each shows the other's power too: `site_cars_allocated` there, `site_batteries_allocated` here.
- Its `site_available_l1` … `l3` is the fuse less the margin and what is measured; here it is the fuse (the island limit during island operation) less the margin, the house without the cars and what the cars have been given.
- Its `site_available_…` is **unavailable** without a fresh reading; here `site_available_…` and `site_house_…` keep showing the last measurement or the forecast, so an automation made for BattMind's sensors must not read them as free room without checking `site_status`.

When this site uses BattMind's main fuse, its device is shown as connected via BattMind's main fuse device (set when the site starts,
so reload the site if BattMind's main fuse was created after it).

The current per car is in its own [action entities](charger-control.md#the-action-entities) – the
blueprint needs no changes for load balancing, only for a [shared circuit](#shared-circuit-eg-easee-master).
