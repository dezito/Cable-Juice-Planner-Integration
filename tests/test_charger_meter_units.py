"""The charger's kWh meter in any energy unit (Wh, kWh, MWh ...): every reader gets kWh (engine/charger_meter/ charger_meter_kwh).

A meter that changes its unit, loses it or gets it corrected never makes an enormous or a negative charge, and history that was
counted without the unit (before the unit was read) is neither rewritten nor subtracted from a reading in kWh."""
from __future__ import annotations

import copy
import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.control.connection_kwh import new_connection
from custom_components.cable_juice_planner.utils.codec import decode, encode
from custom_components.cable_juice_planner.utils.formatting import emoji_parse

from .engine_helpers import OPTIONS, PLUGGED_IN, TEXTS, snapshot
from .test_unbooked_charging import LAST_KEY, METER, _at, _engine, _entry, _rows

LIFETIME = "sensor.charger_lifetime_kwh"
SESSION_DATA = {"Price": 3.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0}
MANUAL_DATA = {**SESSION_DATA, "manual": True}
SIZE = {"Wh": 1000.0, "kWh": 1.0, "MWh": 0.001, None: 1.0, "": 1.0}  # what one kWh reads in the unit; no unit is kWh
UNITS = pytest.mark.parametrize("unit", ["Wh", "kWh", "MWh", None])
LABELS = ("Wh", "kWh", "MWh")


def _meter_engine(monkeypatch, unit: str | None, last: float = 100.0, **kwargs) -> CJPEngine:
    """The history ends at 03:59 with the meter at 100 kWh, and the meter was last read there, in this unit."""
    kwargs.setdefault("entries", {_at(1, 0): _entry(ended="01:30", start_charger_meter=84.0, end_charger_meter=92.0), LAST_KEY: _entry()})
    engine = _engine(monkeypatch, **kwargs)
    engine.charger_meter_unit = {"unit": unit or "", "factor": 1.0 / SIZE[unit], "kwh": last}
    return engine


def _job(engine: CJPEngine, now: datetime.datetime, function, *args, reading, unit: str | None, buffer: list | None = None, **status):
    """A job with the meter's state as Home Assistant has it: the raw reading and its unit (None: no unit attribute)."""
    snap = snapshot(now, **{**PLUGGED_IN, **status})
    snap.states[METER] = str(reading)
    if unit is not None:
        snap.units[METER] = unit
    if buffer is not None:
        snap.buffers = {METER: buffer}
    result = engine.run_job(snap, function, *args)
    assert result.error is None, result.error
    return result


def _session(engine: CJPEngine, readings: list[tuple]) -> dict:
    """A manual session: started at the first reading, updated at those between, ended at the last. Returns its entry."""
    for number, (raw, unit) in enumerate(readings):
        charging_type, data = ("manual", MANUAL_DATA) if number < len(readings) - 1 else ("", None)
        _job(engine, _at(16, 5 * number), engine.charging_history, data, charging_type, reading=raw, unit=unit)
        for entry in engine.charging_history_db.values():
            assert -0.1 <= entry["kWh"] < 50.0, entry
    return engine.charging_history_db.get(_at(16, 0))


# --- the units ----------------------------------------------------------------------------------------------------------


def test_the_energy_units_are_the_ones_of_home_assistant() -> None:
    from homeassistant.util.unit_conversion import EnergyConverter  # noqa: PLC0415

    from custom_components.cable_juice_planner.utils.energy import ENERGY_UNITS, energy_factor_to_kwh  # noqa: PLC0415

    assert set(ENERGY_UNITS) == {str(unit) for unit in EnergyConverter.VALID_UNITS}
    for unit in ENERGY_UNITS:
        assert energy_factor_to_kwh(unit) == pytest.approx(EnergyConverter.convert(1.0, unit, "kWh"), rel=1e-9)


@pytest.mark.parametrize(
    ("unit", "factor"),
    [(None, 1.0), ("", 1.0), (" ", 1.0), ("kwh", 1.0), ("KWh", 1.0), ("wh", 0.001), (" kWh", 1.0),
     ("кВт·ч", 1.0), ("кВт·год", 1.0), ("кВт*ч", 1.0), ("кВтч", 1.0), ("kW·h", 1.0), ("kW⋅h", 1.0), ("kW h", 1.0), ("kW\u00a0h", 1.0), ("kW*h", 1.0),
     ("kW-h", 1.0), ("kW.h", 1.0), ("W·h", 0.001), ("W h", 0.001), ("Вт·ч", 0.001), ("Вт·год", 0.001),
     ("mW·h", None), ("MW·h", None), ("мВт·ч", None), ("МВт·ч", None), ("kW/h", None), ("кВт", None), ("кВт/ч", None), ("kvar·h", None), ("kVA·h", None),
     ("mwh", None), ("kW", None), ("W", None), ("m³", None), ("%", None), ("kvarh", None), ("kr/kWh", None), (5, None)],
)
def test_no_unit_is_kwh_and_a_unit_that_is_no_energy_is_never_guessed(unit, factor) -> None:
    """kwh and wh can only mean one thing; mwh can be MWh or mWh."""
    from custom_components.cable_juice_planner.utils.energy import energy_factor_to_kwh  # noqa: PLC0415

    assert energy_factor_to_kwh(unit) == factor


# --- every reader, in every unit ----------------------------------------------------------------------------------------


@UNITS
def test_a_session_is_booked_in_kwh_whatever_the_meters_unit(monkeypatch, unit) -> None:
    engine = _meter_engine(monkeypatch, unit)
    size = SIZE[unit]
    entry = _session(engine, [(100.0 * size, unit), (103.5 * size, unit), (107.2 * size, unit)])
    assert entry["kWh"] == pytest.approx(7.2) and 0.5 < entry["unit"] < 4.0 and entry["cost"] == pytest.approx(7.2 * entry["unit"], abs=0.01)
    assert (entry["start_charger_meter"], entry["end_charger_meter"]) == (pytest.approx(100.0), pytest.approx(107.2))
    assert entry["percentage"] == pytest.approx(7.2 / engine.percentage_to_kwh(1.0, include_charging_loss=True), abs=0.1)


def test_a_kwh_meter_and_one_without_a_unit_give_the_very_same_history_as_before(monkeypatch) -> None:
    """The numbers of a kWh meter as they were before the unit was read: byte for byte the same with the unit and without one."""
    histories = []
    for unit in ("kWh", None):
        engine = _meter_engine(monkeypatch, unit)
        _session(engine, [(100.0, unit), (103.5, unit), (107.23, unit)])
        histories.append(encode(engine.charging_history_db))
        entry = engine.charging_history_db[_at(16, 0)]
        assert (entry["start_charger_meter"], entry["end_charger_meter"], entry["kWh"]) == (100.0, 107.23, 7.2)
        assert engine.charger_meter_source["since"] is None and engine.charger_meter_source["baseline"] is None
    assert histories[0] == histories[1]


