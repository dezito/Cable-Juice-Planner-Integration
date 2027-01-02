"""The AI lookup tools and the answers they give: the status, the plan and the costs of a car."""
from __future__ import annotations

import datetime
import logging
from typing import Any, Callable

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from .. import llm_state
from ..const import CHARGER_ACTION_STATES, DOMAIN
from ..coordinator import CJPCoordinator
from ..engine.control.connection_kwh import kwh_per_charge_limit
from ..engine.economy import ECONOMY_MONTHS
from ..engine.planner.lookup import FAILED
from .data import (
    REASON_NOT_CONFIRMED,
    REASON_NOT_KNOWN_CURRENT,
    _attributes,
    _car_coordinators,
    _car_name,
    _charger_view,
    _clean_reason,
    _connection,
    _failed,
    _freshness,
    _from_lookup,
    _is_later,
    _local_time,
    _lookup_of,
    _number,
    _plan_failure,
    _rounded,
    _select,
    _withheld,
)

_LOGGER = logging.getLogger(__name__)

PARAMETERS = vol.Schema({vol.Optional("name"): str})

_ANNOTATIONS_CLASS = getattr(llm, "ToolAnnotations", None)
_TOOL_RESULT_CLASS = getattr(llm, "ToolResult", None)


def _result(data: dict[str, Any], error: bool = False) -> Any:
    """A ToolResult where Home Assistant has one, else the plain JSON object (older versions)."""
    if _TOOL_RESULT_CLASS is not None:
        return _TOOL_RESULT_CLASS(data=data, error=error)
    return data


def _annotations() -> Any | None:
    if _ANNOTATIONS_CLASS is None:
        return None
    return _ANNOTATIONS_CLASS(read_only=True, destructive=False, idempotent=True, open_world=False)


# ---------------------------------------------------------------------------- #
# the answers
# ---------------------------------------------------------------------------- #


def _battery_answer(lookup: dict[str, Any] | None, fresh: dict[str, Any]) -> Any:
    """The battery as published, with the time the car's reading was taken (the plan's confirmation): not 'now' when stale."""
    value = _from_lookup(lookup, "battery")
    if isinstance(value, dict) and "measured_percent" in value:
        return {**value, "as_of": fresh["confirmed_at"]}
    return value


def _departures_answer(lookup: dict[str, Any] | None, now: datetime.datetime, withheld: str | None) -> Any:
    """The departures still ahead. When the plan is not confirmed (withheld: the reason) they are not presented as current."""
    if withheld is not None and lookup is not None and not _failed(lookup) and "unavailable" not in lookup:
        return _withheld(withheld)
    value = _from_lookup(lookup, "departures")
    if not isinstance(value, list):
        return value
    return [item for item in value if isinstance(item, dict) and (item.get("repeated_hour") or _is_later(item.get("departure"), now))]


def _recent_changes(coordinator: CJPCoordinator) -> list[dict[str, Any]]:
    """The last changes the AI control tools made for this car (time, what, old and new values); none is a person's name."""
    try:
        return llm_state.recent_changes(coordinator.hass, coordinator.entry.entry_id)
    except AttributeError:  # a coordinator without its hass or entry (a stand-in)
        return []


def _kwh_per_charge(coordinator: CJPCoordinator) -> dict[str, Any] | None:
    """The kWh per charge limit and its count on this connection; None without a limit (the answer is then as it was).
    counted_kwh and left_kwh are None when no count is running: never a 0 that was not counted. A guest's car, or another one, on
    the charger is not under this car's limit: nothing is told of the count then (asked of the coordinator, as _charger_view does:
    outside a job the engine does not know)."""
    engine = getattr(coordinator, "engine", None)
    if engine is None:
        return None
    limit = kwh_per_charge_limit(engine.config)
    if limit <= 0.0:
        return None
    if _charger_view(coordinator) is not None:
        return {"limit_kwh": round(limit, 2), "counted_kwh": None, "left_kwh": None, "reached": None}
    counted = engine.kwh_per_charge_counted()
    left = engine.kwh_per_charge_left()
    return {
        "limit_kwh": round(limit, 2),
        "counted_kwh": None if counted is None else round(counted, 2),
        "left_kwh": None if left is None else round(left, 2),
        "reached": engine.kwh_per_charge_reached(),
    }


