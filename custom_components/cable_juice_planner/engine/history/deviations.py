"""The charging that is not the plan's usual charging, per month, for the monthly summary.

The charging history is merged per day after a week and then loses what each charge was, so every charge is counted here
when it ends: ``economy_db["deviations"] = {"since": <local time>, "months": {"YYYY-MM": {kind: {kwh, cost, sessions}}}}``.
A charge is one kind, the one of the lowest priority number among the kinds it carries (``CHARGING_TYPES``), so the kinds
never add up to more than the month's charging: error, no rule (a planned hour without a rule, and a car or charger that
charges by itself), manual, low battery (forced charging), battery health, trip and the charging loss measurement.

``since`` is when the counting began: a month is only told when the counting began before its first day, never a month it
saw from the middle (the same rule as ``solar_energy_since``). The sums are those of the sessions when they ended; the
hourly recalculation of the price may move an entry by a few cents afterwards.
"""
from __future__ import annotations

import datetime
import logging
import math

from ...const import CHARGING_TYPES

_LOGGER = logging.getLogger(__name__)

# the kinds, in the order they are told (the priority of CHARGING_TYPES)
DEVIATION_KINDS: tuple[str, ...] = tuple(
    sorted(("error", "no_rule", "manual", "low_battery", "battery_health", "trip", "charging_loss"), key=lambda kind: CHARGING_TYPES[kind]["priority"])
)
# months kept
DEVIATION_MONTHS = 14


def deviation_kind(types=None, flags=None) -> str | None:
    """The kind of a charge from its type(s) (a string or a list) and the flags of its data (``{"trip": True, ...}``);
    None for the plan's usual charging."""
    present: set[str] = set()
    if isinstance(types, str):
        present.add(types)
    elif isinstance(types, (list, tuple, set)):
        present.update(item for item in types if isinstance(item, str))
    if isinstance(flags, dict):
        present.update(key for key, value in flags.items() if value is True and isinstance(key, str))
    return next((kind for kind in DEVIATION_KINDS if kind in present), None)


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class HistoryDeviations:
    """Counts the charges that are not the usual ones, per month."""

    def start_deviations_ledger(self) -> None:
        """At the start: the ledger exists from now, so a month that begins after this is counted from its first day."""
        database = getattr(self, "economy_db", None)
        if not isinstance(database, dict):
            return
        ledger = database.get("deviations")
        if not (isinstance(ledger, dict) and isinstance(ledger.get("months"), dict) and isinstance(ledger.get("since"), str)):
            database["deviations"] = {"since": self.now().replace(tzinfo=None).isoformat(), "months": {}}

    def record_session_deviation(self, key: datetime.datetime, entry: dict) -> None:
        """A session that ended: its entry of the charging history (the session holds its type and the flags of its hour)."""
        try:
            session = entry.get("charging_session") if isinstance(entry.get("charging_session"), dict) else {}
            kind = deviation_kind(session.get("charging_type") or entry.get("charging_type"), session.get("data"))
            self._record_deviation(key, kind, entry.get("kWh"), entry.get("cost"))
        except Exception as err:  # noqa: BLE001 - the monthly summary must never stop the charging history
            _LOGGER.warning("Could not count a charge for the monthly summary: %s %s", err, type(err))

    def record_entry_deviation(self, key: datetime.datetime, entry: dict) -> None:
        """An entry booked after the fact (unbooked.py): its types are those of the entry it belongs to, or charging without a rule."""
        try:
            self._record_deviation(key, deviation_kind(entry.get("charging_type")), entry.get("kWh"), entry.get("cost"))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not count a charge for the monthly summary: %s %s", err, type(err))

    def _record_deviation(self, key: datetime.datetime, kind: str | None, kwh, cost) -> None:
        database = getattr(self, "economy_db", None)
        if kind is None or not isinstance(database, dict) or not isinstance(key, datetime.datetime) or not _finite(kwh) or kwh <= 0.0:
            return
        self.start_deviations_ledger()
        months = database["deviations"]["months"]
        slot = months.setdefault(key.strftime("%Y-%m"), {}).setdefault(kind, {"kwh": 0.0, "cost": 0.0, "sessions": 0})
        slot["kwh"] = round(slot["kwh"] + float(kwh), 3)
        slot["cost"] = round(slot["cost"] + (float(cost) if _finite(cost) else 0.0), 3)
        slot["sessions"] += 1
        for month in sorted(months)[:-DEVIATION_MONTHS]:
            del months[month]
        self.mark_dirty("economy")

    def deviations_of_month(self, month: str) -> dict[str, dict] | None:
        """The charges of a month by kind ({} when there were none), in the order of DEVIATION_KINDS. None when the counting did
        not begin before the month's first day: the month is not known whole, so nothing is told about it."""
        ledger = (getattr(self, "economy_db", None) or {}).get("deviations")
        if not isinstance(ledger, dict) or not isinstance(ledger.get("months"), dict):
            return None
        try:
            since = datetime.datetime.fromisoformat(ledger["since"]).replace(tzinfo=None)
            first_day = datetime.datetime.strptime(month, "%Y-%m")
        except (KeyError, TypeError, ValueError):
            return None
        if since > first_day:
            return None
        found = ledger["months"].get(month) or {}
        return {kind: found[kind] for kind in DEVIATION_KINDS if isinstance(found.get(kind), dict)}