@UNITS
def test_the_recalculation_of_the_hour_reads_the_unit(monkeypatch, unit) -> None:
    hour = _at(16, 0)
    entries = {LAST_KEY: _entry(), hour: _entry(ended="16:20", start_charger_meter=100.0, end_charger_meter=103.0, kWh=3.0, unit=2.0, cost=6.0)}
    engine = _meter_engine(monkeypatch, unit, last=103.0, entries=entries)
    monkeypatch.setattr(engine, "calc_local_energy_kwh", lambda *args, **kwargs: (0.0, 0.0, 0.0))
    monkeypatch.setattr(engine, "calc_kwh_price", lambda *args, **kwargs: 3.0)
    assert _job(engine, _at(16, 59), engine.charging_history_recalc_price, reading=104.0 * SIZE[unit], unit=unit).value is True
    entry = engine.charging_history_db[hour]
    assert entry["kWh"] == pytest.approx(4.0) and entry["cost"] == pytest.approx(12.0) and entry["end_charger_meter"] == pytest.approx(104.0)


@UNITS
def test_charging_no_session_booked_is_booked_in_kwh(monkeypatch, unit) -> None:
    engine = _meter_engine(monkeypatch, unit)
    assert _job(engine, _at(16, 20), engine.book_unbooked_charging, reading=102.208 * SIZE[unit], unit=unit).value is True
    entry = engine.charging_history_db[_at(16, 0)]
    assert entry["kWh"] == pytest.approx(2.208) and entry["end_charger_meter"] == pytest.approx(102.208)


@UNITS
def test_a_public_charge_keeps_the_home_meter_in_kwh(monkeypatch, unit) -> None:
    engine = _meter_engine(monkeypatch, unit)
    value = _job(
        engine, _at(16, 20), engine.manual_add_public_charging_session, _at(12, 0), None, None, None, 10.0, 40.0, False, True,
        reading=100.0 * SIZE[unit], unit=unit,
    ).value
    assert value["status"] == "success", value
    entry = engine.charging_history_db[_at(12, 0)]
    assert (entry["start_charger_meter"], entry["end_charger_meter"]) == (pytest.approx(100.0), pytest.approx(100.0))


@UNITS
def test_the_charging_loss_is_measured_in_kwh(monkeypatch, unit) -> None:
    """40 % to 80 %: the charger gives 10 % more than the car gets."""
    engine = _meter_engine(monkeypatch, unit)
    size = SIZE[unit]
    into_car = engine.config["ev_car"]["battery_size"] * 0.4
    settings = {"calculate_charging_loss": True}
    _job(engine, _at(16, 0), engine.calculate_charging_loss, "switch", True, reading=100.0 * size, unit=unit, settings=settings, level=40)
    assert engine.charging_loss_charger_begin_kwh == pytest.approx(100.0)
    end = {"unit": unit, "settings": settings, "level": 80, "status": "completed", "reading": (100.0 + into_car * 1.1) * size}
    assert _job(engine, _at(18, 0), engine.calculate_charging_loss, "status", "completed", "charging", **end).value == "wait_for_meter"
    _job(engine, _at(18, 5), engine.calculate_charging_loss, "timeout", **end)
    assert engine.config["charger"]["charging_loss"] == pytest.approx(-0.1, abs=0.001)


@UNITS
def test_the_lifetime_meter_is_read_in_its_unit(monkeypatch, unit) -> None:
    engine = _meter_engine(monkeypatch, unit)
    monkeypatch.setattr(engine, "is_solar_configured", lambda: True)
    engine.sensor_states["kwh_charged_by_solar"] = 250.0
    snap = snapshot(_at(16, 0), **PLUGGED_IN)
    snap.states[LIFETIME] = str(1000.0 * SIZE[unit])
    if unit is not None:
        snap.units[LIFETIME] = unit
    assert engine.run_job(snap, engine.solar_charged_percentage).error is None
    assert engine.sensor_states["solar_charged_percentage"] == pytest.approx(25.0)


# --- a unit that is no energy -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("unit", ["kW", "%", "m³", "mwh"])
def test_a_meter_in_a_unit_that_is_no_energy_books_nothing(monkeypatch, unit) -> None:
    engine = _meter_engine(monkeypatch, "kWh")
    before = copy.deepcopy(engine.charging_history_db)
    _job(engine, _at(16, 0), engine.charging_history, SESSION_DATA, "planned", reading=107.0, unit=unit)
    assert engine.current_charging_session["start"] is None
    assert _job(engine, _at(16, 20), engine.book_unbooked_charging, reading=102.208, unit=unit).value is False
    assert engine.charging_history_db == before
    # the unit is right again: the count goes on where it was, nothing is lost
    assert _job(engine, _at(16, 25), engine.book_unbooked_charging, reading=102.208, unit="kWh").value is True


def test_a_public_charge_is_not_lost_because_the_home_meter_cannot_be_read(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "kWh")
    engine.public_charging_sessions = [
        {"start_battery_level": 40.0, "end_battery_level": 60.0, "added_percentage": 20.0, "timestamp": _at(12, 0)}
    ]
    engine.sensor_states["public_charging_session_done"] = "on"
    _job(engine, _at(16, 0), engine.public_charging_session, "add_to_history", reading=5.0, unit="m³", settings={"public_charging_session_cost": 50.0})
    entry = engine.charging_history_db[_at(12, 0)]
    assert entry["public_cost"] == 50.0 and "end_charger_meter" not in entry


# --- the unit changes ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("first", "second"), [(a, b) for a in LABELS for b in LABELS if a != b])
def test_a_meter_that_changes_its_unit_during_a_charge_counts_on(monkeypatch, first, second) -> None:
    engine = _meter_engine(monkeypatch, first)
    a, b = SIZE[first], SIZE[second]
    entry = _session(engine, [(100.0 * a, first), (103.5 * a, first), (105.0 * b, second), (107.2 * b, second)])
    assert entry["kWh"] == pytest.approx(7.2) and entry["end_charger_meter"] == pytest.approx(107.2)
    assert engine.charger_meter_source["since"] is None


def test_a_reading_of_0_without_a_unit_while_the_sensor_starts_changes_nothing(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "MWh")
    _job(engine, _at(16, 0), engine.sync_charger_meter_source, reading=0, unit=None)
    assert _job(engine, _at(16, 20), engine.book_unbooked_charging, reading=0.102208, unit="MWh").value is True
    assert engine.charging_history_db[_at(16, 0)]["kWh"] == pytest.approx(2.208)
    assert engine.charger_meter_source["since"] is None


@pytest.mark.parametrize("lost", [None, ""])
def test_a_meter_that_loses_its_unit_is_read_in_the_unit_it_had(monkeypatch, lost) -> None:
    """The value goes on in Wh: read as kWh it was a charge of 5000 kWh."""
    engine = _meter_engine(monkeypatch, "Wh")
    entry = _session(engine, [(100000.0, "Wh"), (103500.0, "Wh"), (105000.0, lost), (106000.0, lost), (107200.0, "Wh")])
    assert entry["kWh"] == pytest.approx(7.2)


def test_the_unit_that_was_lost_is_remembered_over_a_restart(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "Wh")
    _job(engine, _at(16, 0), engine.sync_charger_meter_source, reading=100000.0, unit=None)
    saved = decode(encode({"runtime": engine._databases()["runtime"], "charging_history": engine.charging_history_db}))
    restarted = CJPEngine(const.build_config({**OPTIONS, "refund": 0.0}), "cjp_test", TEXTS)
    _job(restarted, _at(16, 10), restarted.startup, saved, reading=101000.0, unit=None)
    assert restarted.charger_meter_chain(LAST_KEY, restarted.charging_history_db[LAST_KEY]) == pytest.approx(100.0)
    snap = snapshot(_at(16, 15), **PLUGGED_IN)
    snap.states[METER] = "101000"
    seen: list = []
    assert restarted.run_job(snap, lambda: seen.append(restarted.charger_meter_kwh())).error is None
    assert seen == [pytest.approx(101.0)]


