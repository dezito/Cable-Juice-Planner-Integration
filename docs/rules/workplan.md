# 🏢 Work plan

**Switch:** *Work Plan charging* · **Per weekday:** *Workday*, *Departure*, *Homecoming*, *km needed*, *Preheat*

For a fixed weekly pattern: CJP makes sure the car has enough for every workday, and charges in the
cheapest hours before each departure.

<p align="center">
  <img src="../images/settings-work-plan.png" alt="The Work plan settings per weekday" width="100%">
</p>

## Settings

| Setting | Meaning |
|---|---|
| Workday (per weekday) | the car drives to work this day |
| Departure / homecoming | when the car leaves and comes home (default 07:00 and 16:00). Can be [learned from the charger](../learn-departure.md): the plan then uses the earlier departure and the later homecoming of the entered and the learned |
| km needed | the day's round trip in km (default 50). Can be [learned from the odometer](../learn-distance.md) |
| Preheat (per weekday) | preheat the car before departure |
| Daily arrival battery level | the level the car must still have at homecoming (default 30 %) |
| EV max recommended charging limit | the highest level charged to (default 90 %) |
| Preheat X minutes before | how long before departure the preheating starts (on the dashboard under *Settings → Preheating*) |
| Hours before departure (setup) | charging must be done this many hours before departure (default 2) |

## How it plans

For each workday CJP calculates:

`need = the day's km in battery % (with the car's real consumption) + daily arrival battery level`

and compares it with the expected level at departure. What is missing is charged in the **cheapest hours
from now until the last charging hour before departure** – solar surplus first, if solar charging is on.
Days off use the [typical daily distance](smart.md#days-without-work) (none with *Driving on days off* turned off),
whatever the charging method is, and every
[charging method](foresighted-ai.md#choose-a-method) can be used with the work plan.

**Example:** Thursday is a workday with 60 km, departure 07:00. The car uses 18 kWh/100 km in a 75 kWh
battery, so 60 km ≈ 14 %. With 30 % daily minimum the car needs 44 % at departure. It has 35 % tonight, so
9 % (≈ 7 kWh incl. loss) is charged in the cheapest hours before 05:00.

Very small needs (below 1 % of the battery) are skipped, so the car isn't started for a few hundred Wh.

### The buffer before departure

Charging is planned to be **done *Hours before departure* (default 2) before the departure**, so there is time
to catch up if something goes wrong or the charger is slow at the end. With 07:00 and 2 hours, the last
planned hour is 04:00–05:00. If energy is still missing (a big need, or the car is plugged in too late), the
missing energy is also charged in the hours inside the buffer, up to the departure hour (a departure at
07:30 uses the hours until 07:00).

If the car is **still plugged in at home after the departure** and hasn't reached the level it needs, charging
continues for up to **2 hours after the departure**, but not past the planned homecoming. The battery graph then
shows the drive out at that later departure. The same applies to a [trip](trip.md).

### While the car is at work

When the car is away on a workday and hasn't come home yet, only the way back (half the distance) is left
for that day.

No charging is planned in the hours the car is at work, cheap-hour, fill-up and full-charge hours included.

### Night shifts

A workday whose homecoming is entered earlier than its departure (departure 22:00, homecoming 06:00) is a night
shift: the car comes home the **next morning**.

- The hours before 06:00 on the shift's own day are at home, so they can be charged in (a shift starting that
  evening has not begun).
- In the early hours after a shift that began the day before, the car counts as at work only while it is not at
  home. A car plugged in at home at 01:00 did not go to work and is charged as usual. A car without a car
  integration counts as home when the charger shows it plugged in, whatever its location says.
- The car counts as gone to the shift from the departure time on. Being away in the afternoon before it is not the
  shift.
- While the car is still on yesterday's shift, the plan and the battery graph count on the level it comes home with:
  the level now less the drive home. Not in the last hour before the homecoming: the car may be on its way then, and
  the level it reports may already include the drive.
- A car still plugged in at home after the departure keeps charging for up to 2 hours, as after a day shift (see
  [the buffer before departure](#the-buffer-before-departure)). The extension stops at midnight when the shift
  began before it.

## Preheating

With *Preheat* on for a weekday (and a car integration with a climate entity), CJP fires
`preheat_start` on `event.cjp_<prefix>_ev_request` before departure – with `departure` and `defrost` (from
the weather forecast or the outdoor temperature) in the data – and `preheat_stop` afterwards when the car did not
leave. The same is published as the `preheat` attribute (`on`, `stop`, `off`) of the charger action, kept over a
restart: a running preheating is not started again after a restart, and once per departure (a climate you turned off
stays off). An unplugged car, or one away from home (it drives), ends the preheating without a stop; a location that is unavailable, or a car the charger or its port still shows plugged in, is not away. The charger control blueprint's
[Preheating and wake-up](../charger-control.md#preheating-and-wake-up) starts and stops the climate, or your own
automation does. See [Charger and car control](../charger-control.md#the-action-entities).
The departure is the one the plan uses: with [*Learn departure and homecoming*](../learn-departure.md) on, the earlier of
the entered and the learned departure.

## Together with other rules

- **Solar:** the expected surplus of the week is used, so the car takes as much solar as possible before
  grid charging is planned.
- **Cheap power:** in cheap hours the car may be charged higher than the work plan needs. See [Cheap power](cheap-power.md).
- **Trips** on the same day are added to the need. See [Trip](trip.md).
