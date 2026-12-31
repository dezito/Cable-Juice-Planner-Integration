"""The charges imported from a CSV file (the history as CSV, utils/history_csv.py and docs/history-csv.md).

They are kept apart from the recorded ones, in analysis_db["imported_history"] ({naive local start: entry}), and never in
charging_history_db: the price of the energy in the battery, the meter chain, the comparisons of the connections, What-if, what is
learned and with them the plan all read charging_history_db. So an import can't change any of them, also not in an older version,
which does not know the key and leaves it alone. Only the history table with its monthly sums (combine.py), the money per month
(economy.py), the export and the checks here read both.

What the file did not say is None and is never read as 0. An imported entry has its ``end`` as a time, and is never merged.
"""
from __future__ import annotations

import bisect
import datetime
import logging
import math
from typing import Any

from ...utils.helpers import days_between, months_between
from ...utils.history_csv import TIME_FORMAT, Problem, Row, end_time

_LOGGER = logging.getLogger(__name__)

DB_KEY = "imported_history"
ODOMETER_ROUNDING = 1.0
UNKNOWN_END = datetime.timedelta(days=1)  # a charge whose end is not known is taken to have ended within this
PUBLIC_MARGIN = datetime.timedelta(hours=1)  # a public charge is recorded by one moment (its end, or its start when added by hand)


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _minute(moment: datetime.datetime) -> datetime.datetime:
    return moment.replace(second=0, microsecond=0, tzinfo=None)


def _moment(value: Any) -> datetime.datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value)
        except ValueError:
            return None
    return _minute(value) if isinstance(value, datetime.datetime) else None


def clean_imported_history(value: Any) -> dict:
    """The stored imported charges; anything that is not one is dropped."""
    if not isinstance(value, dict):
        return {}
    return {
        start: entry for start, entry in value.items()
        if isinstance(start, datetime.datetime) and start.tzinfo is None and isinstance(entry, dict) and _finite(entry.get("kWh"))
    }


def table_entry(entry: dict) -> dict:
    """An imported charge as the sums need it: 0 where a number is not known, and all its kWh without a price when the cost is not known."""
    numbers = ("percentage", "kWh_from_public", "kWh_from_grid", "kWh_from_local_energy", "solar_kwh_of_local_energy", "powerwall_kwh_of_local_energy", "cost", "public_cost", "unit")
    shown = {**entry, **{key: float(entry.get(key) or 0.0) for key in numbers}}
    if entry.get("kWh_from_grid") is None:  # what is not known to be the sun, the home battery or a public charger counts as from the grid
        shown["kWh_from_grid"] = max(entry["kWh"] - shown["kWh_from_local_energy"] - shown["kWh_from_public"], 0.0)
    shown["ended"] = entry["end"].strftime("%H:%M") if isinstance(entry.get("end"), datetime.datetime) else ""
    if entry.get("cost") is None:
        shown["kWh_unpriced"] = entry["kWh"]
    if entry.get("odometer") is None:
        shown.pop("odometer", None)
    return shown


def is_public_only(entry: dict) -> bool:
    """A public charge, or several of a day, with nothing charged at home in it."""
    kinds = entry.get("charging_type") or []
    kinds = {kinds} if isinstance(kinds, str) else set(kinds)
    public = entry.get("kWh_from_public") or 0.0
    return "public_charging" in kinds and ((entry.get("kWh") or 0.0) - public <= 0.001 or (kinds == {"public_charging"} and not public))


