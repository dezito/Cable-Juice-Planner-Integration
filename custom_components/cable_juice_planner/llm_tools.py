"""Read-only AI lookup tools for Home Assistant's conversation agents (the LLM API of homeassistant.helpers.llm).

The tools answer from what the integration has already calculated and published: the car's `lookup` (engine/planner/lookup.py,
one attribute made at the end of each planning job), the charger's published state and the economy figures (coordinator.data
and coordinator.attributes, written on the event loop). They never call a service, never change a setting or the charger, and
never start a calculation. Nothing is sent out by the integration; a conversation agent sends the answers to its own provider
when the user ticks this API for it.

The API is registered as the first step of a car's setup and stays registered over unload, reload and a failed setup; it is
removed when the last car entry is removed. While no car is loaded the tools answer with the reason "not_loaded".
"""
from __future__ import annotations

import datetime
import logging
import math
import re
from typing import Any, Callable

import voluptuous as vol

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from . import llm_state
from .const import CHARGER_ACTION_STATES, DOMAIN, is_car_entry
from .coordinator import CJPCoordinator
from .engine.control.connection_kwh import kwh_per_charge_limit
from .engine.economy import ECONOMY_MONTHS
from .engine.planner.lookup import FAILED

_LOGGER = logging.getLogger(__name__)

API_NAME = "Cable Juice Planner"
# the registration is kept in hass.data[DOMAIN] under this key (the unregister callback)
_REGISTERED_KEY = "llm_api_unregister"
# the reasons of a charger that is not this car's to answer for
REASON_OTHER_CAR = "this_car_not_on_charger"
REASON_GUEST = "guest_car_on_charger"
REASON_NOT_CONFIRMED = "plan_not_confirmed_recently"
REASON_NOT_KNOWN_CURRENT = "not_known_to_be_current"

API_PROMPT = (
    "You answer questions about Cable Juice Planner, which plans when an electric car is charged. "
    "Use only the Cable Juice Planner tools. These lookup tools change nothing. They only read what the integration has already calculated; "
    "say so if asked to. Another API, which may make changes, is separate and ticked separately; never use it for a question. Answer in the user's language. Times are local time; a time with "
    "repeated_hour true is in the hour the clocks go back, where the same wall time occurs twice. "
    "Never invent a number. When a value is null, or a tool says it is unavailable, not confirmed recently, not known to be "
    "current, not loaded or not calculated yet, say so and give the reason the tool gives. If plan.stale is not false, say that "
    "the plan may be out of date, and do not present the connection, the charging limit or the departures as current. Present "
    "an action as happening now only when action_now is given. "
    "Battery: battery.measured_percent is the car's own reading, as_of says when it was read; battery.plan_percent is the level "
    "the plan uses. plan_source simulated means CJP's estimate while the car charges, entered_or_counted means a level typed in "
    "or counted up from the charger's meter for a car without its integration. If measured_percent is null, say the level now "
    "is not available. "
    "Charging now: requested_watts is what CJP asks the charger for; charger_power.measured_watts is the charger's own reading. "
    "Departures: not_expected_ready means the plan found the car would not reach the needed level in time (missing_percent, "
    "or need_above_full_battery); no_shortfall_found means the plan found none, an estimate and never a guarantee; unknown means "
    "the tool cannot tell, say why. "
    "Periods: each has battery_added_percent (the percentage points the period adds, not the level) and expected_battery_percent "
    "(the expected level at its end). The plan assumes the car is connected; connected says whether it is. "
    "Prices of planned periods: price_source published is a published price, forecast is a price forecast, estimate is a "
    "stand-in taken from the price history, and null is unknown. Say which one a price is. Energy and cost of a planned period "
    "are estimates. Costs of recorded months are the recorded figures; the saving against daily charging is an estimate. Name "
    "the period a cost covers, and say why a cost is null. "
    "Name a currency only when the answer's currency field is set; otherwise do not name one. "
    "If the charger reason is this_car_not_on_charger or guest_car_on_charger, do not say what another car or a guest does. "
    "If the user has several cars, use the name parameter; if the name is unknown, the tool lists the valid names."
)

PARAMETERS = vol.Schema({vol.Optional("name"): str})

_ANNOTATIONS_CLASS = getattr(llm, "ToolAnnotations", None)
_TOOL_RESULT_CLASS = getattr(llm, "ToolResult", None)