def _status(coordinator: CJPCoordinator, now: datetime.datetime) -> dict[str, Any]:
    lookup = _lookup_of(coordinator)
    fresh = _freshness(lookup, now)
    withheld = _withheld_reason(lookup, fresh)
    data = coordinator.data or {}
    action = data.get("charger_action")
    updated = _iso_or_none(_attributes(coordinator, "charger_action").get("updated"))
    answer: dict[str, Any] = {"car": _car_name(coordinator), "plan": fresh, "currency": (lookup or {}).get("currency")}
    if (changes := _recent_changes(coordinator)):
        answer["recent_changes"] = changes
    if (kwh_limit := _kwh_per_charge(coordinator)) is not None:
        answer["kwh_per_charge"] = kwh_limit
    answer["battery"] = _battery_answer(lookup, fresh)
    answer["departures"] = _departures_answer(lookup, now, withheld)
    if (blocked := _charger_view(coordinator)) is not None:
        answer["charger"] = blocked
        return answer
    if withheld is not None:
        # an action, the connection and the limit are only what they were when the cron last confirmed the plan: not "now"
        answer["action_now"] = {
            "available": False, "reason": withheld, "last_known": action if action in CHARGER_ACTION_STATES else None, "as_of": updated,
        }
        answer["connected"] = _withheld(withheld)
        answer["charging_limit_percent"] = _withheld(withheld)
        return answer
    answer["connected"] = _connection(lookup)
    limit = _rounded(data.get("charging_limit"), 1)
    answer["charging_limit_percent"] = limit if limit is not None else _withheld("not_known")
    action_attributes = _attributes(coordinator, "charger_action")
    if (note := _plan_failure(action_attributes, action)) is not None:
        # the charger's own attributes (an error text is never read for it): the action is still known, with the fallback's note
        mode = action_attributes.get("mode")
        answer["action_now"] = {"action": action if action in CHARGER_ACTION_STATES else None, "mode": mode, "note": note}
        answer["mode"], answer["plan_failed"] = mode, True
    elif action in CHARGER_ACTION_STATES:
        answer["action_now"] = action
        answer["mode"] = action_attributes.get("mode")
        answer["charger_enabled"] = action_attributes.get("charger_enabled")
        answer["site_limited"] = action_attributes.get("site_limited")
        answer["updated"] = updated
    else:
        answer["action_now"] = _withheld("not_calculated_yet")
    if (watts := _number(data.get("charging_watts"))) is not None:
        answer["requested_watts"] = round(watts)
    charger = (lookup or {}).get("charger") if isinstance(lookup, dict) else None
    if lookup is not None and lookup.get("connected_reason"):
        answer["charger_power"] = _withheld(str(lookup["connected_reason"]))
    elif isinstance(charger, dict):
        answer["charger_power"] = {"measured_watts": charger.get("measured_watts"), "as_of": fresh["confirmed_at"]}
    if (reason := _clean_reason(data.get("current_charging_rule"))) is not None:
        answer["reason"] = reason
    return answer


def _iso_or_none(value: Any) -> str | None:
    parsed = _local_time(value)
    return parsed.isoformat() if parsed is not None else None


def _withheld_reason(lookup: dict[str, Any] | None, fresh: dict[str, Any]) -> str | None:
    """Why the plan's current facts are not given: the reason the plan has no lookup (not calculated, failed, no plan), or that
    it was not confirmed recently. None when the plan was confirmed recently."""
    if lookup is None:
        return "not_calculated_yet"
    if _failed(lookup):
        return FAILED
    if "unavailable" in lookup:
        return str(lookup["unavailable"])
    if fresh["stale"] is False:
        return None
    return REASON_NOT_CONFIRMED if fresh["stale"] else REASON_NOT_KNOWN_CURRENT


