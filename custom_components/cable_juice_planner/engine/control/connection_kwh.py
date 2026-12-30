"""At most X kWh per charge (ev_car.max_kwh_per_charge, 0 = no limit): what the charger delivered from the plug-in to the unplug.

The count is the charger's kWh meter, the one the charging history counts from, read in kWh. Every job looks at it, so charging no
session booked, manual charging and the charger test count too. It is what the charger delivers: the charging loss is in it. The
record is kept in the runtime state (a restart and a reload go on with it) and ends when the charger is seen without a cable
(``track_charger_plugged``), not with a status event that may be missed across an unavailable status.

- A limit that is reached stops every charging rule (schedule.py ``_charge_if_needed``), also when the plan fails. A count that is too
  high would leave a car without its charge, so nothing unconfirmed is in the count: it may lag, never lead (``counted_look``). An
  unreadable meter adds nothing.
- A guest's car, and another car on a shared charger, is not counted and does not end the count: it goes on from the meter's reading
  when the car has the charger again.

The plan's side (what is left is all the plan takes) is in engine/planner/kwh_limit.py.
"""
from __future__ import annotations

import datetime
import logging
import math

from ...const import CHARGER_COMPLETED_STATUS, CHARGER_READY_STATUS
from ...utils.power import power_to_w

_LOGGER = logging.getLogger(__name__)

# a reading that differs from the last one by less than this is rounding
SAME_KWH = 0.01
# what the charger can have delivered: its highest power with a margin (the voltage, reports that do not come evenly) and some more
# for a meter that counts in whole kWh
POSSIBLE_MARGIN = 1.25
POSSIBLE_SLACK_KWH = 0.5
# what a charger at home can deliver (3 x 32 A): when the meter keeps climbing by more than the charger is said to deliver (its size
# is set too small, or it is said to rest), it is the meter that is right (kW)
HOME_KW = 22.0
# where the charger's own power is known, no more than this times it (it is read now and then, and the power can change between)
MEASURED_MARGIN = 1.5
# what the charger's own power reading explains
DRAWN_MARGIN = 1.1
DRAWN_SLACK_KWH = 0.1
# the power readings at both ends of a gap say nothing about more than this much of it (seconds)
DRAWN_GAP = 1800.0
# a reading can be as old as the look before the one that saw it: the least and the most of that (seconds)
SHORT_LOOK, LONG_LOOK = 300.0, 900.0
# two looks closer than this are one look (seconds)
CONFIRM_SECONDS = 60.0
# a rise larger than a usual look's is confirmed by a new report of the meter: one report can still be shown for as long as it
# takes until the next one. When it has stood for this long there is none to wait for (seconds, more than an hourly meter's)
STANDS_SECONDS = 3900.0
# this many rises that were too large for the charger, but not for one at home, and none of them gone again
CLIMBS = 2
# without a reading for this long nothing is counted (kwh_per_charge_uncounted, seconds)
UNREAD_SECONDS = 1800.0
# a charger with less power than this does not charge (kW)
IDLE_KW = 0.1
# less than this left is nothing left (the meter's decimals)
REACHED_TOLERANCE_KWH = 0.005

ENERGY_FACTORS_TO_KWH = {None: 1.0, "": 1.0, "Wh": 0.001, "kWh": 1.0, "MWh": 1000.0}  # no unit is kWh, as for the other readers


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def kwh_per_charge_limit(config) -> float:
    """The limit in kWh, 0.0 when there is none (a missing, malformed, negative or zero value is no limit)."""
    value = ((config or {}).get("ev_car") or {}).get("max_kwh_per_charge", 0.0)
    return float(value) if _finite(value) and value > 0 else 0.0


def new_connection(at: float) -> dict:
    """The record of a connection.

    kwh: what is counted, up to the reading ``meter`` (None: no reading yet, or the charger was another car's).
    room: the kWh the charger can have delivered since that reading. drawn: what its power reading says it did deliver.
    pending: a reading that differs from the meter and is not confirmed: {value, at, room, look (as they were then), since, drawn (after it),
    home (a charger at home can have delivered the step to it)}.
    before: the state before the last unexplained rise, to take it back: {meter, kwh, room, top (the reading it rose to)}.
    seen, power, idle: the last look at the charger (nothing was plugged in before the first one). read: the last time the meter
    could be read. offered: a charge was offered or seen since the last look. done: the charger was done then, while it was offered.
    last, risen: the last reading, and when it last rose. climbs: the rises that were too large for the charger (CLIMBS)."""
    return {
        "kwh": 0.0, "meter": None, "room": 0.0, "drawn": 0.0, "pending": None, "before": None,
        "seen": at, "power": None, "idle": True, "read": None, "entity": None, "registry_id": None,
        "offered": False, "done": False, "last": None, "climbs": 0, "risen": at,
    }


