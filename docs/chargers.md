# Ready-made charger actions

<!-- {% raw %} -->

Actions for the [charger blueprint](charger-control.md#the-blueprints) with a few common chargers.
Choose *Edit in YAML* in the blueprint's field and paste. The variables (`max_phase` and the others in
[Charger and car control](charger-control.md#charger-and-car)) come from CJP, so you don't read any sensor
yourself.

> **Starting points, not a limit.** The blueprint works with any charger whose integration can start and stop
> charging or set a current – these pages are only ready-made examples. The services, entities, option names and
> ranges below are checked against each integration's source code, but have not been confirmed on a real charger
> yet. Try each one by hand (*Developer tools → Actions*) before you rely on it. If they work for you, please
> share them under
> [Blueprint setups](https://github.com/dezito/Cable-Juice-Planner-Integration/discussions/categories/blueprint-setups).

Things that are the same for all of them:

- Entity ids and `device_id` below are examples. Copy the real ones from the charger's device page: the
  entity ids are built from the names in your Home Assistant language, so they can differ from the examples.
- **Set charging current** is in ampere. Home Assistant refuses a value outside the entity's range (e.g. a
  *Maximum charging current* that has a minimum of 6 A) and the blueprint logs the error and goes on with the
  rest.
- Also fill in [Charging state](charger-control.md#charging-state) with the charger's own status or power
  sensor, so the blueprint can check that it charges. The status values differ per charger; look at the
  sensor's states.

## KEBA

[KEBA](https://www.home-assistant.io/integrations/keba/) is built into Home Assistant and is controlled with
services (the integration has no number or switch entities).

**Start charging**

```yaml
- action: keba.enable
```

**Stop charging**

```yaml
- action: keba.disable
```

**Set charging current**

```yaml
- action: keba.set_current
  data:
    current: "{{ max_phase }}"
```

The service describes 6 to 63 A, but Home Assistant doesn't check it, so a value under 6 A is passed on to the
charger. What KEBA does with it, and whether *disable* ends the session or only blocks the charger, is not
verified.

## Wallbox

[Wallbox](https://www.home-assistant.io/integrations/wallbox/) is built into Home Assistant. The current is
the number *Maximum charging current*, and charging is started and stopped with the switch *Pause/resume*
(on = charging, off = paused).

**Set charging current**

```yaml
- action: number.set_value
  target:
    entity_id: number.wallbox_maximum_charging_current
  data:
    value: "{{ max_phase }}"
```

**Start charging**

```yaml
- action: switch.turn_on
  target:
    entity_id: switch.wallbox_pause_resume
```

**Stop charging**

```yaml
- action: switch.turn_off
  target:
    entity_id: switch.wallbox_pause_resume
```

The minimum is 6 A for chargers that can't feed power back, and Home Assistant refuses lower values. The
switch is unavailable while the charger's status is *Ready* or *Disconnected*, so a start can fail while the
car is plugged in but hasn't asked for power yet. The unit of the maximum is not verified.

## Easee

[Easee](https://github.com/nordicopen/easee_hass) is controlled with services on the charger's device. Replace
`YOUR_CHARGER_DEVICE_ID` with the device id (shown in the address bar on the device's page).

**Set charging current**

```yaml
- action: easee.set_charger_dynamic_limit
  data:
    device_id: YOUR_CHARGER_DEVICE_ID
    current: "{{ max_phase }}"
```

**Start charging**

```yaml
- action: easee.action_command
  data:
    device_id: YOUR_CHARGER_DEVICE_ID
    action_command: resume
```

**Stop charging**

```yaml
- action: easee.action_command
  data:
    device_id: YOUR_CHARGER_DEVICE_ID
    action_command: pause
```

`pause` keeps the charger authorised; `stop` would deauthorise it. Without `time_to_live`, the limit stays
until it is changed. The service description says 32 A at most, while the code accepts 40 A.

**Enable and disable.** If you use **Enable the charger** and **Disable the charger**, select the charger's
*enabled* switch as an entity, never the whole device. A `switch.turn_on` or `switch.turn_off` on the device
reaches every switch of the charger. In the Easee integration that is also *smart charging*, the smart button,
*cable locked permanently* and the idle current, so each enable or disable would change them too. The *enabled*
switch is the only one that isn't listed under *Configuration* on the device's page.

```yaml
- action: switch.turn_on
  target:
    entity_id: switch.YOUR_CHARGER_ENABLED
```

**Current per phase.** Easee charges at the lower of the charger's limit and its circuit's limit. The charger
limit above is one value: the highest current the charger may use on the phases it has. The current per phase
is set with the circuit's limit, so fill in **Set circuit current** as well, also with a single charger
(which is then its own master):

**Set circuit current**

```yaml
- action: easee.set_circuit_dynamic_limit
  data:
    device_id: YOUR_CHARGER_DEVICE_ID
    current_p1: "{{ circuit_phase_1 }}"
    current_p2: "{{ circuit_phase_2 }}"
    current_p3: "{{ circuit_phase_3 }}"
```

If several chargers share one circuit, fill it in **only** in the automation of the charger that is the
master, as described under [Shared circuit](charger-control.md#shared-circuit). Add a *Wait between charger
commands* of 2 to 5 seconds, because Easee goes through the cloud.

**A car that charges by itself on plug-in.** Easee resets the charger's limit to its maximum at every plug-in, but
not the circuit's. With a charger that is alone on its circuit, turn on
[Set circuit limit to 0 A when stopped](charger-control.md#set-the-circuit-limit-to-0-a-when-stopped): a stop then
sets the circuit to 0 A as well, so the car does not charge until the plan asks for it. With it on, the closed
circuit keeps the charger from charging at a stop, so **Start charging** (`resume`) and **Stop charging** (`pause`)
above are optional for such a charger: fill them in only if the charger itself should be paused and resumed, and try
the charger without them first.

## Zaptec

[Zaptec](https://github.com/custom-components/zaptec) (HACS) controls the current on the **installation**, with the
number *Available current*. A value under 6 A gives the car no current, so 0 A is the stop, and the current is all
you need to fill in. Leave **Start charging** and **Stop charging** empty.

**Set charging current**

```yaml
- action: number.set_value
  target:
    entity_id: number.YOUR_INSTALLATION_AVAILABLE_CURRENT
  data:
    value: "{{ max_phase }}"
```

What has to be in place, according to the integration:

- The Zaptec user needs the role *Owner* or *Service* on the installation.
- *Zaptec Sense* (APM) and stand-alone mode must be off. In stand-alone mode the available current has no effect.
- *Available current* applies to **every charger on the installation**. Use this only when the charger is alone on it.

**At most one change every 15 minutes.** Zaptec asks for this, because frequent changes can interrupt the charging.
The [charger test](charger-control.md#test-your-charger-automation) changes the current several times within a few minutes,
so run it only when you need it. A plan by price stays well within it. [Solar surplus charging](rules/solar.md) and [load balancing](load-balancing.md)
can change the current more often:

- Set CJP's calculation interval to 15 minutes if you charge from solar surplus: *Interval* under
  *Advanced* in the car's settings.
- Do not hold back a lower current from load balancing: it protects the main fuse. If your house often needs it, the
  charger's own load balancing may suit you better than CJP's.

**Status.** Use *Charger mode*. Its states are `disconnected`, `connected_requesting`, `connected_charging` and `connected_finished`.
In the blueprint, add `connected_charging` to *States that mean charging*, and `disconnected`, `connected_requesting` and
`connected_finished` to *States that mean the charger is not ready*, written exactly like this. Without them the blueprint can't see that a start or a
stop worked and sends it again. Don't add `connected_finished` to *States that mean done*: Zaptec shows it both for a full
car and after a stop. Fill in *Charge power* as the power sensor too.

**Energy.** The integration says that *Energy meter* can be about an hour behind. Use a Riemann sum integral of
*Charge power* as the kWh meter instead ([Getting started](getting-started.md)).

**If 0 A does not stop your charger**, use the switch *Charging* as well:

```yaml
# Start charging
- action: switch.turn_on
  target:
    entity_id: switch.YOUR_CHARGER_CHARGING
```

```yaml
# Stop charging
- action: switch.turn_off
  target:
    entity_id: switch.YOUR_CHARGER_CHARGING
```

The switch is unavailable when Zaptec would refuse the command, and nothing is sent then. Turning it on only resumes a
charge that was stopped with the switch or the *Stop charging* button. Zaptec also unlocks the cable while
charging is stopped this way, unless *Permanent cable lock* is on. The actions `zaptec.stop_charging` and
`zaptec.resume_charging` are deprecated, so don't use them in a new automation.

That 0 A also stops a charge that is already running is not verified on a charger.

## go-e

Two HACS integrations have the entities you need, and one is enough:
[go-eCharger APIv2](https://github.com/marq24/ha-goecharger-api2) (local network or cloud; turn on *Allow local HTTP API v2* in the go-e app
for local access) and [go-eCharger MQTT](https://github.com/syssi/homeassistant-goecharger-mqtt) (needs an MQTT broker, and
*Enable MQTT API* in the go-e app). Charging is started and stopped with the select *Force state*, and the current is
the number *Requested current* (6 to 32 A).

The options of *Force state* differ:

| Integration | Charge | Don't charge | Neutral |
|---|---|---|---|
| go-eCharger APIv2 | `"2"` | `"1"` | `"0"` |
| go-eCharger MQTT | `charge` | `dont_charge` | `neutral` |

**Start charging**

```yaml
- action: select.select_option
  target:
    entity_id: select.YOUR_CHARGER_FORCE_STATE
  data:
    option: "2"   # MQTT: charge
```

**Stop charging**

```yaml
- action: select.select_option
  target:
    entity_id: select.YOUR_CHARGER_FORCE_STATE
  data:
    option: "1"   # MQTT: dont_charge
```

**Set charging current**

```yaml
- if:
    - condition: template
      value_template: "{{ max_phase | int(0) >= 6 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.YOUR_CHARGER_REQUESTED_CURRENT
      data:
        value: "{{ max_phase }}"
```

The check is there because CJP sends 0 A at a stop, and the number refuses values under 6 A. *Stop charging* is what
stops the charger, so it must be filled in.

- **Quote the numbers** in `option: "2"`: without the quotes Home Assistant refuses the option.
- **Turn off the charger's own planning** in the go-e app (Eco mode, PV surplus, schedules and trip planning), so that only CJP decides. How
  they act together with *Force state* is not verified.
- **When you stop using CJP**, set *Force state* to neutral. On *Don't charge*, expect the car to get no power.
- **Status.** Use *Car state*. The MQTT integration has the states `idle` (no car), `wait_for_car`, `charging`, `complete` and `error`.
  The APIv2 integration shows German labels when Home Assistant is in German, and English ones in every other language. CJP knows the states of both integrations.
  In the blueprint, add yours exactly as they are written here:

  | List in the blueprint | MQTT | APIv2 | APIv2, Home Assistant in German |
  |---|---|---|---|
  | States that mean charging | `charging` | `Charging` | `Laden` |
  | States that mean done | `complete` | `Complete` | `Abgeschlossen` |
  | States that mean the charger is not ready | `idle`, `wait_for_car` | `Idle`, `Wait for car` | `Inaktiv/Frei`, `Warte auf Fahrzeug` |

- **Power** is *Power total now* (APIv2) or *Current power* (MQTT), in W. Fill it in as the power sensor too.

Whether the charger stores every new current permanently, and whether *Force state* survives an unplug or a power cut, is
not described in the documentation we read.

## OCPP

[OCPP](https://github.com/lbbrhzn/ocpp) lets Home Assistant be the server that a charger from almost any brand
connects to. Which entities work depends on the charger. Charging is started and stopped with the switch *Charge Control*,
and the current is the number *Maximum Current*.

**Start charging**

```yaml
- action: switch.turn_on
  target:
    entity_id: switch.YOUR_CHARGER_CHARGE_CONTROL
```

**Stop charging**

```yaml
- action: switch.turn_off
  target:
    entity_id: switch.YOUR_CHARGER_CHARGE_CONTROL
```

**Set charging current**

```yaml
- if:
    - condition: template
      value_template: "{{ max_phase | int(0) >= 6 }}"
  then:
    - action: number.set_value
      target:
        entity_id: number.YOUR_CHARGER_MAXIMUM_CURRENT
      data:
        value: "{{ max_phase }}"
```

**Try a stop and a start without unplugging the car.** CJP often stops and starts several times in one night. A stop
ends the session, and some chargers then stay in `Finishing` and refuse a new start until the cable has been out. If yours does:

1. Leave **Start charging** and **Stop charging** empty.
2. Use *Set charging current* without the check, so 0 A is sent at a stop:

```yaml
- action: number.set_value
  target:
    entity_id: number.YOUR_CHARGER_MAXIMUM_CURRENT
  data:
    value: "{{ max_phase }}"
```

Some owners report that 0 A pauses the charge, but it is not the same for every charger. Try it by hand first.

- **Maximum Current is unavailable** when the charger doesn't report *Smart Charging*. Then CJP can only start and
  stop it, and solar surplus charging and load balancing can't regulate the current. The number applies to the whole charger, also
  one with two connectors.
- **Frequent changes.** The integration warns that some chargers save every new limit in memory that wears out, and advises
  against using *Maximum Current* for fast regulation unless the manufacturer says it is safe. Ask the manufacturer
  before you use solar surplus charging or load balancing, or choose a longer calculation interval for CJP.
- **Status.** Use *Status Connector*, not *Status*, which on many chargers only tells whether the charger is available. In the
  blueprint, add `Charging` to *States that mean charging*, and `Available`, `SuspendedEV`, `SuspendedEVSE` and `Finishing` to
  *States that mean the charger is not ready*, with capital letters. Leave `Preparing` out, as OCPP 2.0.1 can show it while the car charges, and add
  nothing to *States that mean done*: `Finishing` also comes after a stop.
- **Power** is *Power Active Import*. Fill it in as the power sensor too. If it is missing, select it among the measurands in
  the integration's settings; not every charger sends it.
- **Don't use *Current Import* as a phase sensor** for load balancing. With three phases it is the average of them, and it measures
  the charger, not the house.

## myenergi (zappi)

[myenergi](https://github.com/CJNE/ha-myenergi) (HACS) has no setting for the current. The zappi is started and
stopped with the select *Charge Mode*, whose options are `Fast`, `Eco`, `Eco+` and `Stopped`. Leave **Set
charging current** empty: the blueprint then only starts and stops, so solar surplus charging and
[load balancing](load-balancing.md) can't regulate the current.

**Start charging**

```yaml
- action: select.select_option
  target:
    entity_id: select.myenergi_zappi_charge_mode
  data:
    option: Fast
```

**Stop charging**

```yaml
- action: select.select_option
  target:
    entity_id: select.myenergi_zappi_charge_mode
  data:
    option: Stopped
```

Stopping doesn't put the mode back to the one you used before (e.g. `Eco+`). Add a step to *Stop charging* if
you want that. How the zappi behaves in `Stopped` is not verified on a charger.

## Ohme

[Ohme](https://www.home-assistant.io/integrations/ohme/) is built into Home Assistant and has no setting for the
current either. Leave **Set charging current** empty. The select *Charge mode* has the options `max_charge`
and `paused`, among others.

**Start charging**

```yaml
- action: select.select_option
  target:
    entity_id: select.ohme_charge_mode
  data:
    option: max_charge
```

**Stop charging**

```yaml
- action: select.select_option
  target:
    entity_id: select.ohme_charge_mode
  data:
    option: paused
```

Stopping doesn't put the mode back to the one you used before. Whether `paused` only pauses or ends the
session is not verified. Check the real entity id, as it can depend on your language.

## A status CJP does not know

CJP knows the states of Zaptec, go-e and OCPP in this document. The plugged-in states that do not say why (Zaptec `connected_finished`, go-e `Wait for car`, OCPP `Preparing`, `SuspendedEV`, `SuspendedEVSE`, `Finishing`) count as plugged in: never full or done, and load balancing frees their current only while the power sensor reads below 500 W (never for `Preparing`).

A state CJP does not know for 10 minutes gives the repair *The charger status is a value Cable Juice Planner does not know*, and CJP then doesn't see when a car is plugged in. Only a template helper can translate such a state, for a charger that is not in this document or a sensor you made yourself. OCPP `Available` gives the repair above, and CJP cannot see a plug-in or an unplug from it: on some chargers it is the status of the whole station, and one OCPP 2.0.1 firmware shows `Available` after every session with the cable still in. Choose *Ignore* on that repair if your charger shows it like that. If `Available` on your connector means exactly that the cable is out, a template helper can translate it (*Settings → Devices & services → Helpers → Create helper → Template → Sensor*) and you choose the helper as **Charger → Status**. Do not do this for a charger that shows `Available` with the cable in: CJP would read the car as unplugged.

```jinja
{% set status = states('sensor.YOUR_CHARGER_STATUS') %}
{{ {
  'Available': 'disconnected'
}.get(status, status) }}
```

Check the state in *Developer tools → States* first. Do not translate faults (`Faulted`, `unknown_error`): the repair is wanted for them.

- **A full car is not told apart from a stopped one.** On Zaptec and OCPP the charger shows the same plugged-in state after a stop command as for a full car. CJP therefore never counts these states as full: the car's battery level decides, as for any car.
- **OCPP 2.0.1** can show `Preparing` while the car charges. It never frees the car's current in load balancing.
- **Load balancing** gives a car's unused current to others only when its status was reported within the last 5 minutes. A helper reports only when the status changes, so that current is given on less often. This is on the safe side for the main fuse.

## A charger that cannot lower the current while charging

Some chargers ignore, or fail on, a lower current while they are charging (a charger behind a cloud service or a
Tuya-based one, for example), but accept it when it is not charging. Then the charger blueprint's *Set charging current* has to
stop the charger, set the lower current and start it again, **only when the current goes down**. A rise, a stop and the
start of a charge are set directly.

The charger blueprint does not start the charger after a change of the current alone (only after a new decision to charge), so the
whole sequence belongs in *Set charging current*. Replace the entities with your charger's; this is the same action as in the
examples above, wrapped in a check:

```yaml
- if:
    - condition: template
      value_template: >
        {{ already_charging
           and max_phase | float(0) > 0
           and max_phase | float(0) < states('number.charger_max_current') | float(0) }}
  then:
    - action: switch.turn_off
      target:
        entity_id: switch.charger_charging
    - delay: 5
    - action: number.set_value
      target:
        entity_id: number.charger_max_current
      data:
        value: "{{ max_phase }}"
    - delay: 2
    - action: switch.turn_on
      target:
        entity_id: switch.charger_charging
  else:
    - action: number.set_value
      target:
        entity_id: number.charger_max_current
      data:
        value: "{{ max_phase }}"
```

How it works, and what to know:

- `already_charging` is the blueprint's own answer to "does it charge now" and needs
  [Charging state](charger-control.md#charging-state) to be filled in; without it the check is never true and the current is
  set directly, as without the recipe. `max_phase` is the new current (0 when the plan stops).
- The current is compared with what the charger holds now: the number entity that *Set charging current* writes
  (`number.charger_max_current` above). If it has no number (it is unavailable or a service sets the current), the check is
  never true and the current is set directly. Use the charger's own current limit entity, not a power sensor.
- The delays give the charger time to stop and to take the value. Choose them from how your charger behaves: look at
  its status in *Developer tools → States* after a manual stop. The charger blueprint's *Wait between charger commands* is not used
  inside this action.
- A stop and start ends the charge for a few seconds, and some cars start a new session. The plan changes the current at most
  once per calculation, so it happens a few times a day at most, but watch it the first days, and use it only for a charger
  that needs it: one that lowers the current while it charges should keep the plain action.
- The charger blueprint carries out one decision at a time, so a new decision waits until the sequence is done. If the charger has
  been stopped and a later action fails (for example the cloud does not answer), the charger can be left stopped: the plan
  sends nothing new while the current is unchanged. Turn on [Restart when not charging](charger-control.md#restart-when-not-charging)
  so a charger that does not charge although the plan asks for it is started again, and look at the blueprint's traces
  (*Settings → Automations → Traces*) the first days.
- This is a starting point, not tested on a real charger. Try it by hand first (*Developer tools → Actions*), and test the
  whole setup with the [charger test](charger-control.md#test-your-charger-automation).

## Other chargers

For chargers that are not on this page, see the typical actions in
[Charger and car control](charger-control.md#charger-and-car).

<!-- {% endraw %} -->
