"""Which kWh meter the charging history counts from: the charger's kWh meter setting.

The entity the history is counted from is recorded (with the entity registry id of that entity, ``registry_id``, when Home Assistant
knows it) and compared with the configured entity at every start, at the start of every job and on every booking:

- the same entity id: nothing changes; the registry id is kept up to date when it is known;
- another entity id with the same registry id, known on both sides: a rename of the same sensor. The record takes the new entity id
  and nothing else changes: the count goes on;
- any other entity id (a new charger, a replaced meter, another registry id, or a registry id that is not known): a changed
  meter. Counting starts again from its first reading (``since`` is the time of that reading, ``baseline`` its value). Until that
  reading is there the change is pending: nothing is booked and no session is completed.

The entries closed before the change count from the baseline, never from their old end meter, and no value of the old meter is
subtracted from the new one. A missing or malformed record means: the configured meter is recorded, nothing changes (existing users,
backups, the PyScript import). The same entity id with another registry id is no change.

The meter is read in its unit and given in kWh, by every reader (``charger_meter_kwh``). The unit it was read in is recorded too
(``charger_meter_unit``, runtime state):

- another unit and a value that fits it (10000 Wh, 10.1 kWh): the count goes on;
- no unit any more: it is still read in the unit it had, unless the value says that it is kWh now;
- another unit and a value that goes on as it was (a unit that was wrong or missing and is corrected): the count starts again from
  the reading, as for a changed meter;
- another unit while there is only the last value from the history, or 0: the value's unit is not known, so there is no reading
  until the meter gives one;
- a unit that is no energy: no reading. After more than a day of it the count starts again.

No record of the unit: the history was counted before the unit was read, so its meter values are the raw numbers (unless they fit the
reading in kWh: the record was lost). For a meter that
is not in kWh the count starts again from the last of them in kWh; an open session and a loss measurement go on, their start is
converted. The entries that are closed are never changed.

A comparison that fails changes nothing (``_meter_change``): there is no reading in that job, and the next one compares again.
"""
from __future__ import annotations

import contextlib
import datetime
import logging
import math
from collections.abc import Iterator

from ..const import ENTITY_UNAVAILABLE_STATES
from ..utils.energy import energy_factor_to_kwh, energy_unit_of

_LOGGER = logging.getLogger(__name__)