# a planner reason is text for the dashboard: emoji and markup are removed before a tool gives it to an agent (the words are
# not judged: a reason such as "charging failed" says what the charger does, and an error is shown by the charger's mode)
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]")
_MARKUP = re.compile(r"[*_`#|>~\[\]]")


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
# reading the published values
# ---------------------------------------------------------------------------- #


def _car_coordinators(hass: HomeAssistant) -> list[CJPCoordinator]:
    """The loaded car entries. A charger or the grid connection is not a car and has no answer of its own."""
    coordinators = [
        entry.runtime_data
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if is_car_entry(entry) and isinstance(entry.runtime_data, CJPCoordinator)
    ]
    return sorted(coordinators, key=lambda coordinator: coordinator.title.casefold())


def _car_name(coordinator: CJPCoordinator) -> str:
    return getattr(coordinator, "car_name", None) or coordinator.title


def _names(coordinator: CJPCoordinator) -> list[str]:
    return [name for name in (getattr(coordinator, "car_name", None), coordinator.title) if name]


def _select(coordinators: list[CJPCoordinator], name: Any) -> tuple[list[CJPCoordinator], dict[str, Any] | None]:
    """The cars the question is about: all of them without a name, else every car with that name (two cars can share one).
    None as the second value; an unknown name gives the valid names instead."""
    if not isinstance(name, str) or not name.strip():
        return coordinators, None
    wanted = name.strip().casefold()
    chosen = [coordinator for coordinator in coordinators if wanted in {candidate.casefold() for candidate in _names(coordinator)}]
    if chosen:
        return chosen, None
    valid = [_car_name(coordinator) for coordinator in coordinators]
    return [], {"available": False, "reason": "unknown_name", "valid_names": valid}


def _number(value: Any) -> float | None:
    """A finite number, else None (unknown, unavailable and non-numeric values are never 0)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _rounded(value: Any, digits: int) -> float | None:
    number = _number(value)
    return round(number, digits) if number is not None else None


def _local_time(value: Any) -> datetime.datetime | None:
    """A stored time as an aware datetime in Home Assistant's time zone. A naive one is local time (the engine's own)."""
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime.datetime):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_local(parsed)


def _instant(value: datetime.datetime) -> datetime.datetime:
    """In UTC for comparing and subtracting: two times in one zone compare by their wall clock, which is wrong in a repeated hour."""
    return value.astimezone(datetime.UTC)


def _is_later(stamp: Any, now: datetime.datetime) -> bool:
    """True when a published time is still ahead. A time in the repeated hour (marked) is kept: its pass is not known."""
    parsed = _local_time(stamp)
    return parsed is not None and _instant(parsed) > _instant(now)


def _attributes(coordinator: CJPCoordinator, key: str) -> dict[str, Any]:
    attributes = coordinator.attributes.get(key)
    return attributes if isinstance(attributes, dict) else {}


def _lookup_of(coordinator: CJPCoordinator) -> dict[str, Any] | None:
    """The car's lookup (engine/planner/lookup.py) as published; None before the first plan job has published it."""
    value = _attributes(coordinator, "current_charging_rule").get("lookup")
    return value if isinstance(value, dict) else None


def _failed(lookup: dict[str, Any] | None) -> bool:
    return lookup is not None and lookup.get("error") == FAILED


def _connection(lookup: dict[str, Any] | None) -> Any:
    """Whether the car is plugged in; withheld with its reason when the car is not home (nothing is plugged in for it here)."""
    if lookup is None:
        return None
    if lookup.get("connected_reason"):
        return _withheld(str(lookup["connected_reason"]))
    return lookup.get("connected")


# the charge control's own fallback when it fails (engine/control/schedule.py charge_if_needed: charger and car to maximum)
ERROR_NOTE = "The charge control failed, so CJP set the charger and the car to maximum as a fallback. Say so; do not present the plan as followed."

LIMITED_NOTE = "The charge control failed, so CJP charges with the current the load balancing has for the car as a fallback. Say so; do not present the plan as followed."
STOPPED_NOTE = (
    "The charge control failed, and the charger is stopped: the load balancing has no current for the car now, or its maximum kWh per charge is reached (see reason). "
    "Say so; do not present the plan as followed."
)


