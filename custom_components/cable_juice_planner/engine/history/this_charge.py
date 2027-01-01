"""The charge going on, or the last one: ``sensor.<prefix>_this_charge`` (kWh) and its attributes.

Nothing is counted here. It is the sum of the entries of the charging history that belong to one charge, and the session that is
open is calculated as it would be booked now (``session_amounts``, combine.py), so the numbers are those of the history when the
charge ends. The hourly recalculation and a charge booked late change both alike.

A charge starts with the first energy booked after the cable was plugged in. It goes on over every pause (the plan waits for a cheaper
hour, the sun is gone, the load balancing stops it, midnight, a restart), and ends

- when the cable is unplugged (below), or the car loses a shared charger to another car, or
- when nothing was charged for ``CHARGE_GAP_HOURS`` with the cable still in: what is charged after that is a new charge, or
- when a guest's charging follows the car's own, or the other way round.

``status``: ``charging``, ``waiting`` (a pause) or ``finished``. A car that is done with the cable in, with nothing more planned within
``CHARGE_GAP_HOURS``, is finished too; if it charges again before the gap has passed, the same charge goes on. Away from home and
unplugged the last charge stays, as finished. ``unknown``: there is none, or the charge that goes on can't be read.

The unplug is the charger's own status (``track_charger_plugged``). Some chargers never say it for sure (OCPP ``Available``, go-e
``idle``: control/events.py does not take them for an unplug), so while the status does not say that a car is plugged in,
``_look_for_an_unplug`` also takes

- the cable or the charge port, of the charger or the car, that went from plugged in to unplugged, and
- the location of the car, when it says that the car is not at home and the charger shows a state that is known.

Not the odometer: it can be read late, so a new number comes in the middle of a charge too. Without any of them two charges less than
``CHARGE_GAP_HOURS`` apart are one.

Not known, and not guessed: right after the update to the version with this sensor, the unplugs are the ends of the measured
connections, without the meter at them, so two charges in one clock hour are shown as one until the next charge. And the history
stores local times without their offset: in the hour that is repeated when the clocks go back, every time is read as the first
of the two, so a start or an end in it can be an hour too early, and an unplug in it can come before the charge it ended, which
then goes on as with the cable in. The kWh and the money of the entries are right.

What is not known is never 0: kWh without a price are told apart (``kwh_without_price``) and are not in the price per kWh, and a
meter that can't be read gives the last numbers with ``incomplete``.
"""
from __future__ import annotations

import datetime
import logging
import math

from ...const import (
    CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS, CHARGER_NOT_READY_STATUS, CHARGER_PLUGGED_UNKNOWN_STATUS, CHARGER_READY_STATUS,
    ENTITY_UNAVAILABLE_STATES, EV_PLUGGED_STATES, EV_UNPLUGGED_STATES,
)
from ...utils.history_csv import end_time

_LOGGER = logging.getLogger(__name__)

KEY = "this_charge"
CHARGING, WAITING, FINISHED = "charging", "waiting", "finished"
# longer than the pause between two cheap stretches of one night and day, shorter than from one day's sun to the next
CHARGE_GAP_HOURS = 12
BREAKS_KEPT = 10  # unplugs. Those without a charge between them are dropped first, so never the one that ended a charge before
# an open session with no more than this is removed from the history when it ends (combine.py)
MIN_KWH = 0.1
# less than this is what the rounding of the entries leaves
ROUNDING_KWH = 0.01
AMOUNTS = ("kwh", "unpriced", "cost", "solar", "powerwall", "percentage")


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def split_at(parts: list[dict], breaks: list) -> list[dict]:
    """A part that spans an unplug (two charges in one clock hour become one entry, recalculate.py) as one part before it and one
    after it, by the meter at the unplug. Without that meter it stays whole."""
    for at, meter in breaks:
        split = []
        for part in parts:
            begin, end = part["meters"]
            if not (part["start"] < at < part["end"] and all(_finite(value) for value in (meter, begin, end)) and begin <= meter <= end and begin < end):
                split.append(part)
                continue
            share = (meter - begin) / (end - begin)
            split.append({**part, **{key: part[key] * share for key in AMOUNTS}, "end": at, "meters": (begin, meter)})
            split.append({**part, **{key: part[key] * (1.0 - share) for key in AMOUNTS}, "start": at, "meters": (meter, end)})
        parts = split
    return [part for part in parts if part["kwh"] > 0.0]