UNBOOKED_GIVE_UP_HOURS = 24  # the power readings of the buffers reach back about two days, a price is there or never
UNBOOKED_RETRY_MINUTES = 10
METER_STEP = "comparing the charger's kWh meter with the one the history counts from"  # (run_step, control/fail_safe.py)
METER_UNREAD_HOURS = 24  # a unit that was no energy for longer: when the kWh were charged, and their price, is not known any more


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _time(value) -> datetime.datetime | None:
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return datetime.datetime.fromisoformat(value).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _registry_id(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _in_kwh(value: float, factor: float) -> float:
    """The meter's number in kWh: a kWh meter's as it is, any other without the noise of the multiplication (100500 Wh is 100.5 kWh, not
    a little more: the next reading in kWh would be lower than it)."""
    return value if factor == 1.0 else round(value * factor, 6)


def _counts_on(reading: float, as_before: float, reference: float) -> bool:
    """Whether the reading in the unit of now is nearer to what the meter showed before than the same number in the unit it had."""
    def apart(value: float) -> float:
        return abs(math.log((max(value, 0.0) + 0.01) / (max(reference, 0.0) + 0.01)))

    return apart(reading) <= apart(as_before)


def _kwh_without_unit(raw: float, as_before: float, reference: float) -> bool:
    """Whether a meter that lost its unit is in kWh now. Only a number that goes on from the last kWh says so: a meter that started over
    in Wh can show any number, and in kWh it is a thousand times more. But a number that would be a jump in the old unit (MWh) is kWh."""
    slightly = max(2.0, reference * 0.01)
    if reference - 0.01 <= raw <= reference + slightly:
        return True
    return as_before > raw and as_before > reference * 1.5 + 10.0


class ChargerMeterSource:
    """The recorded kWh meter: {"entity_id", "registry_id" (None when not known), "since" (naive local time of the change or None),
    "baseline" (kWh at the change or None)}."""

    charger_meter_source: dict | None = None
    # {"unit" (as Home Assistant gives it, "" without one), "factor" (to kWh), "kwh" (the last reading)} of the recorded meter; None:
    # its unit was never read
    charger_meter_unit: dict | None = None
    # {"from", "until"} (naive local times, "from" None: from the first): the entries counted from a meter in Wh that was read as kWh,
    # which the repair of them goes by (history/wh_repair.py). Runtime state
    charger_meter_raw: dict | None = None
    charger_meter_unread_since: datetime.datetime | None = None  # since when its unit is no energy (naive local time)
    _meter_change_failed: bool = False  # the comparison failed in this job: there is no reading (_meter_change)
    charger_meter_loaded: bool = False  # the record is loaded (startup): only then is the meter compared at the start of a job
    charger_meter_changed_at_start: bool = False  # committed during this start: virtual EV measurements loaded after it are dropped again
    charger_was_away: bool = False  # runtime record: another car, or none known, was on the shared charger
    # sessions a car left on a shared charger whose kWh could not be booked from the charger's power (no power readings, no price):
    # [{"start", "end", "entry", "tried"}], tried again at the next jobs for UNBOOKED_GIVE_UP_HOURS (never mutated in place: a new list)
    unbooked_sessions: list | None = None

    def charger_meter_state(self) -> dict | None:
        """The record for the runtime state."""
        source = self.charger_meter_source
        if not source:
            return None
        return {"entity_id": source["entity_id"], "registry_id": source.get("registry_id"), "since": source["since"], "baseline": source["baseline"]}

    def charger_meter_load(self, stored) -> None:
        """Restore the record. Missing or malformed: the configured meter is recorded and nothing changes."""
        valid = (
            isinstance(stored, dict)
            and isinstance(stored.get("entity_id"), str)
            and (stored.get("since") is None or _time(stored.get("since")) is not None)
            and (stored.get("baseline") is None or _finite(stored.get("baseline")))
        )
        self.charger_meter_loaded = True
        if valid:
            self.charger_meter_source = {
                "entity_id": stored["entity_id"],
                "registry_id": _registry_id(stored.get("registry_id")),
                "since": _time(stored.get("since")),
                "baseline": None if stored.get("baseline") is None else float(stored["baseline"]),
            }
            return
        self.charger_meter_source = {"entity_id": self._configured_charger_meter() or "", "registry_id": None, "since": None, "baseline": None}
        self.mark_dirty("runtime")

    def charger_meter_unit_state(self) -> dict | None:
        """The record of the unit for the runtime state."""
        unread = {"unread_since": self.charger_meter_unread_since.isoformat()} if self.charger_meter_unread_since else {}
        return {**(self.charger_meter_unit or {}), **unread} or None

    def charger_meter_unit_load(self, stored) -> None:
        """Restore the record of the unit. A malformed one is none."""
        valid = (
            isinstance(stored, dict) and isinstance(stored.get("unit"), str)
            and _finite(stored.get("factor")) and stored["factor"] > 0.0 and _finite(stored.get("kwh"))
        )
        self.charger_meter_unit = {key: stored[key] for key in ("unit", "factor", "kwh")} if valid else None
        self.charger_meter_unread_since = _time(stored.get("unread_since")) if isinstance(stored, dict) else None

    def charger_meter_raw_state(self) -> dict | None:
        raw = self.charger_meter_raw
        return None if raw is None else {key: None if raw[key] is None else raw[key].isoformat() for key in ("from", "until")}

    def charger_meter_raw_load(self, stored) -> None:
        began, until = (_time(stored.get(key)) for key in ("from", "until")) if isinstance(stored, dict) else (None, None)
        known = until is not None and (began is not None or stored.get("from") is None)
        self.charger_meter_raw = {"from": began, "until": until} if known else None

    def charger_meter_since(self) -> datetime.datetime | None:
        """When the counting started again (the first reading of the new meter), None when it never did."""
        source = self.charger_meter_source
        return source["since"] if source else None

    def charger_meter_pending(self) -> bool:
        """A changed meter whose first reading is not taken yet, or another unit without a reading in it, or a comparison that failed:
        nothing counted from the old chain can be completed."""
        return self._meter_change_failed or self._meter_changed(self._current_registry_id()) or self._meter_unit_unsettled()

    def charger_meter_chain(self, key, entry: dict) -> float | None:
        """The meter the charging after this entry counts from. An entry closed before the change counts from the new meter's reading at
        the change; one closed after it has its own end meter, which is the new meter's. None while the change is pending."""
        return None if self.charger_meter_pending() else self._counted_to(key, entry)

    def _counted_to(self, key, entry: dict) -> float | None:
        end_meter = entry.get("end_charger_meter")
        since = self.charger_meter_since()
        if since is None or not isinstance(key, datetime.datetime):
            return end_meter if _finite(end_meter) else None
        if entry.get("ended") == ">" or self._entry_end_time(key, entry) >= since:
            return end_meter if _finite(end_meter) else None
        baseline = self.charger_meter_source["baseline"]
        return baseline if _finite(baseline) else None

    def last_metered_key(self) -> datetime.datetime | None:
        """The newest entry, or the one before it when that is a public charge without the home meter's values (session.py: booked
        while the meter could not be read): the charging at home goes on from there."""
        db = self.charging_history_db
        keys = sorted((key for key in db if isinstance(key, datetime.datetime) and isinstance(db[key], dict)), reverse=True)
        return next((key for key in keys if not self._public_without_meter(db[key])), keys[0] if keys else None)

    @staticmethod
    def _public_without_meter(entry: dict) -> bool:
        at_home = (entry.get("kWh") or 0.0) - (entry.get("kWh_from_public") or 0.0)
        return "public_charging" in (entry.get("charging_type") or []) and not _finite(entry.get("end_charger_meter")) and at_home <= 0.001

    @contextlib.contextmanager
    def _meter_change(self) -> Iterator[None]:
        """What a change of the meter or its unit touches, as it was when it fails in between: half of it would subtract the old meter from
        the new one. Then there is no reading for the rest of the job, so nothing is booked, and the next job compares again."""
        self._meter_change_failed = False
        names = ("charger_meter_source", "charger_meter_unit", "charger_meter_raw", "charger_meter_unread_since", "virtual_charge_anchor", "connection_kwh", "battery_simulation",
                 "charging_loss_car_begin_battery_level", "charging_loss_car_begin_kwh", "charging_loss_charger_begin_kwh", "charging_loss_charging_completed")
        before = {name: dict(value) if isinstance(value := getattr(self, name), dict) else value for name in names}
        # (the session is the same object as in its entry, so both are put back in place)
        session = self.current_charging_session
        entry = self.charging_history_db.get(session.get("start"))
        open_now = [(item, dict(item)) for item in (session, entry, *self.public_charging_sessions) if isinstance(item, dict)]
        try:
            yield
        except BaseException:
            self._meter_change_failed = True
            for name, value in before.items():
                setattr(self, name, value)
            for item, value in open_now:
                item.clear()
                item.update(value)
            raise

    def sync_charger_meter_source(self) -> None:
        """Compare the configured kWh meter with the record (run in a job, before any history is counted). A failure changes nothing."""
        with self._meter_change():
            self._sync_charger_meter_source()

    def _sync_charger_meter_source(self) -> None:
        configured = self._configured_charger_meter()
        source = self.charger_meter_source
        # away from the charger nothing is counted, and the car may come back to another charger with its own meter
        # (charger_unit.py): _charger_taken_back starts the count at the one that is configured then
        if source is None or not configured or self.charger_was_away:
            return
        current = self._current_registry_id()
        if not source["entity_id"]:
            self._store_source({**source, "entity_id": configured}, current)
            self._note_meter_unit()
            return
        if not self._meter_changed(current):
            if source["entity_id"] != configured:  # a rename of the same sensor: only its entity id changes
                source = {**source, "entity_id": configured}
            self._store_source(source, current)
            self._sync_meter_unit()
            return
        reading = self._charger_meter_reading()
        if reading is not None:
            self._charger_meter_changed(configured, reading, current)

    # ------------------------------------------------------------------ #
    # A charger several cars use (charger_unit.py)
    # ------------------------------------------------------------------ #

    def charger_elsewhere(self) -> bool:
        """What the charger measures is not this car's: it is away from it, or its meter count has not started again."""
        return self.charger_was_away or bool(self._snap is not None and self._snap.charger_away)

    def sync_charger_presence(self) -> None:
        """Run at the start of a job: close what is open when the car loses the charger, and start counting the meter
        again when it gets it, so another car's charging is never booked to this one."""
        if self._snap is None or self._snap.charger_away == self.charger_was_away:
            return
        if self._snap.charger_away:
            self.run_step("noting the end of a charge", self.note_charge_break)  # (history/this_charge.py)
            self.run_step("closing the charge of a car that left the charger", self._charger_taken_away, self._charger_taken_away_unread)
        else:
            with self._meter_change():  # when it fails the car stays away, so nothing is booked, and the next job tries again
                self._charger_taken_back()

    def _charger_taken_away(self) -> None:
        # booked now: the meter still shows this car's charging
        try:
            if self.current_charging_session.get("start") is not None:
                self.stop_current_charging_session()
            self._book_unbooked_charging(force=True)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not book the charging before the car left the charger: %s %s", err, type(err))
        self._close_session_as_it_is()
        self._mark_last_entry_closed()
        if self.is_calculating_charging_loss():
            self._stop_charging_loss("The charger was disconnected before charging completed")
        self.charger_was_away = True
        self.mark_dirty("runtime")

    def _charger_taken_away_unread(self) -> None:
        """The simple way when _charger_taken_away failed: the open session ends with what the meter last counted, never with a reading
        (it goes on with the next car's charging). Nothing counted: it is kept to be booked from the charger's power."""
        self.charger_was_away = True
        self.mark_dirty("runtime")
        start = self.current_charging_session.get("start")
        self.reset_current_charging_session()
        entry = self.charging_history_db.get(start) if start is not None else None
        if isinstance(entry, dict):
            begin, end = entry.get("start_charger_meter"), entry.get("end_charger_meter")
            if _finite(begin) and _finite(end) and end - begin > 0.1:
                entry["ended"] = self.now().strftime("%H:%M")
            else:
                del self.charging_history_db[start]
                self._keep_unbooked(start, entry, "error")
            self.mark_dirty("charging_history")
        self._mark_last_entry_closed()
        if self.is_calculating_charging_loss():
            self._stop_charging_loss("The charger was disconnected before charging completed")

    def _close_session_as_it_is(self) -> None:
        """A session that could not be closed (the meter can't be read): end it with what the meter last counted, never
        with a later reading, which would hold another car's charging. Without a counted reading (a planned hour holds
        the plan's kWh until it ends) its kWh come from the charger's power, which was this car's then, all as grid
        power. Without either the entry goes."""
        start = self.current_charging_session.get("start")
        if start is None:
            return
        entry = self.charging_history_db.get(start)
        if isinstance(entry, dict):
            begin, end = entry.get("start_charger_meter"), entry.get("end_charger_meter")
            counted = end - begin if _finite(begin) and _finite(end) else 0.0
            problem = None
            if counted <= 0.1:
                counted, problem = self._book_from_power(start, entry)
            if counted > 0.1:
                entry["ended"] = self.now().strftime("%H:%M")
            else:
                if problem:
                    self._keep_unbooked(start, entry, problem)
                del self.charging_history_db[start]
            self.mark_dirty("charging_history")
        self.reset_current_charging_session()

    def _close_open_entry_of_a_car_away(self, key: datetime.datetime, entry: dict) -> None:
        """An entry still open at a start while the car is away from the charger (history/load.py): it ends with what the meter
        counted until the last save, never with the meter now, which holds another car's charging. Nothing counted: it goes."""
        begin, end = entry.get("start_charger_meter"), entry.get("end_charger_meter")
        if _finite(begin) and _finite(end) and end - begin > 0.1:
            entry["ended"] = self.now().strftime("%H:%M")
            entry["left_charger"] = True
        else:
            del self.charging_history_db[key]
        self.mark_dirty("charging_history")

    def _configured_power_entity(self) -> str:
        return self.config["charger"]["entity_ids"]["charger_power_entity_id"]

    def _book_from_power(
        self, start: datetime.datetime, entry: dict, end: datetime.datetime | None = None, retry: bool = False, allow_unpriced: bool = False
    ) -> tuple[float, str | None]:
        """Write the session's kWh and cost from the charger's average power from its start to its end (now); returns
        (kWh, problem). Nothing booked is (0, None) when the charger drew almost nothing, and (0, problem) when it could not
        be booked and may be later: "no_power" (no readings of the charger's power), "no_price" or "error".

        A retry (the end is in the past) reads the recorded states of the window only: the hourly statistics of the hour
        the session ended in also hold what the next car charged after it."""
        log = _LOGGER.debug if retry else _LOGGER.warning
        try:
            now = end or self.now()
            power_id = self._configured_power_entity()
            if retry:
                readings = self.history.get_values(power_id, start, now, float_type=True, convert_to="kW")
                average = sum(readings) / len(readings) if readings else None
            else:
                average = self.history.get_average_value(power_id, start, now, convert_to="kW", error_state=None)
            if average is None:
                log("No readings of the charger's power for the session of %s: its charging is not booked yet", start)
                return 0.0, "no_power"  # not 0 kW: a charger that was idle gives readings of 0
            kwh = round(abs(float(average)) * max((now - start).total_seconds(), 0.0) / 3600, 3)
            if not _finite(kwh) or kwh <= 0.1:
                return 0.0, None
            price = entry.get("unit")
            if not _finite(price) or price == 0:
                # an entry's unit of 0 is "no price known" (a failed or unpriced hour), not free charging
                try:
                    price = self._highest_buy_price(start, now)
                except Exception as err:  # noqa: BLE001
                    if not allow_unpriced:
                        raise
                    log("Could not look up a price for the session of %s: %s %s", start, err, type(err))
                    price = None  # the last try: the kWh are known and are kept without a price
            if not _finite(price):
                if not allow_unpriced:
                    # no price at all: nothing is booked (not a cost of 0, which would look like free charging)
                    log("No price for the session of %s: its charging is not booked yet", start)
                    return 0.0, "no_price"
                price = None  # given up: the kWh are kept with no price (kWh_unpriced), not as a price of 0

        except Exception as err:  # noqa: BLE001
            log("Could not read the charger's power for the session of %s: %s %s", start, err, type(err))
            return 0.0, "error"
        entry.update(
            kWh=kwh, kWh_from_grid=kwh, kWh_from_local_energy=0.0, solar_kwh_of_local_energy=0.0, powerwall_kwh_of_local_energy=0.0,
            cost=round(kwh * price, 3) if price is not None else 0.0, unit=round(price, 3) if price is not None else 0.0,
            percentage=round(self.kwh_to_percentage(kwh, include_charging_loss=True), 1),
        )
        # a price that is known now prices the whole charge: an unpriced marker the entry carried (a planned one) is cleared, never left
        if price is None or "kWh_unpriced" in entry:
            entry["kWh_unpriced"] = kwh if price is None else 0.0
        if _finite(entry.get("start_charger_meter")):
            entry["end_charger_meter"] = entry["start_charger_meter"] + kwh
        return kwh, None

    def _keep_unbooked(self, start: datetime.datetime, entry: dict, problem: str) -> None:
        """A session that could not be booked: kept (not the entry itself, its kWh are a plan's) to be tried again at the next jobs."""
        _LOGGER.warning(
            "The charging session of %s could not be booked (%s): it is tried again for %s hours", start, problem, UNBOOKED_GIVE_UP_HOURS
        )
        kept = [record for record in (self.unbooked_sessions or []) if _time(record.get("start")) != start]
        now = self.now().replace(tzinfo=None)
        # tried: now (this job has just tried), so the next try is after UNBOOKED_RETRY_MINUTES
        # power_entity: the sensor the session was measured by (a car that moves to another charger gets another one)
        record = {
            "start": start.isoformat(), "end": now.isoformat(), "entry": dict(entry), "tried": now.isoformat(),
            "power_entity": self._configured_power_entity(), "problem": problem,
        }
        self.unbooked_sessions = [*kept, record]
        self.mark_dirty("runtime")

    def retry_unbooked_sessions(self) -> None:
        """Run at the start of a job: book the sessions kept by _keep_unbooked() when the power or the price is there now."""
        if not self.unbooked_sessions:
            return
        now = self.now().replace(tzinfo=None)
        remaining: list[dict] = []
        for record in self.unbooked_sessions:
            start, end, tried = _time(record.get("start")), _time(record.get("end")), _time(record.get("tried"))
            entry = record.get("entry")
            if start is None or end is None or not isinstance(entry, dict):
                continue
            if now - end > datetime.timedelta(hours=UNBOOKED_GIVE_UP_HOURS):
                if record.get("power_entity") == self._configured_power_entity() and start not in self.charging_history_db:
                    # one last try: with the power known the kWh are booked, with no price when it never came (not dropped, not a price of 0)
                    given_up = dict(entry)
                    kwh, _problem = self._book_from_power(start, given_up, end, retry=True, allow_unpriced=True)
                    if kwh > 0.1:
                        given_up["ended"] = end.strftime("%H:%M")
                        given_up["left_charger"] = True
                        self.charging_history_db[start] = given_up
                        self.charging_history_combine_and_set()
                        self.mark_dirty("charging_history")
                        _LOGGER.warning("The charging session of %s is booked at the last try%s: %.2f kWh", start, " without a price" if given_up.get("kWh_unpriced") else "", kwh)
                        continue
                _LOGGER.warning("The charging session of %s could not be booked in %s hours: it is dropped", start, UNBOOKED_GIVE_UP_HOURS)
                continue
            if tried is not None and now - tried < datetime.timedelta(minutes=UNBOOKED_RETRY_MINUTES):
                remaining.append(record)
                continue
            if record.get("power_entity") != self._configured_power_entity():
                # the car has another charger (or another power sensor) now: its readings are not those of the session
                _LOGGER.warning("The charging session of %s can not be booked: the charger's power sensor is another one now", start)
                continue
            entry = dict(entry)
            kwh, problem = self._book_from_power(start, entry, end, retry=True)
            if kwh > 0.1 and start not in self.charging_history_db:
                entry["ended"] = end.strftime("%H:%M")
                entry["left_charger"] = True
                self.charging_history_db[start] = entry
                self.charging_history_combine_and_set()
                self.mark_dirty("charging_history")
                _LOGGER.info("The charging session of %s is booked now: %.2f kWh", start, kwh)
            elif problem:
                remaining.append({**record, "tried": now.isoformat(), "problem": problem})  # the reason may have changed (no price now, no power before)
        if remaining != self.unbooked_sessions:
            self.unbooked_sessions = remaining
            self.mark_dirty("runtime")

    def unbooked_sessions_state(self) -> list[dict]:
        """The records for the runtime state."""
        return [dict(record) for record in (self.unbooked_sessions or [])]

    def unbooked_sessions_load(self, stored) -> None:
        """Restore the records; anything that is not a record with a start, an end and an entry is left out."""
        self.unbooked_sessions = [
            {
                "start": record["start"], "end": record["end"], "entry": dict(record["entry"]), "tried": record.get("tried"),
                "power_entity": record.get("power_entity"), "problem": record.get("problem"),
            }
            for record in (stored if isinstance(stored, list) else [])
            if isinstance(record, dict) and _time(record.get("start")) is not None and _time(record.get("end")) is not None
            and isinstance(record.get("entry"), dict)
        ]

    def _mark_last_entry_closed(self) -> None:
        """A restart in the same clock hour reopens the newest entry (history/load.py): not one the car left the charger
        after, it would count what the next car charges."""
        keys = [key for key in self.charging_history_db if isinstance(key, datetime.datetime)]
        if keys and isinstance(entry := self.charging_history_db[max(keys)], dict):
            entry["left_charger"] = True
            self.mark_dirty("charging_history")

    def _charger_taken_back(self) -> None:
        """The count starts at the meter's reading now. Without one the car stays away until it can be read."""
        if configured := self._configured_charger_meter():
            same = bool((self.charger_meter_source or {}).get("entity_id")) and not self._meter_changed(self._current_registry_id())
            if same:
                self._sync_meter_unit()  # (not compared while the car was away)
            reading = self._charger_meter_reading()
            if reading is None:
                return
            source = self.charger_meter_source or {}
            registry_id = self._current_registry_id()
            if registry_id is None and source.get("entity_id") == configured:
                registry_id = source.get("registry_id")
            self.charger_meter_source = {"entity_id": configured, "registry_id": registry_id, "since": self.now().replace(tzinfo=None), "baseline": reading}
            if not same:
                self._note_meter_unit(reading)  # of the same meter the record stays: it knows the unit of a meter that lost it
            if self.is_calculating_charging_loss():
                self.charging_loss_charger_begin_kwh = reading
        anchor = self.virtual_charge_anchor
        if isinstance(anchor, dict) and anchor.get("meter") is not None:
            self.virtual_charge_anchor = {**anchor, "meter": None}
        self.drop_virtual_charge_power()
        self._battery_simulation_from_now()
        self.charger_was_away = False
        self.mark_dirty("runtime")

    def _battery_simulation_from_now(self) -> None:
        """The simulated level is kept and counts from the meter's reading now."""
        if self.battery_simulation and (kwh := self.charger_meter_kwh()) is not None:
            simulation = self.battery_simulation
            self.battery_simulation = {**simulation, "base": simulation["level"], "meter": kwh, "counted": simulation["kwh"]}

    # ------------------------------------------------------------------ #
    # The unit of the meter
    # ------------------------------------------------------------------ #

    def _meter_label(self) -> str:
        """The meter's unit as Home Assistant has it now, "" without one."""
        unit = (self._snap.units or {}).get(self._configured_charger_meter()) if self._snap is not None else None
        return "" if unit is None else str(unit).strip()

    def _meter_raw(self) -> float | None:
        """The meter's own number now, None when it gives none (then only its last value in the history is left)."""
        state = self._snap.states.get(self._configured_charger_meter()) if self._snap is not None else None
        try:
            value = float(state) if state not in ENTITY_UNAVAILABLE_STATES else None
        except (TypeError, ValueError):
            return None
        return value if _finite(value) else None

    def _recorded_unit(self) -> dict | None:
        """The record of the unit when it is the configured meter's."""
        return None if self.charger_meter_source is None or self._meter_changed(self._current_registry_id()) else self.charger_meter_unit

    def _meter_unit_unsettled(self) -> bool:
        """The unit is another one than what was counted in, and _sync_meter_unit has not settled it: only the last value from the
        history is there, or 0, or the car is away."""
        if not (self.charger_meter_source or {}).get("entity_id") or self._meter_changed(self._current_registry_id()):
            return False
        record, label = self.charger_meter_unit, self._meter_label()
        if record is not None and (label == record["unit"] or (not label and self._meter_raw() is None)):
            return False  # (a state without a value can lack its unit)
        factor = energy_factor_to_kwh(label)
        return factor is not None and factor != (record["factor"] if record else 1.0)

    def _meter_factor(self) -> float | None:
        """What brings the meter's number to kWh, None when its unit is no energy or is not known."""
        record, label = self._recorded_unit(), self._meter_label()
        if record is not None and (label == record["unit"] or (not label and self._meter_raw() is None)):
            return record["factor"]
        return None if self._meter_unit_unsettled() else energy_factor_to_kwh(label)

    def charger_meter_kwh(self, try_history: bool = False) -> float | None:
        """The charger's kWh meter in kWh, whatever its unit: every reader of the meter reads it here. None when it is unknown or its
        unit is no energy. try_history: the last value of the past day when it gives none now."""
        entity_id = self._configured_charger_meter()
        if not entity_id or self._snap is None or self._meter_change_failed or (factor := self._meter_factor()) is None:
            return None
        value = self.get_state(entity_id, float_type=True, try_history=try_history, error_state=None)
        return _in_kwh(value, factor) if _finite(value) else None

    def _note_meter_unit(self, reading: float | None = None) -> None:
        """The unit of a meter whose count starts now (nothing of the unit before counts), at this reading in kWh. Also when it is the last
        value from the history: without the record its count would be taken for raw numbers."""
        self.charger_meter_unit = self.charger_meter_unread_since = None
        factor, raw = energy_factor_to_kwh(self._meter_label()), self._meter_raw()
        if factor is not None and (reading is not None or raw is not None):
            self._store_meter_unit(self._meter_label(), factor, _in_kwh(raw, factor) if reading is None else reading)

    def charger_meter_lost_unit(self, entity_id: str) -> str | None:
        """The unit this meter had and is still read in, though it has none any more, "" when that is not so (health_checks.py tells it: the
        meter can be in kWh now). None: not known yet, the record is not loaded."""
        if not self.charger_meter_loaded:
            return None
        source, record = self.charger_meter_source or {}, self.charger_meter_unit
        lost = record is not None and record["unit"] == "" and record["factor"] != 1.0 and source.get("entity_id") == entity_id
        return energy_unit_of(record["factor"]) or "?" if lost else ""

    def _store_meter_unit(self, label: str, factor: float, kwh: float) -> None:
        before = self.charger_meter_unit
        self.charger_meter_unit = {"unit": label, "factor": factor, "kwh": kwh}
        if before is None or (before["unit"], before["factor"]) != (label, factor):
            self.mark_dirty("runtime")  # (not for every reading: the last saved one is near enough for _counts_on)

    def _sync_meter_unit(self) -> None:
        """Compare the meter's unit with the recorded one, at a reading (see the module text)."""
        raw, label = self._meter_raw(), self._meter_label()
        if raw is None:
            return
        now = self.now().replace(tzinfo=None)
        if energy_factor_to_kwh(label) is None:
            if self.charger_meter_unread_since is None:  # there is no reading, and what was counted waits for one
                self.charger_meter_unread_since = now
                self.mark_dirty("runtime")
            return
        if (reading := self._settle_meter_unit(raw, label)) is None or (unread := self.charger_meter_unread_since) is None:
            return
        self.charger_meter_unread_since = None
        self.mark_dirty("runtime")
        if now - unread > datetime.timedelta(hours=METER_UNREAD_HOURS):
            _LOGGER.warning("The unit of the charger's kWh meter could not be read since %s: counting starts again from its reading (%s kWh)", unread, reading)
            self.charger_meter_source = {**self.charger_meter_source, "since": now, "baseline": reading}
            self._count_from_reading(reading)

    def _settle_meter_unit(self, raw: float, label: str) -> float | None:
        """The reading in kWh, with its unit recorded and the count moved to it. None: the value does not tell."""
        record = self.charger_meter_unit
        if record is not None and label == record["unit"]:
            reading = _in_kwh(raw, record["factor"])
            self._store_meter_unit(label, record["factor"], reading)
            return reading
        factor, before = energy_factor_to_kwh(label), record["factor"] if record is not None else 1.0
        new = record is None and not self._counted_before()
        if raw == 0.0 and factor != before and not new:
            return None  # 0 is 0 in every unit (a sensor that is starting can show it without its unit): the next reading tells
        reading = _in_kwh(raw, factor)
        reference = record["kwh"] if record is not None else self._last_counted_meter()
        if record is not None and not label and factor != before:
            if not _kwh_without_unit(raw, as_before := _in_kwh(raw, before), reference):
                _LOGGER.warning("The charger's kWh meter has no unit any more: it is still read in %s", record["unit"])
                factor, reading = before, as_before
            self._store_meter_unit(label, factor, reading)
            return reading
        if record is not None:
            goes_on = _counts_on(reading, raw * before, reference)
        else:
            # raw numbers, unless the record was lost (a lost runtime state, an older version in between): then the last count fits the
            # reading in kWh and is not above it. A count converted twice would be a charge of all the meter ever counted
            goes_on = reference is not None and reading >= reference - 0.01 and _counts_on(reading, raw, reference)
        if factor == before or new or goes_on:
            self._store_meter_unit(label, factor, reading)
            return reading
        self._store_meter_unit(label, factor, reading)
        self.mark_dirty("runtime")
        if record is not None:
            _LOGGER.warning(
                "The charger's kWh meter is in %s now and was read in %s: counting starts again from its reading (%s kWh)",
                label, record["unit"] or "kWh (it had no unit)", reading,
            )
            self.charger_meter_source = {**self.charger_meter_source, "since": self.now().replace(tzinfo=None), "baseline": reading}
            self._count_from_reading(reading)
            return reading
        self._raw_count_to_kwh(factor, reading)
        _LOGGER.warning(
            "The charger's kWh meter is in %s, but the history was counted without its unit: counting starts again from %s kWh, "
            "the entries in the history are not changed", label, self.charger_meter_source["baseline"],
        )
        if label not in ("Wh", "MWh"):
            self._virtual_count_from_now()  # the virtual level and the simulation read only Wh and MWh in their unit then
        return reading

    def _closed_entries(self) -> list[tuple[datetime.datetime, dict]]:
        """The newest first. (An entry that is left open is dropped at the next charge, history/combine.py.)"""
        db = self.charging_history_db
        keys = sorted((key for key in db if isinstance(key, datetime.datetime) and isinstance(db[key], dict)), reverse=True)
        return [(key, db[key]) for key in keys if db[key].get("ended") != ">"]

    def _counted_before(self) -> bool:
        """Whether anything was counted from the meter: the history, a public charge that waits for its cost, or a loss measurement."""
        return (
            self._last_counted_meter() is not None
            or any(_finite(waiting.get("charger_meter")) for waiting in self.public_charging_sessions)
            or (self.is_calculating_charging_loss() and self.charging_loss_charger_begin_kwh > 0.0)
        )

    def _last_counted_meter(self) -> float | None:
        """What the meter showed when the history last counted it: what the open session has counted to, else the end meter of the newest
        entry that has one, None without any."""
        session = self.current_charging_session
        if session.get("start") is not None and _finite(start := session.get("start_charger_meter")):
            end = (self.charging_history_db.get(session["start"]) or {}).get("end_charger_meter")
            return max(start, end) if _finite(end) else start  # (0 while the sensor started is no end)
        return next((meter for key, entry in self._closed_entries() if (meter := self._counted_to(key, entry)) is not None), None)

    def _raw_count_to_kwh(self, factor: float, reading: float) -> None:
        """The history was counted in the meter's raw numbers: the count goes on in kWh, never above the reading, and the closed entries
        stay. An open session goes on from its start. Without one the charging after the newest entry is still to be booked, so the
        count starts at the end of that entry, with what the meter showed then."""
        def kwh(value: float) -> float:
            return min(_in_kwh(value, factor), reading)

        now = self.now().replace(tzinfo=None)
        since, baseline = now, reading
        session = self.current_charging_session
        if session.get("start") is not None:
            entry = self.charging_history_db.get(session["start"])
            for item in (session, entry):
                for key in ("start_charger_meter", "end_charger_meter"):
                    if isinstance(item, dict) and _finite(item.get(key)):
                        item[key] = kwh(item[key])
            self.mark_dirty("charging_history")
        elif (counted := self._last_counted_meter()) is not None:
            baseline = kwh(counted)
            closed = max(self._entry_end_time(key, entry) for key, entry in self._closed_entries()) + datetime.timedelta(seconds=1)
            if closed < now - datetime.timedelta(seconds=1):
                since = max(closed, self.charger_meter_since() or closed)
        if math.isclose(factor, 0.001):
            self.charger_meter_raw = {"from": self.charger_meter_since(), "until": since}
        self.charger_meter_source = {**self.charger_meter_source, "since": since, "baseline": baseline}
        for waiting in self.public_charging_sessions:  # its cost is entered later
            if _finite(waiting.get("charger_meter")):
                waiting["charger_meter"] = kwh(waiting["charger_meter"])
        if self.is_calculating_charging_loss():
            self.charging_loss_charger_begin_kwh = kwh(self.charging_loss_charger_begin_kwh)

    def _meter_changed(self, current_registry_id: str | None) -> bool:
        """The configured entity is another one than the recorded one, and not a rename of it (the same registry id on both sides)."""
        source = self.charger_meter_source
        configured = self._configured_charger_meter()
        if not source or not source["entity_id"] or not configured or source["entity_id"] == configured:
            return False
        stored = source.get("registry_id")
        return not (stored is not None and current_registry_id is not None and stored == current_registry_id)

    def _store_source(self, source: dict, registry_id: str | None) -> None:
        """The record with the registry id of the configured meter, when it is known: a known id is never replaced by None."""
        if registry_id is not None:
            source = {**source, "registry_id": registry_id}
        if source != self.charger_meter_source:
            self.charger_meter_source = source
            self.mark_dirty("runtime")

    def _charger_meter_changed(self, configured: str, reading: float, registry_id: str | None) -> None:
        now = self.now().replace(tzinfo=None)
        previous = self.charger_meter_source["entity_id"]
        self.charger_meter_source = {"entity_id": configured, "registry_id": registry_id, "since": now, "baseline": reading}
        self._note_meter_unit(reading)
        self.mark_dirty("runtime")
        _LOGGER.warning("The charger's kWh meter changed from %s to %s: counting starts again from its first reading (%s)", previous, configured, reading)
        self._count_from_reading(reading)

    def _count_from_reading(self, reading: float) -> None:
        """Everything that is counted right now counts from this reading: what the meter showed before it says nothing any more."""
        self._virtual_count_from_now()
        session = self.current_charging_session
        if session.get("start") is not None:
            session["start_charger_meter"] = reading  # a session that started before the change counts from the new meter
            self.mark_dirty("charging_history")
        if self.is_calculating_charging_loss():
            self._stop_charging_loss_on_change()

    def _virtual_count_from_now(self) -> None:
        """The virtual levels, the kWh of this charge and the level watch count from the meter's reading now."""
        self.charger_meter_changed_at_start = True
        anchor = self.virtual_charge_anchor
        if isinstance(anchor, dict) and anchor.get("meter") is not None:
            self.virtual_charge_anchor = {**anchor, "meter": None}
            self.mark_dirty("runtime")
        if self.connection_kwh is not None:
            self.connection_kwh = {**self.connection_kwh, "meter": None, "last": None, "pending": None, "before": None}
        self._battery_simulation_from_now()
        self.level_watch = None
        self.drop_virtual_charge_power()  # the waiting measurements of a virtual EV counted the old meter

    def _stop_charging_loss_on_change(self) -> None:
        """A measurement that counted the old meter is stopped, as when the charger's meter is unavailable: reset, switched off, told."""
        self._stop_charging_loss(self.t('ui.calculate_charging_loss.meter_changed'))

    def _stop_charging_loss(self, reason: str) -> None:
        self.charging_loss_car_begin_battery_level = 0.0
        self.charging_loss_car_begin_kwh = 0.0
        self.charging_loss_charger_begin_kwh = 0.0
        self.charging_loss_charging_completed = False
        self.mark_dirty("runtime")
        self.set_setting("calculate_charging_loss", False)
        message = f"{self.t('ui.calculate_charging_loss.failed')}:\n{reason}"
        self.my_notify(message, title=f"{self.title} {self.t('ui.calculate_charging_loss.failed_title')}", always=True, persistent_notification=True)

    def _current_registry_id(self) -> str | None:
        """The entity registry id of the configured meter, as the job's snapshot has it (None when not known)."""
        return getattr(self._snap, "charger_meter_registry_id", None) if self._snap is not None else None

    def _configured_charger_meter(self) -> str:
        return str(self.config["charger"]["entity_ids"].get("kwh_meter_entity_id") or "")

    def _charger_meter_reading(self) -> float | None:
        """The configured kWh meter now, or its last value of the past day, in kWh; None when it is unknown."""
        return self.charger_meter_kwh(try_history=True)