def counted_look(
    record: dict, reading: float | None, now: float, *, max_kw: float, power_kw: float | None = None, idle: bool = False, offered: bool = False,
) -> dict:
    """The record after a look at the charger (pure). reading: the same meter's, None when it cannot be read. power_kw: the charger's
    own power reading, None when unknown. idle: the charger is known not to charge now. offered: it may have charged since the last look.

    - A rise the charger's power explains counts at once. Any other one waits until a later look confirms it, so a spike counts nothing.
    - A confirmed rise counts when the charger can have delivered it since the last reading. Else it is no charging (a wrong first
      reading, a replaced meter): the count goes on from the new level without it. A charger that is idle at both looks, and was
      offered no charge between them, delivers nothing, however long it is.
    - A meter that keeps climbing by what a charger at home can deliver is believed: from then on its rises count, also when the
      charger is set to less or is said to be idle. What it climbed before that is not counted.
    - A meter that drops and comes back (10 -> 0 -> 10.1) counts from the last good reading. One that rises from the low reading and
      stays below the good one was reset (10 -> 0 -> 0.9): it counts from there, from 0 when it charged already at the first look.
    - A meter that goes back to before a rise that was counted takes the rise back."""
    gap = now - record["seen"]
    if gap < 0.0:
        gap = SHORT_LOOK  # the clocks went back: the real time is not known
    kw = max(power_kw or 0.0, record["power"] or 0.0)
    climbs, risen, home = record["climbs"], record["risen"], False
    if reading is not None and record["last"] is not None:
        waited = min(max(now - risen, SHORT_LOOK), STANDS_SECONDS)
        if reading > record["last"] + SAME_KWH:
            home = reading - record["last"] <= max(max_kw, HOME_KW) * POSSIBLE_MARGIN / 3600.0 * waited + POSSIBLE_SLACK_KWH
            risen = now
        elif reading < record["last"] - SAME_KWH or waited >= STANDS_SECONDS:
            if idle and climbs >= CLIMBS and reading >= record["last"] - SAME_KWH:
                record = {**record, "room": 0.0}  # it stands still, so nothing was delivered
            climbs = 0
    climbing = climbs >= CLIMBS
    rate = max(max_kw, kw, HOME_KW if climbing else 0.0) * POSSIBLE_MARGIN / 3600.0
    if not climbing and power_kw is not None and record["power"] is not None and kw >= IDLE_KW and gap <= DRAWN_GAP:
        rate = min(rate, kw * MEASURED_MARGIN / 3600.0)
    resting = idle and record["idle"] is True and not offered and not climbing
    possible = 0.0 if resting else rate * gap
    look = 0.0 if resting else rate * min(max(gap, SHORT_LOOK), LONG_LOOK)
    drawn = kw * min(gap, DRAWN_GAP) / 3600.0 if kw >= IDLE_KW else 0.0
    record = {
        **record, "seen": now, "power": power_kw, "idle": idle, "room": record["room"] + possible, "drawn": record["drawn"] + drawn,
        "last": record["last"] if reading is None else reading, "climbs": climbs, "risen": risen,
    }
    if (pending := record["pending"]) is not None:
        record["pending"] = {**pending, "since": pending["since"] + possible, "drawn": pending["drawn"] + drawn}
    if (before := record["before"]) is not None:
        record["before"] = {**before, "room": before["room"] + possible}
    if reading is None:
        return record
    record["read"] = now
    if record["meter"] is None:
        return {**record, "meter": reading, "room": look, "drawn": 0.0, "pending": None, "before": None}
    return _read(record, reading, now, look, rate, home)