@pytest.mark.parametrize(
    ("before", "after", "raw"),
    [(None, "Wh", 100000.0), (None, "MWh", 0.1), ("Wh", "kWh", 100.0), ("kWh", "Wh", 100.0), ("MWh", "kWh", 100.0), ("kWh", "MWh", 100.0)],
)
def test_a_unit_that_is_corrected_while_the_value_goes_on_starts_the_count_again(monkeypatch, before, after, raw) -> None:
    """The same number in another unit: its difference to what was counted is no charging, in either direction."""
    engine = _meter_engine(monkeypatch, before, last=raw / SIZE[before], entries={
        _at(1, 0): _entry(), LAST_KEY: _entry(start_charger_meter=raw / SIZE[before] - 1.0, end_charger_meter=raw / SIZE[before]),
    })
    engine.virtual_charge_anchor = {"meter": raw / SIZE[before], "level": 40.0, "base": 40.0}
    engine.connection_kwh = {**new_connection(0.0), "meter": raw / SIZE[before], "kwh": 4.0}
    engine.battery_simulation = {"meter": raw / SIZE[before], "level": 45.0, "base": 40.0, "kwh": 3.0, "counted": 0.0}
    old = copy.deepcopy(engine.charging_history_db)
    entry = _session(engine, [(raw, before), (raw, before), (raw, after), (raw + 3.0 * SIZE[after], after)])
    assert entry["kWh"] == pytest.approx(3.0) and entry["cost"] == pytest.approx(3.0 * entry["unit"], abs=0.01)
    assert engine.charger_meter_source["baseline"] == pytest.approx(raw / SIZE[after])
    assert engine.virtual_charge_anchor["meter"] is None
    assert engine.connection_kwh["meter"] is None and engine.connection_kwh["kwh"] == 4.0
    assert engine.battery_simulation == {"meter": pytest.approx(raw / SIZE[after]), "level": 45.0, "base": 45.0, "kwh": 3.0, "counted": 3.0}
    assert {key: engine.charging_history_db[key]["kWh"] for key in old} == {key: value["kWh"] for key, value in old.items()}


# --- the recorder's last value (the meter is unavailable now) -----------------------------------------------------------


@UNITS
def test_the_last_value_of_an_unavailable_meter_is_read_in_its_unit(monkeypatch, unit) -> None:
    """Home Assistant keeps the unit on an unavailable state; one that lost it is read in the unit it had."""
    size = SIZE[unit]
    buffer = _rows((_at(16, 0), 100.0 * size), (_at(16, 15), 102.208 * size))
    for now_unit in (unit, None):
        engine = _meter_engine(monkeypatch, unit)
        assert _job(engine, _at(16, 20), engine.book_unbooked_charging, reading="unavailable", unit=now_unit, buffer=buffer).value is True
        assert engine.charging_history_db[_at(16, 0)]["kWh"] == pytest.approx(2.208)


def test_a_unit_that_changed_while_the_meter_is_unavailable_is_not_put_on_the_old_value(monkeypatch) -> None:
    """The last value was written in Wh; the sensor came back from an update in kWh and gives nothing yet: which unit the value has is
    not known, so nothing is booked and no session ends until it can be read."""
    engine = _meter_engine(monkeypatch, "Wh")
    buffer = _rows((_at(16, 0), 102208.0))
    assert _job(engine, _at(16, 20), engine.book_unbooked_charging, reading="unavailable", unit="kWh", buffer=buffer).value is False
    pending: list = []
    _job(engine, _at(16, 21), lambda: pending.append(engine.charger_meter_pending()), reading="unavailable", unit="kWh", buffer=buffer)
    assert pending == [True]
    assert _job(engine, _at(16, 25), engine.book_unbooked_charging, reading=102.208, unit="kWh", buffer=buffer).value is True
    assert engine.charging_history_db[_at(16, 0)]["kWh"] == pytest.approx(2.208)


# --- history counted before the unit was read ---------------------------------------------------------------------------


def _stored(raw: float, **session) -> dict:
    """The databases of a version that read the meter without its unit: the raw numbers, and no unit in the runtime state."""
    history = {
        _at(1, 0): _entry(start_charger_meter=raw * 0.8, end_charger_meter=raw * 0.9),
        LAST_KEY: _entry(start_charger_meter=raw * 0.9, end_charger_meter=raw, **session),
    }
    return {"charging_history": history, "runtime": {"charger_meter": {"entity_id": METER, "registry_id": None, "since": None, "baseline": None}}}


def _started(monkeypatch, databases: dict, now: datetime.datetime, reading, unit, burst=None, **kwargs) -> CJPEngine:
    engine = _engine(monkeypatch, burst=burst, **kwargs)
    engine.charging_history_db = {}
    engine.reset_current_charging_session()
    _job(engine, now, engine.startup, databases, reading=reading, unit=unit, status="charging")
    return engine


@pytest.mark.parametrize(("unit", "raw"), [("Wh", 1234567.0), ("MWh", 1.234567)])
def test_the_first_charge_after_the_update_is_not_subtracted_from_the_raw_history(monkeypatch, unit, raw) -> None:
    """A MWh meter at 1.23 is 1234.6 kWh now: 1233 kWh above the stored end meter. The stored entries stay as they are."""
    databases = _stored(raw)
    old = copy.deepcopy(databases["charging_history"])
    engine = _started(monkeypatch, databases, _at(15, 0), raw, unit)
    kwh = raw / SIZE[unit]
    entry = _session(engine, [(raw, unit), (raw + 3.5 * SIZE[unit], unit), (raw + 7.2 * SIZE[unit], unit)])
    assert entry["kWh"] == pytest.approx(7.2) and entry["start_charger_meter"] == pytest.approx(kwh)
    for key, value in old.items():
        kept = engine.charging_history_db[key]
        assert all(kept[name] == value[name] for name in ("kWh", "cost", "unit", "start_charger_meter", "end_charger_meter"))


@pytest.mark.parametrize(("unit", "raw"), [("Wh", 1234567.0), ("MWh", 1.234567)])
def test_a_charge_open_at_the_update_keeps_what_it_has_charged(monkeypatch, unit, raw) -> None:
    start, size = _at(16, 0), SIZE[unit]
    databases = _stored(raw)
    session = {"charging_type": "manual", "start": start, "start_charger_meter": raw, "emoji": "🔌", "data": {}}
    databases["charging_history"][start] = _entry(ended=">", kWh=2.0, start_charger_meter=raw, end_charger_meter=raw + 2.0 * size, charging_session=session)
    engine = _started(monkeypatch, databases, _at(16, 30), raw + 5.0 * size, unit)
    entry = engine.charging_history_db.get(start)
    if entry is None or entry["ended"] == ">":
        _job(engine, _at(16, 35), engine.charging_history, None, "", reading=raw + 5.0 * size, unit=unit)
        entry = engine.charging_history_db[start]
    assert entry["kWh"] == pytest.approx(5.0) and entry["start_charger_meter"] == pytest.approx(raw / size)


