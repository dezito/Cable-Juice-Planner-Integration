"""Ready at departure: why something was missing, and the level the car came home with.

Nothing here changes a plan or a charging decision: it only looks at what was planned, asked for and measured.

The watch (`departure_watch` in the analysis database, so a restart in the night keeps it) belongs to one connection (the plug-in)
and one departure. Every plan looks at the interval since the look before it, while the car is below the level it is judged on,
and adds up the energy it did not get, by cause. At the departure a cause counts only when it explains at least half of what is
missing. When several do, the first of this order is the reason:

1. late     not plugged in, or so late that full power all the time could not reach the level
2. stopped  the charger or the car took no power although current was offered
3. early    unplugged before the departure while the plan still had charging left. Only what the car could be expected to get in that
            time counts: at the share of the offered power it took last, so nothing after a stop
4. site     the load balancing (main fuse) gave less current than was asked for
5. slow     charging, but well below the power that was offered
6. plan     the plan said itself that it could not reach the requirement (departure_shortfall, the kWh per charge limit)
7. unknown  none of them is shown by what was measured. Never a guess

"Too few hours" also follows from everything that went wrong before it. It is the plan's own only while the whole connection was
measured and nothing was lost: after a gap (Home Assistant was off, a power or level that could not be read, a level that stands still
while the car takes energy) only what the plan had said before the gap counts.

What a departure is judged on (departure_aim): Foresighted and Weekly on the requirement alone (the plan's target may be higher, and
missing it is no fault), Smart also on the max recommended level it promises, Always charge like Smart (it promises the same level,
only at once), Do not charge on nothing: nothing is missing that the user asked for.

The level at homecoming is the car's own, read when it is plugged in at home for the first time after the departure. It stays empty
when it cannot be trusted: no live level, no sign that the car has reported since it came home, or charged on the way. A car that was
ready and came home below the daily minimum has the reason "used": it drove further or used more than expected, no charging fault. Never
in the place of a charging reason, and not with a trip before the homecoming: the requirement is the work day's alone.
"""
from __future__ import annotations

import datetime
import math

from ...const import (
    CHARGER_CHARGING_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGER_READY_STATUS,
    CHARGING_METHOD_ALWAYS,
    CHARGING_METHOD_OFF,
    CHARGING_METHOD_SMART,
    CHARGING_METHODS,
    DEFAULT_CHARGING_METHOD,
    MIN_SHORTFALL_PERCENT,
)
from ...utils.helpers import reset_datetime
from ..control.readiness import PLUGGED_UNKNOWN_IDLE_W, REASON_KWH, REASON_LIMIT, SLOW_RATIO, WORK

WATCH_KEY = "departure_watch"

LATE = "late"
EARLY = "early"
STOPPED = "stopped"
SITE = "site"
SLOW = "slow"
PLAN = "plan"
UNKNOWN = "unknown"
USED = "used"

# the tolerances of `met` and `target_met` (storage.py)
MET_TOLERANCE = 0.5
TARGET_TOLERANCE = 1.0
# the night before a departure: what happened earlier says nothing about it
WATCH_HOURS = 24
# a plug-in this long before the departure is never "too late": with a need that size the plan is what fell short
LATE_HOURS = 12
# unplugged within this long before the departure and not in again: left early. Earlier than that it was not plugged in for it
EARLY_HOURS = 3
# unplugged and in again within this long is the same connection (the car was moved)
REPLUG_MINUTES = 30
# a cause must explain this share of what is missing
EXPLAINS = 0.5
# lost energy that is too small to say that something went wrong before the plan fell short
NOTICEABLE_KWH = 0.5
# the analysis database is saved again when this much more was lost (it is saved every hour anyway)
SAVE_KWH = 1.0
# the departure is judged later than this (Home Assistant was off): the level is not the one the car left with
JUDGE_MINUTES = 30
# the car's report may be this long before the plug-in (it reports when it is parked): it cannot have driven far since. The report is
# the car's own time, or without one the last change of its level
HOME_REPORT_MINUTES = 5
# the level has not moved although the car took this much: it is not reported while it charges
LEVEL_STILL_PERCENT = 5.0
# the charging that has begun when the plug-in is seen adds nothing that matters in this long
HOME_CHARGED_MINUTES = 3
# a rise of the level on the way is a charge
AWAY_CHARGE_PERCENT = 2.0

