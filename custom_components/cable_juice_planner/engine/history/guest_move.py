"""A guest's charge that was handed from one car to another is moved to the car that ends it (charger_unit.py).

The first car's closed guest entries are copied into one guest entry of the last car (the summed kWh and cost, from the first
start to the last end), and only then removed from the first car's history, so a failure in between leaves a duplicate guest
line, never a loss. Guest entries are no part of the economy, the monthly sums or the deviations, so a duplicate changes nothing
but the list. Three jobs, each on the car whose history it changes:

- ``export_guest_history`` (first car): its closed guest entries from the guest's plug-in to the hand-over (not while a guest's
  session is open; a session of its own, on the charger it has now, is no reason to wait)
- ``import_guest_history`` (last car): folded with all its own closed guest entries since the plug-in into one. Nothing is
  moved (the entries stay where they are) when the last car has none (that session was below the smallest one kept), when an
  entry that is no guest's lies between them, or when the charge spans more than a day. The folded entry stays the newest
  entry of the car, so its meter chain is as it was
- ``drop_guest_history`` (first car): removes what was imported; its meter chain is the baseline of the charger it left
"""
from __future__ import annotations

import datetime
import logging

from ...utils.formatting import emoji_sorting, emoji_update_local_energy, join_unique_emojis

_LOGGER = logging.getLogger(__name__)

SUMMED = (
    "kWh", "kWh_from_public", "kWh_from_grid", "kWh_from_local_energy", "solar_kwh_of_local_energy", "powerwall_kwh_of_local_energy",
    "cost", "public_cost", "kWh_unpriced",
)
# a charge that spans more than this is not folded: its entry would end on another day than its key (unbooked.py)
MAX_SPAN = datetime.timedelta(hours=20)


def _naive(value: datetime.datetime) -> datetime.datetime:
    return value.replace(tzinfo=None)


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) != float("inf")