def test_a_loss_measurement_open_at_the_update_goes_on_in_kwh(monkeypatch) -> None:
    databases = _stored(1234567.0)
    databases["runtime"]["charging_loss_measurement"] = {
        "car_begin_battery_level": 40.0, "car_begin_kwh": 30.0, "charger_begin_kwh": 1230000.0, "charging_completed": False,
    }
    engine = _engine(monkeypatch, burst=None)
    engine.charging_history_db = {}
    _job(engine, _at(15, 0), engine.startup, databases, reading=1234567.0, unit="Wh", settings={"calculate_charging_loss": True}, status="charging")
    assert engine.charging_loss_charger_begin_kwh == pytest.approx(1230.0)


def test_the_update_changes_nothing_for_a_kwh_meter(monkeypatch) -> None:
    engine = _started(monkeypatch, _stored(100.0), _at(15, 0), 100.0, "kWh")
    assert engine.charger_meter_source == {"entity_id": METER, "registry_id": None, "since": None, "baseline": None}
    assert engine.charger_meter_chain(LAST_KEY, engine.charging_history_db[LAST_KEY]) == 100.0


@pytest.mark.parametrize("stored", [5, [], {"unit": "Wh"}, {"unit": "Wh", "factor": 0.0, "kwh": 1.0}, {"unit": 3, "factor": 1.0, "kwh": 1.0}, {"unit": "Wh", "factor": 0.001, "kwh": "x"}])
def test_a_malformed_unit_in_the_runtime_state_is_no_unit(monkeypatch, stored) -> None:
    databases = _stored(100.0)
    databases["runtime"]["charger_meter_unit"] = stored
    engine = _started(monkeypatch, databases, _at(15, 0), 100.0, "kWh")
    assert engine.charger_meter_unit == {"unit": "kWh", "factor": 1.0, "kwh": 100.0}


# --- a charger several cars use ------------------------------------------------------------------------------------------


def _shared(engine: CJPEngine, now: datetime.datetime, reading, unit: str | None, away: bool = False, function=None, *args):
    snap = snapshot(now, **{**PLUGGED_IN, "status": "disconnected" if away else "awaiting_start"})
    snap.states[METER] = str(reading)
    if unit is not None:
        snap.units[METER] = unit
    snap.charger_away = away
    result = engine.run_job(snap, function or (lambda: None), *args)
    assert result.error is None, result.error
    return result.value


@pytest.mark.parametrize("lost_while_away", [False, True])
def test_a_shared_charger_whose_meter_lost_its_unit_is_read_in_the_unit_it_had(monkeypatch, lost_while_away) -> None:
    """The unit is lost before the car leaves the charger, or while another car has it: the count starts at 1234.567 kWh and goes on
    in Wh. Read as kWh the next session was one of 1,233,332 kWh (or the count started at 1,234,567)."""
    engine = _meter_engine(monkeypatch, "Wh", last=1230.0, entries={
        _at(1, 0): _entry(start_charger_meter=1210.0, end_charger_meter=1220.0), LAST_KEY: _entry(start_charger_meter=1220.0, end_charger_meter=1230.0),
    }, burst=None)
    before = "Wh" if lost_while_away else None
    _shared(engine, _at(14, 0), 1230000.0, before)
    _shared(engine, _at(14, 5), 1230000.0, before, away=True)
    _shared(engine, _at(14, 30), 1233000.0, None, away=True)
    _shared(engine, _at(15, 0), 1234567.0, None)
    assert not engine.charger_was_away
    assert engine.charger_meter_source["baseline"] == pytest.approx(1234.567)
    assert engine.charger_meter_unit["factor"] == 0.001
    entry = _session(engine, [(1234567.0, None), (1236567.0, None), (1237899.0, None)])
    assert entry["kWh"] == pytest.approx(3.3)


def test_a_car_that_comes_to_another_charger_reads_its_meter_in_its_own_unit(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "Wh", last=100.0)
    _shared(engine, _at(14, 0), 100000.0, "Wh")
    _shared(engine, _at(14, 5), 100000.0, "Wh", away=True)
    engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"] = "sensor.other_kwh"
    snap = snapshot(_at(15, 0), **PLUGGED_IN)
    snap.states["sensor.other_kwh"] = "500.0"
    assert engine.run_job(snap, lambda: None).error is None
    assert engine.charger_meter_source["baseline"] == 500.0 and engine.charger_meter_unit == {"unit": "", "factor": 1.0, "kwh": 500.0}


# --- the unit is lost and the meter starts over --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("unit", "last", "raw", "kwh"),
    [
        ("Wh", 10.0, 20.0, 0.02),  # reset at the same time: 20 kWh was nearer than 0.02, and 7200 Wh became 7180 kWh
        ("Wh", 1234.567, 900.0, 0.9),
        ("Wh", 1234.567, 1235000.0, 1235.0),
        ("Wh", 1234.567, 1234.6, 1234.6),  # the unit was changed to kWh and is not shown
        ("Wh", 1234.567, 1236.0, 1236.0),
        ("MWh", 1234.567, 1.2351, 1235.1),
        ("MWh", 1234.567, 1235.1, 1235.1),
        ("MWh", 1234.567, 1300.0, 1300.0),  # (kept in MWh it is 1,300,000 kWh)
        ("MWh", 1234.567, 5.0, 5.0),  # (kept in MWh it is 5000 kWh: a jump of 3765)
    ],
)
def test_a_lost_unit_is_kwh_only_when_the_value_says_so(monkeypatch, unit, last, raw, kwh) -> None:
    engine = _meter_engine(monkeypatch, unit, last=last)
    seen: list = []
    _job(engine, _at(16, 0), lambda: seen.append(engine.charger_meter_kwh()), reading=raw, unit=None)
    assert seen == [pytest.approx(kwh)]


def test_a_meter_that_starts_over_without_its_unit_books_no_enormous_charge(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "Wh", last=10.0, entries={
        _at(1, 0): _entry(start_charger_meter=1.0, end_charger_meter=2.0), LAST_KEY: _entry(start_charger_meter=2.0, end_charger_meter=10.0),
    })
    entry = _session(engine, [(20.0, None), (3600.0, None), (7200.0, None)])
    assert entry["kWh"] == pytest.approx(7.2)


# --- a unit that is no energy, for long ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("hours", "kwh"), [(20, 5.0), (30, 2.0)])
@pytest.mark.parametrize("restart", [False, True])
def test_the_count_starts_again_when_the_unit_was_unreadable_for_more_than_a_day(monkeypatch, hours, kwh, restart) -> None:
    """What the meter counted meanwhile (3 kWh) has no time and no price any more; within a day it is still booked."""
    engine = _meter_engine(monkeypatch, "kWh")
    now = _at(16, 0)
    first = now - datetime.timedelta(hours=hours)
    engine.charging_history_db = {
        first - datetime.timedelta(hours=9): _entry(ended=(first - datetime.timedelta(hours=8)).strftime("%H:%M"), start_charger_meter=84.0, end_charger_meter=92.0),
        first - datetime.timedelta(hours=3): _entry(ended=(first - datetime.timedelta(hours=2)).strftime("%H:%M")),
    }
    _job(engine, first, engine.sync_charger_meter_source, reading=100.0, unit="m³")
    _job(engine, first + datetime.timedelta(hours=9), engine.sync_charger_meter_source, reading=102.0, unit="m³")
    if restart:
        saved = decode(encode({"runtime": engine._databases()["runtime"]}))["runtime"]
        engine.charger_meter_unit_load(saved["charger_meter_unit"])
    _job(engine, now - datetime.timedelta(minutes=5), engine.sync_charger_meter_source, reading=103.0, unit="kWh")
    monkeypatch.setattr(engine, "book_unbooked_charging", lambda **kwargs: False)
    entry = _session(engine, [(103.0, "kWh"), (104.0, "kWh"), (105.0, "kWh")])
    assert entry["kWh"] == pytest.approx(kwh)
    assert (engine.charger_meter_source["since"] is not None) is (hours > 24)


