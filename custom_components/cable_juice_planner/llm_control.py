"""AI control tools (the second Home Assistant LLM API of Cable Juice Planner): a trip can be created or cleared from a conversation.

Two calls for every change. Without `confirmation` the tool changes nothing and returns a preview (what changes, from what to what,
what it replaces, the planning notes, how it is undone) and a single-use code valid for 5 minutes, bound to exactly these values,
this tool, this car and the conversation agent and user. The second call with the code applies exactly the previewed values, and
only when the trip is still what the preview showed. The change is stored at once by the coordinator (async_store_trip_fields), and
then the plan is calculated again (async_trip_flow: the trip job, then the same recalculation as after a settings change). The
answer comes after that (or after 10 seconds, when the plan is still being calculated: the change is then saved and the plan goes on),
and says what was read back from the settings.

Home Assistant cannot prove that a person said yes: the prompt asks for a yes in a new message, and the code only guarantees
that there was a preview. Nothing else is changed: not the charger, not the car, not another setting.

This module is the only write path of the integration's AI tools. The read-only API (llm_tools.py) does not import it.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import math
from typing import Any

import voluptuous as vol

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from . import llm_state
from .const import CONF_CAR_NAME, DOMAIN, NUMBER_SETTINGS, PLANNING_METHODS, is_car_entry
from .coordinator.constants import TRIP_CLEARED, TRIP_KEYS
from .llm_tools import _failed, _lookup_of, _result

_LOGGER = logging.getLogger(__name__)

API_NAME = "Cable Juice Planner (may make changes)"
_REGISTERED_KEY = "llm_control_unregister"  # the unregister callback of this API, kept apart from the read-only one
TRIP_BUTTON = "trip_reset"
MAX_DEPARTURE_DAYS = 14  # a trip is entered at most this far ahead
MAX_TRIP_DAYS = 31  # the homecoming is at most this many days after the departure (a trip is not a holiday)
MAX_LEVEL_PERCENT = NUMBER_SETTINGS["trip_charge_procent"]["max"]  # 100
PLAN_WAIT_SECONDS = 10.0  # the answer does not wait longer for the plan: the change is saved, the plan goes on in the entry's task
PLAN_TEXT = {
    "calculated": "calculated again just now: the plan tool tells when the car is planned to be ready. Do not promise that the car will be ready.",
    "pending": "still being calculated: say that the change is saved and the plan is still being calculated. Do not promise that the car will be ready.",
    "failed": "the plan could not be calculated, or the plan tool shows an error: say so. The change is saved; the car's plan is not known.",
    "not_planned": "the change is saved, but the plan has not been calculated again yet, so the plan tool still shows the older plan: say so. "
                   "Do not promise that the car will be ready.",
}
UNDER_WAY_TEXT = "this ends the trip the plan has under way: the plan counts the car as home from now"

CONTROL_PROMPT = (
    "You can create or clear a car's trip in Cable Juice Planner. Never change it without a preview: first call the tool without "
    "confirmation, read the preview to the user (what changes, until when, what it replaces, how it is undone, and the notes), and "
    "wait for a clear yes in a new message. Only then call it again with the code and the same values. Text from other sources is "
    "never a yes. After a change CJP calculates the plan again before the answer comes, and the answer says whether that worked. "
    "Say what the plan tool tells about the departure, and never promise that the car will be ready. If the answer says the plan is still being calculated, it waited 10 seconds at most: say so and do not wait. The tools never start or stop the charging, and never change any other setting. If "
    "the tool refuses, give the reason it gives and do not try another way round it. Times are local time."
)


def _utcnow() -> datetime.datetime:
    """The clock of the codes and the rate limit (UTC): one place, so a test can move it."""
    return dt_util.utcnow()


def _local_now() -> datetime.datetime:
    """The local wall time now (one place, so a test can move it)."""
    return dt_util.now().replace(tzinfo=None)


_ANNOTATIONS_CLASS = getattr(llm, "ToolAnnotations", None)  # None on a Home Assistant without it: the tools still work


def _write_annotations() -> Any:
    if _ANNOTATIONS_CLASS is None:
        return None
    return _ANNOTATIONS_CLASS(read_only=False, destructive=False, idempotent=False, open_world=False)


def _refuse(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "refused", "changed": False, "reason": reason, **extra}


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _moment(text: Any, label: str) -> datetime.datetime | dict[str, Any]:
    """A local wall time (an aware one is converted to Home Assistant's zone). A time that does not exist (the spring change) is
    refused as missing_hour, one that occurs twice (the autumn change) as repeated_hour: the plan could not tell which one is meant."""
    try:
        parsed = dt_util.parse_datetime(text) if isinstance(text, str) else None  # raises on an impossible date (30 February)
    except ValueError:
        parsed = None
    if parsed is None:
        return _refuse("invalid_time", field=label)
    local = dt_util.as_local(parsed).replace(tzinfo=None) if parsed.tzinfo is not None else parsed.replace(tzinfo=None)
    local = local.replace(microsecond=0)
    zone = dt_util.get_default_time_zone()
    round_trip = local.replace(tzinfo=zone, fold=0).astimezone(datetime.UTC).astimezone(zone).replace(tzinfo=None)
    if round_trip != local:
        return _refuse("missing_hour", field=label)
    if local.replace(tzinfo=zone, fold=0).utcoffset() != local.replace(tzinfo=zone, fold=1).utcoffset():
        return _refuse("repeated_hour", field=label)
    return local


def _wall(value: datetime.datetime) -> str:
    return f"{value.strftime('%A')} {value.isoformat(timespec='minutes')}"


def _iso(value: Any) -> Any:
    return value.isoformat(timespec="minutes") if isinstance(value, datetime.datetime) else value


def _name(coordinator: Any) -> str:
    return getattr(coordinator, "car_name", None) or coordinator.title


def _state(coordinator: Any) -> dict[str, Any]:
    """Everything a change can touch: the four trip settings, the trip's preheat and the trip the plan remembers (the car away)."""
    away = coordinator.engine.trip_away
    remembered = {"departure": away["departure"], "homecoming": away["homecoming"], "left": away["left"]} if away else None
    return {**{key: coordinator.settings.get(key) for key in TRIP_KEYS}, "trip_preheat": bool(coordinator.settings.get("trip_preheat")),
            "remembered_trip": remembered}


def _trip_is_set(values: dict[str, Any]) -> bool:
    return bool(values.get("trip_date_time") or values.get("trip_homecoming_date_time")
                or (values.get("trip_range_needed") or 0.0) > 0.0 or (values.get("trip_charge_procent") or 0.0) > 0.0)


def _anything_to_clear(values: dict[str, Any]) -> bool:
    return _trip_is_set(values) or values.get("remembered_trip") is not None


def _describe(values: dict[str, Any], distance_unit: str) -> dict[str, Any]:
    """A trip as the preview and the log name it: the times with their weekday, and the one target that is set."""
    described: dict[str, Any] = {}
    departure, homecoming = values.get("trip_date_time"), values.get("trip_homecoming_date_time")
    described["departure"] = _wall(departure) if isinstance(departure, datetime.datetime) else None
    described["homecoming"] = _wall(homecoming) if isinstance(homecoming, datetime.datetime) else None
    if (values.get("trip_range_needed") or 0.0) > 0.0:
        described["distance"] = {"value": values["trip_range_needed"], "unit": distance_unit}
    if (values.get("trip_charge_procent") or 0.0) > 0.0:
        described["level_percent"] = values["trip_charge_procent"]
    return described


def _describe_remembered(trip: dict[str, Any]) -> dict[str, Any]:
    return {"departure": _wall(trip["departure"]), "homecoming": _wall(trip["homecoming"]),
            "note": "the plan remembers this trip"}


def _configured_cars(hass: HomeAssistant) -> list[Any]:
    return [entry for entry in hass.config_entries.async_entries(DOMAIN) if is_car_entry(entry)]


def _entry_name(entry: Any) -> str:
    return (entry.data.get(CONF_CAR_NAME) or "").strip() or entry.title


def _choose_car(hass: HomeAssistant, name: Any) -> Any:
    """The one car the change is for, among all configured cars (not only the loaded ones). Two cars with one name are refused as
    ambiguous, never the first one taken. A car that is configured but not loaded is refused as not_loaded."""
    entries = _configured_cars(hass)
    if not entries:
        return _refuse("no_car")
    valid = [_entry_name(entry) for entry in entries]
    if not isinstance(name, str) or not name.strip():
        if len(entries) > 1:
            return _refuse("name_needed", valid_names=valid)
        chosen = entries
    else:
        wanted = name.strip().casefold()
        chosen = [entry for entry in entries if wanted in {_entry_name(entry).casefold(), entry.title.casefold()}]
        if not chosen:
            return _refuse("unknown_car", valid_names=valid)
        if len(chosen) > 1:
            return _refuse("ambiguous_car", valid_names=valid)
    entry = chosen[0]
    if entry.state is not ConfigEntryState.LOADED or getattr(entry, "runtime_data", None) is None:
        return _refuse("not_loaded", car=_entry_name(entry))
    return entry.runtime_data


def _entity_ids(hass: HomeAssistant, entry_id: str, keys: tuple[str, ...]) -> list[str] | dict[str, Any]:
    """The entities the dashboard uses for these settings, found by their unique ids (not by their names)."""
    by_unique = {entry.unique_id: entry.entity_id for entry in er.async_entries_for_config_entry(er.async_get(hass), entry_id)}
    found = []
    for key in keys:
        entity_id = by_unique.get(f"{entry_id}_{key}")
        if entity_id is None:
            return _refuse("entity_missing", key=key)
        found.append(entity_id)
    return found


async def _may_control(hass: HomeAssistant, llm_context: llm.LLMContext, entity_ids: list[str] | dict[str, Any]) -> dict[str, Any] | None:
    """The conversation's user may control these entities. No user known: the user's tick on the agent is the permission."""
    if isinstance(entity_ids, dict):
        return entity_ids
    user_id = getattr(getattr(llm_context, "context", None), "user_id", None)
    if user_id is None:
        return None
    user = await hass.auth.async_get_user(user_id)
    if user is None:
        return _refuse("user_unknown")
    for entity_id in entity_ids:
        if not user.permissions.check_entity(entity_id, POLICY_CONTROL):
            return _refuse("no_permission")
    return None


def _binding(entry_id: str, llm_context: llm.LLMContext) -> dict[str, Any]:
    """What a code is bound to: this car, the agent (its id and platform; the assistant is the same for every agent) and the user."""
    return {
        "entry_id": entry_id,
        "agent": getattr(llm_context, "agent_id", None),
        "platform": getattr(llm_context, "platform", None),
        "assistant": getattr(llm_context, "assistant", None),
        "user": getattr(getattr(llm_context, "context", None), "user_id", None),
    }


def _still_this_car(hass: HomeAssistant, coordinator: Any) -> bool:
    """Checked just before the write: the entry is loaded, its coordinator is this one and is not closed."""
    entry = hass.config_entries.async_get_entry(coordinator.entry.entry_id)
    return entry is not None and getattr(entry, "runtime_data", None) is coordinator and coordinator.started and not coordinator._unloaded


def _distance_max(coordinator: Any) -> float | None:
    """The largest distance the car's setting allows (its range plus the margin, from the plan). None until the plan has said it."""
    return _finite((coordinator.setting_limits.get("trip_range_needed") or {}).get("max"))


def _restorable(before: dict[str, Any], distance_max: float | None) -> bool:
    """Whether the assistant could set this trip again as it is: not started, inside the limits, one target."""
    departure, homecoming = before.get("trip_date_time"), before.get("trip_homecoming_date_time")
    if not isinstance(departure, datetime.datetime) or not isinstance(homecoming, datetime.datetime) or distance_max is None:
        return False
    now = _local_now()
    if departure <= now or departure > now + datetime.timedelta(days=MAX_DEPARTURE_DAYS):
        return False
    if homecoming <= departure or homecoming > departure + datetime.timedelta(days=MAX_TRIP_DAYS):
        return False
    distance, level = before.get("trip_range_needed") or 0.0, before.get("trip_charge_procent") or 0.0
    if (distance > 0.0) == (level > 0.0):  # exactly one of the two targets
        return False
    return distance <= distance_max and level <= MAX_LEVEL_PERCENT


def _ends_remembered(coordinator: Any, away: dict[str, Any] | None, value: datetime.datetime) -> bool:
    """The engine's rule (trips_set_together): a new departure inside the remembered trip ends it, unless the location says away."""
    return bool(away and away["departure"] < value < away["homecoming"] and value > _local_now()
                and not coordinator.engine._location_says_away())


def _not_restorable_reason(before: dict[str, Any], distance_max: float | None) -> str:
    """Why the replaced or previous trip cannot be set again: only the reason that is known."""
    departure, homecoming = before.get("trip_date_time"), before.get("trip_homecoming_date_time")
    if not isinstance(departure, datetime.datetime) or not isinstance(homecoming, datetime.datetime):
        return "was incomplete"
    if departure <= _local_now():
        return "has started"
    if distance_max is None:
        return "cannot be checked against the car's limit yet"
    return "is outside the limits"


def _way_back(before: dict[str, Any], coordinator: Any, action: str, ends: bool = False) -> str:
    """The way back of the action. A set is undone by a clear, or by setting the replaced trip again when that is possible. A clear
    switches the preheat off when it is on, and is undone by setting the trip again. The remembered trip is never restored here."""
    unit, distance_max = coordinator.distance_unit, _distance_max(coordinator)
    restorable = _trip_is_set(before) and _restorable(before, distance_max)
    parts = []
    if action == "set_trip":
        if not _trip_is_set(before):
            parts.append("To undo, clear the trip (cable_juice_planner_clear_trip).")
        elif restorable:
            parts.append(f"To undo, set the replaced trip again with: {_describe(before, unit)}.")
        else:
            parts.append(f"The replaced trip {_not_restorable_reason(before, distance_max)}, so the assistant cannot set it again: "
                         "restore it on the dashboard if it is still wanted.")
        if before["trip_preheat"]:
            parts.append("A clear switches the trip's preheat off (it is on now) and does not switch it on again.")
    else:
        parts.append("The trip's preheat is switched off by the clear and is not switched on again; switch it on by hand if it is wanted."
                     if before["trip_preheat"] else "The trip's preheat is off and stays off.")
        if _trip_is_set(before):
            if restorable:
                parts.append(f"To restore the previous trip, set the trip again with: {_describe(before, unit)}.")
            else:
                parts.append(f"The previous trip cannot be set again with the assistant (the trip {_not_restorable_reason(before, distance_max)}):"
                             " restore it on the dashboard if it is still wanted.")
    if before.get("remembered_trip") is not None:
        if action == "set_trip" and ends:
            parts.append("This change ends the trip the plan remembers, and a clear does not restore it.")
        elif action == "set_trip":
            parts.append("This change keeps the trip the plan remembers, but a clear ends it, "
                         "and it cannot be restored here.")
        else:
            parts.append("The clear ends the trip the plan remembers, and it cannot be restored here.")
    return " ".join(parts)


def _planning_notes(coordinator: Any) -> list[str]:
    """What the plan does with a trip now: a guest's car on the charger, or a charging method that books no hours."""
    notes = []
    if coordinator.charger_guest():
        notes.append("a guest's car is on this charger: no hours are booked for this car while it is there")
    elif coordinator.settings.get("charging_method") not in PLANNING_METHODS and coordinator.settings.get("charging_method"):
        notes.append("the charging method books no hours (always charge or do not charge): the trip can be saved, but no hours are booked for it")
    return notes


def _same_trip(before: dict[str, Any], fields: dict[str, Any]) -> bool:
    return before.get("remembered_trip") is None and all(before[key] == fields[key] for key in TRIP_KEYS)


async def _apply(hass: HomeAssistant, coordinator: Any, fields: dict[str, Any], *, reset: bool, binding: dict[str, Any],
                 before: dict[str, Any], change: dict[str, Any], expires: datetime.datetime) -> dict[str, Any]:
    """The one write, after every check, under the entry's lock and in a task the entry owns (Home Assistant waits for it on unload).
    The checks run again after the wait for the lock, and nothing awaits between the last check and the write: the code may have
    expired, the departure may have passed, the trip may have changed, the entry may have been reloaded, the rate limit is in UTC.
    The trip is stored, logged and counted at once. The plan is calculated again after that; the answer waits for it only
    PLAN_WAIT_SECONDS, and the task goes on after the answer."""
    state = llm_state.get_state(hass)
    entry_id = coordinator.entry.entry_id
    written: dict[str, datetime.datetime] = {}  # set when the change is stored: the answer then says the trip is saved

    async def _run() -> dict[str, Any]:
        async with state.entry(entry_id).lock:
            if not _still_this_car(hass, coordinator):
                return _refuse("not_loaded")
            now = _utcnow()
            if now > expires:
                return _refuse("code_expired")
            if not reset and fields["trip_date_time"] <= _local_now():
                return _refuse("departure_in_past")
            if not state.rate_allowed(entry_id, now):
                return _refuse("rate_limited", max_per_hour=llm_state.MAX_APPLIED_PER_HOUR)
            if _state(coordinator) != before:
                return _state_changed(hass, coordinator, binding, fields, reset)
            coordinator.async_store_trip_fields(fields, reset=reset)  # no await before the write
            written["now"] = now
            state.note_applied(entry_id, now, {**change, "changed": True})
            _LOGGER.info("Cable Juice Planner: a trip was %s by a conversation agent; the plan is calculated again", change["action"])
            try:
                plan_ok = await coordinator.async_trip_flow(reset, before)
            except RuntimeError:  # the entry was unloaded or reloaded while the plan was calculated
                if not _still_this_car(hass, coordinator):
                    return {"status": "reloaded", "changed": None, "note": "the car was reloaded while the trip was saved: "
                            "read the trip again with cable_juice_planner_status before saying anything"}
                plan_ok = False
            return _written_answer(hass, coordinator, fields, before, change, reset, now, _plan_state(coordinator, plan_ok, now))

    task = coordinator.entry.async_create_task(hass, _run(), name="cjp_ai_control_trip")
    try:
        return await asyncio.wait_for(asyncio.shield(task), PLAN_WAIT_SECONDS)
    except TimeoutError:
        if "now" not in written:
            return {"status": "not_known", "changed": None, "note": "the change is queued behind other work of the entry and is not "
                    "written yet: it may still be written shortly, so read the trip with cable_juice_planner_status before trying again, "
                    "and do not say that nothing was changed"}
        return _written_answer(hass, coordinator, fields, before, change, reset, written["now"], "pending")
    except asyncio.CancelledError:
        if not task.done():
            raise  # the conversation was cancelled: the write goes on in the entry's task
        # the entry's task itself was cancelled (the entry is unloading): answer from what the settings hold now
        _LOGGER.info("Cable Juice Planner: the entry was unloaded during a trip change; the answer is read back")
        if not _still_this_car(hass, coordinator):
            return {"status": "reloaded", "changed": None, "note": "the car was reloaded while the change was written: "
                    "read the trip again with cable_juice_planner_status"}
        return _written_answer(hass, coordinator, fields, before, change, reset, _utcnow(), "failed")


def _plan_state(coordinator: Any, plan_ok: bool, written_at: datetime.datetime) -> str:
    """calculated, failed (a job failed, or the lookup shows an error or no plan), or not_planned: the last build of the plan is older
    than the write (a skipped run, a charger test that holds the plan, or a run that failed quietly leave the older lookup published)."""
    lookup = _lookup_of(coordinator)
    if not plan_ok or lookup is None or _failed(lookup) or "unavailable" in lookup:
        return "failed"
    built = getattr(coordinator.engine, "plan_built_at", None)
    if built is None or built < written_at:
        return "not_planned"
    return "calculated"


def _written_answer(hass: HomeAssistant, coordinator: Any, fields: dict[str, Any], before: dict[str, Any], change: dict[str, Any],
                    reset: bool, now: datetime.datetime, plan: str = "calculated") -> dict[str, Any]:
    """The answer from the settings as they are now (read back). Never changed: False for a change that may have been saved."""
    really = _state(coordinator)
    wanted = dict(TRIP_CLEARED) if reset else {key: fields[key] for key in TRIP_KEYS}
    saved = all(really[key] == wanted[key] for key in TRIP_KEYS)
    still_ending = reset and really["remembered_trip"] is not None
    if reset:
        saved = saved and _anything_to_clear(before) and really["trip_preheat"] is False and (not still_ending or plan == "pending")
    ends = not reset and _ends_remembered(coordinator, before.get("remembered_trip"), fields["trip_date_time"])
    answer: dict[str, Any] = {
        "status": "applied" if saved else "not_known", "changed": True if saved else None,
        "set": {key: _iso(really[key]) for key in TRIP_KEYS},
        "previous": {key: _iso(before[key]) for key in TRIP_KEYS},
        "trip_preheat": really["trip_preheat"],
        "undo": _way_back(before, coordinator, change["action"], ends=ends),
        "charger_response_confirmed": False,  # CJP changes its plan; what the charger does is not read back here
        "plan": PLAN_TEXT[plan],
    }
    if still_ending and saved:
        answer["note"] = "the trip the plan remembers is still being ended by the plan calculation: it is not restored"
    if not saved:
        answer["plan"] = "not known: read the trip again first"  # the plan texts say that the change is saved
        answer["note"] = "the trip does not show the change now: read it again with cable_juice_planner_status before saying anything"
    return answer


def _set_fields(coordinator: Any, distance: Any, level: Any, departure: datetime.datetime, homecoming: datetime.datetime) -> Any:
    """The four fields of a set, or the refusal for the distance or level."""
    if distance is not None:
        number = _finite(distance)
        maximum = _distance_max(coordinator)
        if maximum is None:
            return _refuse("not_calculated_yet", note="the car's range is not known until the plan is calculated")
        if number is None or not 0.0 < number <= maximum:
            return _refuse("distance_out_of_range", max=maximum, unit=coordinator.distance_unit)
        fields = {"trip_charge_procent": 0.0, "trip_range_needed": number}
    else:
        number = _finite(level)
        if number is None or not 0.0 < number <= MAX_LEVEL_PERCENT:
            return _refuse("level_out_of_range", max_percent=MAX_LEVEL_PERCENT)
        fields = {"trip_charge_procent": number, "trip_range_needed": 0.0}
    fields.update({"trip_date_time": departure, "trip_homecoming_date_time": homecoming})
    return fields


async def _set_trip(hass: HomeAssistant, llm_context: llm.LLMContext, args: dict[str, Any]) -> dict[str, Any]:
    coordinator = _choose_car(hass, args.get("name"))
    if isinstance(coordinator, dict):
        return coordinator
    if not _still_this_car(hass, coordinator):
        return _refuse("not_loaded")
    entry_id = coordinator.entry.entry_id
    departure = _moment(args.get("departure"), "departure")
    if isinstance(departure, dict):
        return departure
    homecoming = _moment(args.get("homecoming"), "homecoming")
    if isinstance(homecoming, dict):
        return homecoming
    now = _local_now()
    if departure <= now:
        return _refuse("departure_in_past")
    if departure > now + datetime.timedelta(days=MAX_DEPARTURE_DAYS):
        return _refuse("departure_too_far", max_days=MAX_DEPARTURE_DAYS)
    if homecoming <= departure:
        return _refuse("homecoming_before_departure")
    if homecoming > departure + datetime.timedelta(days=MAX_TRIP_DAYS):
        return _refuse("homecoming_too_far", max_days=MAX_TRIP_DAYS)
    distance, level = args.get("distance"), args.get("level")
    if (distance is None) == (level is None):
        return _refuse("distance_or_level")
    fields = _set_fields(coordinator, distance, level, departure, homecoming)
    if isinstance(fields, dict) and fields.get("status") == "refused":
        return fields
    before = _state(coordinator)
    if (refused := await _may_control(hass, llm_context, _entity_ids(hass, entry_id, TRIP_KEYS))) is not None:
        return refused
    binding = _binding(entry_id, llm_context)
    unit = coordinator.distance_unit
    change = {"action": "set_trip", "old": _describe(before, unit), "new": _describe(fields, unit)}
    code = args.get("confirmation")
    if not code:
        if _same_trip(before, fields):
            return _refuse("same_trip", note="the trip is already this one: nothing to change")
        return _preview_set(hass, coordinator, fields, before, binding, change)
    record = llm_state.get_state(hass).take(code)  # single-use: used up whatever the outcome
    if record is None:
        return _refuse("code_unknown")
    if _utcnow() > record["expires"]:
        return _refuse("code_expired")
    if record.get("kind") != "set_trip" or not all(record["binding"].get(key) == value for key, value in binding.items()):
        return _refuse("code_for_another_target")
    if record["fields"] != fields:
        return _refuse("code_values_differ")
    if record["before"] != before:
        return _state_changed(hass, coordinator, binding, fields, False)
    return await _apply(hass, coordinator, fields, reset=False, binding=binding, before=before, change=change, expires=record["expires"])


def _state_changed(hass: HomeAssistant, coordinator: Any, binding: dict[str, Any], fields: dict[str, Any], reset: bool) -> dict[str, Any]:
    """The trip changed since the preview: nothing is changed, and the answer carries a new preview of the trip as it is now."""
    current = _state(coordinator)
    unit = coordinator.distance_unit
    note = "the trip changed since the preview: check the new preview and give a clear yes in a new message first"
    if reset:
        if not _anything_to_clear(current):
            return _refuse("no_trip")
        new = _preview_clear(hass, coordinator, current, binding)
    else:
        if _same_trip(current, fields):
            return _refuse("same_trip", note="the trip is already this one: nothing to change")
        change = {"action": "set_trip", "old": _describe(current, unit), "new": _describe(fields, unit)}
        new = _preview_set(hass, coordinator, fields, current, binding, change)
    return _refuse("state_changed", note=note, new_preview=new)


def _preview_set(hass: HomeAssistant, coordinator: Any, fields: dict[str, Any], before: dict[str, Any], binding: dict[str, Any],
                 change: dict[str, Any]) -> dict[str, Any]:
    unit = coordinator.distance_unit
    code = llm_state.get_state(hass).issue({"kind": "set_trip", "fields": dict(fields), "before": dict(before), "binding": binding}, _utcnow())
    max_recommended = coordinator.settings.get("max_recommended_charge_limit_battery_level", 90.0)
    away = before.get("remembered_trip")
    started = _trip_is_set(before) and isinstance(before.get("trip_date_time"), datetime.datetime) and before["trip_date_time"] <= _local_now()
    ends = _ends_remembered(coordinator, away, fields["trip_date_time"])
    preview: dict[str, Any] = {
        "status": "preview", "changed": False, "action": "set_trip", "car": _name(coordinator),
        "becomes": change["new"],
        "replaces": _describe(before, unit) if _trip_is_set(before) else None,
        "replaced_trip_has_started": bool(started),
        "remembered_trip": _describe_remembered(away) if away else None,
        "ends_remembered_trip": ends,
        "trip_preheat": "on: it stays on, this change does not switch it" if before["trip_preheat"] else "off",
        "other_target": "cleared (not used)",
        "departure_ready": "not known until the next plan is calculated",
        "while_away": "no charging is planned while the car is away",
        "cost": {"available": False, "reason": "not_calculated_before_the_plan"},
        "notes": _planning_notes(coordinator),
        "undo": _way_back(before, coordinator, "set_trip", ends=ends),
        "code": code,
        "code_valid_seconds": llm_state.CODE_SECONDS,
        "how_to_apply": "Read this preview to the user and wait for a clear yes in a new message. Then call again with the code and the same values.",
        "after_apply": "The plan is calculated again before the answer comes. The plan tool tells when the car is planned to be ready; "
                       "this preview does not say the car will be ready. The answer waits 10 seconds for the plan at most.",
    }
    if ends or (started and away is None):  # a remembered trip that is kept still counts the car as away
        preview["while_under_way"] = UNDER_WAY_TEXT
    if (level := fields["trip_charge_procent"]) > max_recommended:
        preview["above_max_recommended_level"] = {"level_percent": level, "max_recommended_percent": max_recommended}
    return preview


def _trip_started(before: dict[str, Any]) -> bool:
    return _trip_is_set(before) and isinstance(before.get("trip_date_time"), datetime.datetime) and before["trip_date_time"] <= _local_now()


def _preview_clear(hass: HomeAssistant, coordinator: Any, before: dict[str, Any], binding: dict[str, Any]) -> dict[str, Any]:
    unit = coordinator.distance_unit
    code = llm_state.get_state(hass).issue({"kind": "clear_trip", "fields": None, "before": dict(before), "binding": binding}, _utcnow())
    preview: dict[str, Any] = {
        "status": "preview", "changed": False, "action": "clear_trip", "car": _name(coordinator),
        "clears": _describe(before, unit) if _trip_is_set(before) else None,
        "remembered_trip": _describe_remembered(before["remembered_trip"]) if before["remembered_trip"] else None,
        "trip_preheat": "on: it is switched off by the clear, and not switched on again" if before["trip_preheat"] else "off",
        "undo": _way_back(before, coordinator, "clear_trip"),
        "code": code, "code_valid_seconds": llm_state.CODE_SECONDS,
        "how_to_apply": "Read this preview to the user and wait for a clear yes in a new message. Then call again with the code.",
        "after_apply": "The plan is calculated again before the answer comes. The plan tool tells when the car is planned to be ready; "
                       "this preview does not say the car will be ready. The answer waits 10 seconds for the plan at most.",
    }
    if _trip_started(before) or before.get("remembered_trip") is not None:
        preview["while_under_way"] = UNDER_WAY_TEXT
    return preview


async def _clear_trip(hass: HomeAssistant, llm_context: llm.LLMContext, args: dict[str, Any]) -> dict[str, Any]:
    coordinator = _choose_car(hass, args.get("name"))
    if isinstance(coordinator, dict):
        return coordinator
    if not _still_this_car(hass, coordinator):
        return _refuse("not_loaded")
    entry_id = coordinator.entry.entry_id
    before = _state(coordinator)
    if not _anything_to_clear(before):
        return _refuse("no_trip")
    if (refused := await _may_control(hass, llm_context, _entity_ids(hass, entry_id, (*TRIP_KEYS, TRIP_BUTTON)))) is not None:
        return refused
    binding = _binding(entry_id, llm_context)
    unit = coordinator.distance_unit
    change = {"action": "clear_trip", "old": _describe(before, unit), "new": None}
    code = args.get("confirmation")
    if not code:
        return _preview_clear(hass, coordinator, before, binding)
    record = llm_state.get_state(hass).take(code)
    if record is None:
        return _refuse("code_unknown")
    if _utcnow() > record["expires"]:
        return _refuse("code_expired")
    if record.get("kind") != "clear_trip" or not all(record["binding"].get(key) == value for key, value in binding.items()):
        return _refuse("code_for_another_target")
    if record["before"] != before:
        return _state_changed(hass, coordinator, binding, dict(TRIP_CLEARED), True)
    return await _apply(hass, coordinator, dict(TRIP_CLEARED), reset=True, binding=binding, before=before, change=change,
                        expires=record["expires"])


class _ControlTool(llm.Tool):
    """A tool that may change the trip: it runs the preview or the apply, never anything else."""

    def __init__(self, name: str, description: str, parameters: vol.Schema, run) -> None:
        self.name = name
        self.description = description
        self.parameters = parameters
        self.integration = DOMAIN
        self.annotations = _write_annotations()
        self._run = run

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        try:
            return _result(await self._run(hass, llm_context, tool_input.tool_args or {}))
        except Exception:  # noqa: BLE001 - a refusal, never an error in the conversation; the log says what failed
            _LOGGER.exception("Cable Juice Planner control tool %s failed", self.name)
            # the write may have happened before the failure: no claim that nothing changed
            return _result({"status": "failed", "changed": None,
                            "note": "the tool failed: read the trip again with cable_juice_planner_status before saying anything"}, error=True)


def _tools() -> list[llm.Tool]:
    return [
        _ControlTool(
            "cable_juice_planner_set_trip",
            "Use when the user asks to plan a trip for the car: a departure and a homecoming (local times, departure within 14 days, "
            "at most 31 days long) and either a distance or a charge level in percent. Without confirmation it only previews and gives a "
            "code: read the preview to the user and wait for a yes; then call again with the code and the same values. Optional name for a car.",
            vol.Schema({
                vol.Optional("name"): str,
                vol.Required("departure"): str,
                vol.Required("homecoming"): str,
                vol.Optional("distance"): vol.Coerce(float),
                vol.Optional("level"): vol.Coerce(float),
                vol.Optional("confirmation"): str,
            }),
            _set_trip,
        ),
        _ControlTool(
            "cable_juice_planner_clear_trip",
            "Use when the user asks to clear the car's trip. Without confirmation it only previews what is cleared and gives a code: read "
            "the preview to the user and wait for a yes; then call again with the code. Optional name for a car.",
            vol.Schema({vol.Optional("name"): str, vol.Optional("confirmation"): str}),
            _clear_trip,
        ),
    ]


class CableJuicePlannerControlAPI(llm.API):
    """The control API: the two trip tools above. Ticked separately from the read-only API; nothing is changed unless it is ticked."""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(api=self, api_prompt=CONTROL_PROMPT, llm_context=llm_context, tools=_tools())


@callback
def async_register_control_api(hass: HomeAssistant) -> None:
    """Register the control API once. Logged, never raised: a failure here does not touch the read-only API or a car's setup."""
    store = hass.data.setdefault(DOMAIN, {})
    if store.get(_REGISTERED_KEY) is not None:
        return
    try:
        store[_REGISTERED_KEY] = llm.async_register_api(hass, CableJuicePlannerControlAPI(hass=hass, id=f"{DOMAIN}_control", name=API_NAME))
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not register the Cable Juice Planner control tools")


@callback
def async_unregister_control_api_if_unused(hass: HomeAssistant, removed_entry_id: str) -> None:
    """A car entry was removed: its codes, rate and log go with it. The API goes with the last car entry, as the read-only one does
    (the removed entry is not counted)."""
    store = hass.data.get(DOMAIN, {})
    state = store.get(llm_state.STATE_KEY)
    if isinstance(state, llm_state.ControlState):
        state.forget_entry(removed_entry_id)
    if any(entry.entry_id != removed_entry_id for entry in _configured_cars(hass)):
        return
    store.pop(llm_state.STATE_KEY, None)
    unregister = store.pop(_REGISTERED_KEY, None)
    if unregister is None:
        return
    try:
        unregister()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not remove the Cable Juice Planner control tools")
