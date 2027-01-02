"""The recorded kWh meter: which one the history counts from, and the change to another one."""
from __future__ import annotations

import contextlib
import datetime
import logging
from collections.abc import Iterator

from .booking import ChargerMeterBooking
from .common import _finite, _time
from .units import ChargerMeterUnits

_LOGGER = logging.getLogger(__name__)

METER_STEP = "comparing the charger's kWh meter with the one the history counts from"  # (run_step, control/fail_safe.py)


def _registry_id(value) -> str | None:
    return value if isinstance(value, str) and value else None


class ChargerMeterSource(ChargerMeterBooking, ChargerMeterUnits):
    """The recorded kWh meter: {"entity_id", "registry_id" (None when not known), "since" (naive local time of the change or None),
    "baseline" (kWh at the change or None)}."""

    charger_meter_source: dict | None = None
    _meter_change_failed: bool = False  # the comparison failed in this job: there is no reading (_meter_change)
    charger_meter_loaded: bool = False  # the record is loaded (startup): only then is the meter compared at the start of a job
    charger_meter_changed_at_start: bool = False  # committed during this start: virtual EV measurements loaded after it are dropped again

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
        # (charger_unit/): _charger_taken_back starts the count at the one that is configured then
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