def _read(record: dict, reading: float, now: float, look: float, rate: float, home: bool) -> dict:
    meter, pending, before = record["meter"], record["pending"], record["before"]
    rise = reading - meter
    if -SAME_KWH <= rise <= record["drawn"] * DRAWN_MARGIN + DRAWN_SLACK_KWH:
        if rise <= 0.0:
            return {**record, "pending": None}
        if before is not None and reading - before["top"] > POSSIBLE_SLACK_KWH:
            before = None  # it went on from there: the rise was real
        # (first seen at an earlier look: what the charger delivered since then is not in it)
        first = pending if pending is not None and abs(reading - pending["value"]) <= SAME_KWH else {"since": 0.0, "drawn": 0.0}
        return {
            **record, "kwh": record["kwh"] + rise, "meter": reading, "room": first["since"] + look, "drawn": first["drawn"], "pending": None,
            "before": before,
        }
    lower = reading < meter - SAME_KWH
    if (
        pending is None or not CONFIRM_SECONDS <= abs(now - pending["at"])
        or not -SAME_KWH <= reading - pending["value"] <= pending["since"] + POSSIBLE_SLACK_KWH
        or lower != (pending["value"] < meter)
    ):
        if pending is not None and abs(reading - pending["value"]) <= SAME_KWH:
            return record  # the same reading, too soon to confirm it
        if pending is not None and pending["home"] and meter < pending["value"] < reading:
            record = {**record, "climbs": record["climbs"] + 1}
        return {**record, "pending": {"value": reading, "at": now, "room": record["room"], "look": look, "since": 0.0, "drawn": 0.0, "home": home}}
    value, moved = pending["value"], reading > pending["value"] + SAME_KWH
    after = {"meter": value, "room": pending["since"] + look, "drawn": pending["drawn"], "pending": None}
    if not lower:
        wanted = value - meter
        counts = wanted <= pending["room"] + POSSIBLE_SLACK_KWH
        if counts and wanted > 2 * max(look, pending["look"]) + POSSIBLE_SLACK_KWH and not moved and abs(now - pending["at"]) < STANDS_SECONDS:
            return record  # large, and it may be one report that is still shown
        if not counts:
            _LOGGER.warning("The charger's kWh meter went from %s to %s kWh, more than the charger can have delivered: not counted for the kWh per charge limit", meter, value)
        record = {
            **record, **after, "kwh": record["kwh"] + (wanted if counts else 0.0), "climbs": record["climbs"] + (not counts and pending["home"]),
            "before": {"meter": meter, "kwh": record["kwh"], "room": pending["room"] + pending["since"], "top": value},
        }
    elif before is not None and value >= before["meter"] - SAME_KWH:
        given = max(value - before["meter"], 0.0)
        given = given if given <= before["room"] + POSSIBLE_SLACK_KWH else 0.0
        record = {**record, **after, "kwh": before["kwh"] + given, "room": max(before["room"] - given, after["room"]), "before": None}
    elif moved:
        # only what the charger can have given in the looks around it: a replaced meter shows some other reading
        charged = value < meter / 2 and value <= min(pending["room"], rate * LONG_LOOK) + POSSIBLE_SLACK_KWH
        record = {**record, **after, "kwh": record["kwh"] + (value if charged else 0.0), "before": None}
    else:
        return record  # low and standing still: the meter's next rise tells
    return _read(record, reading, now, look, rate, home)


def _loaded(stored) -> dict | None:
    """A stored record, None when it is malformed. A field an older version did not have gets its start value."""
    if not isinstance(stored, dict) or not _finite(stored.get("kwh")) or stored["kwh"] < 0.0:
        return None
    at = stored.get("at") if _finite(stored.get("at")) else None  # (what an older version called the last look)
    start = {**new_connection(at or 0.0), "idle": None}
    record = {key: stored.get(key, value) for key, value in start.items()}
    if at is None and "seen" not in stored:
        # when the meter was read is not known, so not what can have been delivered since: the count goes on from the next reading
        record.update(meter=None, pending=None, before=None)

    def fits(part, keys, flags=()) -> bool:
        return part is None or (
            isinstance(part, dict) and set(part) == {*keys, *flags} and all(_finite(part[key]) for key in keys)
            and all(isinstance(part[key], bool) for key in flags)
        )

    valid = (
        all(_finite(record[key]) and record[key] >= 0.0 for key in ("room", "drawn", "seen", "climbs", "risen"))
        and all(record[key] is None or _finite(record[key]) for key in ("meter", "power", "read", "last"))
        and all(record[key] is None or isinstance(record[key], str) for key in ("entity", "registry_id"))
        and all(record[key] in allowed for key, allowed in (("idle", (None, True, False)), ("offered", (True, False)), ("done", (True, False))))
        and fits(record["pending"], ("value", "at", "room", "look", "since", "drawn"), ("home",))
        and fits(record["before"], ("meter", "kwh", "room", "top"))
    )
    return record if valid else None