class HistoryGuestMove:
    """Moves the guest entries of a car that handed the guest over to the car that ended it."""

    def _guest_session_open(self) -> bool:
        """A guest's session is still open: its entry is not closed, so its charge is not complete. A session of the car's own is
        no reason to wait: it is no guest entry, and the entries here are older than it."""
        session = self.current_charging_session
        return session.get("start") is not None and bool(session.get("guest"))

    def _closed_guest_entries(self, since: datetime.datetime, until: datetime.datetime | None = None) -> list[datetime.datetime]:
        return sorted(
            key for key, entry in self.charging_history_db.items()
            if isinstance(key, datetime.datetime) and isinstance(entry, dict) and entry.get("guest") and entry.get("ended") != ">"
            and _naive(key) >= _naive(since) and (until is None or _naive(key) <= _naive(until))
        )

    def export_guest_history(self, since: datetime.datetime, until: datetime.datetime | None = None) -> dict:
        """The closed guest entries from the guest's plug-in (``since``) to the hand-over (``until``): {"state": "open"} while a
        session is open (it is not closed yet), else {"state": "ok", "entries": [(key, entry)]}."""
        if self._guest_session_open():
            return {"state": "open", "entries": []}
        return {"state": "ok", "entries": [(key, dict(self.charging_history_db[key])) for key in self._closed_guest_entries(since, until)]}

    def import_guest_history(self, since: datetime.datetime, entries: list[tuple[datetime.datetime, dict]], source: str) -> dict:
        """Fold ``entries`` (another car's guest entries) and the closed guest entries of this car since ``since`` into one.
        Returns {"state": "imported"|"open"|"nothing", "keys": the entries taken over}. Done once per entry (marker ``guest_from``)."""
        if self._guest_session_open():
            return {"state": "open", "keys": []}
        db = self.charging_history_db
        targets = self._closed_guest_entries(since)
        if not targets or not entries:
            return {"state": "nothing", "keys": []}
        taken = {mark for key in targets for mark in db[key].get("guest_from") or []}
        marks = {key: f"{source}@{key.isoformat()}" for key, _ in entries}
        new = [(key, entry) for key, entry in sorted(entries, key=lambda item: item[0]) if marks[key] not in taken]
        if not new:
            return {"state": "imported", "keys": [key for key, _ in entries]}  # taken over before: only the removal is left
        first_key, last_key = min(new[0][0], targets[0]), targets[-1]
        # an entry of the car's own between them would end up after the folded one: the chain of the meter would be its, not ours
        if any(isinstance(key, datetime.datetime) and not (entry.get("guest") if isinstance(entry, dict) else True)
               and _naive(first_key) < _naive(key) <= _naive(last_key) for key, entry in db.items()):
            _LOGGER.info("%s: the guest's charge of another car is not folded in: an entry of its own lies between", self.title)
            return {"state": "nothing", "keys": []}
        if self._entry_end_time(last_key, db[last_key]) - first_key >= MAX_SPAN:
            return {"state": "nothing", "keys": []}
        parts = [dict(db[key]) for key in targets] + [entry for _, entry in new]
        last = db[last_key]
        merged = dict(last)
        for name in SUMMED:
            if name == "kWh_unpriced" and not any(name in part for part in parts):
                continue  # only where a part carries it: other entries keep their shape
            merged[name] = round(sum(float(part.get(name) or 0.0) for part in parts), 3)
        start_meter = min((part["start_charger_meter"] for part in parts if _finite(part.get("start_charger_meter"))), default=None)
        if start_meter is not None:
            merged["start_charger_meter"] = start_meter
        merged["percentage"] = 0.0  # a guest's car has its own battery
        priced_kwh = merged["kWh"] - float(merged.get("kWh_unpriced") or 0.0)
        merged["unit"] = round(merged["cost"] / priced_kwh, 3) if priced_kwh > 1e-9 else last.get("unit", 0.0)
        emojis = ""
        for part in parts:
            emojis = join_unique_emojis(emojis, part.get("emoji") or "")
        merged["emoji"] = emoji_sorting(emoji_update_local_energy(
            emojis=emojis, kwh_from_local_energy=merged["kWh_from_local_energy"],
            solar_kwh_of_local_energy=merged["solar_kwh_of_local_energy"], powerwall_kwh_of_local_energy=merged["powerwall_kwh_of_local_energy"],
        ))
        types: list = []
        for part in parts:
            kinds = part.get("charging_type") or []
            for kind in ([kinds] if isinstance(kinds, str) else kinds):
                if kind not in types:
                    types.append(kind)
        if types:
            merged["charging_type"] = types
        merged["guest"] = True
        merged["guest_from"] = sorted(taken | set(marks.values()))
        merged.pop("charging_session", None)  # it belongs to the session of the entry that was folded
        merged["left_charger"] = True  # a restart in the same hour does not open it again
        for key in targets:
            del db[key]
        key = first_key
        while key in db:
            key += datetime.timedelta(seconds=1)
        db[key] = merged
        self.mark_dirty("charging_history")
        self.charging_history_combine_and_set()
        _LOGGER.info("%s: %.2f kWh of a guest's charge taken over from another car", self.title, sum(float(e.get("kWh") or 0.0) for _, e in new))
        return {"state": "imported", "keys": [key for key, _ in entries]}

    def drop_guest_history(self, keys: list[datetime.datetime]) -> dict:
        """Remove the guest entries another car has taken over. What is left counts as before: the newest entry is an older one
        of this car, which ended before it was given the charger it has now (the meter chain is the baseline then). {"state":
        "open"} while a session is open: it is tried again."""
        if self._guest_session_open():
            return {"state": "open", "dropped": 0}
        db = self.charging_history_db
        gone = [key for key in keys if isinstance(db.get(key), dict) and db[key].get("guest") and db[key].get("ended") != ">"]
        for key in gone:
            del db[key]
        if gone:
            newest = max((key for key in db if isinstance(key, datetime.datetime)), default=None)
            if newest is not None and db[newest].get("ended") != ">":
                self._mark_last_entry_closed()
            self.mark_dirty("charging_history")
            self.charging_history_combine_and_set()
        return {"state": "ok", "dropped": len(gone)}