def test_a_meter_that_is_unavailable_for_days_counts_on_as_before(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "kWh")
    _job(engine, _at(16, 0), engine.sync_charger_meter_source, reading="unavailable", unit="kWh")
    _job(engine, _at(16, 0) + datetime.timedelta(days=3), engine.sync_charger_meter_source, reading=103.0, unit="kWh")
    assert engine.charger_meter_source["since"] is None


# --- more of the update from raw history ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("unit", "raw"), [("Wh", 1225000.0), ("MWh", 1.225), ("kJ", 1225.0 * 3600)])
def test_the_hour_open_at_the_update_is_kept_when_it_starts_in_the_next_hour(monkeypatch, unit, raw) -> None:
    """Down 02:55-03:01, the hour's entry was open and goes, as for a kWh meter: what the meter shows after the last closed entry
    (15 kWh) is booked, at its own time."""
    size = {**SIZE, "kJ": 3600.0}[unit]
    databases = _stored(raw)
    closed = databases["charging_history"][LAST_KEY]
    closed["ended"] = "02:00"
    databases["charging_history"] = {
        _at(1, 0): closed,
        _at(2, 0): _entry(ended=">", kWh=5.0, start_charger_meter=raw, end_charger_meter=raw + 5.0 * size, charging_session={
            "charging_type": "planned", "start": _at(2, 0), "start_charger_meter": raw, "emoji": "", "data": {},
        }),
    }
    engine = _started(monkeypatch, databases, _at(3, 1), raw + 15.0 * size, unit, burst=(_at(2, 0), _at(3, 0)), watt=15000.0)
    _job(engine, _at(3, 5), engine.charging_history, SESSION_DATA, "planned", reading=raw + 15.0 * size, unit=unit)
    _job(engine, _at(3, 30), engine.charging_history, None, "", reading=raw + 18.0 * size, unit=unit)
    new = {key: entry["kWh"] for key, entry in engine.charging_history_db.items() if key != _at(1, 0)}
    assert sum(new.values()) == pytest.approx(18.0, abs=0.1), new
    assert min(new) < _at(2, 1) and new[min(new)] == pytest.approx(15.0) and new[max(new)] == pytest.approx(3.0), new
    assert engine.charging_history_db[_at(1, 0)]["end_charger_meter"] == raw  # closed: not changed


@pytest.mark.parametrize("unit", ["Wh", "kJ"])
def test_a_charge_open_at_the_update_goes_on_also_when_the_meter_first_shows_0(monkeypatch, unit) -> None:
    start, size = _at(16, 0), {**SIZE, "kJ": 3600.0}[unit]
    raw = 1234.0 * size
    databases = _stored(raw)
    session = {"charging_type": "manual", "start": start, "start_charger_meter": raw, "emoji": "🔌", "data": {}}
    databases["charging_history"][start] = _entry(ended=">", emoji=emoji_parse({"manual": True}), kWh=2.0, start_charger_meter=raw, end_charger_meter=raw + 2.0 * size, charging_session=session)
    engine = _engine(monkeypatch, burst=None)
    engine.charging_history_db = {}
    engine.reset_current_charging_session()
    engine.charger_meter_loaded = False
    monkeypatch.setattr(engine, "charge_if_needed", lambda *args, **kwargs: None)
    _job(engine, _at(16, 30), engine.startup, databases, reading=0, unit=unit, status="charging")
    _job(engine, _at(16, 31), engine.charging_history, MANUAL_DATA, "manual", reading=0, unit=unit)
    assert engine.charging_history_db[start]["end_charger_meter"] != 0.0
    _job(engine, _at(16, 35), engine.charging_history, MANUAL_DATA, "manual", reading=raw + 4.0 * size, unit=unit)
    _job(engine, _at(16, 40), engine.charging_history, None, "", reading=raw + 5.0 * size, unit=unit)
    entry = engine.charging_history_db[start]
    assert entry["kWh"] == pytest.approx(5.0) and entry["start_charger_meter"] == pytest.approx(1234.0)


def test_a_public_charge_that_waits_for_its_cost_at_the_update_is_in_kwh(monkeypatch) -> None:
    """Its home meter value was kept raw (1.225 MWh): the next session at home counted from it was one of 1224 kWh."""
    databases = _stored(1.225)
    databases["runtime"]["public_charging_session"] = [
        {"start_battery_level": 40.0, "end_battery_level": 60.0, "added_percentage": 20.0, "timestamp": _at(12, 0), "charger_meter": 1.225},
    ]
    databases["runtime"]["public_charging_session_done"] = "on"
    engine = _started(monkeypatch, databases, _at(15, 0), 1.225, "MWh")
    _job(engine, _at(15, 5), engine.public_charging_session, "add_to_history", reading=1.225, unit="MWh", settings={"public_charging_session_cost": 50.0})
    assert engine.charging_history_db[_at(12, 0)]["public_cost"] == 50.0
    assert _session(engine, [(1.225, "MWh"), (1.228, "MWh")])["kWh"] == pytest.approx(3.0)


# --- a public charge without the home meter ------------------------------------------------------------------------------


def _public_entry() -> dict:
    entry = _entry(ended="16:10", kWh_from_public=8.0, public_cost=50.0, charging_type="public_charging")
    del entry["start_charger_meter"], entry["end_charger_meter"]
    return entry


def test_the_recalculation_leaves_a_public_charge_without_meter_values_alone(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "kWh", entries={LAST_KEY: _entry(), _at(16, 10): _public_entry()})
    told: list = []
    monkeypatch.setattr(engine, "persistent_notification", lambda *args, **kwargs: told.append(args))
    assert _job(engine, _at(16, 59), engine.charging_history_recalc_price, reading=103.0, unit="kWh").value is False
    assert told == []


def test_a_public_charge_without_meter_values_does_not_break_the_chain(monkeypatch) -> None:
    """The home charging after it still counts from the entry before it."""
    engine = _meter_engine(monkeypatch, "kWh", entries={_at(1, 0): _entry(end_charger_meter=92.0), LAST_KEY: _entry(), _at(12, 0): {**_public_entry(), "ended": "12:00"}})
    assert _job(engine, _at(16, 20), engine.book_unbooked_charging, reading=102.208, unit="kWh").value is True
    assert engine.charging_history_db[_at(16, 0)]["kWh"] == pytest.approx(2.208)


def test_a_session_after_a_public_charge_without_meter_values_counts_from_the_entry_before_it(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "kWh", entries={_at(1, 0): _entry(end_charger_meter=92.0), LAST_KEY: _entry(), _at(12, 0): {**_public_entry(), "ended": "12:00"}})
    monkeypatch.setattr(engine, "book_unbooked_charging", lambda **kwargs: False)
    assert _session(engine, [(101.0, "kWh"), (104.0, "kWh")])["kWh"] == pytest.approx(4.0)


