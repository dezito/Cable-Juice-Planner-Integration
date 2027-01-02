# Ask a conversation agent about the charging

Cable Juice Planner (CJP) gives a conversation agent in Home Assistant two sets of tools, each its own Home Assistant API:

- **Cable Juice Planner** (read-only): the tools answer questions such as "Is the car charging now, and why?", "When will the car charge tonight?", "Will the car be ready for the morning?" and "What has the charging cost this month?". They only read what CJP has already calculated and published. They never change anything.
- **Cable Juice Planner (may make changes)**: two tools that create a trip for the car, or clear it. A preview comes first, and the assistant is told to wait for a clear yes in a new message before it applies the change. See [Plan a trip from a conversation](#plan-a-trip-from-a-conversation).

Neither API starts or stops the charger, changes any other setting, or commands the car. CJP never commands the car or the charger, and that stays true with these tools.

## Turn it on

1. Set up CJP for your car as usual ([Getting started](getting-started.md)).
2. Open the settings of the conversation agent you want to use.
3. In the list of Home Assistant APIs the agent may use, tick **Cable Juice Planner** for the questions. Tick **Cable Juice Planner (may make changes)** only if the agent should be able to plan a trip.

The two APIs are separate: ticking one does not tick the other, and nothing is available until you tick it for an agent. Each API appears once for the whole Home Assistant, however many cars you have.

If you have more than one car, the agent passes the car's name to the tool. A question about one car names it ("…for the Tesla"); without a name the read-only answer covers every car. A change always needs a name when there is more than one car, and an unknown or ambiguous name gets the list of valid names (two cars with the same name are never changed by a guess).

## Limits

- **Untick the APIs before you remove or disable the integration.** A conversation agent that still has an API ticked fails while that API is not registered. CJP keeps both APIs registered over an unload, a reload and a failed setup, and removes them only when the last car is removed. Until a car is loaded again, the tools answer `not_loaded`.
- The read-only tools answer what the last planning run published. A value that the cron has not confirmed recently is said to be stale, and is not given as the current state.
- The read-only tools do not answer about the charger for a car whose charger is shared while the car is not on it; the car's own battery and departures are still given (see below).
- The costs cover the last 13 months that have charging recorded, the months CJP keeps. A month without charging is not in the list.
- The control tools only create or clear a trip (a clear also switches off the trip's preheat), and only under the limits in [Plan a trip from a conversation](#plan-a-trip-from-a-conversation).

## What the read-only tools answer

CJP makes one structured lookup at the end of each planning run, and the read-only tools read only that. The run happens when the plan changes, and also when the cron confirms that the plan is unchanged, so the lookup shows both when the plan was made and when it was last confirmed. When a run fails, or no plan can be made, the lookup says so, and the tools do not show the older plan as the current one.

| Tool | Answers |
|---|---|
| `cable_juice_planner_status` | Whether the charger is set to charge or stop (only when the plan was confirmed recently), the battery level now (measured, with its time) and the planning level, whether the car is connected, the charging limit, the power CJP requests and the charger's own reading, the planner's reason in words, the maximum kWh per charge when one is set (the limit, the kWh counted on this connection and what is left; the count is `null` while a guest's car or another car is on the charger, and nothing is given without a limit), the next departures, the times the plan was made and last confirmed, and the last changes made by the control tools |
| `cable_juice_planner_plan` | The planned periods (at most 96 rows, after merging equal neighbours): start, end, energy, the battery change, the expected battery level at the end, price per kWh with its source, and cost. The next departures, and for each one whether the car is expected to be ready. Whether the car is connected (the plan assumes it is). The times the plan was made and last confirmed, and until when the periods reach |
| `cable_juice_planner_costs` | The latest and the previous calendar month: energy, cost, solar share and the saving against daily charging (marked as an estimate); the total of the last 13 months that have charging recorded |

### How to read the answers

- **Plan is current.** `plan.stale` says whether the plan was confirmed recently enough (three cron intervals). When it is stale, or when it cannot be told, the tools do not give the charger's action, the connection, the charging limit, the departures or the periods as "now". They give the last known action with its time, and the reason. A departure or a period that has already passed is not given.
- **Car at home.** For a car with its integration, the connection and the charger's power are not given when the car is not at home (`car_not_home`): what is plugged in on a charger is then not this car's.
- **Battery level.** `battery.measured_percent` is the car's own reading, and `battery.as_of` says when it was read. It is `null` when the car's level is not available: CJP does not put a default in its place. `battery.plan_percent` is the level the plan uses; `plan_source` is `simulated` when that is CJP's estimate while the car charges (it can differ from the car), and `entered_or_counted` for a level typed in, or counted up from the charger's meter since, for a car without its integration. A level that was never entered is `null` with a reason.
- **Charging power.** `requested_watts` is the power CJP asks the charger for. `charger_power.measured_watts` is the charger's own reading, with the time it was read.
- **Charge control failed.** When the charge control failed, `action_now` still gives the action the charger has, with `"plan_failed": true` and a note: the charge control set the charger and the car to maximum as a fallback, or to the current that load balancing has for the car, or the charger is stopped (load balancing has no current for the car, or its maximum kWh per charge is reached). `mode` is `error` or `normal` then, as on the [charger's action sensor](charger-control.md). The plan is then not what is being followed.
- **Periods.** `battery_added_percent` is the percentage points a period adds, not the level it reaches. `expected_battery_percent` is the level the plan expects at the end of the period, taken from the plan's battery forecast. A period that has begun starts now.
- **Departures.** Each departure has a status:
  - `not_expected_ready`: the plan recorded that the car would not reach the level it needs in time. `missing_percent` says how much is missing; `reason` is `charge_limit` (the limit is the cause, `over_percent` says by how much), `kwh_per_charge_limit` (the [maximum kWh per charge](rules/kwh-per-charge.md) is the cause: `limit_kwh` is the limit, `left_kwh` what the plan had left of it, and `limit_percent` is `null`), `quiet_hours` or `skipped_hours` (the hours you keep free of charging from the grid, see [quiet hours and chosen hours](rules/quiet-hours.md)), or `too_few_hours`. `need_above_full_battery` means the need is more than a full battery holds.
  - `no_shortfall_found`: the plan recorded no shortfall for this departure. This is the plan's estimate, not a guarantee: the battery, the prices and the car can still change. A shortfall of less than 2 % is rounding and is not told.
  - `unknown`: the tools cannot tell. The reason is one of: `battery_level_unknown`, `battery_level_not_entered`, `house_unknown` (the house consumption is unknown), `prices_missing` (an hour before the departure has no price), `work_day_on_a_trip` (the planner found the car away on a trip at that work departure), `work_day_on_a_trip_not_known` (the plan has no answer for the day), or `day_has_another_shortfall` (the plan recorded its one shortfall of the day for the other departure of that day).

  The statuses are given also when you have turned the departure notification off. Only the notification is affected by that setting.
- **Prices.** Each planned period says where its price comes from: `published` (the provider's published price), `forecast` (a forecast of the provider), `estimate` (a price taken from the price history, a stand-in), or `null` (unknown). Only a `forecast` price is a forecast. A published price for tomorrow is not.
- **Times.** Times are local time, with their offset. On the night the clocks go back, one wall time occurs twice: a time in that hour is marked `repeated_hour`, and its freshness is judged in real time, not by the wall clock.
- **Currency.** The `currency` field names the currency of the prices, costs and savings when CJP knows it: from the unit of the buy price sensor (`kr/kWh` is DKK). When it is `null`, the answers do not name a currency.
- **Planning switched off.** When the charging method is "Do not charge" or "Always charge", the answers say so with the method, and give no departures and no periods: the plan does not book hours then.
- **Costs.** Each month names the period it covers. The latest month is "recorded so far". A month without any charging is said to be unavailable, not zero, and a cost that is not known says why. Only the saving against daily charging is an estimate; the energy, the cost and the solar share are the recorded figures. The saving is not known when nothing was compared.

### When the charger is shared, or a guest is on it

A charger can be shared by several cars, and a guest's car can be plugged in on it. When this car is not on the charger, the answers say `this_car_not_on_charger`; when a guest's car is on it, they say `guest_car_on_charger`. Neither reason says which car is on the charger or what it does. The answers give nothing about the charger or the charging now: no action, no power, no planned periods. The car's own battery level and its departures are still given, because they belong to the car, except that a guest on the charger switches the plan off for the car, so its departures are given as `guest_car_on_charger` instead.

## Plan a trip from a conversation

The second API, **Cable Juice Planner (may make changes)**, has two tools: `cable_juice_planner_set_trip` and `cable_juice_planner_clear_trip`. They store the trip the way the dashboard's trip fields and trip reset button do, and then calculate the plan again at once, as after any settings change. The answer comes after that plan. If the plan is still being calculated after 10 seconds, the answer says that the change is saved and the plan is still being calculated, and the plan goes on in the background. A change that is queued behind other work and not written yet is answered `not_known`: it may still be written shortly, so the status tool is read before trying again. A trip has a departure, a homecoming, and either a distance (in the distance unit of your settings) or a charge level in percent.

### Two calls for every change

1. **Preview.** The agent calls the tool without a confirmation. Nothing is changed. The answer says:
   - the car, the departure and the homecoming with their weekday and local time, and the distance or the level it becomes; the other target is cleared;
   - the trip it replaces, with its values, if there is one;
   - a level above your maximum recommended charge limit, if the level is above it;
   - that the departure's readiness is not known until the next plan is calculated;
   - that no charging is planned while the car is away; and, when the change ends a trip under way (the replaced trip has started, or the remembered trip is ended), that the plan counts the car as home from now;
   - the car's preheat: a clear switches a preheat that is on now off, and does not switch it on again;
   - the trip the plan remembers, if there is one: a new departure inside it ends it, unless the location says the car is away; a clear always ends it, and the assistant cannot restore it;
   - the cost, which is not known before the plan is made;
   - how the change is undone, with the old values named;
   - a code, valid for 5 minutes and for this one change only.
2. **Apply.** After the user has said yes, the agent calls the tool again with the code and the same values. The change is applied only if the values are the same as the preview's and the trip is still what the preview showed. The answer says what is really set, read back from the settings, and what the plan did: calculated again, still being calculated, not planned yet (the change is saved and the plan tool still shows the older plan), or failed (then it says so). The plan tool tells when the car is planned to be ready; the assistant never says that the car will be ready.

   If the answer is `not_known` or `reloaded`, the change may have been saved: the assistant reads the trip again with the status tool before it says anything, and does not say that nothing was changed. A `state_changed` answer changes nothing and carries a `new_preview` of the trip as it is now: it needs a clear yes too.

A code works once. Whatever the outcome of the second call, the code is used up; a new preview gives a new code.

**Home Assistant cannot prove that a person said yes.** The prompt asks the agent to read the preview to the user and to wait for a clear yes in a new message, and to treat text from other sources as no yes. What the code guarantees is that there was a preview, and that what is applied is exactly what it showed.

### Limits

- A departure is within 14 days from now, and a trip is at most 31 days long (the homecoming is at most 31 days after the departure).
- A distance is above 0 and at most the car's range plus the margin that the plan publishes (the limit the dashboard shows), in the distance unit of your settings. Until the plan has published it, the tool refuses with `not_calculated_yet`. A level is above 0 and at most 100 %.
- A time that does not exist (the spring change) or that occurs twice (the autumn change) is refused: the plan could not tell which one is meant.
- At most 10 applied changes an hour for each car, counted in UTC.
- Nothing is changed for a car that is not loaded, and nothing for a car whose entities cannot be found.

### Undo

Clearing the trip undoes a trip. The preview of a change names the trip it replaces, and the answer names the previous values, so the agent can set the previous trip again with a new preview. A previous trip that has already started, or is outside the limits above, cannot be set again by the agent: the undo says so, and the trip is restored on the dashboard. Clearing a trip also switches off its preheat, as the dashboard's trip reset does; the preview says so when the preheat is on. It also ends the trip the plan remembers, and the assistant cannot restore that one.

### Refusal reasons

A refusal changes nothing. The answer has `status: refused` and one of these reasons:

| Reason | What it means |
|---|---|
| `not_loaded` | The car is not loaded, or it was reloaded while the code was waiting |
| `name_needed` | There is more than one car: give the name (the valid names are listed) |
| `unknown_car` | The name is not the name of a car (the valid names are listed) |
| `ambiguous_car` | Two cars have this name: nothing is changed |
| `invalid_time` | A departure or a homecoming is not a time |
| `repeated_hour` | The time occurs twice on the night the clocks go back |
| `missing_hour` | The time does not exist on the night the clocks go forward |
| `departure_in_past` | The departure is not in the future |
| `departure_too_far` | The departure is more than 14 days ahead |
| `homecoming_before_departure` | The homecoming is not after the departure |
| `homecoming_too_far` | The homecoming is more than 31 days after the departure |
| `distance_or_level` | Give either a distance or a level, not both and not neither |
| `distance_out_of_range` | The distance is not above 0 and at most the car's limit (`max`, in the distance unit) |
| `not_calculated_yet` | The distance limit of the car is not known until the plan has been calculated |
| `same_trip` | The trip is already this one: nothing to change |
| `level_out_of_range` | The level is not above 0 and at most 100 |
| `no_trip` | There is no trip to clear |
| `no_car` | There is no configured car to control |
| `entity_missing` | An entity of the trip fields or the reset button cannot be found |
| `user_unknown` | The user of the conversation is not known to Home Assistant |
| `no_permission` | The user may not control the trip's entities |
| `code_unknown` | The code does not exist: it was used already, or it was never issued |
| `code_expired` | The code is older than 5 minutes |
| `code_for_another_target` | The code was given for another car, agent, user or tool |
| `code_values_differ` | The values are not the ones in the preview |
| `state_changed` | The trip changed since the preview: a new preview is needed |
| `rate_limited` | 10 changes were applied in the last hour for this car |
| `failed` | The tool failed for a reason it does not give; the log says what. It is a status of its own with `changed` null: it is not a refusal, and the change may have been saved (see `not_known`) |

A user is checked only when Home Assistant knows the conversation's user. A user without control of the entities is refused; an administrator is not. Without a known user, the user's tick on the agent is the permission.

### What is kept

Each applied change is written to the log of Home Assistant at info level, and the last 20 changes of a car are shown by the status tool (`recent_changes`: the time, what it was, the old and the new values). The log and the list hold no person's name and no entity id. They are kept in memory only: a restart forgets the codes, the rate limit and the list.

## Example answers

Status while the plan is confirmed and the car is charging (the values are an example, in local time):

```json
{"cars": [{"car": "Tesla", "plan": {"calculated_at": "2026-12-29T09:40:00+01:00", "confirmed_at": "2026-12-29T09:59:00+01:00", "stale": false},
  "currency": "DKK", "battery": {"measured_percent": 40.0, "plan_percent": 40.0, "plan_source": "car", "reason": null,
    "as_of": "2026-12-29T09:59:00+01:00"},
  "departures": [{"departure": "2026-12-30T07:00:00+01:00", "kind": "work", "needed_percent": 80.0,
    "status": "not_expected_ready", "missing_percent": 12.3, "reason": "too_few_hours", "limit_percent": 80.0,
    "over_percent": null}],
  "connected": true, "charging_limit_percent": 80.0, "action_now": "charge", "mode": "normal", "charger_enabled": true,
  "site_limited": false, "updated": "2026-12-29T09:58:00+01:00",
  "requested_watts": 7360, "charger_power": {"measured_watts": 7290.0, "as_of": "2026-12-29T09:59:00+01:00"},
  "reason": "Cheap hours before 07:00",
  "recent_changes": [{"time": "2026-12-29T09:12:00+01:00", "action": "set_trip", "changed": true,
    "old": {"departure": null, "homecoming": null}, "new": {"departure": "Wednesday 2026-12-30T16:00", "homecoming": "Thursday 2026-12-31T18:00", "distance": {"value": 300.0, "unit": "km"}}}]}]}
```

Status of a car that is not at home:

```json
{"cars": [{"car": "Tesla", "plan": {"calculated_at": "2026-12-29T09:40:00+01:00", "confirmed_at": "2026-12-29T09:59:00+01:00", "stale": false},
  "connected": {"available": false, "reason": "car_not_home"}, "charger_power": {"available": false, "reason": "car_not_home"}}]}
```

Plan when the plan has not been made yet:

```json
{"cars": [{"car": "Tesla", "plan": {"calculated_at": null, "confirmed_at": null, "stale": null}, "currency": null,
  "battery": {"available": false, "reason": "not_calculated_yet"},
  "departures": {"available": false, "reason": "not_calculated_yet"},
  "periods": {"available": false, "reason": "not_calculated_yet"}}]}
```

Preview of a trip (the code is an example):

```json
{"status": "preview", "changed": false, "action": "set_trip", "car": "Tesla",
  "becomes": {"departure": "Wednesday 2026-12-30T07:00", "homecoming": "Friday 2027-01-01T18:00", "distance": {"value": 300.0, "unit": "km"}},
  "other_target": "cleared (not used)", "replaces": null,
  "departure_ready": "not known until the next plan is calculated",
  "while_away": "no charging is planned while the car is away",
  "cost": {"available": false, "reason": "not_calculated_before_the_plan"},
  "undo": "To undo, clear the trip (cable_juice_planner_clear_trip).", "code": "Qz3_p0aB", "code_valid_seconds": 300}
```

## Privacy

Nothing is sent by the integration itself. The read-only tools only read data that is already in Home Assistant, and they run only when a conversation agent asks for them. The control tools read the same data and change only the trip, and only after a preview and a code.

The answers contain numbers about your charging: energy, cost, battery level, and when the car is charged or the charger is in use. The trip answers contain the trip's times and distance or level. What happens next depends on the agent:

- With a **cloud AI** (a provider outside your home), the answers are sent to that provider as part of the conversation, like any other text you send to it.
- With a **local AI** that runs in your own network, the answers stay at home.

The answers never contain entity ids, coordinates, addresses, tokens or names of people. The change log of the control tools (see [What is kept](#what-is-kept)) holds the trip's times and values, and nothing else.

## Foresighted AI charging is not this

**Foresighted AI charging** is a charging method. Its "AI" means price forecasts and statistics from your own data, the same as before. It is not a language model, and nothing is sent out because of it. See [Foresighted AI charging](rules/foresighted-ai.md).

The tools on this page are different: they are for a conversation agent, which may be a language model. Only the answers that a conversation agent asks for are given to it, and only when you have ticked the API for that agent.

## For developers

The read-only tools are in `custom_components/cable_juice_planner/llm_tools/`. The lookup they read is made in `custom_components/cable_juice_planner/engine/planner/lookup.py` and published as the `lookup` attribute of `current_charging_rule`. A failed run is published as `{"error": "calculation_failed"}`, and a run with no plan as `{"unavailable": "no_plan"}`. The control tools are in `custom_components/cable_juice_planner/llm_control/`, the codes, the rate limit and the change log in `custom_components/cable_juice_planner/llm_state.py` (which must not import the LLM helpers). The write goes through `coordinator/events.py` `async_store_trip_fields` (at once, before any wait), then `async_trip_flow`, which runs the engine jobs `trips_set_together` and `recalculate` and reports whether they worked. The tests are in `tests/test_llm_tools.py` and `tests/test_llm_control.py`. Both APIs are registered in a car's setup (`llm_control/api.py` `async_register_control_api`, `llm_tools/api.py` `async_register_llm_api`, called from `__init__.py`) and removed when the last car entry is removed (`async_unregister_control_api_if_unused`, `async_unregister_llm_api_if_unused`). The read-only tools read the published values and never call a service.
