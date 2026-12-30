# Recipes

Settings for typical setups.

## Commuter with fixed workdays

- [Work plan](rules/workplan.md) on, with km, departure and homecoming per workday.
- [Learn driving distance](learn-distance.md) on after a few weeks, so the km follow reality.
- [Forced charging below daily target](rules/manual-forced.md#-forced-charging-below-the-daily-battery-level)
  on as a safety net.
- [Charge on cheap power](rules/cheap-power.md) on, if you want the car filled when it is really cheap.

## No fixed pattern, or on holiday

- Work plan off, [optimal weekly charging](rules/weekly.md) chosen as the charging method, with a typical daily distance
  a little above a normal day.
- The car is always ready for a normal day, and filled up in the week's cheapest hours.

## Always full in the morning

- Choose [Smart](rules/smart.md) as the charging method: the car is charged to the max recommended level in the
  cheapest hours before the next departure (07:00 without a work plan).
- It costs more energy than only charging what is needed: see the comparison under the departure plan on the dashboard.

## Without a car integration (virtual EV)

- Skip the EV page in the setup.
- When you plug in, set *Virtual EV battery level* to the car's level (the dashboard shows the field).
- *Completed charging battery level* is where the car stops, and *Virtual EV max range* its realistic range.
- The charger must be controllable – the blueprint's **charger** section.
- While it charges, CJP counts the level up from the charger's kWh meter, also across hours and when it charges
  slowly; entering a level starts the count again from it, and unplugging ends it. Without an entered level the
  count starts at 0 %, and the departure notifications are not sent.
- Cars charge slower near full. *Learn charge power by battery level* (on by default) lets the plan count on that,
  learned [from finished charges](how-it-works.md#without-a-car-integration) with a 10 % safety margin on the power. It
  needs 3 finished charges, so let the car charge full now and then, and keep *Completed charging battery level* where
  the car really stops. The plan still starts from the virtual level, so enter it as exactly as you can. *Reset
  charging curve* starts the learning over.

Without a car integration there is no charge limit for the car, no public charging and no continuous
charging loss measurement.

## Car integration that updates slowly

Some car integrations update the battery level only every 30–60 minutes, so the plan and the charger
actions work on an old level – while charging the car's level is soon well behind. Turn on **Simulate
battery level while charging** on the EV page (*Configure → EV*):

- While charging, between the car's updates, the battery level rises with the charger's kWh meter, minus the
  [charging loss](charging-loss.md). It is shown in *Simulated battery level*
  (`number.cjp_<prefix>_battery_level`, the same entity as the virtual EV's battery level), next to the
  car's own level on the dashboard and in the history.
- Every new battery level from the car (or a new time in the car's *Last update* sensor) corrects the
  simulation, which keeps rising from there. A big jump at every correction means the charging loss is off.
- The meter only counts while the charger shows the car plugged in (and the car's charge cable, if set).
- The simulation stops 1 % below the car's charge limit (else the limit CJP publishes), so the car's own
  level confirms that the target is reached.
- When you plug in, a notification asks if the level matches the car's display. If the car's level is
  behind, enter the real one in *Simulated battery level*: the simulation rises from it until the car reports
  a new level.
- The plan, the charger actions, forced charging and load balancing use the simulated level. The charging
  history, driving efficiency, charging loss measurement, public charging and the departure analysis use the
  car's own level. The simulation is kept in memory: after a restart it starts from the car's level.

## Solar panels with the hourly sell price

- [Solar surplus charging](rules/solar.md) on, *Fixed solar sell price* −1.
- *Enable selling during expensive hours* on (default): in the day's 4 most expensive hours the surplus is
  sold instead.
- The car's charger must be able to set the current (charger or car), otherwise the surplus can't be followed.

## Solar panels with a fixed sell price

Your production agreement pays a fixed price and settles the difference to the spot price, so a sold kWh is
worth `fixed price − spot price` – negative when the spot price is above the fixed price.

- Setup: *Fixed solar sell price* = the fixed price. See [Fixed solar sell price](rules/solar.md#fixed-solar-sell-price).
- Selling during expensive hours is off automatically – charging the car with the surplus saves money there.

## Together with BattMind (home battery)

The home battery shouldn't be drained into the car – unless there is energy to spare.

Cable Juice Planner 2.0 gives every charger an entry of its own: BattMind knows those from version 1.3.4.

1. CJP setup → **House and home battery:** the home battery's level and power.
2. CJP settings: *Charge EV after home battery minimum level* (e.g. 80 %) and, if the car may use the
   home battery's surplus, *Home battery surplus to EV*.
3. BattMind setup → **Consumption:** leave **Ignore Cable Juice Planner chargers** on (the default), so BattMind
   finds the chargers of your cars here by itself. A charger that is not set up in Cable Juice Planner goes under
   **Ignored consumers**.
4. [BattMind's blueprint](https://github.com/dezito/BattMind-Integration/blob/main/docs/actions.md#ev-optional) →
   **EV (optional)**: the charger's power sensor, *While the car is charging* (discharge power 0), *Allow
   discharging into the car when* `switch.cjp_<car>_powerwall_discharge_above_needed`, and *Only above this
   battery level* `number.cjp_<car>_ev_charge_after_powerwall_battery_level`.
5. Optional, with phase sensors at the main meter: add BattMind's **Main fuse** (Add integration → BattMind → Main
   fuse; it is filled in from the [shared grid connection](load-balancing.md#home-battery-battmind)), turn on its
   protection and choose under **Home battery priority** whether the battery or the cars get the current first. The
   shared grid connection then uses BattMind's main fuse, margin, voltage and phase sensors.

## Two cars on one main fuse

Add a [shared grid connection](load-balancing.md), give each car a priority and the right phase order, and
add the house's phase sensors (HAN/P1) if you have them ([which ones](load-balancing.md#which-fuse-and-which-sensors)).

## A charger with a slow kWh meter (e.g. Easee)

Make a *Riemann sum integral* helper (method *Left*) of the charger's power sensor, and use it as the kWh
meter in the setup. The charging history and the [charging loss](charging-loss.md) then follow the charge
minute by minute.