# --- the comparison itself fails -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["_configured_charger_meter_fails", "_count_from_reading"])
def test_a_failure_of_the_comparison_does_not_stop_the_job_and_books_nothing(monkeypatch, caplog, where) -> None:
    """The unit was corrected (100 kWh is 0.1 now): the plan runs, nothing is booked or read, and the next job does it."""
    engine = _meter_engine(monkeypatch, "kWh")
    engine.battery_simulation = {"meter": 100.0, "level": 45.0, "base": 40.0, "kwh": 3.0, "counted": 0.0}
    before = copy.deepcopy(engine.charging_history_db)
    seen: list = []

    def broken(*args) -> None:
        raise RuntimeError("no")

    name = "_sync_meter_unit" if where == "_configured_charger_meter_fails" else where
    with monkeypatch.context() as patch:
        patch.setattr(engine, name, broken)
        _job(engine, _at(16, 20), lambda: seen.append((engine.charger_meter_kwh(), engine.charger_meter_pending())), reading=100.0, unit="Wh")
        assert _job(engine, _at(16, 21), engine.book_unbooked_charging, True, reading=100.0, unit="Wh").value is False
        _job(engine, _at(16, 22), engine.charging_history, SESSION_DATA, "planned", reading=100.0, unit="Wh")
    assert seen == [(None, True)] and engine.charging_history_db == before and engine.current_charging_session["start"] is None
    assert engine.charger_meter_source["since"] is None and "RuntimeError" in caplog.text
    _job(engine, _at(16, 25), lambda: seen.append((engine.charger_meter_kwh(), engine.charger_meter_pending())), reading=100.0, unit="Wh")
    assert seen[1] == (pytest.approx(0.1), False) and engine.charger_meter_source["baseline"] == pytest.approx(0.1)


def test_a_failure_of_the_comparison_does_not_read_another_meter(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "kWh")
    engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"] = "sensor.new_kwh"
    seen: list = []

    def broken(*args) -> None:
        raise RuntimeError("no")

    for fails in (True, False):
        with monkeypatch.context() as patch:
            if fails:
                patch.setattr(engine, "_count_from_reading", broken)
            snap = snapshot(_at(16, 20), **PLUGGED_IN)
            snap.states["sensor.new_kwh"] = "5000"
            assert engine.run_job(snap, lambda: seen.append((engine.charger_meter_kwh(), engine.charger_meter_pending()))).error is None
    assert seen == [(None, True), (5000.0, False)] and engine.charger_meter_source["baseline"] == 5000.0


def test_a_start_goes_on_when_the_comparison_fails(monkeypatch) -> None:
    def broken(self) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(CJPEngine, "_sync_meter_unit", broken)
    engine = _started(monkeypatch, _stored(1234567.0), _at(15, 0), 1234567.0, "Wh")
    assert len(engine.charging_history_db) == 2 and engine.charger_meter_source["since"] is None


def _broken(*args, **kwargs) -> None:
    raise RuntimeError("in between")


# every step of a change of the meter or its unit, and what comes right after it
CHANGE_STEPS = [
    "_note_meter_unit", "_store_meter_unit", "_count_from_reading", "_virtual_count_from_now", "_battery_simulation_from_now", "drop_virtual_charge_power",
    "is_calculating_charging_loss", "_stop_charging_loss", "set_setting", "my_notify",
]


def _charging(monkeypatch) -> CJPEngine:
    """A charge and everything else that counts the meter: the session from 12 kWh, the kWh limit (5 of 5 reached), the virtual anchor,
    the simulation and a loss measurement."""
    engine = _meter_engine(monkeypatch, "kWh", last=12.0, entries={
        _at(1, 0): _entry(start_charger_meter=4.0, end_charger_meter=8.0), LAST_KEY: _entry(start_charger_meter=8.0, end_charger_meter=12.0),
    })
    engine.settings_loss = {"calculate_charging_loss": True}
    _job(engine, _at(16, 0), engine.charging_history, MANUAL_DATA, "manual", reading=12.0, unit="kWh", settings=engine.settings_loss)
    engine.connection_kwh = {**new_connection(0.0), "meter": 12.0, "last": 12.0, "kwh": 5.0}
    engine.config["ev_car"]["max_kwh_per_charge"] = 5.0
    engine.virtual_charge_anchor = {"meter": 12.0, "level": 40.0, "base": 40.0}
    engine.battery_simulation = {"meter": 12.0, "level": 45.0, "base": 40.0, "kwh": 3.0, "counted": 0.0}
    engine.charging_loss_charger_begin_kwh, engine.charging_loss_car_begin_battery_level = 12.0, 40.0
    return engine


def _counts(engine: CJPEngine) -> dict:
    names = ("charger_meter_source", "charger_meter_unit", "connection_kwh", "virtual_charge_anchor", "battery_simulation", "charging_loss_charger_begin_kwh",
             "charging_loss_car_begin_battery_level", "current_charging_session", "charging_history_db")
    return copy.deepcopy({name: getattr(engine, name) for name in names})


@pytest.mark.parametrize("change", ["meter", "unit"])
@pytest.mark.parametrize("step", CHANGE_STEPS)
@pytest.mark.parametrize("through", ["job", "unbooked"])
def test_a_change_that_fails_in_between_books_nothing_and_is_done_by_the_next_job(monkeypatch, change, step, through) -> None:
    """The new source was stored before the open session was moved to it: the next job counted 5000 kWh from the old start of 12."""
    if change == "unit" and step == "_note_meter_unit":
        pytest.skip("only a changed meter notes the unit")
    engine = _charging(monkeypatch)
    if change == "meter":
        engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"] = "sensor.new_kwh"
        first, unit = 5000.0, "kWh"
    else:
        first, unit = 13000.0, "MWh"  # much too large to be an honest change: the count starts again
    before, seen = _counts(engine), []

    def job(now, function, *args, raw):
        snap = snapshot(now, **PLUGGED_IN, settings=engine.settings_loss)
        entity = engine._configured_charger_meter()
        snap.states[entity], snap.units[entity] = str(raw), unit
        result = engine.run_job(snap, function, *args)
        assert result.error is None, result.error

    def look() -> None:
        if through == "unbooked":
            assert engine.book_unbooked_charging() is False
        seen.append((engine.charger_meter_kwh(), engine.charger_meter_pending(), engine.kwh_per_charge_reached()))
        engine.charging_history(None, "")  # the plan ends the session

    with monkeypatch.context() as patch:
        patch.setattr(engine, step, _broken)
        patch.setattr(engine, "persistent_notification", lambda *args, **kwargs: None)
        job(_at(16, 20), look, raw=first)
    if change == "unit":
        assert seen == [(None, True, True)]
    assert seen[0][2] is True
    if seen[0][0] is not None:
        pytest.skip(f"{step} is not used by this change")
    after = _counts(engine)
    assert {name for name in before if after[name] != before[name]} <= {"connection_kwh"} and after["connection_kwh"]["kwh"] == 5.0
    job(_at(16, 25), lambda: None, raw=first)
    scale = 1000.0 if unit == "MWh" else 1.0
    assert engine.charger_meter_source["baseline"] == first * scale and engine.current_charging_session["start_charger_meter"] == first * scale
    assert engine.connection_kwh["meter"] is None and engine.connection_kwh["kwh"] == 5.0
    job(_at(16, 40), engine.charging_history, None, "", raw=first + 3.0 / scale)
    assert engine.charging_history_db[_at(16, 0)]["kWh"] == pytest.approx(3.0)


