"""The log of the plug-ins on a charger: which car it was and how that was found.

It is kept in a Store of its own (not in the charger entry, which would reload on every write). It holds ids, times and
methods only, no names, no positions: the debug export redacts the car ids too. It also keeps how often each car's own
sensors report, which decides how long the user is not asked.
"""
from __future__ import annotations

import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, METHOD_EXCLUDED, METHOD_GUEST, METHOD_HISTORY

STORE_VERSION = 1
# enough for the guess from the history: it looks back 12 weeks
KEEP = 150
# what the debug export shows
EXPORT = 10
SAVE_DELAY = 10


class PlugLog:
    """The plug-ins of one charger, newest last."""

    def __init__(self, hass: HomeAssistant, charger_id: str) -> None:
        # named like the other databases of an entry: domain, entry id, what it holds
        self._store: Store = Store(hass, STORE_VERSION, f"{DOMAIN}.{charger_id}.plug_log")
        self.plug_ins: list[dict[str, Any]] = []
        self.intervals: dict[str, float] = {}  # car entry id -> seconds between the reports of its cable sensor

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if not isinstance(data, dict):
            return
        plug_ins = data.get("plug_ins")
        self.plug_ins = [item for item in plug_ins if isinstance(item, dict)][-KEEP:] if isinstance(plug_ins, list) else []
        intervals = data.get("intervals")
        if isinstance(intervals, dict):
            self.intervals = {str(key): float(value) for key, value in intervals.items() if isinstance(value, (int, float))}

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"plug_ins": self.plug_ins, "intervals": self.intervals}, SAVE_DELAY)

    def open(self, at: datetime.datetime) -> None:
        """Something was plugged in. A plug-in that was never decided stays in the log: it is one the user was asked about."""
        local = dt_util.as_local(at)
        self.plug_ins.append(
            {"at": at.isoformat(), "weekday": local.weekday(), "minute": local.hour * 60 + local.minute, "car": None, "method": None, "decisions": []}
        )
        del self.plug_ins[:-KEEP]
        self._save()

    def decide(self, car_id: str | None, method: str | None, at: datetime.datetime | None = None) -> None:
        """The car of the latest plug-in is chosen (or dropped: None) in this way."""
        if not self.plug_ins:
            return
        current = self.plug_ins[-1]
        if car_id is not None:
            current["car"], current["method"] = car_id, method  # a dropped choice leaves the car this plug-in had
        current["decisions"] = [*current.get("decisions", []), {"car": car_id, "method": method, "at": (at or dt_util.utcnow()).isoformat()}][-5:]
        self._save()

    def set_interval(self, car_id: str, seconds: float) -> None:
        if self.intervals.get(car_id) != seconds:
            self.intervals[car_id] = seconds
            self._save()

    def same_weekday(self, now: datetime.datetime, weeks: int, window_minutes: int) -> list[dict[str, Any]]:
        """The decided plug-ins of the same weekday as now, within the last weeks and the same time of day (+- the window).

        A choice that was only a guess from this log, or assumed because the other cars were away, is not a sample: the log must
        not confirm itself, and a guest's car looks the same.
        """
        local = dt_util.as_local(now)
        minute = local.hour * 60 + local.minute
        since = (now - datetime.timedelta(weeks=weeks)).isoformat()
        found = []
        for item in self.plug_ins[:-1]:  # the plug-in that is happening now is not a sample
            if item.get("car") is None or item.get("method") in (None, METHOD_HISTORY, METHOD_EXCLUDED, METHOD_GUEST) or item.get("at", "") < since:
                continue
            # the distance in the week (a week is a circle: Monday 23:30 is near Tuesday 00:45)
            week = 7 * 1440
            gap = (int(item.get("weekday", 0)) * 1440 + int(item.get("minute", 0)) - (local.weekday() * 1440 + minute)) % week
            if min(gap, week - gap) <= window_minutes:
                found.append(item)
        return found

    def export(self) -> list[dict[str, Any]]:
        """The last plug-ins for the debug export: ids, weekday, time of day and method, nothing else."""
        return [
            {"at": item.get("at"), "weekday": item.get("weekday"), "minute": item.get("minute"), "car": item.get("car"), "method": item.get("method")}
            for item in self.plug_ins[-EXPORT:]
        ]
