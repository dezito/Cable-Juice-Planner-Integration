"""What the AI lookup tools read: the cars, the published values, the plan's freshness and the charger's failure notes."""
from __future__ import annotations

import datetime
import math
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, is_car_entry
from ..coordinator import CJPCoordinator
from ..engine.planner.lookup import FAILED

# the reasons of a charger that is not this car's to answer for
REASON_OTHER_CAR = "this_car_not_on_charger"
REASON_GUEST = "guest_car_on_charger"
REASON_NOT_CONFIRMED = "plan_not_confirmed_recently"
REASON_NOT_KNOWN_CURRENT = "not_known_to_be_current"

# a planner reason is text for the dashboard: emoji and markup are removed before a tool gives it to an agent (the words are
# not judged: a reason such as "charging failed" says what the charger does, and an error is shown by the charger's mode)
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]")
_MARKUP = re.compile(r"[*_`#|>~\[\]]")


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
