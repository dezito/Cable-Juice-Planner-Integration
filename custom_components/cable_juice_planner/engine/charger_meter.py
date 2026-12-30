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
"""
from __future__ import annotations

import datetime
import logging
import math

_LOGGER = logging.getLogger(__name__)

UNBOOKED_GIVE_UP_HOURS = 24  # the power readings of the buffers reach back about two days, a price is there or never
UNBOOKED_RETRY_MINUTES = 10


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


class ChargerMeterSource:
    """The recorded kWh meter: {"entity_id", "registry_id" (None when not known), "since" (naive local time of the change or None),
    "baseline" (kWh at the change or None)}."""

    charger_meter_source: dict | None = None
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

    def charger_meter_since(self) -> datetime.datetime | None:
        """When the counting started again (the first reading of the new meter), None when it never did."""
        source = self.charger_meter_source
        return source["since"] if source else None

    def charger_meter_pending(self) -> bool:
        """A changed meter whose first reading is not taken yet: nothing counted from the old chain can be completed."""
        return self._meter_changed(self._current_registry_id())

    def charger_meter_chain(self, key, entry: dict) -> float | None:
        """The meter the charging after this entry counts from. An entry closed before the change counts from the new meter's reading at
        the change; one closed after it has its own end meter, which is the new meter's. None while the change is pending."""
        if self.charger_meter_pending():
            return None
        end_meter = entry.get("end_charger_meter")
        since = self.charger_meter_since()
        if since is None or not isinstance(key, datetime.datetime):
            return end_meter if _finite(end_meter) else None
        if entry.get("ended") == ">" or self._entry_end_time(key, entry) >= since:
            return end_meter if _finite(end_meter) else None
        baseline = self.charger_meter_source["baseline"]
        return baseline if _finite(baseline) else None

    def sync_charger_meter_source(self) -> None:
        """Compare the configured kWh meter with the record (run in a job, before any history is counted)."""
        configured = self._configured_charger_meter()
        source = self.charger_meter_source
        # away from the charger nothing is counted, and the car may come back to another charger with its own meter
        # (charger_unit.py): _charger_taken_back starts the count at the one that is configured then
        if source is None or not configured or self.charger_was_away:
            return
        current = self._current_registry_id()
        if not source["entity_id"]:
            self._store_source({**source, "entity_id": configured}, current)
            return
        if not self._meter_changed(current):
            if source["entity_id"] != configured:  # a rename of the same sensor: only its entity id changes
                source = {**source, "entity_id": configured}
            self._store_source(source, current)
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
            self._charger_taken_away()
        else:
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
            reading = self._charger_meter_reading()
            if reading is None:
                return
            source = self.charger_meter_source or {}
            registry_id = self._current_registry_id()
            if registry_id is None and source.get("entity_id") == configured:
                registry_id = source.get("registry_id")
            self.charger_meter_source = {"entity_id": configured, "registry_id": registry_id, "since": self.now().replace(tzinfo=None), "baseline": reading}
            if self.is_calculating_charging_loss():
                self.charging_loss_charger_begin_kwh = reading
        anchor = self.virtual_charge_anchor
        if isinstance(anchor, dict) and anchor.get("meter") is not None:
            self.virtual_charge_anchor = {**anchor, "meter": None}
        self.drop_virtual_charge_power()
        if self.battery_simulation and (kwh := self.charger_meter_kwh()) is not None:
            simulation = self.battery_simulation
            self.battery_simulation = {**simulation, "base": simulation["level"], "meter": kwh, "counted": simulation["kwh"]}
        self.charger_was_away = False
        self.mark_dirty("runtime")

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
        self.mark_dirty("runtime")
        self.charger_meter_changed_at_start = True
        _LOGGER.warning("The charger's kWh meter changed from %s to %s: counting starts again from its first reading (%s)", previous, configured, reading)
        anchor = self.virtual_charge_anchor
        if isinstance(anchor, dict) and anchor.get("meter") is not None:
            self.virtual_charge_anchor = {**anchor, "meter": None}
            self.mark_dirty("runtime")
        self.drop_virtual_charge_power()  # the waiting measurements of a virtual EV counted the old meter
        session = self.current_charging_session
        if session.get("start") is not None:
            session["start_charger_meter"] = reading  # a session that started before the change counts from the new meter
            self.mark_dirty("charging_history")
        if self.is_calculating_charging_loss():
            self._stop_charging_loss_on_change()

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
        """The configured kWh meter now, in kWh, None when it is unknown."""
        value = self.get_state(self._configured_charger_meter(), float_type=True, error_state=None)
        return value if _finite(value) else None