def _plan(coordinator: CJPCoordinator, now: datetime.datetime) -> dict[str, Any]:
    lookup = _lookup_of(coordinator)
    fresh = _freshness(lookup, now)
    withheld = _withheld_reason(lookup, fresh)
    answer: dict[str, Any] = {"car": _car_name(coordinator), "plan": fresh, "currency": (lookup or {}).get("currency")}
    # the car's own level and its departures: they belong to the car, also when its charger is shared
    answer["battery"] = _battery_answer(lookup, fresh)
    answer["departures"] = _departures_answer(lookup, now, withheld)
    if (blocked := _charger_view(coordinator)) is not None:
        answer["charger"] = blocked
        answer["periods"] = _withheld("charger_not_this_cars_now")
        return answer
    if withheld is not None:
        answer["connected"] = _withheld(withheld)
        answer["periods"] = _withheld(withheld)
        return answer
    answer["connected"] = _connection(lookup)
    answer["connected_note"] = "The plan assumes the car is connected to the charger; when connected is not true the periods are not charging now."
    action_attributes = _attributes(coordinator, "charger_action")
    if (note := _plan_failure(action_attributes, (coordinator.data or {}).get("charger_action"))) is not None:
        answer["mode"], answer["plan_failed"], answer["note"] = action_attributes.get("mode"), True, note
    if lookup is None or _failed(lookup) or "unavailable" in lookup:
        answer["periods"] = _from_lookup(lookup, "periods")
        return answer
    # the periods as the job published them (the plan's order; a repeated hour is marked, never re-sorted), those still ahead
    periods = lookup.get("periods")
    if isinstance(periods, list):
        periods = [item for item in periods if isinstance(item, dict) and (item.get("repeated_hour") or _is_later(item.get("end"), now))]
    answer["periods"] = periods if periods is not None else _withheld("not_known")
    for key in ("periods_total", "periods_truncated", "covered_until"):
        answer[key] = lookup.get(key)
    return answer


def _previous_month(now: datetime.datetime) -> str:
    year, month = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    return f"{year:04d}-{month:02d}"


def _month_row(row: dict[str, Any], month: str, period: str) -> dict[str, Any]:
    kwh = _number(row.get("kwh"))
    solar = _number(row.get("solar"))
    cost = _number(row.get("cost"))
    compared = _number(row.get("compared_kwh"))
    saving = _number(row.get("saving_daily"))
    return {
        "month": month,
        "period": period,
        "kwh": _rounded(kwh, 2),
        "cost": _rounded(cost, 2),
        "cost_null_reason": None if cost is not None else "a session of this month has no usable price, so the cost is not known",
        "grid_kwh": _rounded(row.get("grid"), 2),
        "solar_kwh": _rounded(solar, 2),
        "solar_share_percent": round(solar / kwh * 100, 1) if solar is not None and kwh else None,
        "unit_price": _rounded(row.get("unit_price"), 3),
        "charging_sessions": row.get("charging_sessions"),
        # kWh of the month with no known price: in kwh, not in cost or unit_price
        "kwh_without_price": _rounded(_number(row.get("kwh_without_price")), 2),
        # the saving needs a comparable window: with none compared it is not known, not zero
        "saving_against_daily_charging": {"value": _rounded(saving, 2), "estimate": True}
        if saving is not None and compared else None,
    }


def _month_answer(row: dict[str, Any] | None, month: str, period: str) -> dict[str, Any]:
    """A calendar month as recorded; unavailable (not zero) when the month has no charging recorded."""
    if row is None or (row.get("charging_sessions") == 0 and not _number(row.get("kwh"))):
        return {"available": False, "reason": "no_charging_recorded", "month": month, "period": period}
    return _month_row(row, month, period)


