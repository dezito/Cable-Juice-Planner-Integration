"""What needs the user's attention now, as one list (binary_sensor.<prefix>_problem).

Pure: no Home Assistant objects. It finds nothing itself: the coordinator hands it what the checks of the integration already say
(coordinator/problems.py). Every problem has a delay before it counts and one before it is over, so a sensor that is away for a
moment, a reload or a start never gives a false alarm.

A report has three answers: True (it holds), False (an explicit "it is fine") and None (it can't be judged now: it neither begins nor
ends). The list is not known (None) from a start until every source has been asked once and nothing is waiting for its delay. A problem
that was shown before a restart is kept with its time, and stays shown until it is judged again, so a reload is no news (a plan that
keeps failing reloads the integration again and again). One that was still waiting for its delay goes on from there when it is seen
again; the time nothing ran is not counted.

The keys name what is wrong in general words, not the check that found it. BattMind's sensor works the same way, and a key both have
means the same in both."""
from __future__ import annotations

import datetime
import math
from dataclasses import dataclass
from typing import Any

# key -> the text ui.problem.<key>; in this order when they are equally old
PROBLEMS = (
    "start_failed",  # the integration could not start
    "plan_failed",  # no plan gets through: the fail-safe charges at max
    "load_balancing_failed",  # the car's share of the grid connection can't be told, so it gets no current
    "fuse_no_measurement",  # the phase sensors measure nothing: the load balancing goes by the last measurement or the forecast
    "charger_offline",  # the charger's status gives nothing
    "charger_fault",  # the charger reports an error
    "charger_status_unknown",  # the charger's status is a value CJP does not know
    "battery_level_lost",  # no level from the car for a day: the plan counts on an empty battery
    "sensors_unavailable",  # a sensor the plan or the history reads gives nothing
    "sensors_missing",  # a sensor is disabled or gone
    "consumption_frozen",  # the house consumption shows the same value for hours
    "sensor_units",  # a sensor in a unit or a scale that is read wrong
    "prices_missing",  # no prices: the plan guesses from earlier ones
    "sell_prices_missing",  # no sell prices: what the solar power is worth is guessed from earlier ones
    "price_sensors",  # a price sensor is disabled, missing or has no published prices
    "solar_sensors",  # a solar forecast sensor is disabled, missing or without hours
    "plan_not_followed",  # the charger does not do what the plan says
    "automation_off",  # the automation that controls the charger or the car is off
    "automation_conflict",  # two automations command the same charger, or one commands the wrong one
    "meter_settings",  # a setting of what a meter includes does not fit what it shows
    "fuse_exceeded",  # the house and the cars draw more than the main fuse that is set
    "history_failed",  # the history and what was learned are not saved
)
# seconds a problem must hold before it counts, and be gone before it is over
DELAY = (300.0, 300.0)
DELAYS: dict[str, tuple[float, float]] = {
    "start_failed": (0.0, 0.0),  # (told at once; coordinator/problems.py lets it go when a plan gets through or plan_failed takes over)
    "charger_fault": (600.0, 300.0),  # (a charger that is being restarted, or a plug that is put in again)
    "prices_missing": (1800.0, 300.0),  # (right after a start the price sensors may come later than the first plan)
    "sell_prices_missing": (1800.0, 300.0),
    "fuse_no_measurement": (600.0, 300.0),
}
# a problem from before a restart that nobody has judged since is dropped after this long (the last source to answer is a check an
# hour after the start)
RESTORE_WAIT = 4500.0
# and one that was saved longer ago than this is not the same one any more
RESTORE_MAX_AGE = 86400.0


@dataclass
class Problem:
    since: float  # when it was first seen (epoch seconds)
    shown: bool = False
    gone_since: float | None = None
    restored: bool = False  # from before the restart, not seen again yet
    held: float = 0.0  # how long one that was not shown had lasted before the restart


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def any_of(answers: list[bool | None]) -> bool | None:
    """One answer of several sources for the same problem: one that holds is enough, and "it is fine" needs all of them."""
    if True in answers:
        return True
    return None if None in answers else False


