"""The unit of the charger's kWh meter: every reading in kWh, and a meter whose unit changes or goes."""
from __future__ import annotations

import datetime
import logging
import math

from ...const import ENTITY_UNAVAILABLE_STATES
from ...utils.energy import energy_factor_to_kwh, energy_unit_of
from .common import _finite, _time

_LOGGER = logging.getLogger(__name__)

METER_UNREAD_HOURS = 24  # a unit that was no energy for longer: when the kWh were charged, and their price, is not known any more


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


class ChargerMeterUnits:
    """Reads the meter in kWh, whatever its unit, and settles what a changed or missing unit means for the count."""

    # {"unit" (as Home Assistant gives it, "" without one), "factor" (to kWh), "kwh" (the last reading)} of the recorded meter; None:
    # its unit was never read
    charger_meter_unit: dict | None = None
    # {"from", "until"} (naive local times, "from" None: from the first): the entries counted from a meter in Wh that was read as kWh,
    # which the repair of them goes by (history/wh_repair.py). Runtime state
    charger_meter_raw: dict | None = None
    charger_meter_unread_since: datetime.datetime | None = None  # since when its unit is no energy (naive local time)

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
        """The unit this meter had and is still read in, though it has none any more, "" when that is not so (health_checks/ tells it: the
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