def _costs(coordinator: CJPCoordinator, now: datetime.datetime) -> dict[str, Any]:
    answer: dict[str, Any] = {"car": _car_name(coordinator), "currency": (_lookup_of(coordinator) or {}).get("currency"),
                              "as_of": now.isoformat()}
    economy = _attributes(coordinator, "economy")
    months = economy.get("months")
    if not isinstance(months, list) or not months:
        answer["months"] = _withheld("no_recorded_charging_yet")
        return answer
    by_month = {row["month"]: row for row in months if isinstance(row, dict) and isinstance(row.get("month"), str)}
    this_month = now.strftime("%Y-%m")
    previous = _previous_month(now)
    answer["latest_month"] = _month_answer(by_month.get(this_month), this_month, "calendar month, recorded so far")
    answer["previous_month"] = _month_answer(by_month.get(previous), previous, "calendar month")
    answer["history"] = f"Only the last {ECONOMY_MONTHS} months are kept; a month with no charging recorded is not in the list."
    total = economy.get("total")
    if isinstance(total, dict):
        compared = _number(total.get("compared_kwh"))
        saving = _number(total.get("saving_daily"))
        answer["all_recorded_months"] = {
            "period": f"the last {ECONOMY_MONTHS} recorded months",
            "kwh": _rounded(total.get("kwh"), 2),
            "kwh_without_price": _rounded(_number(total.get("kwh_without_price")), 2),
            "cost": _rounded(total.get("cost"), 2),
            "cost_null_reason": None if _number(total.get("cost")) is not None else
            "a session in these months has no usable price, so the cost is not known",
            "saving_against_daily_charging": {"value": _rounded(saving, 2), "estimate": True}
            if saving is not None and compared else None,
        }
    return answer


# ---------------------------------------------------------------------------- #
# the tools
# ---------------------------------------------------------------------------- #


class _LookupTool(llm.Tool):
    """A read-only tool: it reads the published values of the cars and answers with a JSON object."""

    def __init__(self, name: str, description: str, answer: Callable[[CJPCoordinator, datetime.datetime], dict]) -> None:
        self.name = name
        self.description = description
        self.parameters = PARAMETERS
        self.integration = DOMAIN
        if (annotations := _annotations()) is not None:
            self.annotations = annotations
        self._answer = answer

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        try:
            args = tool_input.tool_args or {}
            now = dt_util.now()
            coordinators, unknown = _select(_car_coordinators(hass), args.get("name"))
            if unknown is not None:
                return _result(unknown)
            if not coordinators:
                return _result({"available": False, "reason": "not_loaded"})
            return _result({"cars": [self._answer(coordinator, now) for coordinator in coordinators]})
        except Exception:  # noqa: BLE001 - a lookup never raises into the conversation
            _LOGGER.debug("Cable Juice Planner tool %s failed", self.name, exc_info=True)
            return _result({"available": False, "reason": "lookup_failed"}, error=True)


def _tools() -> list[llm.Tool]:
    return [
        _LookupTool(
            "cable_juice_planner_status",
            "Use when asked what the car's charging is doing now and why: whether the charger is set to charge or stop (only when "
            "the plan was confirmed recently), the car's battery level now (measured) and the planning level, whether the car is "
            "connected, the charging limit, the power requested and measured, the planner's reason in words, the next departures, "
            "and when the plan was made and last confirmed. Optional name for a car when there is more than one.",
            _status,
        ),
        _LookupTool(
            "cable_juice_planner_plan",
            "Use when asked when the car will charge, the planned charging periods with their prices, energy, the battery change "
            "and expected level, the next departures and whether the car is expected to be ready for them (not_expected_ready, "
            "no_shortfall_found or unknown), and when the plan was made and last confirmed. Each price says its source. Optional name "
            "for a car when there is more than one.",
            _plan,
        ),
        _LookupTool(
            "cable_juice_planner_costs",
            "Use when asked what charging has cost or how much solar energy was used: the latest and previous calendar month's energy, "
            "cost and solar share as recorded, and the saving against daily charging (an estimate). Optional name for a car when there "
            "is more than one.",
            _costs,
        ),
    ]
