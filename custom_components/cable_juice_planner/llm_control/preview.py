"""The preview of a trip change: the trip as it is now, how it is described, the way back and the code."""
from __future__ import annotations

import datetime
import math
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .. import llm_state
from ..const import NUMBER_SETTINGS, PLANNING_METHODS
from ..coordinator.constants import TRIP_KEYS

MAX_DEPARTURE_DAYS = 14  # a trip is entered at most this far ahead
MAX_TRIP_DAYS = 31  # the homecoming is at most this many days after the departure (a trip is not a holiday)
MAX_LEVEL_PERCENT = NUMBER_SETTINGS["trip_charge_procent"]["max"]  # 100
UNDER_WAY_TEXT = "this ends the trip the plan has under way: the plan counts the car as home from now"


def _utcnow() -> datetime.datetime:
    """The clock of the codes and the rate limit (UTC): one place, so a test can move it."""
    return dt_util.utcnow()


def _local_now() -> datetime.datetime:
    """The local wall time now (one place, so a test can move it)."""
    return dt_util.now().replace(tzinfo=None)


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