def _plan_failure(attributes: dict[str, Any], action: Any) -> str | None:
    """The note when the last plan failed, None when it did not. The mode alone does not say it: it is normal when the charger is
    stopped all the same."""
    if attributes.get("plan_failed") is not True and attributes.get("mode") != "error":
        return None
    if attributes.get("mode") == "error" and not attributes.get("site_limited"):
        return ERROR_NOTE
    if action == "stop":
        return STOPPED_NOTE
    return LIMITED_NOTE if attributes.get("site_limited") else ERROR_NOTE


def _withheld(reason: str) -> dict[str, Any]:
    return {"available": False, "reason": reason}


def _charger_view(coordinator: CJPCoordinator) -> dict[str, Any] | None:
    """Set when the car's charger is not this car's to answer for: a guest's car is on it, or this car is not on it (another
    car is, or none is known: the tool does not say which)."""
    if coordinator.charger_guest():
        return {
            "available": False,
            "reason": REASON_GUEST,
            "note": "A guest's car is plugged in on this car's charger. Nothing is reported about the charger or the charging now.",
        }
    if coordinator.charger_away():
        return {
            "available": False,
            "reason": REASON_OTHER_CAR,
            "note": "The charger is shared and this car is not on it. Nothing is reported about the charger or the charging now.",
        }
    return None


def _freshness(lookup: dict[str, Any] | None, now: datetime.datetime) -> dict[str, Any]:
    """calculated_at: when the plan was last made (information). confirmed_at: when the cron last confirmed it, built or
    unchanged. stale: whether that confirmation is older than the cron should allow; None when it cannot be told."""
    if lookup is None or _failed(lookup) or "unavailable" in lookup:
        return {"calculated_at": None, "confirmed_at": None, "stale": None}
    confirmed = _local_time(lookup.get("confirmed_at"))
    calculated = _local_time(lookup.get("calculated_at"))
    minutes = _number(lookup.get("stale_after_minutes"))
    stale = None
    if confirmed is not None and minutes is not None:
        stale = _instant(now) - _instant(confirmed) > datetime.timedelta(minutes=minutes)
    return {
        "calculated_at": calculated.isoformat() if calculated is not None else None,
        "confirmed_at": confirmed.isoformat() if confirmed is not None else None,
        "stale": stale,
    }


def _from_lookup(lookup: dict[str, Any] | None, key: str) -> Any:
    """A part of the lookup as published (it is already in the form the tools give), or why it is not there."""
    if _failed(lookup):
        return _withheld(FAILED)
    if lookup is None:
        return _withheld("not_calculated_yet")
    if "unavailable" in lookup:
        return _withheld(str(lookup["unavailable"]))
    value = lookup.get(key)
    return value if value is not None else _withheld("not_known")


def _clean_reason(text: Any) -> str | None:
    """The planner's reason in words: no emoji and no markup."""
    if not isinstance(text, str):
        return None
    cleaned = " ".join(_MARKUP.sub("", _EMOJI.sub("", text)).split())
    return cleaned or None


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


class CableJuicePlannerLLMAPI(llm.API):
    """The Cable Juice Planner LLM API: the tools above, for the conversation agents the user ticks."""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=_tools(),
        )


@callback
def async_register_llm_api(hass: HomeAssistant) -> None:
    """Register the API once for Home Assistant. Logged, never raised: a failure must not stop the car's setup."""
    store = hass.data.setdefault(DOMAIN, {})
    if store.get(_REGISTERED_KEY) is not None:
        return
    try:
        store[_REGISTERED_KEY] = llm.async_register_api(
            hass, CableJuicePlannerLLMAPI(hass=hass, id=DOMAIN, name=API_NAME)
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not register the Cable Juice Planner AI tools")


@callback
def async_unregister_llm_api_if_unused(hass: HomeAssistant, removed_entry_id: str) -> None:
    """Remove the API with the last car entry: called when a car entry is removed (the removed entry is not counted)."""
    if any(is_car_entry(entry) and entry.entry_id != removed_entry_id for entry in hass.config_entries.async_entries(DOMAIN)):
        return
    unregister = hass.data.get(DOMAIN, {}).pop(_REGISTERED_KEY, None)
    if unregister is None:
        return
    try:
        unregister()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not remove the Cable Juice Planner AI tools")