@pytest.mark.parametrize("step", ["_count_public", "is_calculating_charging_loss", "_virtual_count_from_now"])
def test_the_conversion_of_raw_history_is_done_once_when_it_fails_in_between(monkeypatch, step) -> None:
    """Converted twice, the start of 1234 kWh was 1.2."""
    raw, start = 1234.0 * 3600, _at(16, 0)
    engine = _meter_engine(monkeypatch, None, entries={LAST_KEY: _entry(start_charger_meter=raw * 0.9, end_charger_meter=raw)}, burst=None)
    engine.charger_meter_unit = None
    session = {"charging_type": "manual", "start": start, "start_charger_meter": raw, "emoji": "", "data": {}}
    engine.current_charging_session = session
    engine.charging_history_db[start] = _entry(ended=">", start_charger_meter=raw, end_charger_meter=raw, charging_session=session)
    with monkeypatch.context() as patch:
        if step == "_count_public":
            patch.setattr(engine, "public_charging_sessions", [{"charger_meter": raw}])
            patch.setattr(engine, "is_calculating_charging_loss", _broken)
        else:
            patch.setattr(engine, step, _broken)
        _job(engine, _at(16, 20), lambda: None, reading=raw + 3600, unit="kJ")
        assert engine.current_charging_session["start_charger_meter"] == raw
        assert all(waiting["charger_meter"] == raw for waiting in engine.public_charging_sessions)
    _job(engine, _at(16, 25), lambda: None, reading=raw + 3600, unit="kJ")
    assert engine.current_charging_session["start_charger_meter"] == pytest.approx(1234.0)
    _job(engine, _at(16, 30), engine.charging_history, None, "", reading=raw + 5 * 3600, unit="kJ")
    assert engine.charging_history_db[start]["kWh"] == pytest.approx(5.0)


# --- the car leaves or gets the charger, and it fails ---------------------------------------------------------------------


LEAVE_STEPS = ["stop_current_charging_session", "_book_unbooked_charging", "_close_session_as_it_is", "_mark_last_entry_closed", "is_calculating_charging_loss"]


@pytest.mark.parametrize("step", LEAVE_STEPS)
@pytest.mark.parametrize("counted", [True, False])
def test_a_car_that_leaves_the_charger_never_books_the_next_cars_kwh(monkeypatch, step, counted) -> None:
    """The session stayed open and the car was not noted as away: the plan's stop booked what the next car charged."""
    engine = _meter_engine(monkeypatch, "kWh", burst=None)
    _shared(engine, _at(16, 0), 100.0, "kWh", False, engine.charging_history, MANUAL_DATA, "manual")
    if counted:
        _shared(engine, _at(16, 10), 102.0, "kWh", False, engine.charging_history, MANUAL_DATA, "manual")
    with monkeypatch.context() as patch:
        patch.setattr(engine, step, _broken)
        patch.setattr(engine, "stop_current_charging_session", _broken)  # (else the session is ended with this look at the meter)
        _shared(engine, _at(16, 20), 109.0, "kWh", True, engine.charging_history, None, "")
    assert engine.charger_was_away and engine.current_charging_session["start"] is None
    _shared(engine, _at(16, 25), 115.0, "kWh", True, engine.charging_history, None, "")
    home = [entry for key, entry in engine.charging_history_db.items() if key >= _at(16, 0)]
    assert all(entry["kWh"] <= 2.0 and entry["ended"] != ">" for entry in home), home
    assert len(home) == (1 if counted else 0) and (counted or len(engine.unbooked_sessions) == 1)
    _shared(engine, _at(17, 0), 120.0, "kWh")
    assert not engine.charger_was_away and engine.charger_meter_source["baseline"] == 120.0


@pytest.mark.parametrize("step", ["_sync_meter_unit", "drop_virtual_charge_power", "_battery_simulation_from_now", "is_calculating_charging_loss"])
def test_a_car_that_gets_the_charger_back_stays_away_until_the_count_has_started(monkeypatch, step) -> None:
    engine = _meter_engine(monkeypatch, "kWh", burst=None)
    _shared(engine, _at(14, 0), 100.0, "kWh", True)
    engine.battery_simulation = {"meter": 100.0, "level": 45.0, "base": 40.0, "kwh": 3.0, "counted": 0.0}
    seen: list = []
    with monkeypatch.context() as patch:
        patch.setattr(engine, step, _broken)
        _shared(engine, _at(15, 0), 130.0, "kWh", False, lambda: seen.append(engine.charger_meter_kwh()))
    assert seen == [None] and engine.charger_was_away and engine.battery_simulation["meter"] == 100.0
    _shared(engine, _at(15, 5), 131.0, "kWh")
    assert not engine.charger_was_away and engine.charger_meter_source["baseline"] == 131.0 and engine.battery_simulation["meter"] == 131.0
    entry = _session(engine, [(131.0, "kWh"), (134.0, "kWh")])
    assert entry["kWh"] == pytest.approx(3.0)


@pytest.mark.parametrize("step", ["sync_charger_meter_source", "sync_charger_presence"])
@pytest.mark.parametrize("site", [None, {"live": [10, 12, 14], "circuit_phases": None}])
def test_the_plan_and_the_load_balancing_run_when_the_meter_cannot_be_compared(monkeypatch, step, site) -> None:
    """An overload is limited whatever the meter does: the current is what protects the main fuse."""
    engine = _engine(monkeypatch, burst=None)
    ran: list = []
    monkeypatch.setattr(engine, step, _broken)
    snap = snapshot(_at(16, 20), site=site, **PLUGGED_IN)

    def charge() -> None:
        engine.start_charging()
        engine.set_charger_phase_limits([16, 16, 16], [16, 16, 16])
        ran.append(True)

    assert engine.run_job(snap, charge).error is None and ran == [True]
    plan = engine.run_job(snapshot(_at(16, 21), site=site, **PLUGGED_IN), engine.charge_if_needed)
    assert plan.error is None and engine.charger_mode == "normal" and "charger_action" in plan.states
    if site is not None:
        assert engine.run_job(snapshot(_at(16, 22), site=site, **PLUGGED_IN), charge).error is None
        limit = engine.run_job(snapshot(_at(16, 23), site={"live": [7, 7, 7], "circuit_phases": None}, **PLUGGED_IN), engine.site_limit)
        assert limit.error is None and engine.current_charging_amps == [7, 7, 7]


# --- what the check of it found -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("unit", ["Wh", "MWh"])
def test_a_brand_new_meter_at_0_starts_its_first_session(monkeypatch, unit) -> None:
    """No history and no record: 0 is where it starts, not a sensor that is starting."""
    engine = _engine(monkeypatch, burst=None)
    engine.charging_history_db, engine.charger_meter_unit = {}, None
    told: list = []
    monkeypatch.setattr(engine, "persistent_notification", lambda *args, **kwargs: told.append(args))
    size = SIZE[unit]
    _job(engine, _at(16, 0), engine.charging_history, MANUAL_DATA, "manual", reading=0, unit=unit)
    assert engine.current_charging_session["start"] == _at(16, 0) and told == []
    _job(engine, _at(16, 30), engine.charging_history, None, "", reading=3.5 * size, unit=unit)
    assert engine.charging_history_db[_at(16, 0)]["kWh"] == pytest.approx(3.5) and engine.charger_meter_source["since"] is None


