"""The repair of old charges that were counted from a kWh meter in Wh, so they stand 1000 times too high.

Before the unit of the meter was read (charger_meter.py) a meter in Wh was counted as if it was kWh. New charges are right, and the
old entries were left as they were. Here they are found, and corrected when the user has seen and confirmed them
(management/wh_history.py, coordinator/wh_repair.py). Nothing is changed by itself.

An entry is corrected only when all of this holds for what was charged at home in it:

- it is impossible as it stands: more than the charger could give in the time it took, or than the car's battery could take, both with
  a wide margin, and never for less than MIN_IMPOSSIBLE_KWH;
- a thousandth of it is possible by the same limits, and is not less than what the history keeps of a charge;
- it is not alone. One charge can be impossible because the meter jumped (0 for a moment, then the whole count), and a thousandth of
  that is no charge. So it stands in a run of RUN impossible charges through which the meter goes on (a meter that begins again at 0 can do
  that three times too), or it was surely counted from a meter in Wh read as kWh (charger_meter.py charger_meter_raw; a count that began
  again for another reason, such as another meter, says nothing about it). One of the run is impossible also when all the time since the
  charge before it is counted;
- it holds only Wh: not a day where the count in kWh began, nor one whose meter went back, nor one with public charging whose kWh are not
  written apart, nor one that holds less than the meter counted from its start to its end (GAP);
- it is known how much of it came from the sun and the home battery (_wh_local).

What looks wrong but is not certain is told, and left alone. Public charging, charges added by hand and imported charges
(imported.py) have their own kWh, and are never changed; the public part of a day is kept as it is. A guest's charges came from the
same meter and are judged like the others.

A corrected entry is possible, so it is never found again: a second repair changes nothing.

One thing is not seen. On a shared charger a charge whose reading was missing is booked from the charger's power, in real kWh (charger_meter.py
_book_from_power). When it was the last of a day that was merged later, the readings of the day end with it, and nothing stored tells it
from the others: it becomes a thousandth with them.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import math
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from ...const import CHARGING_TYPES
from ...utils.codec import encode
from ...utils.history_csv import end_time
from ..economy import ECONOMY_SAME_CHARGING
from .imported import is_public_only

_LOGGER = logging.getLogger(__name__)

WH_PER_KWH = 1000.0
CHARGER_KW = 3 * 32 * 0.23  # the most a charger for the home gives: the one of the old charges may have been another than now
POWER_MARGIN = 1.1
TIME_MARGIN_HOURS = 0.25  # an entry has whole minutes, and the meter can be a little behind
BATTERY_TIMES_A_DAY = 2.5  # the battery filled twice in a day, with the loss of the charging
BATTERY_AT_LEAST_KWH = 100.0  # another car than the one of the settings may have charged, a guest's or the one before it
MIN_IMPOSSIBLE_KWH = 100.0  # 0.1 kWh in Wh: the history keeps no charge below it (combine.py)
RUN = 3
SETTLED = datetime.timedelta(hours=2)  # a charge that has just ended can still be changed by the history itself
METER_SAME = 1.5  # Wh: two entries that go on from each other
LOCAL_MORE = 1.5  # the sun and the home battery never give more than the car's power sensor shows; the meter can show less than it
LOCAL_SAME = 0.05  # kWh: half of what the count of a charge is rounded to
GAP = 1000.0  # Wh the meter may count within an entry that the entry does not hold: the seconds between its sessions

# why a charge is doubtful
ALONE, MIXED, IMPLAUSIBLE, POSSIBLE, PUBLIC, LOCAL, UNCOUNTED = "alone", "mixed", "implausible", "possible", "public", "local", "gap"
USUAL, WEAK, CERTAIN = range(3)


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _number(entry: dict, key: str) -> float:
    value = entry.get(key)
    return float(value) if _finite(value) else 0.0


def _digest(databases: dict) -> str:
    return hashlib.sha256(json.dumps(databases, default=str).encode()).hexdigest()


def home_kwh(entry: dict) -> float:
    return 0.0 if is_public_only(entry) else _number(entry, "kWh") - _number(entry, "kWh_from_public")


def public_not_apart(entry: dict) -> bool:
    """A day with public charging and charging at home, from before the public kWh were written (utils/history_csv.py reads it as well)."""
    kinds = entry.get("charging_type") or []
    named = "public_charging" in ([kinds] if isinstance(kinds, str) else kinds) or CHARGING_TYPES["public_charging"]["emoji"] in str(entry.get("emoji") or "")
    return named and _number(entry, "kWh_from_public") <= 0.0 and not is_public_only(entry)


def _fits(measured: float, value: float) -> bool:
    return abs(measured - value) <= max(0.25 * max(measured, value), 0.1)


def local_kwh(entry: dict) -> float:
    """What the sun and the home battery gave, as it stands."""
    return max(_number(entry, "kWh_from_local_energy"), _number(entry, "solar_kwh_of_local_energy") + _number(entry, "powerwall_kwh_of_local_energy"))


@dataclass
class Limits:
    """What is possible. kw: with the margin; battery_kwh: None when it is not known."""

    kw: float
    battery_kwh: float | None

    def kwh(self, hours: float) -> float:
        most = self.kw * (hours + TIME_MARGIN_HOURS)
        if self.battery_kwh:
            most = min(most, max(self.battery_kwh, BATTERY_AT_LEAST_KWH) * BATTERY_TIMES_A_DAY * (math.floor(hours / 24) + 1))
        return most


@dataclass
class Row:
    """The charging at home of one entry."""

    key: datetime.datetime
    entry: dict
    end: datetime.datetime
    home: float
    limit: float  # in the time it took
    wide: float  # in all the time since the charge before it
    before: bool  # it ended before the count in kWh began (or that is not known)
    mixed: bool
    raw: bool = False  # surely counted from a meter in Wh that was read as kWh
    level: int = USUAL
    plausible: bool = True
    local: float = 0.0  # the corrected energy from the sun and the home battery

    def meter(self, name: str) -> float | None:
        value = self.entry.get(f"{name}_charger_meter")
        return float(value) if _finite(value) else None

    def metered(self) -> float | None:
        """What the meter counted from its start to its end, as it stands. None without both readings."""
        start, end = self.meter("start"), self.meter("end")
        return None if start is None or end is None else end - start


@dataclass
class Found:
    """The charges that are wrong, and the doubtful ones."""

    repair: list[Row] = field(default_factory=list)
    doubtful: list[tuple[Row, str]] = field(default_factory=list)


def _goes_on(first: Row | None, second: Row | None) -> bool:
    """Whether the meter of the second starts where the first ended."""
    if first is None or second is None:
        return False
    end, start = first.meter("end"), second.meter("start")
    return end is not None and start is not None and end > 0.0 and abs(start - end) <= METER_SAME


def _through(rows: list[Row]) -> list[list[Row]]:
    """A run cut where the meter does not go on: a start below the end before it, no readings, or an entry that holds more than its readings."""
    parts: list[list[Row]] = []
    for row in rows:
        before, metered = parts[-1][-1].meter("end") if parts and parts[-1] else None, row.metered()
        if metered is None or row.home > metered + max(METER_SAME, 0.001 * row.home):
            parts.append([])
        elif before is not None and row.meter("start") >= before - METER_SAME:
            parts[-1].append(row)
        else:
            parts.append([row])
    return parts


def find_wrong(rows: list[Row]) -> Found:
    """rows: the oldest first."""
    for row in rows:
        most = max(row.limit, MIN_IMPOSSIBLE_KWH)
        if row.home >= most:
            row.level = CERTAIN if row.home >= max(row.wide, MIN_IMPOSSIBLE_KWH) else WEAK
            row.plausible = 0.1 <= row.home / WH_PER_KWH <= row.limit
    found = Found()
    reasons: dict[int, str] = {}
    accepted: set[int] = set()
    run: list[int] = []

    def judge(after: int | None) -> None:
        """The run of impossible charges between two usual ones (after: the usual one that ended it)."""
        certain = [i for i in run if rows[i].level == CERTAIN]
        if not all(rows[i].raw for i in run):
            kept = [part for part in _through([rows[i] for i in run]) if sum(row.level == CERTAIN for row in part) >= RUN]
            going_on = {row.key for part in kept for row in part}
            accepted.update(i for i in run if rows[i].key in going_on)
            reasons.update((i, ALONE) for i in run if rows[i].key not in going_on)
            return
        sure = len(certain) >= RUN
        if certain and not sure:
            first, last = run[0], run[-1]
            before = rows[first - 1] if first > 0 else None
            following = rows[after] if after is not None and rows[after].before else None
            # one charge among usual ones is a jump of the meter, unless the meter goes on through it
            sure = len(certain) > 1 or before is None or following is None or (_goes_on(before, rows[first]) and _goes_on(rows[last], following))
        for i in run:
            if sure:
                accepted.add(i)
            else:
                reasons[i] = ALONE

    for i, row in enumerate(rows):
        if row.level == USUAL:
            judge(i)
            run = []
        elif public_not_apart(row.entry):
            reasons[i] = PUBLIC
        elif row.mixed:
            reasons[i] = MIXED
        elif (metered := row.metered()) is not None and metered > row.home + GAP:
            reasons[i] = UNCOUNTED
        elif not row.before:
            reasons[i] = ALONE
        elif not row.plausible:
            reasons[i] = IMPLAUSIBLE
        else:
            run.append(i)
    judge(None)
    for i, row in enumerate(rows):  # possible as it is, but the meter goes on through it between two that are wrong
        if row.level == USUAL and row.before and row.home >= 1.0 and {i - 1, i + 1} <= accepted and _goes_on(rows[i - 1], row) and _goes_on(row, rows[i + 1]):
            reasons[i] = POSSIBLE
    found.repair = [rows[i] for i in sorted(accepted)]
    found.doubtful = [(rows[i], reasons[i]) for i in sorted(reasons)] if accepted else []
    return found


def corrected(row: Row, meters: bool) -> dict:
    """The entry with its charging at home in kWh. meters: its meter readings too (not when the count goes on from them)."""
    entry = deepcopy(row.entry)
    public, public_cost = _number(entry, "kWh_from_public"), _number(entry, "public_cost")
    home = row.home / WH_PER_KWH
    before = row.home + public
    kwh = home + public
    entry["kWh"] = round(kwh, 3)
    entry["cost"] = round((_number(entry, "cost") - public_cost) / WH_PER_KWH + public_cost, 3)
    if _finite(entry.get("percentage")):
        entry["percentage"] = round(entry["percentage"] * kwh / before, 1)
    unpriced = _number(entry, "kWh_unpriced")
    if unpriced > public:  # (of a day with a public charge: that one is not priced either when it has no cost)
        other = public if public > 0.0 and public_cost == 0.0 else 0.0
        unpriced = (unpriced - other) / WH_PER_KWH + other
        entry["kWh_unpriced"] = round(unpriced, 3)
    if public > 0.0 and kwh - unpriced > 1e-9:
        entry["unit"] = round(entry["cost"] / (kwh - unpriced), 3)
    solar, powerwall = _number(entry, "solar_kwh_of_local_energy"), _number(entry, "powerwall_kwh_of_local_energy")
    old_local, local = local_kwh(entry), row.local
    share = local / old_local if old_local > 0.0 else 0.0
    for key, value in (("kWh_from_local_energy", local), ("solar_kwh_of_local_energy", solar * share), ("powerwall_kwh_of_local_energy", powerwall * share)):
        if key in entry:
            entry[key] = round(value, 3)
    if "kWh_from_grid" in entry:
        entry["kWh_from_grid"] = round(max(home - local, 0.0), 3)
    if meters:
        for item in (entry, entry.get("charging_session")):
            for key in ("start_charger_meter", "end_charger_meter"):
                if isinstance(item, dict) and _finite(item.get(key)):
                    item[key] = round(item[key] / WH_PER_KWH, 6)
    if isinstance(counted := entry.get("deviation"), dict):
        for key in ("kwh", "cost", "kwh_unpriced"):
            if _finite(counted.get(key)):
                counted[key] = round(counted[key] / WH_PER_KWH, 3)
    return entry


def _cost(entry: dict) -> float | None:
    """None when no kWh of it has a price."""
    unpriced = _number(entry, "kWh_unpriced")
    return None if unpriced > 0.0 and _number(entry, "kWh") - unpriced <= 1e-9 else _number(entry, "cost")


class HistoryWhRepair:
    """Finds the charges counted in Wh, and corrects them with everything that is calculated from them."""

    def _wh_limits(self) -> Limits:
        charger, battery = self.config["charger"], self.config["ev_car"].get("battery_size")
        kw = int(charger["charging_phases"]) * float(charger["charging_max_amp"]) * float(charger["power_voltage"]) / 1000
        return Limits(max(kw, CHARGER_KW) * POWER_MARGIN, float(battery) if _finite(battery) and battery > 0 else None)

    def _wh_rows(self) -> list[Row]:
        now, limits, raw = self.now(), self._wh_limits(), self.charger_meter_raw or {}
        since, raw_from = raw.get("until") or self.charger_meter_since(), raw.get("from")  # (what is counted after the first is right)
        rows: list[Row] = []
        for key in sorted(key for key in self.charging_history_db if isinstance(key, datetime.datetime)):
            entry = self.charging_history_db[key]
            if not isinstance(entry, dict) or not _finite(entry.get("kWh")) or home_kwh(entry) <= 0.001:
                continue
            if entry.get("ended") == ">" or key == self.current_charging_session.get("start"):
                continue
            start, end = key.replace(second=0, microsecond=0), end_time(key, entry) or key
            if now - end < SETTLED:
                continue
            closed = self._entry_end_time(key, entry)  # (as the count of the meter sees it: with the seconds of the start)
            waited = end - rows[-1].end if rows else end - start + datetime.timedelta(days=1)
            hours, wide = (max(span, end - start).total_seconds() / 3600 for span in (end - start, waited))
            first, last = entry.get("start_charger_meter"), entry.get("end_charger_meter")
            rows.append(Row(
                key, entry, end, home_kwh(entry), limits.kwh(hours), limits.kwh(wide),
                before=since is None or closed <= since,
                mixed=(since is not None and key < since < closed) or (_finite(first) and _finite(last) and last < first),
                raw=bool(raw) and closed <= since and (raw_from is None or key >= raw_from),
            ))
        return rows

    def _wh_found(self) -> Found | None:
        """None while the kWh meter itself is not settled: the count can't be judged."""
        if self.charger_meter_pending():
            return None
        found = find_wrong(self._wh_rows())
        sure = []
        for row in found.repair:
            if (local := self._wh_local(row)) is None:
                found.doubtful.append((row, LOCAL))
            else:
                row.local = local
                sure.append(row)
        found.repair = sure
        found.doubtful = sorted(found.doubtful, key=lambda item: item[0].key) if sure else []
        return found

    def _wh_local(self, row: Row) -> float | None:
        """What the sun and the home battery gave to the corrected charge. None when it is not certain.

        It was booked in one of two ways (energy/solar.py calc_local_energy_kwh): as a share of the kWh, when the price changed within the
        session, so it is 1000 times too high too; or from their power, so it is right, and only not held to what the car charged. Before
        that it was stored in a third way (_wh_local_power). An entry does not say which, and one of several sessions can hold more than one.
        What tells the two apart:
        - from their power it is never (much) more than the car charged;
        - of one session it is the one or the other. A session never goes on into another clock hour (hour_end);
        - what was not from them of an entry is the most that can hide the other way in it;
        - the hourly statistics of the sun, the house and the charger, kept for the economy, say about how much it was."""
        home, old = row.home / WH_PER_KWH, local_kwh(row.entry)
        share, power = min(old / WH_PER_KWH, home), min(old, home)
        from_power = old <= LOCAL_MORE * home + 0.1
        if from_power and power - share <= LOCAL_SAME:
            return power
        one_session = row.key.replace(minute=0, second=0, microsecond=0) == row.end.replace(minute=0, second=0, microsecond=0)
        minutes = (row.end - row.key.replace(second=0, microsecond=0)).total_seconds() / 60
        since = self.economy_db.get("solar_energy_since")
        # (a session of no whole minute is still booked as if it lasted an hour)
        if not _finite(since) or self._economy_ts(row.key) < since or (one_session and minutes < 2 and old <= CHARGER_KW * POWER_MARGIN):
            return self._wh_local_power(row, home, old, max(minutes, 1.0) / 60 if one_session else 1.0)
        if not from_power and (one_session or home - share <= LOCAL_SAME):
            return share
        if (measured := self._wh_measured_local(row, home)) is None:
            return None
        if _fits(measured, share):
            return None if from_power and _fits(measured, power) else share
        return power if from_power and _fits(measured, power) else None

    def _wh_local_power(self, row: Row, home: float, old: float, hours: float) -> float | None:
        """The same of a charge from before ``solar_energy_since``: the average power of the sun and the home battery (kW) was stored as if it
        was kWh, so a number larger than the charge is no share of it. hours: how long the session was; of an entry of several sessions
        that is not known any more, and only when they were whole hours the sum of their kW is the energy. It has to be what the hourly
        statistics say, else it is not certain."""
        if old <= LOCAL_SAME:
            return old
        began, ended = (moment.replace(minute=0, second=0, microsecond=0) for moment in (row.key, row.end))
        if began != ended and (row.key.minute > 1 or 1 < row.end.minute < 58):
            return None  # several sessions, and the first or the last was not a whole hour
        if old > CHARGER_KW * POWER_MARGIN * ((ended - began).total_seconds() // 3600 + 1):
            return None  # more than a charger can take in these hours: a share of the kWh (the marker is newer than the charge)
        value = min(old * hours, home)
        measured = self._wh_measured_local(row, home)
        return value if measured is not None and _fits(measured, value) else None

    def _wh_measured_local(self, row: Row, home: float) -> float | None:
        """About what the sun and the home battery gave (kWh), by the hourly averages the economy keeps (whatif/solar_part.py). None when an
        hour is missing, or the charger's power does not fit the corrected kWh."""
        stored = self.economy_db.get("power_hours")
        if not isinstance(stored, dict):
            return None
        solar, powerwall = _number(row.entry, "solar_kwh_of_local_energy"), _number(row.entry, "powerwall_kwh_of_local_energy")
        if solar <= 0.0 < powerwall:
            return None  # (the home battery's power is not kept: only its part next to the sun is known)
        both = 1.0 + powerwall / solar if solar > 0.0 else 1.0  # (one number, without the two parts, is from before the home battery counted)
        start, end = self._economy_ts(row.key.replace(second=0, microsecond=0)), self._economy_ts(row.end) + 60.0
        charged = local = 0.0
        hour = start // 3600 * 3600
        while hour < end:
            values = stored.get(hour, stored.get(str(hour)))
            if not isinstance(values, (list, tuple)) or len(values) != 3 or not all(_finite(value) for value in values):
                return None
            sun, house, car = values  # (the house with the car)
            part = (min(end, hour + 3600.0) - max(start, hour)) / 3600.0
            charged += car / 1000.0
            local += max(min(max(sun * both - max(house - car, 0.0), 0.0) * part, car), 0.0) / 1000.0
            hour += 3600.0
        return local if 0.75 * home - 0.1 <= charged <= 1.35 * home + 0.1 else None

    def _wh_corrections(self, found: Found) -> dict[datetime.datetime, dict]:
        # the count of the meter goes on from the newest entry, unless it began again after it: then its readings stay as they were counted
        goes_on = self.last_metered_key() if self.charger_meter_since() is None else None
        return {row.key: corrected(row, meters=row.key != goes_on) for row in found.repair}

    def note_wh_history(self) -> None:
        """What the repair of Home Assistant says (JobResult.wh_history): how many charges are wrong, and from when to when."""
        if self._out is None or (found := self._wh_found()) is None:
            return
        keys = [row.key for row in found.repair]
        self._out.wh_history = {"count": len(keys), **({"first": keys[0], "last": keys[-1]} if keys else {})}

    def wh_history_preview(self) -> dict[str, Any] | None:
        """What a repair would change. None while it can't be judged. fingerprint: what the user saw is what is changed."""
        if (found := self._wh_found()) is None:
            return None
        new = self._wh_corrections(found)
        changes = [
            {
                "start": row.key, "end": row.end, "kwh_before": _number(row.entry, "kWh"), "kwh_after": new[row.key]["kWh"],
                "cost_before": _cost(row.entry), "cost_after": _cost(new[row.key]),
            }
            for row in found.repair
        ]
        doubtful = [{"start": row.key, "end": row.end, "kwh": _number(row.entry, "kWh"), "cost": _cost(row.entry), "reason": reason} for row, reason in found.doubtful]
        text = json.dumps([changes, [item["start"] for item in doubtful]], default=str)
        return {"changes": changes, "doubtful": doubtful, "fingerprint": hashlib.sha256(text.encode()).hexdigest()}

    def wh_history_databases(self) -> dict[str, Any]:
        """The databases a repair changes, encoded as they are stored, for the backup before it. digest: what repair_wh_history() compares."""
        databases = {"charging_history": encode(self.charging_history_db), "economy": encode(self.economy_db)}
        return {"databases": databases, "digest": _digest(databases)}

    def repair_wh_history(self, fingerprint: str, digest: str | None = None) -> dict[str, Any]:
        """Correct the charges the user saw in the preview with this fingerprint. All of it or nothing. digest: of the databases in the
        backup; when they have changed since, nothing is corrected. Until settle_wh_history() it is not stored (wh_repair_open)."""
        seen = self.wh_history_preview()
        if seen is None or not seen["changes"] or seen["fingerprint"] != fingerprint or (digest is not None and digest != self.wh_history_databases()["digest"]):
            return {"repaired": 0}
        before = {"charging_history_db": self.charging_history_db, "economy_db": self.economy_db}
        self.wh_repair_open = before
        try:
            found = self._wh_found()
            old, new, ends = self.charging_history_db, self._wh_corrections(found), {row.key: row.end for row in found.repair}
            self.charging_history_db = {key: new.get(key) or deepcopy(entry) for key, entry in old.items()}
            self.economy_db = deepcopy(self.economy_db)
            self._repair_wh_deviations(old, new)
            left_out = self._repair_wh_windows(old, new, ends)
            self._repair_wh_solar_ledger(old, new, ends)
            dropped = [name for name in ("what_if", "what_if_no_solar") if self.economy_db.pop(name, None) is not None]
            for name in dropped:
                self.economy_db.pop(f"{name}_attempt", None)
            self._show_wh_history()
        except Exception:
            self.restore_wh_history(before)
            raise
        return {**seen, "repaired": len(new), "left_out_windows": left_out, "what_if_dropped": bool(dropped), "before": before}

    # the databases from before a repair that is not stored yet: an unload takes it back (coordinator/wh_repair.py)
    wh_repair_open: dict[str, Any] | None = None

    def settle_wh_history(self) -> None:
        """The repair is stored."""
        self.wh_repair_open = None

    def drop_wh_repair(self) -> None:
        """At the unload: a repair that is not stored is taken back, only in the databases."""
        before, self.wh_repair_open = self.wh_repair_open, None
        for name, database in (before or {}).items():
            setattr(self, name, database)

    def restore_wh_history(self, before: dict[str, Any]) -> None:
        """Take a repair back that failed or could not be stored. before: the databases from before it."""
        self.wh_repair_open = None
        for name, database in before.items():
            setattr(self, name, database)
        self._show_wh_history()

    def _show_wh_history(self) -> None:
        """Everything that is calculated from the history and the economy, again."""
        self.mark_dirty("charging_history")
        self.mark_dirty("economy")
        self.charging_history_combine_and_set(get_ending_byte_size=True)  # (the first pass measures the sums below the table)
        self.charging_history_combine_and_set()
        self.publish_economy()
        for name, step in (
            ("the charge going on", self.publish_this_charge),
            ("the price of what is in the battery", self.current_battery_level_expenses),
            ("the what-if of the sun", self.publish_what_if_solar),
            ("the what-if", self.publish_what_if),
            ("the what-if without the sun", self.publish_what_if_no_solar),
            ("the analysis", self.publish_analysis),
        ):
            self.run_step(f"after the repair of the history: {name}", step)

    # what was calculated once from the charges, and is stored --------------- #

    def _repair_wh_deviations(self, old: dict, new: dict) -> None:
        """The charges that were not the usual ones, per month (deviations.py). A month whose charging at home is all corrected is corrected
        with it, once (``in_kwh``: the economy can be stored while the charges are not, and then they are corrected again). In another month
        the two can't be told apart: it is dropped, and the ledger begins after its start, so the monthly summary does not tell it."""
        ledger = self.economy_db.get("deviations")
        if not isinstance(ledger, dict) or not isinstance(ledger.get("months"), dict):
            return
        own = [key for key, entry in old.items() if isinstance(key, datetime.datetime) and isinstance(entry, dict) and not entry.get("guest") and home_kwh(entry) > 0.001]
        for month in sorted({key.strftime("%Y-%m") for key in new if key in own}):
            kinds = ledger["months"].get(month)
            if not isinstance(kinds, dict) or not kinds or month in ledger.get("in_kwh", []):
                continue
            if all(key in new for key in own if key.strftime("%Y-%m") == month):
                for slot in (slot for slot in kinds.values() if isinstance(slot, dict)):
                    for name in ("kwh", "cost", "kwh_unpriced"):
                        if _finite(slot.get(name)):
                            slot[name] = round(slot[name] / WH_PER_KWH, 3)
                ledger["in_kwh"] = [*ledger.get("in_kwh", []), month]
                continue
            del ledger["months"][month]
            begins = datetime.datetime.strptime(month, "%Y-%m") + datetime.timedelta(seconds=1)
            try:
                begins = max(begins, datetime.datetime.fromisoformat(ledger["since"]).replace(tzinfo=None))
            except (KeyError, TypeError, ValueError):
                pass
            ledger["since"] = begins.isoformat()

    def _repair_wh_windows(self, old: dict, new: dict, ends: dict) -> int:
        """The connections that were compared with the prices (economy.py): the kWh and the cost, the average price and the two cheapest ways,
        which are counted again from the stored prices. Returns how many could not be, and are left out of the comparison."""
        refund = None if self.price_provider is None else self.price_provider.refund
        unmeasured = self._unmeasured_marks()
        prices = {}
        if refund is not None:
            for table in (self.economy_db.get("prices_history"), self.economy_db.get("prices")):
                prices.update({float(ts): float(price) - refund for ts, price in (table or {}).items() if _finite(price)})
            prices = {ts: price for ts, price in prices.items() if ts not in unmeasured}

        def inside(window: dict, spans: list[tuple[float, float]]) -> bool:
            return any(first <= window["end"] and window["start"] - 600 <= last for first, last in spans)

        spans = {key: (self._economy_ts(key), self._economy_ts(ends[key])) for key in new}
        corrected_spans = list(spans.values())

        def local_of(window: dict, kwh: float) -> float | None:
            """Its energy from the sun and the home battery, corrected in the same way as in its charges. None when they were not all alike."""
            if not _finite(window.get("local_kwh")):
                return None
            ways = set()
            for key, span in spans.items():
                before, after = local_kwh(old[key]), local_kwh(new[key])
                if before <= 0.0 or not inside(window, [span]):
                    continue
                if after >= before - 0.002:
                    ways.add("same")
                elif after <= before / WH_PER_KWH + 0.002:
                    ways.add("share")
                else:  # held to what the car charged, or a power that is an energy now
                    ways.add("all" if after >= home_kwh(new[key]) - 0.002 else "other")
            if len(ways) > 1 or "other" in ways:
                return None
            return min(window["local_kwh"] / WH_PER_KWH if "share" in ways else window["local_kwh"], kwh)

        other_spans = [
            (self._economy_ts(key), self._economy_ts(end_time(key, entry) or key)) for key, entry in old.items()
            if key not in new and isinstance(key, datetime.datetime) and isinstance(entry, dict) and not entry.get("guest") and home_kwh(entry) > 0.001
        ]
        sessions_old, sessions_new = self._economy_sessions(old), self._economy_sessions(self.charging_history_db)
        left_out = 0
        for window in self.economy_db["windows"]:
            end = window.get("end")
            if end is None or not _finite(window.get("kwh")) or window["kwh"] < MIN_IMPOSSIBLE_KWH or not _finite(window.get("achieved")):
                continue
            if not inside(window, corrected_spans):
                continue
            inside_old, inside_new = (self._economy_window_sessions(window, sessions) for sessions in (sessions_old, sessions_new))
            # the history still holds exactly the charges it was compared with (they are merged per day after a week)
            same = abs(sum(s["kwh"] for s in inside_old) - window["kwh"]) <= ECONOMY_SAME_CHARGING
            if same:
                kwh, achieved, local = (sum(s[name] for s in inside_new) for name in ("kwh", "cost", "local_energy"))
            elif not inside(window, other_spans):
                kwh, achieved = window["kwh"] / WH_PER_KWH, window["achieved"] / WH_PER_KWH
                local = local_of(window, kwh)
            else:
                kwh, achieved, local = 0.0, 0.0, None  # charges that are right are in it too: how much of it they are is not known any more
            compared = self.compare_window(window, kwh, prices, self.economy_charger_kw()) if kwh > 0.0 else None
            average = _number(window, "average") * kwh / window["kwh"]
            if compared is not None and abs(compared["average"] - average) > 0.01 * max(abs(average), 0.01 * kwh):
                compared = None  # some of the prices it was compared with are gone: the cheapest hours would be of other hours
            if compared is None:
                for name in ("average", "daily", "lowest", "local_kwh"):
                    window.pop(name, None)
                if same:  # (compared again from the corrected charges, with the prices of the recorder: economy_update)
                    window.pop("kwh")
                    window.pop("achieved")
                else:
                    window.update(kwh=0.0, achieved=0.0)
                    left_out += 1
                continue
            window.pop("local_kwh", None)
            window.update(kwh=round(kwh, 3), achieved=round(achieved, 3), average=round(average, 3), daily=compared["daily"], lowest=compared["lowest"])
            if local is not None:
                window["local_kwh"] = round(local, 3)
        return left_out

    def _repair_wh_solar_ledger(self, old: dict, new: dict, ends: dict) -> None:
        """The charges the what-if of the sun has priced (whatif/solar_part.py), by how much the solar energy of their entry changed."""
        ledger = self.economy_db.get("solar_ledger")
        if not isinstance(ledger, dict):
            return
        for key, entry in new.items():
            before, after = _number(old[key], "solar_kwh_of_local_energy"), _number(entry, "solar_kwh_of_local_energy")
            first, last = self._economy_ts(key.replace(second=0, microsecond=0)), self._economy_ts(ends[key]) + 60.0
            priced = [
                item for item in ledger.values()
                if isinstance(item, dict) and item.get("outcome") == "counted" and _finite(item.get("start")) and first <= item["start"] <= last
            ]
            if before <= 0.0 or sum(_number(item, "solar_kwh") for item in priced) <= after * 1.01 + 0.01:
                continue
            for item in priced:
                for name in ("solar_kwh", "grid_cost", "sell_value", "powerwall_kwh"):
                    if _finite(item.get(name)):
                        item[name] = round(item[name] * after / before, 4)
