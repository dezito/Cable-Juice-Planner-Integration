"""The change of a trip: the checks of the request and the code, the one write, and the answer read back from the settings."""
from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from .. import llm_state
from ..const import CONF_CAR_NAME, DOMAIN, is_car_entry
from ..coordinator.constants import TRIP_CLEARED, TRIP_KEYS
from ..llm_tools import _failed, _lookup_of
from .preview import (
    MAX_DEPARTURE_DAYS,
    MAX_LEVEL_PERCENT,
    MAX_TRIP_DAYS,
    _anything_to_clear,
    _describe,
    _distance_max,
    _ends_remembered,
    _finite,
    _iso,
    _local_now,
    _preview_clear,
    _preview_set,
    _refuse,
    _same_trip,
    _state,
    _state_changed,
    _utcnow,
    _way_back,
)

_LOGGER = logging.getLogger(__name__)

TRIP_BUTTON = "trip_reset"
PLAN_WAIT_SECONDS = 10.0  # the answer does not wait longer for the plan: the change is saved, the plan goes on in the entry's task
PLAN_TEXT = {
    "calculated": "calculated again just now: the plan tool tells when the car is planned to be ready. Do not promise that the car will be ready.",
    "pending": "still being calculated: say that the change is saved and the plan is still being calculated. Do not promise that the car will be ready.",
    "failed": "the plan could not be calculated, or the plan tool shows an error: say so. The change is saved; the car's plan is not known.",
    "not_planned": "the change is saved, but the plan has not been calculated again yet, so the plan tool still shows the older plan: say so. "
                   "Do not promise that the car will be ready.",
}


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