@pytest.mark.parametrize(("begin", "end"), [(100.0, 100.0), (100.0, 3200.0), (3.0, 3200.0)])
def test_an_open_session_of_a_meter_that_starts_over_per_session_is_converted_at_the_update(monkeypatch, begin, end) -> None:
    """From 100 Wh to 3500 Wh: 3.5 is nearer to 100 than 3500, so the start stayed 100 and the session of -96.5 kWh was deleted."""
    start = _at(16, 0)
    databases = _stored(7200.0)
    session = {"charging_type": "manual", "start": start, "start_charger_meter": begin, "emoji": "", "data": {}}
    databases["charging_history"][start] = _entry(ended=">", kWh=1.0, start_charger_meter=begin, end_charger_meter=end, charging_session=session)
    engine = _engine(monkeypatch, burst=None)
    engine.charging_history_db = {}
    engine.reset_current_charging_session()
    monkeypatch.setattr(engine, "charge_if_needed", lambda *args, **kwargs: None)
    _job(engine, _at(16, 30), engine.startup, databases, reading=3500.0, unit="Wh", status="charging")
    _job(engine, _at(16, 35), engine.charging_history, None, "", reading=3500.0, unit="Wh")
    assert engine.charging_history_db[start]["kWh"] == pytest.approx(3.5 - begin / 1000, abs=0.05)


def test_a_loss_measurement_without_any_history_is_converted_at_the_update(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    engine.charging_history_db, engine.charger_meter_unit = {}, None
    engine.charging_loss_charger_begin_kwh = 1230000.0
    for minute, reading in ((0, 0), (5, 1234567.0), (10, 1235000.0)):
        _job(engine, _at(16, minute), lambda: None, reading=reading, unit="Wh", settings={"calculate_charging_loss": True})
    assert engine.charging_loss_charger_begin_kwh == pytest.approx(1230.0)


@pytest.mark.parametrize(("unit", "raw"), [("Wh", 1234567.0), ("MWh", 1.234567)])
@pytest.mark.parametrize("is_open", [False, True])
def test_history_in_kwh_without_the_record_is_not_converted_again(monkeypatch, unit, raw, is_open) -> None:
    """The runtime state was lost, or an older version ran in between (it does not keep the record): 1234 kWh is not 1.2."""
    start = _at(16, 0)
    databases = _stored(1234.567)
    if is_open:
        session = {"charging_type": "manual", "start": start, "start_charger_meter": 1234.567, "emoji": "", "data": {}}
        databases["charging_history"][start] = _entry(ended=">", start_charger_meter=1234.567, end_charger_meter=1234.567, charging_session=session)
    engine = _started(monkeypatch, databases, _at(16, 30), raw, unit)
    monkeypatch.setattr(engine, "book_unbooked_charging", lambda **kwargs: False)
    _job(engine, _at(16, 35), engine.charging_history, MANUAL_DATA, "manual", reading=raw, unit=unit)
    _job(engine, _at(16, 50), engine.charging_history, None, "", reading=raw + 3.0 * SIZE[unit], unit=unit)
    booked = sum(entry["kWh"] for key, entry in engine.charging_history_db.items() if key >= start)
    assert booked == pytest.approx(3.0)


def test_a_new_meter_known_from_its_history_is_not_converted_when_it_reads_again(monkeypatch) -> None:
    """The unit is recorded with the value from the history, so its count is not taken for raw numbers."""
    engine = _meter_engine(monkeypatch, "kWh")
    engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"] = "sensor.new_kwh"

    def job(now, reading, function=lambda: None, *args):
        snap = snapshot(now, **PLUGGED_IN)
        snap.states["sensor.new_kwh"], snap.units["sensor.new_kwh"] = str(reading), "Wh"
        snap.buffers = {"sensor.new_kwh": _rows((_at(15, 0), 1234567.0))}
        assert engine.run_job(snap, function, *args).error is None

    job(_at(16, 0), "unavailable")
    assert engine.charger_meter_unit == {"unit": "Wh", "factor": 0.001, "kwh": 1234.567} and engine.charger_meter_source["baseline"] == 1234.567
    job(_at(16, 5), 1000.0)  # it comes back after a reset
    assert engine.charger_meter_source["baseline"] == 1234.567 and engine.charger_meter_unit["kwh"] == 1.0


def test_the_lost_unit_is_told_until_the_meter_has_one(monkeypatch) -> None:
    engine = _meter_engine(monkeypatch, "Wh")
    assert engine.charger_meter_lost_unit(METER) == ""
    _job(engine, _at(16, 0), lambda: None, reading=100000.0, unit=None)
    assert engine.charger_meter_lost_unit(METER) == "Wh" and engine.charger_meter_lost_unit("sensor.other") == ""
    _job(engine, _at(16, 5), lambda: None, reading=100000.0, unit="Wh")
    assert engine.charger_meter_lost_unit(METER) == ""
    engine.charger_meter_loaded = False
    assert engine.charger_meter_lost_unit(METER) is None  # not known yet


@pytest.mark.parametrize(("plugged", "said"), [(True, True), (None, True), (False, False)])
def test_a_charger_whose_count_cannot_start_again_is_said_not_to_be_counted(monkeypatch, plugged, said) -> None:
    """The car charges, but nothing is booked and the kWh limit cannot stop it."""
    engine = _meter_engine(monkeypatch, "kWh", burst=None)
    engine.config["ev_car"]["max_kwh_per_charge"] = 5.0
    seen: list = []
    _shared(engine, _at(14, 0), 100.0, "kWh", True, lambda: seen.append(engine.kwh_per_charge_uncounted()))
    engine.charger_plugged = plugged
    monkeypatch.setattr(engine, "_charger_taken_back", _broken)
    _shared(engine, _at(15, 0), 130.0, "kWh", False, lambda: seen.append(engine.kwh_per_charge_uncounted()))
    assert seen == [False, said]


def test_a_failed_comparison_keeps_the_simulated_level(monkeypatch) -> None:
    """40 % from the car and 55 % simulated: without the simulation the plan of that job charged 15 points too much."""
    engine = _meter_engine(monkeypatch, "kWh")
    engine.battery_simulation_enabled = True
    simulation = {"real": 40.0, "reported": "", "meter": 100.0, "base": 40.0, "level": 55.0, "counted": 0.0, "kwh": 9.0, "seen": _at(15, 0), "manual": False, "published": None}
    engine.battery_simulation = dict(simulation)
    seen: list = []
    with monkeypatch.context() as patch:
        patch.setattr(engine, "_sync_meter_unit", _broken)
        _job(engine, _at(16, 0), lambda: seen.append(engine.simulated_battery_level(40.0)), reading=100.0, unit="kWh")
        assert engine.battery_simulation == simulation
        _job(engine, _at(16, 1), lambda: seen.append(engine.simulated_battery_level(62.0)), reading=100.0, unit="kWh")  # the car reported
    assert seen == [55.0, 62.0]