_KWH_KEYS = (STOPPED, SITE, SLOW)
# the rest of the watch. gap: something was not measured. share: of the offered power the car took last. level and taken: the last level,
# and the kWh taken since it changed
_TIME_KEYS = ("from", "seen", "out", "low", "level")
_NUMBER_KEYS = (*_KWH_KEYS, PLAN, "left", "share", "taken")


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def clean_watch(saved) -> dict | None:
    """The stored watch, None when it is not one: a broken value must not become a reason."""
    if not isinstance(saved, dict) or not isinstance(saved.get("date"), str):
        return None
    if any(saved.get(key) is not None and not _finite(saved[key]) for key in _TIME_KEYS):
        return None
    if any(not _finite(saved.get(key)) or saved[key] < 0.0 for key in _NUMBER_KEYS) or not isinstance(saved.get("gap"), bool):
        return None
    return {key: saved.get(key) for key in ("date", "gap", *_TIME_KEYS, *_NUMBER_KEYS)}


class AnalysisDepartures:
    """Why a departure was not ready, and the level at homecoming."""

    # the current since the last look (kW asked for and given), kept in memory only: a gap is not known, and explains nothing
    _departure_current: tuple[float, float, float] | None = None
    _departure_energy: tuple[float, float] = (0.0, 0.0)
    _departure_saved_kwh = 0.0

    # ------------------------------------------------------------------ #
    # what a departure is judged on
    # ------------------------------------------------------------------ #

    def chosen_charging_method(self) -> str:
        """The method the user chose (charging_method() says Do not charge while a guest is on the charger)."""
        method = self._snap.settings.get("charging_method")
        return method if method in CHARGING_METHODS else DEFAULT_CHARGING_METHOD

    def departure_aim(self, method: str, plan_day: dict, required: float) -> float | None:
        """The level the departure is judged on, None when nothing is (Do not charge)."""
        if method == CHARGING_METHOD_OFF:
            return None
        if method not in (CHARGING_METHOD_SMART, CHARGING_METHOD_ALWAYS):
            return required
        aim = self.get_max_recommended_charge_limit_battery_level()
        if method == CHARGING_METHOD_SMART and plan_day.get("trip"):  # the planner's own target (planner/future/smart.py)
            aim = max(aim, float(plan_day.get("trip_battery_level_needed", 0.0)) + float(plan_day.get("trip_battery_level_above_max", 0.0)))
        return round(min(aim, 100.0), 1)

    def departure_judged_on(self, plan_day: dict, required: float) -> dict:
        """What is stored with the pending departure, so an old row is never judged by a method chosen later."""
        method = self.chosen_charging_method()
        trip, homecoming = plan_day.get("trip_goto"), plan_day.get("work_homecoming")
        after_work = isinstance(trip, datetime.datetime) and isinstance(homecoming, datetime.datetime) and trip > homecoming
        return {
            "method": method, "min": round(float(self.get_min_daily_battery_level()), 1), "aim": self.departure_aim(method, plan_day, required),
            "trip": bool(plan_day.get("trip")) and not after_work,
        }

    # ------------------------------------------------------------------ #
    # the connections at home
    # ------------------------------------------------------------------ #

    def _departure_connections(self) -> list[list]:
        """[start, end or None] of the connections at home, a short unplug counted as the same one."""
        found: list[list] = []
        for window in (getattr(self, "economy_db", None) or {}).get("windows") or []:
            if not isinstance(window, dict) or not _finite(window.get("start")):
                continue
            end = window.get("end") if _finite(window.get("end")) else None
            if found and found[-1][1] is not None and window["start"] - found[-1][1] < REPLUG_MINUTES * 60:
                found[-1][1] = end
            else:
                found.append([window["start"], end])
        return found

    # ------------------------------------------------------------------ #
    # the watch before a departure
    # ------------------------------------------------------------------ #

    def departure_note_current(self) -> None:
        """Every time the current is set (control/actions.py): the energy asked for and given until now, so a limit of the load
        balancing between two plans counts for the minutes it lasted."""
        if self._snap is None or self._snap.tz is None:
            return
        if self._charger_hold is not None:
            # the test of the automation sets the current, not the plan
            self._departure_current, self._departure_energy = None, (0.0, 0.0)
            return
        now = self._analysis_ts()
        if self._departure_current is not None:
            since, asked, given = self._departure_current
            hours = (now - since) / 3600
            if hours > 0.0:
                self._departure_energy = (self._departure_energy[0] + asked * hours, self._departure_energy[1] + given * hours)
        volt = float(self.config["charger"]["power_voltage"]) / 1000
        given = sum(self.current_charging_amps) * volt
        asked = max(sum(self.requested_charger_amps) * volt, given) if self.site_active() else given
        if self.restarting_charger:
            # the stop is the restart's: the charger did not start on the plan's current
            asked = given = max(asked, float(self.max_kwh_charging))
        self._departure_current = (now, asked, given)

    def _departure_ahead(self) -> tuple[dict, datetime.datetime] | None:
        """The plan day and the time of the next work plan departure, the coming WATCH_HOURS."""
        plan = getattr(self, "charging_plan", None)
        now = self.now()
        ahead = []
        for plan_day in plan.values() if isinstance(plan, dict) else ():
            if not isinstance(plan_day, dict) or not plan_day.get("workday"):
                continue
            departure = plan_day.get("work_departure") or plan_day.get("work_goto")
            if isinstance(departure, datetime.datetime) and now < departure.replace(tzinfo=None) <= now + datetime.timedelta(hours=WATCH_HOURS):
                ahead.append((departure, plan_day))
        if not ahead:
            return None
        departure, plan_day = min(ahead, key=lambda item: item[0])
        return plan_day, departure

    def departure_watch(self) -> None:
        """Every plan: look at the time since the last look."""
        self.departure_note_current()
        asked, given = self._departure_energy
        self._departure_energy = (0.0, 0.0)
        ahead = self._departure_ahead()
        if ahead is None or self.charger_guest() or self.charger_elsewhere():
            return
        plan_day, departure = ahead
        now = self._analysis_ts()
        date = departure.date().isoformat()
        watch = self.analysis_db.get(WATCH_KEY)
        connections = self._departure_connections()
        start = connections[-1][0] if connections and connections[-1][1] is None else None
        plugged = self.charger_plugged
        if watch is None or watch["date"] != date or (plugged is not False and watch["from"] != start):
            watch = {"date": date, "gap": False, **dict.fromkeys(_TIME_KEYS), **dict.fromkeys(_NUMBER_KEYS, 0.0), "share": 1.0}
            if plugged is not False:
                watch["from"] = start
                # plugged in before the first look at it (Home Assistant was off), or not known when
                watch["gap"] = start is None or now - max(start, self._analysis_ts(departure) - WATCH_HOURS * 3600) > self._departure_look_seconds()
            self.analysis_db[WATCH_KEY] = watch
            self._departure_saved_kwh = 0.0
            self.mark_dirty("analysis")
        if plugged is False:
            watch["out"] = now  # nothing to look at, and what was seen before the unplug is kept
            return
        seen, watch["seen"], watch["out"] = watch["seen"], now, None
        aim = self.departure_aim(self.chosen_charging_method(), plan_day, round(float(plan_day.get("work_battery_level_needed", 0.0)) + self.get_min_daily_battery_level(), 1))
        level = self.battery_level(real=True, unknown=None)
        gap = watch["gap"]
        if level is None:
            watch["gap"] = True
            return
        if watch["low"] is None or level < watch["low"]:
            watch["low"] = round(level, 1)
        if level != watch["level"]:
            watch.update(level=level, taken=0.0)
        if aim is None or level >= aim - MET_TOLERANCE:
            # the level was reached: what went wrong on the way there did not matter
            watch.update({**dict.fromkeys(_KWH_KEYS, 0.0), PLAN: 0.0, "gap": False, "share": 1.0})
            self._departure_saved_kwh = 0.0
        else:
            if seen is not None:
                if 0.0 < now - seen <= self._departure_look_seconds():
                    self._departure_lost_energy(watch, seen, now, asked, given, level, aim)
                elif now != seen:
                    watch["gap"] = True
            if self.kwh_to_percentage(watch["taken"], include_charging_loss=True) > LEVEL_STILL_PERCENT:
                watch["gap"] = True
            self._departure_plan_shortfall(watch, plan_day)
        watch["left"] = round(self._departure_kwh_left(departure, level, aim, watch["share"]), 2)
        lost = sum(watch[key] for key in _KWH_KEYS)
        if lost >= self._departure_saved_kwh + SAVE_KWH or watch["gap"] and not gap:
            self._departure_saved_kwh = lost
            self.mark_dirty("analysis")

    def _departure_look_seconds(self) -> float:
        """Longer between two looks is a gap: what happened in it is not known."""
        return max(3 * self.config["cron_interval"], 20) * 60.0

    def _departure_kwh_left(self, departure: datetime.datetime, level: float, aim: float | None, share: float) -> float:
        """The kWh the car could still be expected to get before the departure: the plan's, or with Always charge all the time there is,
        at the share of the offered power it took last."""
        power = self.max_kwh_charging * share
        now = self.now().replace(tzinfo=None)
        departure = departure.replace(tzinfo=None)
        if self.chosen_charging_method() == CHARGING_METHOD_ALWAYS:
            if aim is None or self.charger_action != "charge":
                return 0.0
            hours = max((self._analysis_ts(departure) - self._analysis_ts()) / 3600, 0.0)
            return min(self.percentage_to_kwh(max(aim - level, 0.0), include_charging_loss=True), power * hours)
        kwh = 0.0
        for timestamp, hour in (getattr(self, "charge_hours", None) or {}).items():
            if not isinstance(timestamp, datetime.datetime) or not isinstance(hour, dict) or not timestamp.replace(tzinfo=None) < departure:
                continue
            booked = hour.get("kWh")
            if not _finite(booked) or booked <= 0.0:
                continue
            start = timestamp.replace(tzinfo=None)
            left = (min(self.price_period_end(timestamp).replace(tzinfo=None), departure) - max(start, now)).total_seconds() / 3600
            kwh += min(booked, power * max(left, 0.0))
        return kwh

    def _departure_lost_energy(self, watch: dict, seen: float, now: float, asked: float, given: float, level: float, aim: float) -> None:
        """The energy of the interval that the car did not get, by cause."""
        limit = self._published_limit()
        if asked <= 0.0 or (limit is not None and level >= min(aim, limit) - MIN_SHORTFALL_PERCENT):
            return  # nothing was asked for, or the car is done at the limit it was asked to stop at: nothing is lost
        watch[SITE] = round(watch[SITE] + max(asked - given, 0.0), 3)
        if given <= 0.0:
            watch["share"] = 0.0
            return
        hours = (now - seen) / 3600
        charger = self.config["charger"]["entity_ids"]
        power_id = charger["charger_power_entity_id"]
        average = None
        if self.is_entity_configured(power_id) and self._charger_power_readable(power_id):
            average = self.history.get_average_value(power_id, self._analysis_local(seen), self._analysis_local(now), convert_to="W", error_state=None)
        status = self.get_state(charger["status_entity_id"], try_history=False, error_state="unavailable") if self.is_entity_configured(charger["status_entity_id"]) else None
        if average is None:
            # only the status is left to tell, and a charger that says it charges may still be slow: then nothing is known
            if status in CHARGER_COMPLETED_STATUS + CHARGER_READY_STATUS + ("error",):
                watch[STOPPED] = round(watch[STOPPED] + given, 3)
                watch["share"] = 0.0
            else:
                watch["gap"] = True
            return
        taken = abs(float(average)) / 1000 * hours
        watch["taken"] = round(watch["taken"] + taken, 3)
        if abs(float(average)) < PLUGGED_UNKNOWN_IDLE_W:
            watch[STOPPED] = round(watch[STOPPED] + max(given - taken, 0.0), 3)
            watch["share"] = 0.0
            return
        watch["share"] = round(min(taken / asked, 1.0), 3)
        # the power the plan counts on at this level (the learned charging curve), at most what was given
        planned = min(given, self.planning_kw_capacity(self.current_hour(), level, min(level + 1.0, 100.0), given / hours) * hours)
        if status in CHARGER_CHARGING_STATUS and taken < SLOW_RATIO * planned:
            watch[SLOW] = round(watch[SLOW] + planned - taken, 3)

    def _departure_plan_shortfall(self, watch: dict, plan_day: dict) -> None:
        """What the plan said itself that it could not reach, in percent."""
        shortfall = plan_day.get("departure_shortfall")
        if not isinstance(shortfall, dict) or shortfall.get("kind") != WORK or shortfall.get("house_unknown"):
            shortfall = {}
        missing = max(float(shortfall.get("missing") or 0.0), float(shortfall.get("over") or 0.0))
        if self.kwh_per_charge_reached():
            watch[PLAN] = 100.0  # nothing more is charged on this connection
        elif shortfall.get("reason") in (REASON_LIMIT, REASON_KWH):
            watch[PLAN] = round(missing, 1)
        elif not watch["gap"] and sum(watch[key] for key in _KWH_KEYS) < NOTICEABLE_KWH:
            # too few hours: only the plan's own while nothing has gone wrong. Afterwards the hours are short because of that
            watch[PLAN] = round(missing, 1)
        else:
            watch[PLAN] = min(watch[PLAN], round(missing, 1))  # at most what it said before that

    # ------------------------------------------------------------------ #
    # the reason
    # ------------------------------------------------------------------ #

    def departure_reason(self, entry: dict, level_known: bool) -> str | None:
        """Why the departure was missing something; None when nothing was. The watch ends here."""
        watch = self.analysis_db.pop(WATCH_KEY, None)
        aim = entry.get("aim")
        if not _finite(aim):
            return None
        below_target = entry["method"] in (CHARGING_METHOD_SMART, CHARGING_METHOD_ALWAYS) and entry["level"] < aim - TARGET_TOLERANCE
        if entry["met"] and not below_target:
            return None
        departure = entry["departure"]
        if not level_known or self._analysis_ts() - departure > JUDGE_MINUTES * 60:
            return UNKNOWN
        if watch is None or watch["date"] != entry["date"]:
            return UNKNOWN
        aim = max(aim, entry["required"]) if not entry["met"] else aim
        missing_percent = aim - entry["level"]
        missing = self.percentage_to_kwh(missing_percent, include_charging_loss=True)
        before = [connection for connection in self._departure_connections() if connection[0] < departure]
        last = before[-1] if before else None
        if self._departure_late(watch, last, departure, aim, missing):
            return LATE
        if watch[STOPPED] >= EXPLAINS * missing:
            return STOPPED
        if last is not None and last[1] is not None and watch["from"] == last[0] and departure - EARLY_HOURS * 3600 < last[1] < departure and watch["left"] >= EXPLAINS * missing:
            return EARLY
        for key in (SITE, SLOW):
            if watch[key] >= EXPLAINS * missing:
                return key
        return PLAN if watch[PLAN] >= EXPLAINS * missing_percent else UNKNOWN

    def _departure_late(self, watch: dict, last: list | None, departure: float, aim: float, missing: float) -> bool:
        if last is None:
            return False  # no plug-in was ever seen: not known
        start, end = last
        if watch["out"] is not None and end is not None and end <= departure - EARLY_HOURS * 3600:
            return watch["out"] >= departure - 3600  # seen unplugged up to the departure
        if watch["from"] != start or watch["low"] is None or start < departure - LATE_HOURS * 3600:
            return False
        possible = self.max_kwh_charging * (departure - start) / 3600
        return self.kwh_needed_for_charging(aim, watch["low"]) - possible >= EXPLAINS * missing

    # ------------------------------------------------------------------ #
    # the level at homecoming
    # ------------------------------------------------------------------ #

    def departure_homecoming(self) -> None:
        """After the plug-in (control/events.py) and at the plans of the first half hour: the level the car came home with. A later
        report of the same homecoming replaces it, for a car that reports late, until the charging has begun."""
        departures = self.analysis_db["departures"]
        entry = departures[-1] if departures else None
        if not self.is_ev_configured() or not isinstance(entry, dict) or not _finite(entry.get("min")):
            return  # (an older row has no daily minimum: it stays as it was)
        if self.charger_plugged is not True or self.charger_guest() or self.charger_elsewhere() or not self.is_ev_home():
            return
        now, departure = self._analysis_ts(), entry["departure"]
        connections = self._departure_connections()
        after = [index for index, connection in enumerate(connections) if connection[0] > departure]
        if not after or after[0] != len(connections) - 1 or connections[-1][1] is not None:
            return  # not come home yet, or it was home before this
        plugged_in = connections[-1][0]
        pending = self.analysis_db.get("pending_departure")
        if pending and plugged_in >= pending["departure"]:
            return  # the next departure is over too: this homecoming is not this row's
        if not 0.0 <= now - plugged_in <= REPLUG_MINUTES * 60 or self._departure_charging_begun(plugged_in, now):
            return
        left = max(connections[-2][1] or departure, departure - EARLY_HOURS * 3600) if len(connections) > 1 else departure
        level = self._departure_level_at_home(plugged_in, now)
        if level is None or level > entry["level"] + 1.0 or self._departure_charged_away(left, now):
            return
        minimum = entry.get("home_min") if _finite(entry.get("home_min")) else round(float(self.get_min_daily_battery_level()), 1)
        if entry.get("home") == level and entry.get("home_min") == minimum:
            return
        entry.update(home=level, home_min=minimum)
        # never in the place of a charging reason
        more = entry["level"] - level > entry["required"] - entry["min"] + MET_TOLERANCE
        if entry["met"] and entry.get("reason") is None and level < minimum - MET_TOLERANCE and more and not self._departure_with_trip(entry, plugged_in):
            entry["reason"] = USED
        self.mark_dirty("analysis")
        self.publish_analysis()

    def _departure_with_trip(self, entry: dict, plugged_in: float) -> bool:
        """A trip was planned before the homecoming: its driving is not in the requirement of the work day."""
        if entry.get("trip"):
            return True
        trips = set(self.trip_days)  # the trips that have started, also after their settings are reset
        moment = self.get_trip_date_time()
        if isinstance(moment, datetime.datetime) and moment != reset_datetime() and self._analysis_ts(moment) <= plugged_in:
            trips.add(moment.date().isoformat())
        return any(entry["date"] <= date <= self._analysis_local(plugged_in).date().isoformat() for date in trips)

    def _departure_charging_begun(self, plugged_in: float, now: float) -> bool:
        """The charging has begun (the first minutes of it do not count)."""
        if now - plugged_in <= HOME_CHARGED_MINUTES * 60:
            return False
        status_id = self.config["charger"]["entity_ids"]["status_entity_id"]
        statuses = self.history.get_values(status_id, self._analysis_local(plugged_in), self._analysis_local(now), error_state=[])
        status = self.get_state(status_id, try_history=False, error_state="unavailable")
        return any(value in CHARGER_CHARGING_STATUS for value in [*statuses, status]) or self._charger_power_idle() is False

    def _departure_level_at_home(self, plugged_in: float, now: float) -> float | None:
        """The car's level now, when the car has reported since it came home. Without that a later look may have it, until the charging
        begins: a level from the drive hides how far down the car was."""
        entity_id = self.config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"]
        level = self.get_state(entity_id, try_history=False, float_type=True, error_state=None)
        if not _finite(level) or not 0.0 <= level <= 100.0:
            return None
        update_id = self.config["ev_car"]["entity_ids"]["last_update_entity_id"]
        reported = self._car_report_minutes() if self.is_entity_configured(update_id) else self._level_change_minutes(entity_id)
        if reported is None or now - reported * 60 < plugged_in - HOME_REPORT_MINUTES * 60:
            return None
        return round(float(level), 1)

    def _departure_charged_away(self, left: float, now: float) -> bool:
        """It charged between the unplug (left) and the homecoming, or that cannot be told."""
        for session in self.public_charging_sessions:
            ended = session.get("timestamp")
            if "end_battery_level" not in session or not isinstance(ended, datetime.datetime) or self._analysis_ts(ended) > left:
                return True
        for moment, charge in self.charging_history_db.items():
            if not isinstance(moment, datetime.datetime) or not isinstance(charge, dict) or self._analysis_ts(moment) <= left:
                continue
            if "public_charging" in str(charge.get("charging_type", "")) or (_finite(charge.get("kWh_from_public")) and charge["kWh_from_public"] > 0.0):
                return True
        rows = self.history.buffers.get(self.config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"]) or []
        if not rows or rows[0][0] > left:
            return True  # the drive is not in the history: a charge on the way would not be seen
        lowest = None
        for timestamp, value in rows:
            try:
                level = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(level) or timestamp > now:
                continue
            if timestamp <= left or lowest is None:
                lowest = level  # the last one before it left
                continue
            if level - lowest >= AWAY_CHARGE_PERCENT:
                return True
            lowest = min(lowest, level)
        return False