def newest_charge(parts: list[dict], breaks: list) -> list[dict]:
    """The parts of the newest charge, the newest first."""
    charge: list[dict] = []
    for part in sorted(parts, key=lambda item: item["start"], reverse=True):
        if charge:
            newer = charge[-1]
            unplugged = any(part["start"] < at <= newer["start"] for at, _meter in breaks)
            if unplugged or part["guest"] != newer["guest"] or newer["start"] - part["end"] >= CHARGE_GAP_HOURS * 3600:
                break
        charge.append(part)
    return charge


class HistoryThisCharge:
    """Publishes the charge going on."""

    # [[timestamp, the charger's kWh meter then or None], ...]: the unplugs, the oldest first. Runtime state
    charge_breaks: list | None = None
    # the cable as its sensors last showed it, None: not seen. Runtime state
    charge_cable_in: bool | None = None
    charge_left: bool = False  # an unplug the charger's status did not tell is noted, and nothing is plugged in since. Runtime state
    _open_part: dict | None = None  # the open session as it was last read, in memory
    _plan_seen: tuple | None = None  # (the planned hours, when they were first seen), in memory

    def charge_breaks_state(self) -> list:
        return [list(item) for item in self.charge_breaks or []]

    def charge_breaks_load(self, stored) -> None:
        """Restore the unplugs. None that can be read: those of the measured connections count (_charge_breaks)."""
        valid = [
            [float(item[0]), float(item[1]) if _finite(item[1]) else None]
            for item in (stored if isinstance(stored, list) else [])
            if isinstance(item, (list, tuple)) and len(item) == 2 and _finite(item[0])
        ]
        self.charge_breaks = sorted(valid, key=lambda item: item[0])[-BREAKS_KEPT:] or None

    def note_charge_break(self) -> None:
        """The cable was unplugged, or another car has the charger: what is charged from now on is another charge."""
        # (a shared charger another car is on: its meter is not this car's)
        meter = None if self._snap.charger_away else self._charger_meter()
        now = self._economy_ts(self.now())
        breaks = [*self._charge_breaks(), [now, meter]]
        if len(breaks) > BREAKS_KEPT:
            parts = self._booked_parts(now)
            if self._open_part is not None:
                parts.append(self._open_part)
            parts = split_at(parts, breaks)
            kept = breaks[:1]
            for item in breaks[1:-1]:  # (what was charged before the last one may not be booked yet)
                if any(kept[-1][0] <= part["start"] < item[0] for part in parts):
                    kept.append(item)
            breaks = [*kept, breaks[-1]][-BREAKS_KEPT:]
        self.charge_breaks = breaks
        self.mark_dirty("runtime")

    def _charge_breaks(self) -> list:
        if self.charge_breaks:
            return self.charge_breaks
        windows = self.economy_db.get("windows") or []  # before the first unplug seen (an update from an earlier version)
        return [[window["end"], None] for window in windows if isinstance(window, dict) and _finite(window.get("end"))]

    def _look_for_an_unplug(self) -> None:
        """Note an unplug the charger's status did not tell, from the cable, the charge port or the location of the car. Nothing that
        contradicts a charger that shows a car plugged in."""
        if self._snap.charger_away:  # another car's
            self._set_cable(None, False)
            return
        guest = self.charger_guest()
        cable = self._cable_state(guest)
        charger_id = self.config["charger"]["entity_ids"]["status_entity_id"]
        status = self.get_state(charger_id, try_history=False, error_state=None) if self.is_entity_configured(charger_id) else None
        if status in CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS:
            # (a cable that says unplugged is looked at again: the charger may only be slower to tell)
            self._set_cable(cable or self.charge_cable_in, False)
            return
        pulled = cable is False and self.charge_cable_in is True
        # one wrong position must not end a charge, so the location counts only with a known status that shows no car
        away = not guest and cable is not True and status not in ENTITY_UNAVAILABLE_STATES and self._location_is_away()
        if pulled or (away and not self.charge_left):
            self.note_charge_break()
            self._set_cable(False if pulled else self.charge_cable_in, True)
            return
        self._set_cable(self.charge_cable_in if cable is None else cable, self.charge_left and not cable)
        if self.charge_left and self.charge_breaks:
            # still out: what a slow meter adds now was charged before the unplug
            at, before = self.charge_breaks[-1]
            meter = self._charger_meter()
            if _finite(before) and _finite(meter) and meter > before:
                self.charge_breaks = [*self.charge_breaks[:-1], [at, meter]]
                self.mark_dirty("runtime")

    def _set_cable(self, cable: bool | None, left: bool) -> None:
        if (cable, left) != (self.charge_cable_in, self.charge_left):
            self.charge_cable_in, self.charge_left = cable, left
            self.mark_dirty("runtime")

    def _cable_state(self, guest: bool) -> bool | None:
        """Whether the cable is in, by the sensors of the cable and the charge port (the car's own only while it is the one that
        charges). Out only when one says so and none says that it is in; None when none tells."""
        ids = [self.config["charger"]["entity_ids"]["cable_connected_entity_id"]]
        if self.is_ev_configured() and not guest:
            ids += [self.config["ev_car"]["entity_ids"][key] for key in ("charge_cable_entity_id", "charge_port_door_entity_id")]
        states = [self.get_state(entity_id, try_history=False, error_state=None) for entity_id in ids if self.is_entity_configured(entity_id) and self.entity_exists(entity_id)]
        if any(state in EV_PLUGGED_STATES for state in states):
            return True
        return False if any(state in EV_UNPLUGGED_STATES for state in states) else None

    def _location_is_away(self) -> bool:
        location = self.config["ev_car"]["entity_ids"]["location_entity_id"]
        if not self.is_entity_configured(location) or not self.entity_exists(location):
            return False
        return self.get_state(location, try_history=False, error_state=None) not in ENTITY_UNAVAILABLE_STATES and not self.is_ev_home()

    def publish_this_charge(self) -> None:
        """After every plan, at a change of the charger's status, at the end of the hour and at the start. Never changes the history."""
        if self.is_shadow or self._snap is None or self._out is None:
            return
        kwh, attributes = self._this_charge()
        self.set_state(KEY, kwh)
        for name, value in attributes.items():
            self.set_attr(KEY, name, value)

    def _this_charge(self) -> tuple[float | None, dict]:
        now = self._economy_ts(self.now())
        if self._plan_seen is None or self._plan_seen[0] is not self.charge_hours:
            self._plan_seen = (self.charge_hours, now)
        opened = self.current_charging_session.get("start")
        open_part, unread = self._open_session_part(opened, now)
        booked = self._booked_parts(now)
        opened_parts = [open_part] if open_part is not None else []
        self._look_for_an_unplug()
        breaks = self._charge_breaks()
        parts = split_at(booked, breaks)
        opened_parts = split_at(opened_parts, breaks)  # (the session can go on past an unplug the charger's status did not tell)
        if opened_parts and opened_parts[-1]["kwh"] <= MIN_KWH:
            opened_parts.pop()
        parts += opened_parts
        charge = newest_charge(parts, breaks)
        status = self._this_charge_status(charge, breaks, now, opened is not None)
        out = opened is not None and any(at > self._economy_ts(opened) for at, _meter in breaks)
        if unread and status == FINISHED and not out and self.charger_plugged is not False and not self.charger_elsewhere():
            # a charge goes on that can't be read: neither 0 kWh nor the numbers of the one before it
            return None, self._charge_attributes([], CHARGING, self._economy_ts(opened), None, unread=True)
        if not charge:
            return None, self._charge_attributes([], None, None, None)
        start, end = charge[-1]["start"], max(part["end"] for part in charge)
        planned = None if status == FINISHED else self._planned_charge_end(parts, unread)
        if status == WAITING and planned is None and self._charge_is_done(charge[0]["guest"]):
            status = FINISHED
        attributes = self._charge_attributes(charge, status, start, end if status == FINISHED else None, planned, unread)
        return round(sum(part["kwh"] for part in charge), 2), attributes

    def _booked_parts(self, now: float) -> list[dict]:
        """The closed entries charged at home, in kWh, money and epoch seconds. An open one is not read here: until it ends, it can hold
        the kWh that were planned."""
        parts: list[dict] = []
        following = now
        for key in sorted((key for key in self.charging_history_db if isinstance(key, datetime.datetime)), reverse=True):
            entry = self.charging_history_db[key]
            if not isinstance(entry, dict) or entry.get("ended") == ">" or entry.get("kWh_from_public") or "public_charging" in str(entry.get("charging_type") or ""):
                continue
            if not _finite(entry.get("kWh")) or entry["kWh"] <= 0.0:
                continue
            start, ended = self._economy_ts(key), end_time(key, entry, self._snap.tz)
            # (an end is stored as an hour and a minute: never after the next charge, nor in the future, when the clocks go back)
            end = max(start, min(self._economy_ts(ended) if ended is not None else start, following))
            parts.append({
                "start": start, "end": end, "guest": bool(entry.get("guest")),
                "meters": (entry.get("start_charger_meter"), entry.get("end_charger_meter")),
                **{name: float(entry[field]) if _finite(entry.get(field)) else 0.0 for name, field in (
                    ("kwh", "kWh"), ("unpriced", "kWh_unpriced"), ("cost", "cost"), ("solar", "solar_kwh_of_local_energy"),
                    ("powerwall", "powerwall_kwh_of_local_energy"), ("percentage", "percentage"),
                )},
            })
            following = start
        return parts

    def _open_session_part(self, opened: datetime.datetime | None, now: float) -> tuple[dict | None, bool]:
        """(the open session as it would be booked now, whether it can't be read). Not read: its last numbers, None without any."""
        entry = self.charging_history_db.get(opened) if opened is not None else None
        if not isinstance(entry, dict):
            self._open_part = None
            return None, False
        start = self._economy_ts(opened)
        noted = len(self._out.notifications)
        try:
            amounts = self.session_amounts(self.current_charging_session)
        except ValueError as err:
            _LOGGER.debug("The charge going on can't be read: %s", err)
            amounts = None
        finally:
            del self._out.notifications[noted:]  # the booking tells it, not every look at it
        if amounts is None or amounts["kwh"] < 0.0:  # (a meter that went back)
            last = self._open_part if self._open_part is not None and self._open_part["start"] == start else None
            return last, True
        self._open_part = {
            "start": start, "end": now, "guest": bool(entry.get("guest")),
            "meters": (self.current_charging_session.get("start_charger_meter"), amounts["charger_meter"]),
            "kwh": amounts["kwh"], "unpriced": amounts["kwh_unpriced"], "cost": amounts["cost"],
            "solar": amounts["solar"], "powerwall": amounts["powerwall"], "percentage": amounts["percentage"],
        }
        return self._open_part, False

    def _this_charge_status(self, charge: list[dict], breaks: list, now: float, session_open: bool) -> str | None:
        if not charge:
            return FINISHED
        newest = charge[0]
        if (
            self.charger_plugged is False or self.charger_elsewhere() or newest["guest"] != self.charger_guest()
            or any(at > newest["start"] for at, _meter in breaks) or now - newest["end"] >= CHARGE_GAP_HOURS * 3600
        ):
            return FINISHED
        status = self.get_state(self.config["charger"]["entity_ids"]["status_entity_id"], try_history=False, error_state=None)
        if status in CHARGER_CHARGING_STATUS:
            return CHARGING
        if status in CHARGER_READY_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_NOT_READY_STATUS:
            return WAITING
        return CHARGING if session_open else WAITING  # a status that does not tell

    def _charge_is_done(self, guest: bool) -> bool:
        """The charger says it is done, or the car is at the max recommended level with no trip that charges above it."""
        status = self.get_state(self.config["charger"]["entity_ids"]["status_entity_id"], try_history=False, error_state=None)
        if status in CHARGER_COMPLETED_STATUS:
            return True
        level, target = self.battery_level(unknown=None), self.get_max_recommended_charge_limit_battery_level()
        return not guest and _finite(level) and _finite(target) and level >= target and not self._live_plan_above_target()

    def _planned_charge_end(self, parts: list[dict], unread: bool) -> float | None:
        """When the last planned hour of this charge ends: before the next departure, and without a pause as long as the one that ends
        a charge. Of the hour that runs only what is left of its kWh. None when the plan does not decide it (charging by hand, a method
        that plans no hours, a plan that failed), when the planned kWh are in, or when what is left of them can't be read."""
        if (
            self.charger_guest() or self.plan_disabled() or self.plan_failed or self.charger_mode == "error" or self.no_charging_modes_active()
            or self.manual_charging_enabled() or self.manual_charging_solar_enabled() or self.is_calculating_charging_loss()
            or self.kwh_per_charge_reached()
        ):
            return None
        departure, end, now = self._live_next_departure(), None, self.now()
        cursor = self._economy_ts(now)
        for hour in sorted(key for key in self.charge_hours if isinstance(key, datetime.datetime)):
            data = self.charge_hours[hour]
            if not isinstance(data, dict) or not _finite(data.get("kWh")) or data["kWh"] <= 0.0 or self.price_period_end(hour) <= now:
                continue
            if (departure is not None and hour >= departure) or self._economy_ts(hour) - cursor >= CHARGE_GAP_HOURS * 3600:
                break
            left = data["kWh"]
            if hour <= now:
                # the plan booked them from when it was made, and it is made again only when something changes
                left -= self._grid_kwh_since(parts, max(self._economy_ts(hour), self._plan_seen[1]))
                if unread or left <= ROUNDING_KWH:
                    end, cursor = None, self._economy_ts(self.price_period_end(hour))
                    continue
            end = cursor = self._economy_ts(self.charge_plan_end(hour, left))
        return end

    @staticmethod
    def _grid_kwh_since(parts: list[dict], since: float) -> float:
        """What was charged from the grid since then, as the plan counts it (the sun charges the car beside the planned kWh). A part
        that began before counts with its share of the time."""
        return sum(
            max(part["kwh"] - part["solar"], 0.0) * min((part["end"] - since) / (part["end"] - part["start"]), 1.0)
            for part in parts if part["end"] > max(since, part["start"])
        )

    def _charge_attributes(
        self, charge: list[dict], status: str | None, start: float | None, end: float | None, planned: float | None = None, unread: bool = False,
    ) -> dict:
        def total(name: str) -> float:
            return sum(part[name] for part in charge)

        def moment(at: float | None) -> str | None:
            return None if at is None else datetime.datetime.fromtimestamp(at, self._snap.tz).replace(microsecond=0).isoformat()

        kwh, unpriced = total("kwh"), total("unpriced")
        priced = kwh - unpriced
        known = priced > (ROUNDING_KWH if unpriced > 0.0 else 0.0)  # no price at all is not a charge for free
        guest = bool(charge) and charge[0]["guest"]
        sun = bool(charge) and self.is_solar_configured()
        return {
            "status": status,
            "start": moment(start),
            "end": moment(end),
            "expected_end": moment(planned),
            "cost": round(total("cost"), 2) if known else None,
            "currency": self.t("ui.common.valuta"),
            "price_per_kwh": round(total("cost") / priced, 3) if known else None,
            "kwh_without_price": round(unpriced, 2) if charge else None,
            "solar_kwh": round(total("solar"), 2) if sun else None,
            "solar_percentage": round(min(total("solar") / kwh, 1.0) * 100.0, 1) if sun else None,
            "home_battery_kwh": round(total("powerwall"), 2) if sun else None,
            # the percentage points the history has booked (from the kWh and the charging loss); a guest's battery is not known
            "battery_added": round(total("percentage"), 1) if charge and not guest else None,
            "guest": guest,
            "incomplete": unread,
        }