class ProblemList:
    """The problems of one entry. The times are epoch seconds, given by the caller."""

    def __init__(self) -> None:
        self._found: dict[str, Problem] = {}
        self._settled = False  # the list has been known once since the start
        self._restored_at = 0.0

    def report(self, key: str, active: bool | None, now: float) -> None:
        """What a source says about a problem: True, False or None (not judged: it neither begins nor ends)."""
        if key not in PROBLEMS:
            return
        problem = self._found.get(key)
        if active is None:
            if problem is not None:
                problem.gone_since = None  # only an unbroken "it is fine" ends it
        elif active:
            if problem is None:
                problem = self._found[key] = Problem(since=now)
            elif problem.restored and not problem.shown:
                problem.since = now - problem.held  # it goes on from there
            problem.gone_since, problem.restored = None, False
        elif problem is not None:
            problem.restored = False
            if problem.shown:
                problem.gone_since = now if problem.gone_since is None else problem.gone_since
            else:
                del self._found[key]  # it never counted

    def forget(self, key: str) -> None:
        """Another problem says it now, and nobody judges this one any more."""
        self._found.pop(key, None)

    def evaluate(self, now: float, judged: bool) -> None:
        """Let the delays pass. judged: every source has been asked since the start."""
        for key, problem in list(self._found.items()):
            before, after = DELAYS.get(key, DELAY)
            if problem.restored:
                if now - self._restored_at >= RESTORE_WAIT:
                    del self._found[key]
            elif not problem.shown:
                problem.shown = now - problem.since >= before
            elif problem.gone_since is not None and now - problem.gone_since >= after:
                del self._found[key]
        self._settled = self._settled or (judged and all(problem.shown for problem in self._found.values()))

    @property
    def shown(self) -> list[tuple[str, float]]:
        """(key, since) of the problems that count now, the oldest first."""
        found = [(key, problem.since) for key, problem in self._found.items() if problem.shown]
        return sorted(found, key=lambda item: (item[1], PROBLEMS.index(item[0])))

    @property
    def state(self) -> bool | None:
        """True: something needs attention, False: nothing does, None: that is not known yet."""
        if self.shown:
            return True
        return False if self._settled else None

    def as_dict(self, now: float) -> dict[str, Any]:
        """What is kept over a restart: the problems that are shown with their time, and how long the ones that wait have lasted."""
        return {
            "saved": now,
            "problems": {key: problem.since for key, problem in self._found.items() if problem.shown and problem.gone_since is None},
            "waiting": {key: problem.held if problem.restored else now - problem.since for key, problem in self._found.items() if not problem.shown},
        }

    def restore(self, data: Any, now: float) -> None:
        """What was known before the restart. Anything malformed or too old is dropped; what is seen already gets the earlier time."""
        saved = _number(data.get("saved")) if isinstance(data, dict) else None
        problems = data.get("problems") if isinstance(data, dict) else None
        if saved is None or not isinstance(problems, dict) or not 0.0 <= now - saved <= RESTORE_MAX_AGE:
            return
        self._restored_at = now
        for key, value in problems.items():
            since = _number(value)
            if key not in PROBLEMS or since is None or since > now:
                continue
            if (known := self._found.get(key)) is not None:
                known.since, known.shown = min(known.since, since), True
            else:
                self._found[key] = Problem(since=since, shown=True, restored=True)
        waiting = data.get("waiting")
        for key, value in waiting.items() if isinstance(waiting, dict) else ():
            held = _number(value)
            if key not in PROBLEMS or held is None or held < 0.0:
                continue
            if (known := self._found.get(key)) is None:
                self._found[key] = Problem(since=now, restored=True, held=held)
            elif not known.shown:
                known.since -= held


class Silence:
    """Since when each sensor has given nothing. Home Assistant starts last_changed again at every restart, so the time is kept over one;
    the time nothing ran is not counted. The times are epoch seconds."""

    def __init__(self) -> None:
        self._since: dict[str, float] = {}

    def heard(self, entity_id: str) -> None:
        """It gives something (or is no longer asked about)."""
        self._since.pop(entity_id, None)

    def silent(self, entity_id: str, changed: float, now: float) -> float:
        """It gives nothing now; for how long (seconds). changed: when its state last changed."""
        self._since[entity_id] = min(self._since.get(entity_id, changed), changed)
        return now - self._since[entity_id]

    def only(self, entity_ids: set[str]) -> None:
        """Forget the sensors that are not used any more."""
        self._since = {entity_id: since for entity_id, since in self._since.items() if entity_id in entity_ids}

    def as_dict(self) -> dict[str, float]:
        return dict(self._since)

    def restore(self, data: Any, saved: Any, now: float) -> None:
        """data: as_dict() from before the restart, saved: when that was."""
        saved = _number(saved)
        if saved is None or not isinstance(data, dict) or not 0.0 <= now - saved <= RESTORE_MAX_AGE:
            return
        for entity_id, value in data.items():
            since = _number(value)
            if isinstance(entity_id, str) and since is not None and since <= saved:
                since += now - saved
                self._since[entity_id] = min(self._since.get(entity_id, since), since)


def listed(problems: list[tuple[str, float]], text, tz: datetime.tzinfo) -> list[dict[str, str]]:
    """The attribute `problems`: [{"key", "text", "since"}], the time with its offset."""
    return [
        {"key": key, "text": text(f"ui.problem.{key}"), "since": datetime.datetime.fromtimestamp(since, tz).isoformat(timespec="minutes")}
        for key, since in problems
    ]