class ImportedHistory:
    """The imported charges, and the history as rows for a CSV file."""

    # the store ----------------------------------------------------------- #

    def imported_history(self) -> dict:
        return self.analysis_db.get(DB_KEY) or {}

    def store_imported_history(self, entries: dict) -> None:
        if entries:
            self.analysis_db[DB_KEY] = entries
        else:
            self.analysis_db.pop(DB_KEY, None)
        self.mark_dirty("analysis")

    def _too_old_to_keep(self, start: datetime.datetime) -> bool:
        """As save_charging_history() removes the recorded ones."""
        return months_between(start, self.now(), error_value=0) > self.config["database"]["charging_history_db_data_to_save"] + 1

    def prune_imported_history(self) -> None:
        entries = self.imported_history()
        kept = {start: entry for start, entry in entries.items() if not self._too_old_to_keep(start)}
        if len(kept) != len(entries):
            _LOGGER.info("Removing %s imported charges that are older than the history is kept", len(entries) - len(kept))
            self.store_imported_history(kept)

    def imported_table_entries(self) -> dict:
        return {start: table_entry(entry) for start, entry in self.imported_history().items()}

    def show_imported_history(self) -> None:
        """The table and the months after the imported charges changed. The first pass only measures the sums below the table, which are
        longer with new months, so the rows leave room for them (a state attribute may hold 16 KB)."""
        self.charging_history_combine_and_set(get_ending_byte_size=True)
        self.charging_history_combine_and_set()
        self.publish_economy()

    def restore_imported_history(self, entries: dict) -> None:
        """Take an import back that could not be saved. entries: imported_history() from before it."""
        self.store_imported_history(entries)
        self.show_imported_history()

    def refuse_taken_start(self, start: datetime.datetime) -> None:
        """ValueError when a charge can't be added by hand at this time, because one is there."""
        start = _minute(start)
        if any(_minute(key) == start for key in self.charging_history_db if isinstance(key, datetime.datetime)):
            raise ValueError(f"The charging history already has a charge that starts at {start.strftime(TIME_FORMAT)}.")
        if any(begin == start or begin <= start < (entry.get("end") or begin) for begin, entry in self.imported_history().items()):
            raise ValueError(f"An imported charge in the charging history already covers {start.strftime(TIME_FORMAT)}.")

    # the export ---------------------------------------------------------- #

    def history_rows(self) -> list[tuple[datetime.datetime, dict]]:
        """The recorded and the imported charges as copies, the oldest first, for the export."""
        now = self.now()
        rows = [(start, dict(entry)) for start, entry in self.imported_history().items()]
        for start, entry in self.charging_history_db.items():
            if not isinstance(start, datetime.datetime) or not isinstance(entry, dict):
                continue
            entry = dict(entry)
            if days_between(start, now) > 7 and not self._could_end_the_same_day(start, entry):
                entry["ended"] = ""
            rows.append((start, entry))
        return sorted(rows, key=lambda row: row[0].replace(tzinfo=None))

    def _could_end_the_same_day(self, start: datetime.datetime, entry: dict) -> bool:
        """The charges of an older day are one entry, with the end of the last one as a time of day. An entry merged by an earlier version
        does not say when that was the next day (``ended_next_day``, combine.py): seen when the charger can't have given the energy by then."""
        end = end_time(start, entry)
        if entry.get("ended_next_day") or end is None or end.date() != start.date() or not self.max_watt_charging:
            return True
        at_home = (entry.get("kWh") or 0.0) - (entry.get("kWh_from_public") or 0.0)
        return at_home <= (end - _minute(start)).total_seconds() / 3600 * self.max_watt_charging / 1000 * 1.15 + 1.0

    # the import ---------------------------------------------------------- #

    def _public_moments(self) -> list[datetime.datetime]:
        """When the public charges in the history, and the ones that wait for their cost, were recorded."""
        moments = [_minute(start) for start, entry in self.charging_history_db.items() if isinstance(start, datetime.datetime) and is_public_only(entry)]
        return moments + [end for session in self.public_charging_sessions or [] if (end := _moment(session.get("timestamp")))]

    def _import_limit(self) -> tuple[datetime.datetime, str]:
        """The moment an imported charge must have ended at, and why: when Cable Juice Planner began to count what is charged at home
        ("recorded"), else this hour ("now").

        That is the first charge measured at home. A public charge is not counted by the home meter, and one added by hand can be
        older than Cable Juice Planner. But it holds a reading of the home meter, and the next charge at home counts on from that
        reading (unbooked.py, the start of a session): what was charged at home in between is in that next charge. So the limit is
        the time of the reading when that is earlier. A charge added by hand says when it was read (``meter_read``); one added by an
        earlier version does not, but a reading above the first charge at home was made after it. A day merged from several has the
        readings of the first and the last."""
        home = [
            (_minute(start), entry.get("start_charger_meter")) for start, entry in self.charging_history_db.items()
            if isinstance(start, datetime.datetime) and not is_public_only(entry)
        ]
        home += [
            (start, (record.get("entry") or {}).get("start_charger_meter")) for record in self.unbooked_sessions or []
            if (start := _moment(record.get("start")))
        ]
        first = min(home, key=lambda item: item[0], default=None)
        readings = [
            (_minute(start), meters, read) for start, entry in self.charging_history_db.items()
            if isinstance(start, datetime.datetime) and is_public_only(entry)
            for meters, read in [([entry[key] for key in ("start_charger_meter", "end_charger_meter") if _finite(entry.get(key))], _moment(entry.get("meter_read")))]
            if meters or read  # (a day merged with a charge without a meter value has only the time)
        ]
        readings += [(end, [session["charger_meter"]], end) for session in self.public_charging_sessions or [] if _finite(session.get("charger_meter")) and (end := _moment(session.get("timestamp")))]
        moments = [first[0]] if first else []
        for start, meters, read in readings:
            if read is not None or first is None or not _finite(first[1]) or min(meters) <= first[1]:
                moments.append(read or start)
        this_hour = self.now().replace(minute=0, second=0, microsecond=0, tzinfo=None)
        return (min(moments), "recorded") if moments and min(moments) <= this_hour else (this_hour, "now")

    def _place_rows(self, rows: list[Row]) -> tuple[list[Row], dict[str, int], list[Problem]]:
        """The rows that can be added, how many are skipped by reason, and what is wrong with the ones that can."""
        imported = self.imported_history()
        limit, limit_reason = self._import_limit()
        public = self._public_moments()
        taken = {_minute(start) for start in (*self.charging_history_db, *imported) if isinstance(start, datetime.datetime)}
        spans = sorted((start, entry.get("end") or start) for start, entry in imported.items())
        starts = [start for start, _end in spans]
        ends: list[datetime.datetime] = []  # the latest end so far
        for _start, end in spans:
            ends.append(max(end, ends[-1]) if ends else end)

        add: list[Row] = []
        skipped: dict[str, int] = {}
        last_end = datetime.datetime.min
        for row in sorted(rows, key=lambda row: row.start):
            end = row.end or row.start
            position = bisect.bisect_right(starts, row.start)
            if row.start in taken:
                reason = "exists"
            elif end > limit or (row.end is None and row.start > limit - UNKNOWN_END) or row.start >= limit:
                reason = limit_reason
            elif self._too_old_to_keep(row.start):
                reason = "old"
            elif last_end > row.start or (position and ends[position - 1] > row.start) or (position < len(starts) and starts[position] < end):
                reason = "overlap"
            elif any(self._may_be_the_same(row, moment) for moment in public):
                reason = "public"
            else:
                add.append(row)
                taken.add(row.start)
                last_end = max(last_end, end)
                continue
            skipped[reason] = skipped.get(reason, 0) + 1
        return add, skipped, self._odometer_problems(add)

    @staticmethod
    def _may_be_the_same(row: Row, public: datetime.datetime) -> bool:
        """Whether a row can be the public charge recorded at that moment, of which the length is not known: a public charge of the same day,
        and any other charge within an hour of it."""
        end = row.end or row.start + PUBLIC_MARGIN
        if row.entry["kWh_from_public"] > 0.0 and row.start.date() <= public.date() <= end.date():
            return True
        return row.start - PUBLIC_MARGIN < public < end + PUBLIC_MARGIN

    def _odometer_problems(self, add: list[Row]) -> list[Problem]:
        """An odometer never goes back: a wrong one would give the months a wrong distance."""
        known: list[tuple[datetime.datetime, float, int]] = [
            (row.start, float(row.entry["odometer"]), row.line) for row in add if row.entry.get("odometer") is not None and not row.entry.get("guest")
        ]
        if not known:
            return []
        known += [
            (_minute(start), float(entry["odometer"]), 0) for start, entry in (*self.charging_history_db.items(), *self.imported_history().items())
            if isinstance(start, datetime.datetime) and _finite(entry.get("odometer")) and not entry.get("guest")
        ]
        problems: dict[int, Problem] = {}
        highest: tuple[datetime.datetime, float, int] | None = None
        for item in sorted(known):
            if highest is not None and item[1] < highest[1] - ODOMETER_ROUNDING:
                if line := item[2] or highest[2]:
                    problems.setdefault(line, Problem(line, "odometer", "odometer_order", {
                        "value": f"{item[1]:.0f}", "time": item[0].strftime(TIME_FORMAT), "earlier": f"{highest[1]:.0f}", "earlier_time": highest[0].strftime(TIME_FORMAT),
                    }))
            if highest is None or item[1] > highest[1]:
                highest = item
        return [problems[line] for line in sorted(problems)]

    @staticmethod
    def _import_totals(rows: list[Row]) -> dict | None:
        """What a person can judge a file on (its dates, its units): the period, the kWh, and the cost of the energy that has one with its
        average per kWh (None: none has)."""
        if not rows:
            return None
        unpriced = [row.entry["kWh"] if row.entry["cost"] is None else row.entry.get("kWh_unpriced") or 0.0 for row in rows]
        kwh = sum(row.entry["kWh"] for row in rows)
        costs = [row.entry["cost"] for row in rows if row.entry["cost"] is not None]
        priced = kwh - sum(unpriced)
        return {
            "from": min(row.start for row in rows).date().isoformat(), "to": max(row.end or row.start for row in rows).date().isoformat(),
            "kwh": round(kwh, 3), "cost": round(sum(costs), 3) if costs else None,
            "price": round(sum(costs) / priced, 3) if costs and priced > 1e-9 else None, "kwh_without_price": round(sum(unpriced), 3),
        }

    def import_history_rows(self, rows: list[Row], dry_run: bool = True) -> dict:
        """Add the rows, all or nothing. {"added": rows that are (dry_run: would be) added, "skipped": {reason: rows}, "problems":
        nothing is added when there are any, "unknown": {what is not known: rows}, "totals": what the added rows add up to}."""
        add, skipped, problems = self._place_rows(rows)
        missing = {
            "cost": lambda entry: entry["cost"] is None or bool(entry.get("kWh_unpriced")),
            "solar": lambda entry: entry["kWh_from_local_energy"] is None,
            "end": lambda entry: entry["end"] is None,
            "level": lambda entry: entry["percentage"] is None,
            "odometer": lambda entry: entry.get("odometer") is None,
        }
        result = {
            "added": len(add), "skipped": skipped, "problems": problems,
            "unknown": {name: count for name, test in missing.items() if (count := sum(1 for row in add if test(row.entry)))},
            "totals": self._import_totals(add),
        }
        if dry_run or problems or not add:
            return result
        before = self.imported_history()
        self.store_imported_history(dict(sorted({**before, **{row.start: dict(row.entry) for row in add}}.items())))
        try:
            self.show_imported_history()
        except Exception:
            self.store_imported_history(before)
            self.run_step("showing the history without the imported charges", self.show_imported_history)
            raise
        _LOGGER.info("Added %s imported charges to the charging history of %s", len(add), self.title)
        return result
