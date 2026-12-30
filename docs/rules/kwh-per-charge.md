# ⚡ Maximum kWh per charge

**Setting:** *Maximum kWh per charge* (Configure → EV - battery page, one number per car, 0 = no limit)

Use it when a car may take at most a set amount of energy from the charger each time it is plugged in, for example on a shared or
rented charger. Without a limit (0, the default) every plan and every decision is as if the setting did not exist.

## What you see

- **The plan** never plans more than what is left of the limit, and picks the cheapest of the hours it would otherwise have used.
  All numbers are those of the limited plan: the hours, the cost, the battery forecast, the departure plan and the comparison
  with the other charging method. The overview says how many kWh the car can get before it drives next, and how much less that is
  than the plan would otherwise charge.
- **The charging rule** says when the limit is reached: "Stopped: the limit of 20 kWh per charge is reached (20.12 kWh charged)".
- **One notification** when the limit leaves a departure short. It tells the whole shortage the departure has, also when a part
  of it was there before the limit. It is not sent when the departure is still reached. Always charge sends it too.
- **The AI tools** report the limit, what is counted and what is left, and name the limit as the reason for a departure that is
  not reached ([AI tools](../ai-lookup.md)).

## What is counted

- What the **charger delivers**, on its kWh meter, from the plug-in to the unplug. The charging loss is in it, so a little less
  reaches the battery. Manual charging, solar charging and the charger test count too.
- The meter is read in its own unit (Wh, kWh, MWh or another energy unit; no unit is kWh). A meter in a unit that is no energy cannot be counted.
- The count goes on after a restart, a reload and a changed setting. It starts from 0 at the next plug-in, also when the charger
  was unavailable while the car was unplugged. A limit set during a charge counts from the plug-in.
- A **guest's car** is not counted and not stopped, and does not change the car's own count.
- While a guest's car, or another car, is on the charger, the AI tools tell the limit but no count.
- With several cars on one charger, each car has its own limit and its own count. A car that is no longer the chosen one starts
  its count again when it is chosen again. A car that is chosen without a new plug-in counts from when it was chosen.

## The plan

The limit is per connection, so the plan has to say when the car leaves the charger: at a departure for work or a trip, and on a
day without work when its typical driving begins (06:00, with Smart 07:00). Until the first of these the plan has what is left of
the limit; after each of them it has the whole limit again. When no car is plugged in, the plan has the whole limit for the next
connection.

The expected solar power counts too. The grid charge is planned first, and the forecast sun gets what is left, because a departure
must not depend on the weather. If you leave the car plugged in after the time the plan expected, the count goes on, and the plan is
made again with what is really left.

## When it stops

When the limit is reached, all charging stops until the car is unplugged: the plan, manual charging, Always charge, solar charging
and charging of a low battery. It is a normal stop, not a fault: no restart of the charger and no notice about a car that does not
charge. Raising the limit, or setting it to 0, starts the charging again at once; lowering it can stop it at once.

The limit is checked at every calculation (every 5 minutes as standard) and at the charger's events, so the charger can deliver a
little more than the limit:

| | At 11 kW | At 3.7 kW |
|---|---|---|
| The charger has a power sensor | about 0.9 kWh | about 0.3 kWh |
| Without a power sensor | about 1.8 kWh | about 0.6 kWh |

Without a power sensor each reading waits until the next calculation confirms it (see below). A meter that reports seldom adds what
is charged between its reports, and without a power sensor up to twice that: a meter that reports once an hour can let an 11 kW
charge run 11 to 22 kWh over the limit. A charger without a power sensor that delivers clearly more than it is set to in CJP, or whose
status says that it waits while it charges, can go on for 20 to 30 minutes, until its meter is believed (see below). With a meter that reports
once an hour it is four to five reports.

- **When the calculation fails**, CJP normally charges at full power so the car is not left empty. When the limit is known to be
  reached, the charger stays stopped. When it is not reached, or not known, the car is charged as before.
- **A measurement of the charging loss** ends with a message when the limit is reached, as the car was not charged full.
- **The charger test** is counted but not stopped.

An hour that is planned only in part is charged at full power until the plan is made again, which happens each time a whole kWh of the
limit is used. So up to about 1 kWh more than planned can be charged in that hour, and less in a cheaper one. Without a limit a partly
planned hour works the same way.

## When the meter is wrong

A wrong reading must not stop a car short of the limit, so only what is confirmed is counted. A rise counts at once when the
charger's power sensor explains it. Any other rise waits for the next calculation. The count can be a little behind, but not ahead by
more than the meter's own rounding (up to 1 kWh for a meter that shows whole kWh). The exceptions are the first two wrong readings under *Known limits*.

- **It cannot be read:** nothing is added, and the car is not stopped for that reason. When it is back, what it counted meanwhile
  is added. After half an hour the overview says that the limit cannot be kept. It says the same when the charger does not show that a
  car is plugged in, but the car does.
- **It drops and comes back** (10 → 0 → 10.1): only the 0.1 kWh are counted.
- **It is really reset** (10 → 0 → 0.9 → 1.8), as a meter that counts per session is: what it counts from 0 is added to the count.
- **It jumps** more than the charger can have delivered since the last reading, for example a first reading of 0 followed by 5000, or
  a replaced meter: the jump is not counted, and the count goes on from the new level. While the charger is known not to charge and is
  offered no charge, any jump is too much. A charge that is started and stopped between two calculations, as the load balancing can do,
  is counted. The log says when a jump is not counted.
- **It keeps climbing** by more than the charger is set to deliver, or while the charger says that it waits: after about three such
  readings the meter is believed, up to what a charger at home can deliver (22 kW). What it climbed before that is not counted.
- **It shows a wrong value once** and goes back: nothing is counted.
- **It is behind** and catches up: all of it is counted when the charger can have delivered it since the last reading.
- **You choose another meter:** the count goes on from the new meter's first reading. A renamed sensor is the same meter.

## Known limits

- A jump by no more than the charger could have delivered since the meter's last rise cannot be told from charging. It is counted,
  until the meter shows its old level again. This is for a meter that reports seldom, and for a full car that is offered a charge
  for hours at a charger without a power sensor, or one that never says that it is done.
- A wrong meter that keeps climbing evenly looks like a charge: it is counted after about three readings.
- **The limit needs a count.** While the meter cannot be read, or the charger has not said that a car is plugged in, the car is charged
  as without a limit.
- **The fail-safe of the blueprint** charges when CJP has not calculated for 20 minutes or its sensor is gone, also after the limit is
  reached: the blueprint does not know the count ([Fail-safe](../charger-control.md#fail-safe)).
- A charge that starts and ends while Home Assistant is off is not counted, unless a charge was offered when Home Assistant stopped.
- A meter that counts per session and is reset right after its first reading (0 → 0.9 → 0) looks like a meter that showed 0.9 by
  mistake. Without a power sensor that one reading is not counted.
- A car that is unplugged and plugged in again while Home Assistant is off is not seen: the count goes on.
- A meter that reports the last kWh of a charge after the next plug-in adds them to the next count.
- A meter that is reset, and first reports again after it has passed its old reading, counts too little. So does a meter that catches
  up with much more in a few minutes than the charger can deliver.
- Restoring a backup from CJP keeps the current count. A full Home Assistant backup brings its own count back, until the next unplug.
