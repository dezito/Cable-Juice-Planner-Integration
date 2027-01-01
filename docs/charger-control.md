# Charger and car control

<!-- {% raw %} -->

CJP sends **no commands** to the charger or the car. It publishes what should happen on the action
entities, and your automation does it – easiest with the two blueprints that come with the integration: one for
a charger and one for a car.

## The action entities

| Entity | Content |
|---|---|
| `sensor.cjp_<prefix>_charger_action` | `charge` or `stop`: whether the charger should charge now |
| ↳ attribute `charger_enabled` | whether the charger should be enabled |
| ↳ attribute `stop_request` | counts up each time CJP asks for stop again although the action already is `stop`: at every plug-in while the action is `stop`, which it nearly always is (a charger such as Easee resets its own current limit then, so the car may start by itself), and each time it sees charging without a rule (0 after a restart of Home Assistant; CJP's own restart of a charger that doesn't start doesn't count it); while it is above 0 it is also in `decision` (`…, stop request 3`) |
| ↳ attributes `phase_1_amps`, `phase_2_amps`, `phase_3_amps` | the charging current per phase in A (0 = phase not used) – so an automation only needs `charger_action` |
| ↳ attributes `circuit_phase_1_amps` … `_3_amps` | the circuit's limit per phase (e.g. Easee's circuit limit); on a [shared circuit](load-balancing.md#shared-circuit-eg-easee-master) the sum per grid phase of what all its chargers charge with (0 when none charges). Without a shared circuit it is left open at the max. current when the plan stops (0 A with [Set circuit limit to 0 A when stopped](#set-the-circuit-limit-to-0-a-when-stopped)), and it is 0 when load balancing has no current for a charge |
| ↳ attribute `decision` | the action, enabled, mode, amps, circuit and charge limit in one text, e.g. `charge, enabled, mode normal, 16/16/16 A, circuit 24/24/24 A, limit 80 %` – trigger on it to run once per change |
| ↳ attribute `circuit_chargers` | only on a shared circuit: the prefixes of the cars on it |
| ↳ attribute `charging_limit` | the charge limit for the car in % |
| ↳ attribute `mode` | `normal` or `error`: the calculation failed and the car charges at max. (the blueprints notify and start the charger when the mode becomes `error`). It is `normal` when the charger is stopped all the same: the [maximum kWh per charge](rules/kwh-per-charge.md) is reached, or load balancing has no current for the car. While the calculation keeps failing, it does not go back to `error` after such a stop, so a changing current does not notify you again; the action starts the charger again. The integration reloads itself at the 4th failure in a row, and `error` is shown again after that: a failure that lasts notifies you once per reload |
| ↳ attribute `plan_failed` | `true` while the latest calculation failed, whatever `mode` says. Not part of `decision` |
| ↳ attribute `car_active` | only when [several cars use the charger](#several-cars-on-one-charger): `false` while this car is not the one plugged in |
| ↳ attributes `charger`, `charger_number`, `charger_status_entity`, `charger_power_entity` | which charger the car is on now and that charger's status and power entities; they follow the car to another charger and are not part of `decision` |
| ↳ attribute `updated` | the time of the latest calculation (heartbeat) |
| ↳ attribute `preheat` | only with an EV integration: `on` while a preheating CJP started runs, `stop` when CJP asks to stop it (the car did not leave), `off` when there is none or the car was unplugged or is away from home (it drives: nothing to stop; a location that is unavailable, or a car the charger or its port still shows plugged in, is not away). Kept over a restart. Not part of `decision` |
| ↳ attributes `preheat_departure`, `preheat_started_at`, `preheat_until`, `preheat_defrost` | the departure the preheating is for, when CJP started it, until when it runs at the latest (`on`: the end of the stop window, 3 × *Preheat minutes before* + 10 minutes after the departure) or when CJP asked for the stop (`stop`), and whether it freezes (times in ISO with the time zone) |
| ↳ attribute `wake_request` | counts up each time CJP wakes the car; missing until the first wake-up and after a restart or reload of the integration. Not part of `decision` |
| `sensor.cjp_<prefix>_charger_phase_1_amps` … `_3_amps` | the same current per phase as sensors |
| `sensor.cjp_<prefix>_charging_watts` | the wanted charging power |
| `sensor.cjp_<prefix>_charging_limit` | the wanted charge limit on the car in % (only with an EV integration) |
| `event.cjp_<prefix>_ev_request` | `wake_up`, `preheat_start` (data: `departure` as HH:MM, `departure_at` and `until` in ISO, `defrost`) and `preheat_stop` (data: `departure`, `departure_at`) |

`wake_up` is sent when the cable or charge port is not ready and the car is at home. The regular check (every cron interval)
never sends it while the car is away from home (the car's location entity is not `home`), whatever the charger's status or
the cable sensor says; it then shows that the car is not at home. A plug-in seen by the charger still wakes the car.

## The blueprints

Two blueprints are installed with the integration. They are placed in
`config/blueprints/automation/cable_juice_planner/` on startup and can be found under
*Settings → Automations & scenes → Blueprints*:

| Blueprint | File | One automation per | *Charger action* to select |
|---|---|---|---|
| **Cable Juice Planner - charger** | `control_charger.yaml` | physical charger | the charger's `sensor.cjp_charger_<n>_charger_action` |
| **Cable Juice Planner - car** | `control_car.yaml` | car | the car's `sensor.cjp_<prefix>_charger_action` |

The picker of *Charger action* offers only the sensors of the kind the blueprint reads (by the device they belong to): the charger
blueprint only the chargers' sensors, one per charger, the car blueprint only the sensors on the cars' devices (choose the car's *Charger action*, not its *Charger test*).

The charger's automation commands the charger and never a car; the car's automation commands the car and never a
charger. Use both when both are controlled, or only one of them (a charger that can't be controlled needs no
charger automation, a car that can't be controlled needs no car automation).

**It does not matter which charger the car is plugged in.** The car's *Charger action* follows the car: its attributes
`charger`, `charger_status_entity` and `charger_power_entity` say which charger it is on, and the car's automation reads
the charger's status and power from them (to wait for the charger and to see whether it charges), so it needs no change
when the car is moved. The charger's automation follows whichever car is on the charger.

The earlier blueprint **Cable Juice Planner - charger control (no longer used)** (`charger_control.yaml`, charger and car in one
automation) still works and is still read like the new ones, but it is no longer developed: see
[Moving from the earlier blueprint](#moving-from-the-earlier-blueprint).

The file is never overwritten on its own. If a new version arrives with a HACS update (or you have edited
the file yourself), a repair shows up after restart under *Settings → System → Repairs*. If you choose to
update, the file is replaced with the bundled version, and automations using it are reloaded. If you ignore
it, you keep your own file. If the file is deleted, the latest version is put back on the next restart.

*Status or "charging" entities* and *Charging power* took one entity in earlier versions and take several now.
An automation with a single entity there still works, but the automation editor shows the field as empty, and
saving the automation without selecting the entity again removes it. A repair lists those automations: open
each one, select the entities again and save. Cable Juice Planner never changes your automations itself.

Create **one automation per charger** and **one per car**. Under *Cable Juice Planner* select the
**Charger action** – the current per phase is read from its attributes.

Others may already have set it up for your charger or car: see
[Blueprint setups](https://github.com/dezito/Cable-Juice-Planner-Integration/discussions/categories/blueprint-setups).
Paste a setup under *Settings → Automations & scenes → Create automation → ⋮ → Edit in YAML* and change what
is marked `TODO`. When yours works, share it there with **New discussion**, so the next one with the same
charger or car can copy it.

### Charger and car

All actions are optional: fill in each task where your setup can do it – in the charger, in the car or both (e.g.
the current in the charger and the charge limit in the car).

| Blueprint | Inputs |
|---|---|
| Charger | Start charging, Stop charging, Set charging current, Set circuit current (master only), Enable the charger, Disable the charger, Wait between charger commands; the charging state, restart, fail-safe and notification |
| Car | Wait before starting the car, Wait for the charger to be ready, Start charging in the car, Stop charging in the car, Set charging current in the car, Set charge limit in the car, Wait between car commands; the charging state, restart, fail-safe and notification; [preheating and wake-up](#preheating-and-wake-up) |

On start the charger's automation does: enable the charger → circuit limit → current in the charger → start the
charger. The car's does at the same time: charge limit in the car → current in the car → (wait for the charger) →
start the car. On stop, both are stopped. The two never wait for each other except for **Wait for the charger to be
ready** and **Wait before starting the car** of the car's automation.

The waits:

| Input | Default | What it does |
|---|---|---|
| Wait between charger commands | 0 s | Charger blueprint: pause between two charger commands in the same run (enable/disable, circuit current, charging current, start/stop) – not before the first one. E.g. 2–5 s for Easee. |
| Wait between car commands | 0 s | Car blueprint: pause between two commands to the car in the same run (charge limit, charging current, start) – not before the first one. |
| Wait before starting the car | 0 s | Car blueprint: fixed time before **Start charging in the car**, so the charger's own automation has had time. If the car got a command before, the longer of this and *Wait between car commands* is used. |
| Wait for the charger to be ready | on | Car blueprint: before **Start charging in the car**, wait (at most 30 s) while the status of the charger the car is on (read from the car's *Charger action*) is one of **States that mean the charger is not ready** (default `awaiting_start`, `disconnected`, `off`), e.g. until the Easee cloud has applied the current. A car told to charge before the charger gives power may give up. Without a charger status entity in CJP it does nothing. |

The automation carries out one decision at a time, so a new decision waits for the one before. A decision that gives less current
or a stop does not wait for the 30 s checks: they end at once, so the main fuse is protected quickly. Nor does it wait for
*Wait before starting the car*. Less current for the car waits until the charger is ready (at most 30 s), when that wait is on: the
charger gives no power before. It still waits for the pauses between commands that you set, and for the 60 s after a restart (which only
runs when the charger did not charge). Every command uses the lowest of its own decision and the newest one, so an older, higher current
is never sent after a cut, and nothing is started after a stop. A higher current waits for the check, about 30 s. If one action fails (e.g. the charger's cloud doesn't answer), the
error is logged and the remaining actions still run.

The automation runs **once per change** of the decision (the `decision` attribute), however much changed:
a new action runs the whole start or stop, otherwise only what changed is sent (current, circuit, charge
limit, enable/disable). The trace's `changed` variable shows what it was, e.g. `['amps', 'circuit']`, so each
trace under *Traces* is one whole decision. A calculation that changes nothing doesn't run it.

In your actions you can use the variables `phase_1`, `phase_2`, `phase_3`, `max_phase`, `phases`,
`circuit_phase_1`, `circuit_phase_2`, `circuit_phase_3`, `charging_limit`, `charger_enabled`, `fail_safe` and
`message`. Use them rather than reading the sensors yourself – in fail-safe they hold the fail-safe current.

**Typical setups**

| Setup | Fill in | Example |
|---|---|---|
| The charger can be controlled, the car has no integration (or can't be controlled) | Charger | Easee, Zaptec, Monta, Wallbox or an OCPP charger with a virtual EV |
| The car can be controlled, the charger has no integration ("dumb" charger, optionally measured with an energy meter) | Car | VW/Cupra/Skoda, Kia/Hyundai, Tesla … on a charger without integration – e.g. measured with a Shelly 3EM |
| Both the charger and the car have an integration | Each task where it can be done | current and start/stop in the charger and charge limit in the car – or start/stop and charge limit in the car and current in the charger |

**Typical actions** – the names depend on the integration; find them under *Developer tools → Actions*
and *States*:

| Input | Charger integration | Car integration |
|---|---|---|
| Start / stop | a start/stop or pause/resume service (e.g. Easee `action_command`), a start/stop switch (e.g. Monta, Wallbox, OCPP *Charge Control*) or a button | a charge switch (e.g. Tesla/Tessie) or a start/stop service (e.g. Kia/Hyundai Connect `start_charge`/`stop_charge`, the VW/Cupra integrations) |
| Charging current | a dynamic limit service (e.g. Easee, Zaptec) or a number for max. current (e.g. OCPP *Maximum Current*, Wallbox *Max charging current*) – `{{ max_phase }}` or per phase `{{ phase_1 }}` … | only some cars have a number for the current (e.g. Tesla/Tessie *charge current*) – `{{ max_phase }}` |
| Charge limit | – | a number for the charge limit (e.g. *charge limit*, *AC charging limit*, *target state of charge*) – `{{ charging_limit }}` |
| Enable / disable | the charger's "enabled" switch – select the entity, not the device | – |

If neither the charger nor the car can set the current, the blueprint only starts and stops charging –
solar surplus charging and load balancing then can't regulate the current.

For ready-made actions for KEBA, Wallbox, Easee, Zaptec, go-e, OCPP, myenergi and Ohme, see [Ready-made charger actions](chargers.md). A charger that
cannot lower the current while it charges needs a stop, the lower current and a start: see
[the recipe](chargers.md#a-charger-that-cannot-lower-the-current-while-charging).

### Several cars on one charger

When two or more cars have chosen the same charger, CJP needs to know which of them is plugged in.

- **The plugged-in car** is on the charger (*Plugged-in car*, `select.cjp_charger_<n>_active_car`). It is found
  automatically (below), or you choose it there. A charger with one car always has that car, so nothing changes for it.
- **Until the car is known, charging is stopped** (but for a short trial charge, below). You get a notification when something is plugged in and no car has
  been found: after the time the cars may take to report their plug-in (below), else at once. The choice is forgotten at
  every unplug (a short unplug of under two minutes is the same plug-in). The last car is never assumed at once; only after an
  hour without an answer is the car that is nearly always the one at this time of the week assumed (*Nobody answers*, below). The
  one exception is a car that tells nothing of itself while every other car reports that it is away (*A car that tells nothing of itself*, below).
- **One automation for the charger and one per car.** Use the charger blueprint once, on the charger's own action
  sensor, and the car blueprint once per car. The charger publishes the decision of the car on it (or the stop), and a
  car on it never needs its automation changed.
- **Only the car on the charger gets the car's commands.** The others publish the attribute `car_active: false`; the car
  blueprint then skips every car action. Your own automations must send nothing to the car while it is `false`.
- A car that is not on the charger sees nothing plugged in, and books nothing the charger measures. Load balancing
  counts the charger once.
- A session that was cut short when the car lost the charger (its kWh meter could not be read) is booked from the
  charger's power. When that is not possible (no readings of the power, or no price at all), a warning in the log says
  so and the booking is tried again at the next jobs, every ten minutes, for 24 hours; then it is dropped (a charger that
  drew almost nothing is not a failure: nothing is kept).

#### Finding the car automatically

A car is chosen for you on its own evidence (and, as the last resort after an hour without an answer, from the log):

- Its **cable sensor** (*Charge cable* on the car's page) goes from unplugged to plugged within 15 minutes before or
  after the charger sees something plugged in.
- Its **location** (*Location* on the car's page) says it is home.
- It is the **only** car on the charger that reports such a plug-in. When two do, neither is chosen, also when one of
  them leaves later.

A state alone is not enough: a cable sensor that already showed plugged chooses nothing, and neither does one that was
unavailable for more than 5 minutes and came back as plugged (a car whose integration is unavailable while it sleeps is
therefore not found). After a shorter gap, e.g. an integration that reloads, unplugged before it and plugged after it counts
as a plug-in. A car without a cable sensor or a location is never chosen from its own sensors, and the charge port door
does not count. Nothing is found for something that was already plugged in when Home Assistant started, and the charger
needs a status sensor.

What you choose yourself, also *none*, is not changed until the next unplug (after a restart of Home Assistant a *none* is asked once more, because the plug may have changed while it was down; the charger stays stopped, and the question is ended by choosing a car or *Guest car*, or by the unplug). A car found automatically is dropped again
(charging stops, and you are asked) when a second car reports a plug-in too, or when the found car shows its cable out
for 2 minutes while the charger is still plugged in. That is also checked after a restart of Home Assistant: a found car
whose cable already shows out is dropped after the same 2 minutes.

**A car that tells nothing of itself (a virtual car).** One exception to "chosen only on its own evidence": when exactly one car on
the charger has neither a cable sensor nor a location, and **every other car is ruled out**, that car is assumed. A car is ruled
out in one of two ways:

- It was seen to report that it is **away from home after the charger's plug-in**: its location (a *device tracker*; a *person*
  says where the person is, not the car) changed to away, or its *Last update* sensor changed, after the plug-in. A state that is
  only written again (many integrations and routers do that), one that comes back from unavailable, a location that is unknown, a
  car at home, a car without a location (also one with a cable sensor), or an old "away" from before the plug-in (a car that has
  just come home and been plugged in still shows it) is no evidence. While the other cars say away but have not been seen to
  report since the plug-in, CJP waits for them (the pace learned from their cable sensors, 3 minutes while it is not known) before
  it asks. A car whose location never changes while it is parked far away is only ruled out by its *Last update* sensor.
- It is **plugged in on another charger**, at once and with nothing to wait for: that charger is loaded and its status says something
  is plugged in, and the car is there because you chose it, its cable sensor found it, or it is the one car that charger has on
  its default charger. A car that was itself only assumed (from the log or by ruling out), an only car on a further charger (it may
  be a guest), and a guest's charge are no evidence.

Nothing is assumed when a car's cable went on near the plug-in, wherever the car says it is (two plug-ins close together cannot be
told apart by one cable report), when something is plugged in on another charger of the virtual car that nobody has chosen the car
for or that the virtual car itself is chosen on, with *Find the car automatically* off, after a choice of yours, when the trial charge suggested a guest, or for a plug-in
that was already there when Home Assistant started: you are asked as before. The assumption is shown as method `excluded`, you get a
silent message on the phone and in Home Assistant that says which car was assumed (**a guest's car looks the same as your
virtual car: choose *Guest car* or the right car in the select if it is wrong**), it is dropped when another car's cable reports a
plug-in later (not when a car only says it is home, and not by the cable of a car that is surely on another charger), it is not brought back by a short unplug (it is ruled out again with
the new reports), and it is never a sample for the guess from the log.

**How long you are not asked.** The cars' own sensors can be slow, so CJP waits before it asks. The wait follows how
often the cable sensors of the cars report (learned from the gaps between their reports, at least 3 and at most 30
minutes: one and a half reports and half a minute), and is **15 minutes** while that is not known. The slowest car that
is home counts. When no car says it is home, a car with both sensors that says it is away may have just come home with an old
position, so it is given time to report too: its learned pace, 3 minutes while that is not known (not a car that was plugged
in long before, or that is on another charger). When it then says it is home, it gets the time of a car at home. A car that reports after you were asked is still found, up to 10 minutes later.

**How the car was chosen** is shown as the attribute `method` of *Plugged-in car*: `manual` (you), `plug_sensor` (the
cable sensor of the car), `only_candidate` (the only car that can use the charger), `trial_charge` (the only car that reported during the trial charge), `history` (assumed from the log, after an
hour without an answer), `excluded` (the other cars are away or on another charger, above) or `guest` (a guest's car, below). The last plug-ins of the charger
(time, weekday, car and method; no names) are kept in a log, and the last 10 are in the debug export with the cars
numbered, not named.

**Find the car automatically** (`switch.cjp_charger_<n>_find_car`, a configuration entity of the charger): turn it off,
and no car is ever chosen from what the cars report; you are asked at once, and the choice is yours. A car you choose
while nothing is plugged in is the answer for the plug-in that follows within 10 minutes; if the plug-in comes later,
the choice is dropped and the car is found or asked for as if nothing had been chosen.

**The question on the phone.** When CJP cannot tell which car is plugged in and has waited, the notification has a button
for each car, the likeliest first (a car whose position says away but has not been reported for an hour comes first: it may
be asleep; then the cars that are home, then those that are away a moment ago; within them the cars that were here at this
time of the week, then the car chosen last), and a button *Guest car* after the two likeliest when that can be chosen. What does
not fit gets a button *Choose car* that opens the select. Press a button and the car is chosen as if you chose it in the
select; the notification is replaced at once, silently, by what was chosen. The first answer wins: a button of the same
question pressed later, on another phone, or of an old question does nothing. When the car is found after you were asked, or
you choose it in the select, or the charger is unplugged, the question is taken off the phone again (the companion app,
when its own `notify.mobile_app_*` is in the list of notify services, or the list is empty).
Swiping the notification away changes nothing: charging stays stopped until the car is chosen. A notify service that shows no buttons gets the text only; the
persistent notification in Home Assistant always has a link to the select.

The dashboard of a car that can be the one says the same while the question is open, under *Charger* in the settings view and
right under the status card of the overview: *Which car is plugged in? Choose it on:* and the charger's name, a link to the
charger's select (attribute `choose_car_on` of the car's *Chargers* sensor). A car that is plugged in on another charger does not
show it, and nothing is shown once you have answered, also with *No car*, or the charger is unplugged.

Before the question comes (the cars are given time to report, the trial charge runs, the cars read their sensors again), the same
two places say *Finding which car is plugged in on:* and the charger's name (attribute `finding_car_on`), so the silence is not
taken for nothing happening. The line is replaced by the question, or by the message that a car was assumed, and is not shown with
*Find the car automatically* off (you are asked at once), after your answer, or for a car that is plugged in on another charger.

**The charger of the car** (`select.cjp_<car>_charger`, shown as a tile *Charger* in the status card of the overview). Every car has
the entity, so a name or an area you give it stays; it is *unavailable*, and the tile left out, while the car has only one charger
(with one there is nothing to choose). It shows
the charger that has this car as its plugged-in car, and *Not chosen* while no charger has (a car that is alone on its default
charger is always on it, so *Not chosen* shows when that charger is shared). Tap the tile to choose a charger: that is the same as
choosing the car in the *Plugged-in car* select of that charger, so the car leaves the charger it was on, and a guest's car there is
handed over. *Not chosen* is only the state, it cannot be chosen. A disabled charger is not offered.
The chargers are listed by name, with the likeliest one first: the charger the car is on; when it is on none, or nothing is
plugged in there and you did not choose it, a charger where something is plugged in and the car is not known (the car's default
charger before the others); else the car's default charger, unless another car or a guest is on it. The order is only a help for
you: CJP chooses nothing from it. The actions `select.select_next`, `select_previous`, `select_first` and `select_last` go through
the chargers by name only, so a button can step through all of them.

**Trial charge.** When none of the cars has reported by the time you would be asked, CJP lets the charger charge for a few
minutes at the lowest current (6 A on the charger's phases) so that a sleeping car wakes and reports its plug-in:
`charger_action` of the charger (and of every car on it) shows `charge` with `car_active: false`, so nothing is sent to any
car, and the cars' `charger_phase_<n>_amps` show the 6 A. A car whose cable sensor then goes to plugged in is found as
always (`method`: `trial_charge` when it was during the trial). The trial lasts as long as the slowest car may take to report,
2 to 4 minutes (at most about 0.3 kWh at three phases, less than the blueprint's shortest *Restart after*), and always ends
with a stop. It is made only when all of this holds, else you are asked as before: finding the car is on and you did not
choose *none*; more than one car; the plug-in was seen by this Home Assistant run (never right after a restart); the charger
only waits (`awaiting_start`, not charging, not held by its own load balancing, schedule or approval); a car can report
(cable sensor and location) and one is at home; **no grid connection is set up** (CJP's load balancing could not count the
trial); the charger's automation sets the current (the blueprint with its *amps* steps); the charger's maximum and the
circuit's room are known and at least 6 A (so not with *Close circuit on stop*). It is made once per plug-in. When the
charger drew power during a trial that covered the time the cars may take, and no car reported, a guest's car may be plugged
in: you are asked with *Guest car* first, and nothing is assumed from the log. When no power was drawn (the car is full or
sleeps on) you are asked as usual. What the trial charged is not booked to any car, because no car is on the charger then.
If Home Assistant stops during a trial the charger keeps charging at 6 A until it is up again and stops it.

**Nobody answers.** When the question has been open for an hour, the car that was almost always the one at this time of the
week is assumed: of the plug-ins of the same weekday within 12 weeks and 3 hours of this time of day there must be at least
3, the likeliest car at least 70 % of them and at least twice as many as the next one, and that car must be at home, started
and not plugged in on another charger, and its cable must not have said *out* since the plug-in. Nothing is assumed with *Find the car automatically* off, after you chose *none*, or
when what the cars report spoke against a choice. The notification on the phone is replaced silently by "assumed" (in Home Assistant the question is closed and an "assumed" notice stays until the unplug), and the car is
chosen like one found from its cable sensor: it is given up, and you are asked again, when its cable goes out or when
another car reports that it is plugged in, at any time later while Home Assistant has seen the plug-in (the select changes
it as well). A cable that said *out* before the plug-in does not count against it: a sleeping car has not reported since.
The time of the week is that of the plug-in, and the week is a circle (Monday 23:30 is near Tuesday 00:45). What was only assumed, and a guest, is never a sample for the next guess.

The question has at most three buttons, as the Android companion app shows three actions at most: the cars, and *Choose car*
when they do not all fit.

**Guest car** (an option of *Plugged-in car*): when a guest's car is plugged in, choose *Guest car*. The car that was
chosen last on the charger (not as a guest) then charges the guest, and only as its manual charging switches say:
turn on `switch.cjp_<car>_allow_manual_charging_now` (full current) or `switch.cjp_<car>_allow_manual_charging_solar`
(solar surplus only) of that car. Nothing else charges: the charging method counts as *Do not charge*, nothing is
planned, no preheating or wake-up is sent to that car, its charge limit is not set, its battery level is not simulated
or changed, and nothing is learned from the charge (charging loss, driving efficiency). What was charged is booked in
the history of that car as a manual session that is flagged as a guest's (without a battery percentage), at the prices
of the time. The session stays visible in the history list but is left out of the economy, what-if, analysis and battery-expense
figures and is never merged with the car's own sessions. The manual switches are turned off at the unplug, as always, and the guest is over. The option is offered
only while something is plugged in and the car chosen last has started and is not plugged in on another charger. A
guest is never a sample for finding the car from the log.
The dashboard of the car that was chosen last on the charger (the one that charges the guest) shows under *Charger* that a guest
is plugged in there (attribute `guest_on` of its *Chargers* sensor), also when that car itself is plugged in on another charger.
When that car is found on another charger from its own cable sensor, or chosen there, while the guest is still plugged in, the guest is handed to another car of the
charger: its manual charging switches are turned on as the first car's were (the first car's are turned off), the guest goes on
charging, and you get a message about it. What the first car had charged of the guest is booked as a guest's
session, including the last kWh the meter shows when it lets go of the charger (never as its own charging), and the rest on the
car that took the guest over. When the guest is unplugged (also when you choose another car then) and the last car has
closed its guest session, the first car's guest sessions from the guest's plug-in to the hand-over are folded together with the
last car's guest sessions into one, from the first start to the last end, with the summed kWh and cost, and the first car's guest
sessions are removed. The first car's own sessions are not touched. A car that is not set up yet, or whose guest session is still
open, is tried again (up to five times, two minutes apart). Nothing is moved, and the guest session stays on the first car, when
the last car has no guest session (it charged less than the smallest session that is kept), when a session of its own lies
between them, or when the charge spans almost a day or more. Only when no other car of the charger has started and is free, the guest is over
and the car is taken to be where it was found.

**A short unplug is the same plug-in.** When the charger is plugged in again less than two minutes after it was
unplugged (it restarted, or the cable was pushed in again), the car that was chosen is chosen again, as the same
plug-in, and you are not asked. This holds for a choice of yours and for a car CJP found, but not when the chosen car's
cable went out or the car is away in the meantime, or when another car's cable went on. The choice that comes back is
kept for now: if another car reports a plug-in after the replug, or the chosen car's cable goes out, the choice is given
up and you are asked. Only the choice comes back: everything the cars do at an unplug is still done.

**Read the car again when plugged in** (an option in the car's sensor settings, off by default): for a car whose
integration updates slowly, CJP asks the integration (`homeassistant.update_entity`) to read the car's cable and
location sensors again when a plug-in is seen on a charger that several cars use, and once more before you are asked
which car it is. A car is read at most once a minute, and CJP waits at most 15 seconds for the answer. Turn it on only
if the car integration supports a manual update: it can cost a request to the car (battery, data use).

Limits:

- A car can be chosen wrongly when it is plugged in somewhere else at home (a wall socket, another charger) at the same
  time as a car that reports nothing is plugged in on this charger. If that can happen, check the chosen car, or leave
  the cable sensor of that car empty.
- Without charger actions (a "dumb" charger that only the car can control) CJP cannot stop an unknown car.
- What the charger gives before you choose the car is booked to no car.
- An unplug that is never seen (the status was unavailable, or Home Assistant was down, while the cars were swapped)
  keeps the choice. Check it then.
- A car on a shared charger learns no charging loss from the recorder's history.
- Test the charger automation on the car that is chosen.
- When the cars of a charger charge on different phases, the house forecast of load balancing keeps their charging
  (careful: the plan counts on less current in the hours they use to charge).

### The charger's own action sensor

Every charger also has `sensor.cjp_charger_<n>_charger_action`. It shows the decision of the car on the charger, with
the same attributes as that car's sensor, and **stop** when no car on it is known or its car has not started. While
that car is only set up again (e.g. after a changed option), the sensor keeps its last decision with its `updated`, so
no stop is sent in the middle of a charge and the fail-safe still counts from it. Its attribute `car` says which car is on the charger now (none: `null`). Use it to have one automation per
physical charger: choose it as *Charger action* in the charger blueprint. Its `car_active` is always `false`, so the
car's actions are skipped even when they are filled in with the earlier blueprint; the car's actions belong in an
automation of the car's own sensor (the car blueprint).

### Several chargers for one car

A car can use several chargers at home, on the same grid connection, e.g. one in the garage and one in the drive. Choose
them on the car's page *Charger*: the **default charger**, and *The car can also charge at* for the others.

**Set up the automations first.** Make one automation per charger with the charger blueprint, on the charger's own
action sensor (above), and one per car with the car blueprint, on the car's own sensor. The car's sensor follows the
charger the car is on, so charger actions in an automation of it (the earlier blueprint) would command one charger with
the decision for another: a repair tells you when they are still there. The same goes for another car that uses one of
these chargers: the charger's automation commands it, so the car's automation holds the car's actions only (a repair
tells you when both have the charger's actions).

- The car has the sensors, limits and settings of **one** charger at a time: its default one, or the one it is plugged
  into. A move to another charger sets the car up again, which takes a moment; the action sensors of the two chargers
  show **stop** meanwhile.
- Plugged in on another charger, the car is moved to it when no other car can use that charger and the car is not
  plugged in somewhere else. Else it takes its cable sensor and location (above), or your choice on the charger.
- At the unplug it goes back to its default charger. The plan counts on that one.
- A car is on one charger at a time. Choosing it on a charger takes it off the former one.
- Fill in each charger's own pages *Charger - specifications* and *Load balancing* (on the charger, e.g. voltage, phase
  order and *Set circuit limit to 0 A when stopped*): what is not filled in there is the default value, never the other
  charger's.
- What was charged on the former charger is booked before the move. A kWh meter of its own on the other charger is not
  taken as a replaced meter.

Limits:

- With one car and two chargers, anything plugged in on the second charger is taken to be the car, like a guest on a
  single charger today. Choose *none* on the second charger if it is not: charging stops there until the unplug, the car
  goes back to its default charger and nothing more is booked to it. What was charged before you chose is already booked
  to the car. On the default charger the car is taken to be what is plugged in, so *none* is not offered there while it
  is the only car.
- The charging loss is only measured on the default charger, and nothing is learned from the recorder's history for a
  car with several chargers.
- The charging history does not record which charger was used.
- The circuit limit of a charger without a car on it is the shared circuit's sum (0 A when no car on the circuit charges;
  nothing is shown while a car of the circuit has not started yet), or for a charger of its own its maximum when one is set
  on the charger (0 A with *close the circuit on stop*, and without a maximum).
- A charger no car can use shows a stop (without `updated`, so the blueprint's fail-safe does not start it): its automation sends
  the stop, and a circuit limit as above. Remove the automation of a charger you use without Cable Juice Planner.

### Shared circuit

For chargers controlled through a circuit limit, e.g. Easee chargers behind a master. Fill in **Set circuit
current (master only)** of the charger blueprint **only in the automation of the charger that is the master**, and
leave it empty in the other chargers' automations – otherwise several automations set the same circuit. A single charger is its own
master, so fill it in there too: Easee sets the current per phase through the circuit limit, while the charger's
own limit (**Set charging current**) is the highest current it may use on its phases, and the lower of the two
applies. Example for Easee:

```yaml
action: easee.set_circuit_dynamic_limit
data:
  device_id: <the master charger>
  current_p1: "{{ circuit_phase_1 }}"
  current_p2: "{{ circuit_phase_2 }}"
  current_p3: "{{ circuit_phase_3 }}"
```

Link the chargers under each charger's *Load balancing* page (**Chargers on the same circuit**, see
[Shared circuit](load-balancing.md#shared-circuit-eg-easee-master)). Every car of the circuit then gets the sum
per grid phase of all the circuit's chargers, and the master's automation runs when it changes – also when
another car on the circuit starts or stops. The charging current of each charger (**Set charging current**) is
still set in each charger's own automation. Without linked chargers the values are the car's own circuit limit;
when [load balancing](load-balancing.md) changes the car's current, the circuit limit is exactly that current,
also when it moves the car to 1 phase. In fail-safe the circuit gets the fail-safe current, which the
circuit's chargers share.

### Set the circuit limit to 0 A when stopped

Easee resets the charger's own current limit (**Set charging current**) to its maximum every time a car is plugged
in, so a car that starts charging by itself on plug-in charges until the stop CJP asks for again at every plug-in
while the action is `stop` (see `stop_request`) has reached the charger, which can take a minute with a cloud charger. The circuit's limit is not
reset by a plug-in.

If this charger is **alone on its circuit**, turn on **Set circuit limit to 0 A when stopped** on the charger's *Charger -
specifications* page. A stop then publishes the circuit limit `circuit_phase_1_amps` … `_3_amps` as 0, so with
**Set circuit current** filled in (see above) the circuit is set to 0 A and a car that starts by itself on plug-in
does not charge. A charge publishes the circuit again before it starts the charger, so nothing else changes.

- It is off by default: the circuit limit is then left at the max. current at a stop, as it always did.
- CJP cannot see which other chargers share the circuit in the charger's own system, so you tell it. Never turn it
  on when another charger is on the same circuit: it would be stopped too.
- A circuit you linked under *Load balancing* (**Chargers on the same circuit**) is never changed by this option, also
  when it holds a charger that has no car in CJP and also while the shared grid connection is not loaded: the site
  decides that circuit, and it is 0 only when none of the cars on it charges. When CJP cannot tell, it does not set
  the circuit to 0 A: with a circuit linked under *Load balancing*, that includes a car where none of the charger
  entities set up for it belongs to a device, because CJP cannot see which charger it is.
- It does nothing without **Set circuit current** in the charger automation.
- Every stop sets the circuit to 0 A: the plan's, no charging rule (also when the car charges anyway and CJP asks for
  stop again), manual charging off or the charger unplugged, the charging loss measurement and a solar hour with no
  surplus or a car that is not ready, and the stop CJP makes when it restarts a charger that does not start. Only the
  stop step of the [charger test](#test-your-charger-automation), the error mode and the fail-safe leave the circuit at
  the max.
- While Home Assistant is down, a car that is plugged in does not charge until Home Assistant is running again. In
  fail-safe the blueprint opens the circuit with the fail-safe current.
- Turn the option off before you remove the integration or its automation, or the circuit stays at 0 A until you set it
  in your charger's own app or integration.
- While the option is on, a repair reminds you of it (*The circuit limit is set to 0 A when the car is stopped*): a charger
  added to the circuit later and not linked would get no current, and CJP cannot see it. Choose **Ignore** when the
  charger is alone. See [Repairs from the health checks](faq-troubleshooting.md#repairs-from-the-health-checks).

### Charging state

Tells the blueprint whether it charges, so start isn't sent again and again. Status and power can each be
several entities – **one of them is enough**. In the charger's automation they are the charger's. In the car's
automation they are the car's own, **and the status and power of the charger the car is on are added from the car's
*Charger action*** (`charger_status_entity`, `charger_power_entity`), so they need not be filled in:

| Input | Meaning |
|---|---|
| Status or "charging" entities | the status sensor, or a switch/binary sensor that is `on` while charging |
| States that mean charging / done | e.g. `charging` and `completed`, `finished`. Add the states of your charger exactly as it shows them: Zaptec `connected_charging`, OCPP `Charging`, go-e `Charging` and `Complete` (the blueprint compares them exactly; all of them are under [Ready-made charger actions](chargers.md)) |
| States that mean the charger is not ready | e.g. `awaiting_start`, `disconnected`, `off` – the charger gives no power (yet or any more). Also the states your charger shows after a stop, e.g. Zaptec `connected_finished` or OCPP `Finishing`, or the blueprint sends the stop once more |
| Charging power + Charging above | power sensors, with a threshold (default 500 W) |
| Check that it charges or stops | on by default – see below |

A new charging decision from CJP always sends start.

**Cable Juice Planner reads the same lists.** For the charger's status sensor in *Cable Juice Planner*'s own setup (**Charger →
Status**), the states in *States that mean charging* and *States that mean done* of an automation made from this blueprint
count as charging and done too, when that sensor is one of the automation's *Status or "charging" entities* (fill it in the
charger's automation, where it belongs). The lists of an automation made from the car blueprint count without that: it reads
the charger's status from the car's action sensor. They are added
to the states CJP knows (the usual ones of Easee, Zaptec, Ohme, Wallbox, myenergi, Tesla and others, e.g. `charging`;
`completed`, `complete`, `charge_complete`, `finished`), which always apply and are never moved to another meaning: a state that is also one of those (or that is `ready`, `connected`, `disconnected` …) is left out,
and so is a state that is listed as both charging and done. *States that mean the charger is not ready* is not used, because
it also holds states CJP reads as plugged in (`awaiting_start`). The automation is read from `automations.yaml` (read only) at
start and each time automations are reloaded; an automation kept elsewhere (packages, YAML mode) is not found. Cable Juice
Planner ignores upper and lower case: `Complete`, `COMPLETE` and `complete` are the same state to it. The blueprint itself
compares the lists exactly as written, so list the states in the case the entity has. States that mean no data or a fault
(`unknown`, `unavailable`, `error`) are never read as charging or done.

**Check that it charges or stops:** 30 s after a start or stop the blueprint checks the entities above, and
one of them is enough:

| | Status entity | Power |
|---|---|---|
| Started | in *States that mean charging* or *States that mean done* | above *Charging above* |
| Stopped | in *States that mean the charger is not ready* | below *Charging above* |

If it hasn't started, the charging current and start are sent once more by each automation to what it commands;
if it hasn't stopped, stop and the current are sent once more. Because one entity is enough, the charger's entities
alone check a car that can't be read, which is why the car's automation reads them too.

The lists of states belong to each automation: the car's automation applies its lists to the car's entities and to the
charger's. A car that is used on chargers with different states adds the states of all of them (the defaults cover the
usual ones).

**Charging without a rule:** a car or charger can start by itself when it is plugged in (e.g. a charger that
resets its current limit for a new session, or a car that charges as soon as the cable is in) while the action
already is `stop`. Nothing in the decision changes then, so the automation wouldn't run. When CJP sees charging
power without a rule (⚠️), it counts `stop_request` up on every calculation while it lasts, and the automation
sends **Stop charging**, **Stop charging in the car** and the current (0 A) once more – and **Disable the
charger** when it should be disabled. Update the blueprint (Repairs) to get this.

**A charger that doesn't start:** CJP restarts a charger itself when the action has been `charge` for more
than two update intervals (10 minutes by default) and the charger's status still is ready (e.g.
`awaiting_start`) or `error`, while *Charging power* shows no charging, now and on average. Without a power
reading there is no restart: a status alone can be stuck. That includes no history of the power sensor
(the recorder off, or the sensor excluded from it): the average needs one. The two intervals
are counted from when CJP first saw it waiting with a current to charge at (a new charge, the site giving
current again, or the power stopping), the end of a charger test and the last restart. One interval later,
still so, the action becomes `stop` at 0 A – or `charger_enabled` false, with an *enabled* entity – and you
get a notification. One interval after that the charger is enabled again and the plan publishes `charge`.
After three restarts it gives up and notifies you once more (on the alarm channel). As a fail-safe the action
is then `charge` at full power (the charger's maximum current; the charge limit is the plan's, or the max
recommended level if that is higher), whatever the plan says – also in hours the plan wouldn't charge, and
from the grid in the solar modes (but not with
[every charging rule off](rules/manual-forced.md#no-rules-at-all), and not when the
[maximum kWh per charge](rules/kwh-per-charge.md) is reached) – so the car charges as soon as it can; the site's load balancing still
limits the current, and the cars behind it get what it doesn't draw after 2 minutes (see
[Multiple cars](load-balancing.md#how-it-works)). The charging rule shows why and the fail-safe. It lasts, and no new restart is tried,
until the charger reports charging (with power, when the power can be read) or done, *Charging power* shows
charging (also when the status stays ready), or the cable has been unplugged – not after the hour shift, a stop of the plan or a charger test. Then the plan
decides again (and may stop it at once if the hour is expensive). With an *enabled* entity, a charger the restart has disabled may report `off` or
`disconnected`; that isn't taken as an unplug (or the status back as a plug-in) until the entity is on again and
two update intervals, at least 10 minutes, have passed – at most an hour after the restart. An unplug in that
time is handled when it is over, if the status still says so; an unplug and plug-in within it isn't seen. A car that
stops by itself (e.g. at its own charge limit) while the charger reports ready and gives no power can be
restarted this way too. With an update interval above 15 minutes the restart is slow (the update runs at
least every 15 minutes, the intervals are counted with the setting).

The blueprint's own *Restart when not charging* (below) runs as well: with its default **Restart after** (10
minutes) it comes before CJP's first stop, and each CJP stop makes it count from the start again (with an
*enabled* entity the action stays `charge`, so it doesn't). The two don't block each other: a blueprint start
in CJP's pause only shortens the pause. Turn the blueprint's restart off, or set it above an hour, if you
want CJP's alone.

### Restart when not charging

Actions that run when the action has been `charge` for a while (**Restart after**, e.g. 10 minutes) without
charging – typically `homeassistant.reload_config_entry` targeting one of the entities of the integration, which
reloads it. It is repeated after another 10 and 20 minutes (**Max number of restarts**, default 3), you get a
notification, and 1 minute later the current and start are sent again. Needs *Charging state*. Each automation
restarts what it commands: the charger's reloads the charger's integration, the car's the car's.

### Fail-safe

If `charger_action` becomes unavailable, or its `updated` attribute is older than **Fail-safe after**
(default 20 min), the integration has stopped or hangs. The blueprint then charges with **Fail-safe charging
current** (default 16 A) on **Fail-safe phases** (default 3) and sends the **Notification**. The variable
`fail_safe` is `true` in your actions. With several chargers behind one main fuse, see
[Fail-safe with several chargers](load-balancing.md#fail-safe). The blueprint does not know what has been charged, so it also charges
a car that has reached its [maximum kWh per charge](rules/kwh-per-charge.md#known-limits).

The car's automation also starts the car then (**Start the car in fail-safe**, on by default). The car's attributes are
gone with the sensor, so it is not known which charger the car is on, or whether another car is on a shared charger:
every car's automation starts its car. Turn it off if cars that are not plugged in should be left alone. Fill in the
**Notification** in one of the two automations only, or you are notified twice.

### Preheating and wake-up

In the car blueprint. CJP [preheats the car](rules/workplan.md#preheating) before a departure only when the car's climate entity (a climate
entity, switch or button) is set up in the integration and preheating is on for the day or the trip. Without it the
inputs of this section do nothing. They are all optional: leave them empty and the automation does what it did before.

- **Car climate**: turned on (**HVAC mode** *Turn on*, or set to *Heat/cool*, *Heat* or *Auto*) when CJP starts the
  preheating, and the **Temperature** is set (0 = keep the car's own). For a car without a climate entity use **Start
  preheating** and **Stop preheating** (e.g. buttons); the variables `preheat_departure` and `preheat_defrost` can be
  used in them.
- **Defrost on/off**: only when CJP says it freezes (−1 °C or below outside or in the forecast; the lead time is then
  doubled). **Seat and steering wheel heating on/off**: on every preheating.
- **Wake up the car**: when CJP wakes the car (`wake_request` counts up) and before a preheating.
- **Wait between car commands** (Car) is also the pause between these commands.

**Stop.** When CJP asks for the stop (the car did not leave), the climate is turned off when it is not off – also in
the car's own mode, e.g. `heating` – and the stop, defrost-off and seat-off actions run. A car that is unplugged
(it drives) is never turned off. **Max duration** (default 120 min, 0 = none) is a safety net: at the first check (every
5 minutes) after that long since CJP started it, the preheating is stopped once, but a climate you changed to another
mode stays (with *Turn on* any mode but off counts). CJP's own stop still follows and turns off a climate that is still
on, e.g. one the max left because the car reports its own mode.

**Restarts.** The preheating is started on a new `preheat_started_at` while `preheat` is `on` (also a second preheating
the same day), never when the attributes come back after a restart or a reload of Home Assistant or the integration,
so a running preheating is not started again. A
stop that comes back that way within 30 minutes is still carried out, for a climate that is still as the blueprint set
it.

These runs never touch the charging, also not in fail-safe. If you already act on `event.cjp_<prefix>_ev_request` in
an automation of your own (see below), leave this section empty, or the car gets every command twice.

### Moving from the earlier blueprint

An AI assistant can guide you through this and the rest of the upgrade: [Upgrade from 1.x to 2.x with an AI assistant](ai-upgrade.md).

The earlier blueprint **Cable Juice Planner - charger control (no longer used)** has one automation per car that commands the
charger and the car. It keeps working, but it is no longer developed, and its name says so. Because the bundled file
changed (its name and description), the repair that offers to update the installed copy shows up for it too, but only
while an automation that is switched on uses it (one that is switched off, or none, gives no repair, and it comes when you switch
one on): updating replaces the blueprint file only, not your automations. (While the update of this blueprint is open, a charger power sensor in a unit other than W or kW is
reported, as the installed copy may be an older one that reads only those.) A repair *replace the earlier blueprint* lists
the automations of a car (and of its chargers' sensors) that use it. It writes the setup of the two new blueprints
to the file `cable_juice_planner_<prefix>_blueprint_setup.yaml` in the Home Assistant configuration folder:

- Open it in the configuration folder (e.g. with the File editor). It holds one charger automation per charger and one
  car automation per car, each as a block between lines of three dashes, made from the inputs of the earlier automation: the
  charger's steps and settings go to the charger automation, the car's steps and the preheating to the car automation, and
  the lists of states, the fail-safe and the like to both. The charger's automation is made for the car's **default**
  charger, which is the hardware its earlier steps commanded.
- The status and power entities of an earlier automation with charger steps go to the charger's automation only (an
  automation with car steps only keeps them in the car's), and the car's automation reads the charger it is on from its
  action sensor. The restart actions and the notification go there too, so nothing is restarted or notified twice, when all the
  cars of the charger that had an earlier automation with charger steps have the same (or the charger has one such car). When
  they differ the charger's automation has none and each car keeps its own in its car's automation, with a note; the same when
  only some of them have a restart (the car's automation runs it only while that car is on the charger, the charger's would run it
  for the others too). A notification that only some have is once in the charger's automation. A car automation is made for a restart that stays with the car, also when the car has no car steps. When
  one of them comes from an automation on the charger's own action sensor, which has no car automation to keep it in, the
  charger's automations are given as versions to choose from, each with its own. Add the car's own entities and restart to the car's automation if
  it has some.
- A charger several cars use has its automation in the file of one of them only (the car with the lowest entry id among those
  that have an earlier automation for it; the other files say so), made from the earlier automations of the cars that have it as
  their default charger: one automation when their charger inputs agree
  or differ only in what is empty in one of them (the restart actions and the notification are decided as above), else each
  version with a note to choose one.
- For each block: *Settings → Automations & scenes → Create automation → Create new automation → ⋮ → Edit in YAML*,
  paste ONE block (without the dashes) and save. Delete the earlier automation, or turn it off first to try the new ones.
- Put the circuit current only on the master charger's automation.
- Cable Juice Planner never changes `automations.yaml`: Home Assistant owns it. The repair goes when no automation uses
  the earlier blueprint any more; a file that can't be read leaves it as it is. Inputs the new blueprints don't have are
  listed at the top of the file. The file is removed when the repair goes, and when the car is removed.

## Test your charger automation

To find out whether your automation does what the plan asks, run the test: turn on **Test my charger automation**
under *Settings* on the dashboard (the switch `switch.cjp_<prefix>_charger_test_run`). A car must be plugged in and
not full. CJP then publishes one charging current after the other on `sensor.cjp_<prefix>_charger_action`, reads
the charger's power sensor, and shows the result as a table under the switch (the attribute `markdown` of
`sensor.cjp_<prefix>_charger_test`). Click *Show the test result* to see it; it is open while the test runs.

<p align="center">
  <img src="images/settings-test-my-charger-automation.png" alt="The Test my charger automation section with its switch, the status and Show the test result" width="380">
</p>

As soon as CJP knows which steps it will try (a few seconds after the start), the table lists every one of them, so you
can see what will be tested and how far the test is: ⏳ waits, ▶️ is tested now, and a step gets its result (✅, ⚠️,
❌ or 🔧) when it is done. A line above the table counts the steps that are done, and when the test ends only the
results are left. A step that will not be tried (the charging steps and the stop after a charging step ended the test
early) is shown as not reached as soon as that is known, and so is every step that was not finished when you stop the
test. Without solar steps or without a way to set the current only the maximum and the stop are listed, and the charge
limit step when the car has a charge limit entity. The sensor's attributes `plan` and `current` hold the listed steps and
the one that is tested now while the test runs.

| Step | What is published | Passes when the charger's power is |
|---|---|---|
| Maximum | the charger's maximum amps on all its phases | the amps × phases × the configured voltage |
| Lowest step | the lowest step of the solar calculation on all phases | the same for those amps |
| Highest 1-phase step | the highest single phase step | the same on one phase |
| Lowest 1-phase step | the lowest single phase step | the same on one phase |
| Stop | stop | under 100 W (the last current that worked is published again first, and the stop is only tried when the charger then charges at 1 kW or more). After the stop, a charger status such as *completed* or *awaiting start* is what a stop looks like (an automation that stops the charging in the car makes the charger report *completed*, as for a full car); only an unplugged cable ends the step |
| Charge limit in the car | only with the car's *charge limit* entity: a charge limit 10 percentage points from the car's limit | the car's charge limit entity shows it within 5 minutes (the power is not judged) |

**The test has three parts that end on their own**: the charging steps, the stop and the charge limit. When the charging
steps end early (no charging at the maximum, an overdraw, the car unplugged or full), the other charging steps and the
stop are not reached (the stop needs a charge just before it); when the stop ends early, nothing else is lost. The
charge limit step (when the car has a charge limit entity) depends on neither and still runs. Only the switch and an
internal error end the whole test; a test stopped after a part ended early still shows why that part ended.

**The charge limit step** runs last, while the action of the step before is still held, so the automation sends the
new limit in a run of its own (*Set charge limit in the car*; a limit that changes together with a stop is never sent).
After the charging steps or the stop ended early (a stop reason such as an overdraw, the car full or unplugged), CJP
first holds a stop and waits 15 seconds, so the limit is not tested on the charge of the step that ended the test.
Otherwise the limit is changed on the action held by the step before. That stop replaces the test's own charge also when the charger is unplugged
or reports *completed*, so a car that resumes or is plugged in again is not charged at the test's current meanwhile.
The limit asked for is 10 percentage points above the car's limit now, or 10 below it while that is still above a
known battery level (a lower limit would make the car stop or report *completed*; no level never allows it, while the
car's last level of up to 24 hours ago counts as known),
within the entity's own minimum and maximum, the *min. charge limit* setting and 100 %, and rounded to 10 % for the
integrations the plan rounds for (Kia/Hyundai, Cupra). It is never the limit the plan published already, nor the car's
limit from before the test (the automation only sends a change). When no such limit exists, or the entity has no number
(the car asleep, its integration offline), the step is not tested; without steps in *Set charge limit in the car* it is
not tried. The charge steps before it may already have sent the plan's limit to the car (the automation sends it with
every new charge). Afterwards CJP publishes the car's limit **from before the test** again – also when the test is
stopped during the step – and waits up to 5 minutes for the car to show it, before the plan's action is put back.

The result says the limit is back only when the car showed the test limit first and then its own again. Otherwise –
the car never showed the test limit (it may still arrive from a slow cloud), its own limit was not seen back, Home
Assistant unloaded CJP or stopped during the step (the limit is published back but not waited for), or restarted
before it was put back – the result tells you to check the limit in the car.

The solar steps are those of the solar charging calculation (the amps CJP can pick from, on one phase and on all
phases, between the minimum and maximum amps of solar charging in the settings). Without solar charging, or when the
automations have nothing in *Set charging current* (charger blueprint), *Set charging current in the car* (car blueprint) or *Set circuit current* (charger blueprint), there are
no steps to follow and only the maximum (it passes when the charger starts) and the stop are tried (and the charge
limit, with its entity). A charger that pauses
at 0 A can be started and stopped by *Set charging current* alone, so those steps count for the start and the stop too.
Without any step that sets the current, CJP also
[doesn't wait before a solar stop](rules/solar.md#limiting-starts-and-stops).

The power must be within 5 % (at least 150 W) of the expected power, so the voltage in the charger specs has to be
right: it is what CJP plans with, too. A step is judged on two readings 10 seconds apart, taken 20 seconds or more
after the current was published, from the average of three readings.

**A voltage setting that is not your grid's** (240 V on a grid that gives 223–229 V under the load) fails currents the
charger took exactly, and the search would end on a lower one that happens to fit. So CJP measures the voltage from the
power per amp, separately on all phases and on one phase, over every step: when the currents that charged span at least
1.5 times (16 A and 8 A, not 16 A and 14 A), their power per amp is the same within 2 %, and that voltage is more than
2 % from the setting (and within 85–110 % of it), those steps are judged again at the measured voltage. The result
shows *Judged at the measured … V* on the steps and a note with the voltage and your setting; set the grid voltage to
your grid's (230 V in most of Europe). A charger that gives an amp less than asked usually does not look like this: its
power per amp changes over the span, so its steps are judged at the setting as before. Neither does a car that limits
its power. The steps are judged again from what was measured after each step, so a voltage that later steps no longer
confirm is dropped, and the steps go back to their result at the setting.

The **maximum comes first**: it shows that the charger charges at all. If the power stays under what a start needs
(5 A) at every current tried, the other charging steps and the stop are not tried (the charge limit still is). If it
charges, but not at the maximum, the test goes on.

If a step fails (the maximum too), CJP searches for the current that works. It goes two amps towards the middle of the
group (up for the *lowest* steps, down for the *highest*), and when that works it tries the one amp in between, so the
result is the current closest to the step that works: *6 A: 0 W, 8 A: 1 840 W, 7 A: 0 W* means 8 A is the lowest that
works. At most four currents are tried after the step's own, and never outside the group's steps (except the one lower
current that confirms a car on fewer phases, below).

What the power shows besides a pass or a fail:

- **The power does not rise with the amps** (*16 A: 8 000 W, 14 A: 8 000 W, 12 A: 8 000 W*): the car or the charger
  limits it. The step is shown with ⚠️, the power it stayed at and the current that gives that power. A full or cold
  battery does that for a while: leave the setting. A car that never takes more (an on-board charger smaller than the
  charger, such as an 11 kW car on a 22 kW charger) needs the maximum amps setting lowered to that current, or the plan
  counts on power the car does not take.
- **The power is the same at every current of every step** (*16 A: 4 140 W … 6 A: 4 140 W*), judged on three phases
  and on one phase separately: nothing shows that the charger follows the amps. A charger the automation never sets stays
  at one current, which may happen to match a step (also when it does switch the phases). The steps that charged are
  then shown with 🔧 (not proven) and are not counted as working.
- **The car charges on fewer phases** than asked (a car with a 1- or 2-phase on-board charger on a 3-phase charger): the
  power matches the amps on fewer phases. This is only believed when two currents match the fewer phases at clearly
  different powers (a car that limits its power can match fewer phases at one current); when the step has no other
  current to try (for example the maximum without solar steps), two amps less than the lowest tried confirms it, once.
  From then on every step is judged
  on the car's phases, and the result says so.
- **The charger takes clearly more than it was given** (more than 25 %, at least 500 W, for a whole minute), for example
  an automation that does not switch the phases: the charging steps stop at once. The load balancing counts on the published
  amps, so it would plan with too little. An average above that limit never passes a step, also not a step that only
  needs the charger to start.
- **The car was already charging** when the test began: the first step that charges is shown with ⚠️, because the start
  is not proven.
- **The load balancing limits the car during a step**: the step ends at once and is not tested. When the site has no
  current left for the car, CJP publishes *stop* (with 0 A), like the plan does, also while the test holds a current.

- ✅ **Worked** at the step's current.
- ⚠️ **Worked, see the note:** at another current (the lowest or highest current the charger and the car accept is not
  the step's; change the matching minimum or maximum amps setting if it should be the one that worked), at a power the
  car or the charger limits, or with a start that is not proven.
- ❌ **The charger did not deliver:** open the automation's trace and check that it ran *Set charging current* with the
  amps of the action, and that the charger took the command. The power also differs when the real voltage is not the
  voltage setting.
- 🔧 **Not tested:** the load balancing gives the car less than the step asks for (a step is never pushed past it), the
  power sensor had no number or had not reported for 3 minutes, the automation has no steps for it, a stop could not be
  proven because the charger was not charging just before, or the power was the same at every current, so the amps are
  not proven.

CJP reads `automations.yaml` (only reads it) for the automation made from the blueprint that uses this action sensor, to
see which fields have steps. An automation kept in a package or in YAML mode is not found; the result then says so, and
the amps are tested if the plan steps by amps.

What the test does and does not do:

- It charges the car for a few minutes at currents the plan may not have chosen. The load balancing still limits the
  current, and a shared circuit sees the request. During the stop step the circuit current stays open, also with
  [Set circuit limit to 0 A when stopped](#set-the-circuit-limit-to-0-a-when-stopped). The plan and the settings are not changed. With a charge limit entity, the car's charge limit is changed for a
  few minutes and then set back (see the charge limit step). If the plan was not charging, the energy the test charges
  may be missing from the charging history and the estimated battery level.
- The plan does not run while a current is held: no restart of the charger, no *charging without a rule*. The heartbeat
  `updated` is kept, so the blueprint's fail-safe does not start. A car that pauses after a current it does not take is
  therefore not restarted by CJP during the test.
- While a current is held, `sensor.<prefix>_current_charging_rule` shows *🧪Testing your charger automation: …* with
  the current and phases the step asks for (the load balancing may give fewer, shown on the 🚧 line and in the amps
  of the action), or *Stop charging* (also when the load balancing has no current for the car). During the charge
  limit step it also shows the charge limit that is published. No other text replaces it while the test holds the
  charger. When the test ends, the plan's own rule comes back. If the rule from before the test was a restart of the
  charger that the test ended, the rule says that the test has ended until the plan's next calculation.
- Turning the switch off stops the test: the action, enabled and amps from before the test are put back, and the plan is
  calculated again at once (also with a setting changed during the test). The charge steps end at once if the cable is
  pulled out or the car becomes full (the charge limit step only waits for the car's limit, which also works then). A test is never resumed after a restart; the plan publishes again when CJP starts. If the
  test itself is lost, the held current is dropped by the first calculation after 4½ minutes (during the charge limit
  step after up to 12 minutes). The car's limit from before the test is then published together with the plan's action:
  the automation sends it when the action stays the same, but not with a change to *stop*, and a plan that charges sends
  its own limit instead – check the limit in the car then.
- A whole test takes about 5 minutes (up to 10 more with the charge limit step) with a charger that follows, and up to an hour if every step needs the full search.
- The result of the last finished test is kept over a restart.

## Your own automations

Without the blueprint, e.g. the charge limit and the car requests (the blueprint's
[Preheating and wake-up](#preheating-and-wake-up) does the second; use one of them, not both):

```yaml
alias: CJP - charge limit
triggers:
  - trigger: state
    entity_id: sensor.cjp_<prefix>_charging_limit
conditions:
  - "{{ trigger.to_state.state | is_number }}"
actions:
  - action: number.set_value
    target:
      entity_id: number.my_car_charge_limit
    data:
      value: "{{ trigger.to_state.state | int }}"
---
alias: CJP - wake and preheat the car
triggers:
  - trigger: state
    entity_id: event.cjp_<prefix>_ev_request
actions:
  - choose:
      - conditions: "{{ trigger.to_state.attributes.event_type == 'wake_up' }}"
        sequence:
          - action: button.press
            target:
              entity_id: button.my_car_wake
      - conditions: "{{ trigger.to_state.attributes.event_type == 'preheat_start' }}"
        sequence:
          - action: climate.turn_on
            target:
              entity_id: climate.my_car_climate
      - conditions: "{{ trigger.to_state.attributes.event_type == 'preheat_stop' }}"
        sequence:
          - action: climate.turn_off
            target:
              entity_id: climate.my_car_climate
```

<!-- {% endraw %} -->