class ControlConnectionKwh:
    """The count of the kWh per charge limit (runtime state ``connection_kwh``)."""

    connection_kwh: dict | None = None

    def connection_kwh_state(self) -> dict | None:
        return dict(self.connection_kwh) if self.connection_kwh else None

    def connection_kwh_load(self, stored) -> None:
        """Restore the count. A malformed one is dropped: nothing is invented, the count starts again from the next reading."""
        self.connection_kwh = _loaded(stored)

    def end_connection_kwh(self) -> None:
        """The charger was seen without a cable: the next plug-in counts from the start."""
        if self.connection_kwh is not None:
            self.connection_kwh = None
            self.mark_dirty("runtime")

    def count_connection_kwh(self) -> None:
        """At the plug-in and at every plan (before the charger hold). Never raises: what is counted already stands then."""
        try:
            self._count_connection_kwh()
        except Exception:  # noqa: BLE001 - the count must never take the plan down
            _LOGGER.exception("Counting the kWh of this charge failed")

    def _count_connection_kwh(self) -> None:
        if self.charger_plugged is not True:
            return
        now = self._economy_ts(self.now())
        record = self.connection_kwh
        if self.charger_guest() or self.charger_elsewhere():
            if record is not None and record["meter"] is not None:
                # what the meter counts now is not this car's: the count waits and goes on from the reading when it is again
                self._store_connection_kwh({**record, "meter": None, "last": None, "pending": None, "before": None})
            return
        record = record or new_connection(now)
        entity = self._configured_charger_meter()
        reading = self._connection_meter_kwh(entity)
        if reading is not None:
            registry_id = self._current_registry_id()
            if record["entity"] not in (None, entity) and not (registry_id is not None and registry_id == record["registry_id"]):
                # another meter: the count goes on from its first reading (a renamed sensor is the same meter, charger_meter.py)
                record = {**record, "meter": None, "last": None}
            record = {**record, "entity": entity, "registry_id": registry_id or (record["registry_id"] if record["entity"] == entity else None)}
        power = self._connection_power_kw()
        idle, offering = self._connection_idle(power), self._charge_offered()
        # (a full car at a charger that is offered to it all the time: done at both looks, and no power)
        offered = (record["offered"] and not (idle and offering and record["done"])) or self._drew_power(now - record["seen"])
        record = counted_look(record, reading, now, max_kw=self.max_kwh_charging, power_kw=power, idle=idle, offered=offered)
        # what is offered now goes on until the plan or the load balancing says otherwise
        self._store_connection_kwh({**record, "offered": offering, "done": idle and offering})

    def _charge_offered(self) -> bool:
        """What is published: the charge of the plan, or of the charger test."""
        return self.sensor_states.get("charger_action") == "charge"

    def note_charging_offered(self, seen: bool = False) -> None:
        """After every job (engine.py run_job), and when the charger says it charges: the charger can have charged before the next look.
        The plan and the load balancing can start and stop it between two looks that both see a stop."""
        record = self.connection_kwh
        if record is not None and not record["offered"] and (seen or self._charge_offered()):
            self.connection_kwh = {**record, "offered": True}
            self.mark_dirty("runtime")

    def _drew_power(self, seconds: float) -> bool:
        """The power sensor showed a charge since the last look (the last half hour of it)."""
        entity = self.config["charger"]["entity_ids"]["charger_power_entity_id"]
        if seconds <= 0.0 or not self.is_entity_configured(entity) or not self._charger_power_readable(entity):
            return False
        now = self.now()
        values = self.history.get_values(entity, now - datetime.timedelta(seconds=min(seconds, DRAWN_GAP)), now, float_type=True, convert_to="kW")
        return any(_finite(value) and abs(value) >= IDLE_KW for value in values or [])

    def _connection_meter_kwh(self, entity: str) -> float | None:
        """The meter now in kWh. None when it is unavailable (not its last value: that is no look at it) or in a unit that is not known."""
        if not entity or self._snap is None:
            return None
        factor = ENERGY_FACTORS_TO_KWH.get((self._snap.units or {}).get(entity))
        value = self.get_state(entity, try_history=False, float_type=True, error_state=None)
        return value * factor if factor is not None and _finite(value) else None

    def _connection_power_kw(self) -> float | None:
        entity = self.config["charger"]["entity_ids"]["charger_power_entity_id"]
        if not self.is_entity_configured(entity) or not self._charger_power_readable(entity):
            return None
        watt = power_to_w(self.get_state(entity, try_history=False, float_type=True, error_state=None), self.history.units.get(entity))
        return abs(watt) / 1000.0 if _finite(watt) else None

    def _connection_idle(self, power_kw: float | None) -> bool:
        """Known not to charge: the charger says it waits or is done while CJP asks for no charge, or it is done and gives no power.
        An unknown status, or one that does not tell, is not known."""
        if (power_kw or 0.0) >= IDLE_KW or self.charger_hold_active():
            return False
        status = self.get_state(self.config["charger"]["entity_ids"]["status_entity_id"], try_history=False, error_state=None)
        if self.charger_action != "charge":
            return status in CHARGER_READY_STATUS + CHARGER_COMPLETED_STATUS
        # (a charger can go on saying it is done for a while after it was told to charge again: its power tells)
        return status in CHARGER_COMPLETED_STATUS and power_kw is not None

    def _store_connection_kwh(self, record: dict) -> None:
        """Saved when the count or the meter changes, not for every look: from what is saved a restart finds the same (counted_look)."""
        def saved(item: dict | None) -> dict | None:
            if item is None:
                return None
            parts = {key: (item[key] or {}).get(part) for key, part in (("pending", "value"), ("before", "meter"))}
            return {**{key: item[key] for key in ("kwh", "meter", "idle", "offered", "done", "entity", "registry_id")}, **parts}

        if saved(record) != saved(self.connection_kwh):
            self.mark_dirty("runtime")
        self.connection_kwh = record

    def kwh_per_charge_counted(self) -> float | None:
        """The kWh counted on this connection, None when no count is running (nothing plugged in, a guest, another car)."""
        record = self.connection_kwh
        if record is None or self.charger_guest() or self.charger_elsewhere():
            return None
        return record["kwh"]

    def kwh_per_charge_uncounted(self) -> bool:
        """A limit is set and the car is plugged in, but nothing can be counted, so the limit cannot stop it: the meter is not there or
        has not been read for a while, or the charger does not say that something is plugged in."""
        if kwh_per_charge_limit(self.config) <= 0.0 or self.charger_guest() or self.charger_elsewhere():
            return False
        if self.charger_plugged is None:
            ids = self.config["ev_car"]["entity_ids"]
            cable = any(self.is_entity_configured(ids[key]) for key in ("charge_port_door_entity_id", "charge_cable_entity_id"))
            return self.is_ev_configured() and cable and self.is_ev_home() and self.ev_power_connected()
        if self.charger_plugged is not True:
            return False
        record = self.connection_kwh
        if record is None or not record["entity"] or record["read"] is None:
            return True
        return self._economy_ts(self.now()) - record["read"] >= UNREAD_SECONDS

    def kwh_per_charge_left(self) -> float | None:
        """What is left of the limit on this connection, 0 at the lowest; None without a limit or without a count."""
        limit, counted = kwh_per_charge_limit(self.config), self.kwh_per_charge_counted()
        if limit <= 0.0 or counted is None:
            return None
        left = limit - counted
        return left if left > REACHED_TOLERANCE_KWH else 0.0

    def kwh_per_charge_budget(self) -> float | None:
        """What the plan may take until the car leaves: what is left, or the whole limit when no count is running (nothing is
        plugged in: it is the next connection's). None without a limit."""
        limit = kwh_per_charge_limit(self.config)
        if limit <= 0.0:
            return None
        left = self.kwh_per_charge_left()
        return limit if left is None else left

    def kwh_per_charge_reached(self) -> bool:
        return self.kwh_per_charge_left() == 0.0

    def kwh_per_charge_rule(self) -> str:
        """The charging rule while the limit is reached."""
        limit, counted = kwh_per_charge_limit(self.config), self.kwh_per_charge_counted() or 0.0
        return f"⛔{self.t('ui.charge_if_needed.kwh_limit_reached', limit=f'{limit:g}', charged=f'{counted:.2f}')}"
