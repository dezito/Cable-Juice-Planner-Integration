"""What the health checks share: the repairs, the clock and the texts of a repair."""
from __future__ import annotations

import datetime
from typing import Any

from homeassistant.util import dt as dt_util

ISSUE_MISSING = "entities_missing"
ISSUE_UNITS = "entity_units"
ISSUE_BLUEPRINT = "blueprint_automation_lost"
ISSUE_STATUS = "charger_status_unknown"
ISSUE_NOT_FOLLOWING = "charger_not_following"
ISSUE_POWER_UNIT = "power_without_unit"
ISSUE_BATTERY_FRACTION = "battery_level_fraction"
ISSUE_PRICE_SCALE = "price_unit_scale"
ISSUE_CONSUMPTION_FROZEN = "consumption_frozen"
ISSUE_CHARGER_OUTSIDE_METER = "charger_outside_house_meter"
ISSUE_CIRCUIT_ZERO = "circuit_zero_on_stop"
# no price for the current hour from any provider for PRICE_MISSING_GRACE (the planner falls back to the price history)
ISSUE_PRICE_MISSING = "price_missing"
HEALTH_ISSUES = (
    ISSUE_MISSING,
    ISSUE_UNITS,
    ISSUE_BLUEPRINT,
    ISSUE_STATUS,
    ISSUE_NOT_FOLLOWING,
    ISSUE_POWER_UNIT,
    ISSUE_BATTERY_FRACTION,
    ISSUE_PRICE_SCALE,
    ISSUE_CONSUMPTION_FROZEN,
    ISSUE_CHARGER_OUTSIDE_METER,
    ISSUE_CIRCUIT_ZERO,
    ISSUE_PRICE_MISSING,
)

NOTHING = "–"


def _utcnow() -> datetime.datetime:
    """The clock of the consumption_frozen checks (tests move it on: a clock that stands still would never end the startup grace)."""
    return dt_util.utcnow()


def _lines(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) or NOTHING


def _parse(text: Any) -> datetime.datetime | None:
    """An ISO time that has a time zone, or None. A naive time can't be compared with the aware ones: it is dropped."""
    if not isinstance(text, str):
        return None
    parsed = dt_util.parse_datetime(text)
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _local(moment: datetime.datetime) -> str:
    return dt_util.as_local(moment).strftime("%Y-%m-%d %H:%M")
