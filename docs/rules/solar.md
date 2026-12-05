# ☀️ Solar surplus charging

**Switch:** *Solar surplus charging* · only with solar panels configured

The car charges with the solar surplus – the production the house doesn't use – up to the **max.
recommended charging limit**.

<p align="center">
  <img src="../images/settings-solar-and-home-battery.png" alt="The Solar and home battery settings" width="380">
</p>

## How the surplus becomes charging current

Every interval CJP calculates the surplus and turns it into amps:

- **1 or 3 phases:** with a small surplus the car charges on 1 phase, with enough for the 3-phase minimum
  on 3 phases. The limits are set under *Solar charging* in the setup:

  | Setting | Default |
  |---|---|
  | 1-phase min. / max. current | 6 A / 16 A (0 = no 1-phase charging) |
  | 3-phase min. current | 5 A |

- **Borrow from the expected surplus:** the car may use the whole hour's surplus, even if charging only
  starts later in the hour. *Minutes to borrow* (default 15, 0–180) up to 60 splits the hour into periods
  (13:00, 13:15, 13:30 and 13:45 with 15 min; they start over at every full hour, so 45 gives 13:00–13:44
  and 13:45–13:59), and the surplus is used within those periods. Above 60 it is a rolling window that never
  starts over, and with 0 only the last planning interval counts.
