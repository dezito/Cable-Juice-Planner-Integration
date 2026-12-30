"""The charging that is not the plan's usual charging, per month, for the monthly summary.

The charging history is merged per day after a week and then loses what each charge was, so every charge is counted here
when it ends: ``economy_db["deviations"] = {"since": <local time>, "months": {"YYYY-MM": {kind: {kwh, cost, sessions}}}}``.
A charge is one kind, the one of the lowest priority number among the kinds it carries (``CHARGING_TYPES``), so the kinds
never add up to more than the month's charging: error, no rule (a planned hour without a rule, and a car or charger that
charges by itself), manual, low battery (forced charging), battery health, trip and the charging loss measurement.

``since`` is when the counting began: a month is only told when the counting began before its first day, never a month it
saw from the middle (the same rule as ``solar_energy_since``). The sums are those of the sessions when they ended, or after the
recalculation at the end of the hour (combine.py), which gives an unpriced charge the price that came later in the hour.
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
            self.mark_dirty("economy")

    def record_session_deviation(self, key: datetime.datetime, entry: dict) -> None:
        """A session that ended: its entry of the charging history (the session holds its type and the flags of its hour).
        What was counted is kept on the entry (``deviation``), so a session that is opened again (a restart or a reload in the
        same hour continues the last session) and ends again changes the count by the difference, never counts twice."""
        if entry.get("guest"):
            return  # a guest's charge is no deviation of this car
        try:
            session = entry.get("charging_session") if isinstance(entry.get("charging_session"), dict) else {}
            kind = deviation_kind(session.get("charging_type") or entry.get("charging_type"), session.get("data"))
            before = entry.get("deviation") if isinstance(entry.get("deviation"), dict) else None
            counted = self._record_deviation(key, kind, entry.get("kWh"), entry.get("cost"), before, unpriced=entry.get("kWh_unpriced"))
            if counted is None:
                entry.pop("deviation", None)
            else:
                entry["deviation"] = counted
        except Exception as err:  # noqa: BLE001 - the monthly summary must never stop the charging history
            _LOGGER.warning("Could not count a charge for the monthly summary: %s %s", err, type(err))

    def merge_session_deviations(self, parts: list[tuple[datetime.datetime, dict]], price: float) -> None:
        """The hour's sessions become one entry (recalculate.py; the first part is the entry that stays). Each was counted when it
        ended: its kWh without a price get the price of the hour. The entry that stays keeps the count of all of them when they
        are one kind, so a later recalculation takes the whole off; of several kinds it keeps none and is not counted again."""
        try:
            counts = []
            for key, entry in parts:
                counted = entry.get("deviation")
                if not isinstance(counted, dict):
                    counts.append(None)
                    continue
                unpriced = float(counted["kwh_unpriced"]) if _finite(counted.get("kwh_unpriced")) else 0.0
                if unpriced > 0.0:
                    cost = float(counted["cost"]) if _finite(counted.get("cost")) else 0.0
                    counted = self._record_deviation(key, counted.get("kind"), counted.get("kwh"), cost + unpriced * price, counted)
                counts.append(counted)
            kept = parts[0][1]
            if all(isinstance(counted, dict) for counted in counts) and len({counted.get("kind") for counted in counts}) == 1:
                kept["deviation"] = {
                    "kind": counts[0]["kind"],
                    **{name: round(sum(float(counted.get(name) or 0.0) for counted in counts), 3) for name in ("kwh", "cost", "kwh_unpriced")},
                }
            else:
                kept.pop("deviation", None)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not count the charges of the hour for the monthly summary: %s %s", err, type(err))
            if parts:
                parts[0][1].pop("deviation", None)  # the count of one part must not stand for the whole entry: it would count the others twice

    def record_entry_deviation(self, key: datetime.datetime, entry: dict, flags: dict | None = None) -> None:
        """An entry booked after the fact (unbooked.py): its types are those of the entry it belongs to (``flags``: the flags of
        that entry's session, when it takes its type), or charging without a rule."""
        try:
            self._record_deviation(key, deviation_kind(entry.get("charging_type"), flags), entry.get("kWh"), entry.get("cost"), unpriced=entry.get("kWh_unpriced"))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not count a charge for the monthly summary: %s %s", err, type(err))

    def _record_deviation(self, key: datetime.datetime, kind: str | None, kwh, cost, before: dict | None = None, unpriced=None) -> dict | None:
        """Count a charge in the month of its key; ``before`` is what the same charge counted earlier (taken off first).
        Returns what is counted now ({kind, kwh, cost}), None when it is not a deviation."""
        database = getattr(self, "economy_db", None)
        if not isinstance(database, dict) or not isinstance(key, datetime.datetime):
            return None
        self.start_deviations_ledger()
        months = database["deviations"]["months"]
        month = key.strftime("%Y-%m")
        if before is not None and before.get("kind") in DEVIATION_KINDS and _finite(before.get("kwh")):
            self._add_deviation(
                months, month, before["kind"], -float(before["kwh"]), -float(before["cost"]) if _finite(before.get("cost")) else 0.0, -1,
                -float(before["kwh_unpriced"]) if _finite(before.get("kwh_unpriced")) else 0.0,
            )
        if kind is None or not _finite(kwh) or kwh <= 0.0:
            counted = None
        else:
            cost = float(cost) if _finite(cost) else 0.0
            # kWh with no known price: their cost is not in the cost (not a price of 0); the summary shows a dash when none of the kind's kWh has a price
            kwh_unpriced = min(float(unpriced), float(kwh)) if _finite(unpriced) and unpriced > 0.0 else 0.0
            self._add_deviation(months, month, kind, float(kwh), cost, 1, kwh_unpriced)
            counted = {"kind": kind, "kwh": round(float(kwh), 3), "cost": round(cost, 3), "kwh_unpriced": round(kwh_unpriced, 3)}
        for old in sorted(months)[:-DEVIATION_MONTHS]:
            del months[old]
        self.mark_dirty("economy")
        return counted

    @staticmethod
    def _add_deviation(months: dict, month: str, kind: str, kwh: float, cost: float, sessions: int, unpriced: float = 0.0) -> None:
        by_kind = months.setdefault(month, {})
        slot = by_kind.setdefault(kind, {"kwh": 0.0, "cost": 0.0, "sessions": 0})
        if unpriced or "kwh_unpriced" in slot:  # written only where it says something: older slots keep their shape
            slot["kwh_unpriced"] = max(round(float(slot.get("kwh_unpriced", 0.0)) + unpriced, 3), 0.0)
        slot["kwh"] = max(round(slot["kwh"] + kwh, 3), 0.0)
        slot["cost"] = round(slot["cost"] + cost, 3)
        slot["sessions"] = max(slot["sessions"] + sessions, 0)
        if slot["sessions"] == 0 and slot["kwh"] == 0.0:
            del by_kind[kind]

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
        found = ledger["months"].get(month)
        found = found if isinstance(found, dict) else {}
        return {kind: found[kind] for kind in DEVIATION_KINDS if isinstance(found.get(kind), dict)}