- **Allowed difference:** how many watts above (+) or below (−) the surplus the car may charge (default
  −100 W: stay a little below, so nothing is bought). One exception: while CJP waits before a stop (see
  [limiting starts and stops](#limiting-starts-and-stops)). It counts only once the surplus is at least a
  fifth of the car's lowest step (volts × amps × phases; 276 W for 6 A on 1 phase at 230 V).

### See the steps for your setup

The dashboard shows them under *Settings → Solar → Read more*: a table with the surplus each step starts
at, the current, the phases and the charging power. It follows your charger voltage, the current limits
above, the allowed difference and the inverter limit (*Solar panels → Inverter max power*, default 5000 W:
steps above it are never used, so they are left out). It is rebuilt when CJP starts. With the defaults
(230 V, 3-phase 16 A charger, 1-phase 6–16 A, 3-phase from 5 A, −100 W):

| Surplus from | Current | Phases | Charging power |
|---:|---:|---:|---:|
| – | 0 A | – | 0 W |
| 1455 W | 6 A | 1 | 1380 W |
| 1595 W | 7 A | 1 | 1610 W |
| 1825 W | 8 A | 1 | 1840 W |
| … | … | … | … |
| 3665 W | 16 A | 1 | 3680 W |
| 4010 W | 6 A | 3 | 4140 W |

The car charges at the step closest to the surplus, so a step starts halfway to the one below it. Below
the first step it doesn't charge, and the last step is used for any surplus above it. The one exception is
the way from 1 to 3 phases while the switch below is on:

### Limiting the switching between 1 and 3 phases

**Switch:** *Limit switching between 1 and 3 phases* (`switch.cjp_<prefix>_solar_phase_damping`), **on by
default**, under *Settings → Solar*.

> **Every switch between 1 and 3 phases can strain the charger and the car.** A surplus close to the
> boundary (about 4000 W with the defaults) can switch the phases again and again, and some cars handle
> that badly. Leave the switch on unless you know that your charger and car are made for frequent switching.

With the switch **off** the phases are chosen from the surplus at every planning run, as in the table above.
The car then gets a little more of the solar power, but the charger may switch many times an hour (see the
examples below).

With the switch **on**:

- **From 1 to 3 phases** the surplus must have been enough for 3 phases at every planning run for 10
  minutes, or two planning intervals if that is longer (30 minutes with an interval of 15 or more; the
  planning runs at least every 15 minutes). Until then the car charges at the highest 1-phase step and
  leaves the rest of the surplus unused: it is sold, or goes into the home battery. A single run with less
  starts the wait again, and so does a long pause between two runs. A surplus that keeps crossing the
  boundary on its own, faster than the wait, therefore stays on 1 phase.
- **Back to 1 phase** it switches at once: staying on 3 phases would buy grid power.
- There is no wait when the plan before was not a solar one that charged: at the first solar charging,
  after the plan stopped for lack of surplus, after other charging (a planned hour, manual charging at full
  power, the fail-safe, a charger test) and after a restart of Home Assistant.

**Borrowed surplus and the wait:** close to the boundary, borrowing can itself switch the phases: surplus
builds up while the car is on 1 phase, and once it is used on 3 phases it is gone, so CJP goes back at
once. Borrowed surplus alone still reaches 3 phases when one borrow period has room for planning runs that
borrow and lie at least the wait apart. That depends on *Minutes to borrow* and the planning interval
together. Where it doesn't, those switches are gone, and what is above the highest 1-phase step is not
charged then. Where it does, the wait makes the switches fewer but does not remove them.

Examples from a simulation with a constant surplus of 3900 W and the default charger settings (switches
between 1 and 3 phases per hour, with the switch off and on):

| *Minutes to borrow* | Planning interval | Switch off | Switch on |
|---:|---:|---:|---:|
| 15 (default) | 5 (default) | 8 | 0 |
| 16 | 5 | 8 | 2 |
| 60 | 5 | 8 | 4 |
| 15 | 2 | 24 | 8 |

It also applies to *Allow manual solar-only charging*. [Load balancing](../load-balancing.md) still switches to
1 phase whenever the fuses need it. On a shared circuit where a car ahead charges on 3 phases, a car is not
held back on 1 phase: the circuit decides.

### Limiting starts and stops

**Switch:** *Limit solar starts and stops* (`switch.cjp_<prefix>_solar_start_stop_damping`), **on by
default**, under *Settings → Solar*.

> **Starting and stopping often can strain the charger and the car.** A surplus around the first step (about
> 1455 W with the defaults) or passing clouds can start and stop the charging again and again. Leave the
> switch on unless you know that your charger and car are made for that.

With the switch **on**, the wait is the same as for the phases: 10 minutes, or two planning intervals if that
is longer.

- **Before a stop:** when the surplus falls below the first step right after the car charged on it, the car
  keeps charging at the **lowest step** (6 A on 1 phase, about 1.4 kW with the defaults) for the wait. **What
  the sun doesn't give then comes from the grid or the home battery** – with the defaults at most about
  0.23 kWh per stop with a 10 minute wait, 0.7 kWh with a 30 minute one (planning every 15 minutes or more),
  when the planning runs on time: the car stays on that step until the next run.
  The wait runs from the first dip: a short burst of sun does not give a new one, only a surplus that lasts the
  wait does. So a flickering surplus ends in a stop. CJP books the charging by what was measured, so bought
  power costs the grid price. A solar sensor that is unavailable counts as no surplus, so it too is waited out
  first.
  - A charger that only charges on 3 phases waits on its lowest 3-phase step (about 3.5 kW from 5 A).
  - A car that charged on 3 phases goes to 1 phase to wait, which is a switch of its own; back to 3 phases
    follows the [phase wait](#limiting-the-switching-between-1-and-3-phases).
  - **A charger that can only start and stop, not set the current** ([chargers](../chargers.md)), would charge
    at its full power while waiting. When the automation made from CJP's charger blueprint has no steps that set
    the current (on the charger, in the car or as the circuit limit), CJP therefore **does not wait before a
    stop**, only before the next start. CJP reads this from `automations.yaml`. With your own automation, or one
    CJP can't find there, it can't tell: turn the switch off for such a charger.
  - **Several cars sharing a surplus:** while a car with priority waits to start, another may start on the
    surplus and then wait out its stop on grid power when the first one starts. If that happens often, turn the
    switch off for the car with the lower priority.
- **Before the start after it:** once stopped for lack of surplus, the car starts again only when the surplus
  has been enough at every planning run for the wait. The first solar charging of the day, and the start
  after a plug-in or after other charging, don't wait.

Only a lack of surplus is waited out. Everything else stops at once: an unplugged car, no charging rule, the
max. recommended charge limit, selling in an expensive hour, load balancing, a charger test. **No power is
bought to wait in the day's 4 most expensive hours.** *Allow manual solar-only charging* promises solar only:
it also stops at once, and only waits before it starts again.

With the switch **off** the car stops and starts at every planning run according to the surplus.

If your home battery must not feed the car during the wait, let your automation stop it from discharging
while the car charges ([BattMind's blueprint](https://github.com/dezito/BattMind-Integration/blob/main/docs/actions.md#ev-optional)
does).

**What it costs near the first step:** borrowed surplus starts from nothing every period, so it can't make
the surplus last for the wait. A surplus that only reaches the first step by borrowing no longer restarts the
car: it is sold instead of charged.

Examples from a simulation (not measurements; *Minutes to borrow* 15, planning every 5 minutes; per hour, with
the switch off and on):

| Surplus | Starts | Car kWh | Bought kWh |
|---|---:|---:|---:|
| 15 minutes 3000 W, 15 minutes 500 W | 2 → 0 | 2.15 → 2.38 | 0.98 → 0.90 |
| 5 minutes 2000 W, 5 minutes 800 W | 4 → 0 | 1.15 → 0 | 0.55 → 0 |
| constant 1400 W | 4 → 0 | 0.92 → 0 | 0.45 → 0 |

*Bought kWh* is what the car drew above the surplus of the moment, also what borrowing makes up for.

## In the plan

The expected surplus of the week (the solar forecast integration – Solcast, Forecast.Solar or Helios Forecast –
and/or CJP's own history per weather type) is used by [Foresighted AI charging](foresighted-ai.md),
[Smart](smart.md), [optimal weekly charging](weekly.md) and the [work plan](workplan.md): grid charging is only planned
for what the sun won't cover.

In a planned hour with an expected surplus the charger runs at full power: the sun gives its part and the grid the rest,
so the plan books only the rest of that hour (the kWh and price in the charging overview are the grid's). If the sun
falls short, more comes from the grid in that hour than the plan and its price show, and the next plan makes up what the
battery then misses.

On the day of a [trip](trip.md), or of work without a trip ([work plan](workplan.md)), the sun after the homecoming fills
the room the drive has made and does not hold back the charge before the departure. The sun until the last hours before a
trip, or before work on a day without a trip, comes on top of what is bought for it, and only counts instead of grid power
where the max level leaves no room for both: there the plan counts on the forecast, also for a need
well below the max level when much sun is expected. On a
day with work first and a trip later, the sun between them does not hold back the charge before work either.
Sun the battery cannot take (it is full, before the departure or after it) is not counted, neither its kWh nor its value.
A later departure is not charged in the hours before an earlier departure (work or a trip) where the sun fills the car
anyway.
The departure plan shows the level with the sun that has come by the departure, and with an hourly forecast the battery
graph places the sun of such a day in its hours.

## Selling in expensive hours

**Setup:** *Solar panels → Enable selling during expensive hours* (default on)

In the day's 4 most expensive hours the surplus is sold instead of charging the car, as long as the car
doesn't need it. This only applies with the hourly sell price – with a fixed solar sell price it is off,
because selling in the expensive hours doesn't pay there (see below).

## Fixed solar sell price

**Setup:** *Solar panels → Fixed solar sell price*

With −1 (default) a solar kWh is worth the hourly sell price.

Some production agreements pay a fixed price, but settle the difference to the raw spot price with you: a
sold kWh is then worth `fixed price − the hour's spot price`. With a fixed price of 1.00 kr:

| Spot price | A sold kWh is worth |
|---|---|
| 0.50 kr | 1.00 − 0.50 = **+0.50 kr** |
| 1.00 kr | **0.00 kr** |
| 5.00 kr | 1.00 − 5.00 = **−4.00 kr** (you pay) |

Set the fixed price here, and CJP values the solar surplus this way – in the plan, the charging history and
the cost of the battery level. When selling costs money, charging the car with the surplus saves it.

## Home battery

With a home battery configured (level and power) the dashboard shows these two settings in their own *Home battery* section under *Settings*. Without a home battery they are not created and not shown:

| Setting | Meaning |
|---|---|
| *Charge EV after home battery minimum level* (`number.cjp_<prefix>_ev_charge_after_powerwall_battery_level`) | the solar surplus only charges the car when the home battery is above this level – the home battery is filled first |
| *Home battery surplus to EV* (`switch.cjp_<prefix>_powerwall_discharge_above_needed`) | the car may also be charged **from** the home battery, but only with the energy above the level. Needs solar charging on |

CJP doesn't control the home battery. Create an automation that stops the home battery from discharging
while the car charges, and only allows it while the switch is on and the battery is above the level.
[BattMind's blueprint](https://github.com/dezito/BattMind-Integration/blob/main/docs/actions.md#ev-optional) has
inputs for exactly these two entities.
