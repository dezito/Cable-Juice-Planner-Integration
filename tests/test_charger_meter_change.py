"""A changed charger kWh meter (a new charger or a replaced meter: another entity, its reading can be higher or lower): counting starts
again from its first reading. A renamed entity of the same sensor (same registry id) is no change. No value of the old meter is
subtracted from the new one; a missing or malformed record changes nothing."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.utils.codec import decode, encode

from custom_components.cable_juice_planner.utils.formatting import emoji_parse
from .test_engine import OPTIONS, PLUGGED_IN, TEXTS, snapshot
from .test_unbooked_charging import LAST_END_METER, LAST_KEY, METER, POWER, _at, _engine, _entry, _rows

NEW_METER = "sensor.new_charger_kwh"
# the change is noticed at the start (a reload) at 15:50, 12 h after the last entry ended at 03:59
CHANGE = _at(15, 50)
LATER = _at(16, 20)
SESSION_DATA = {"Price": 3.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0}
OLD_STORED = {"entity_id": METER, "since": None, "baseline": None}


def _changed_engine(monkeypatch, **kwargs) -> CJPEngine:
    """The engine of the test history, its charger's kWh meter configured to the new entity."""
    engine = _engine(monkeypatch, **kwargs)
    engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"] = NEW_METER
    engine.charger_meter_source = {"entity_id": NEW_METER, "registry_id": None, "since": None, "baseline": None}  # as synced
    return engine


def _run(engine: CJPEngine, now: datetime.datetime, function, *args, reading: float | None = None, registry: str | None = None):
    snap = snapshot(now, **PLUGGED_IN)
    if reading is not None:
        snap.states[NEW_METER] = str(reading)
    snap.charger_meter_registry_id = registry  # the entity registry id of the configured meter (coordinator/data.py)
    result = engine.run_job(snap, function, *args)
    assert result.error is None, result.error
    return result.value


def _sync(engine: CJPEngine, stored, now: datetime.datetime = CHANGE, reading: float | None = None, registry: str | None = None) -> None:
    engine.charger_meter_load(stored)
    _run(engine, now, engine.sync_charger_meter_source, reading=reading, registry=registry)


def _book(engine: CJPEngine, reading: float, now: datetime.datetime = LATER, registry: str | None = None) -> bool:
    return _run(engine, now, engine.book_unbooked_charging, False, False, reading=reading, registry=registry)


def _new_entries(engine: CJPEngine) -> list[tuple[datetime.datetime, dict]]:
    return sorted((key, value) for key, value in engine.charging_history_db.items() if key != LAST_KEY)


def _boot(databases: dict, now: datetime.datetime, reading: float | None, registry: str | None = None, **status) -> CJPEngine:
    """An engine started as after a reload: the configured meter is NEW_METER, its reading is given (None: unavailable)."""
    config = const.build_config({**OPTIONS, "refund": 0.0})
    config["charger"]["entity_ids"]["kwh_meter_entity_id"] = NEW_METER
    engine = CJPEngine(config, "cjp_test", TEXTS)
    snap = snapshot(now, **{**PLUGGED_IN, **status})
    if reading is not None:
        snap.states[NEW_METER] = str(reading)
    snap.charger_meter_registry_id = registry
    result = engine.run_job(snap, engine.startup, databases)
    assert result.error is None, result.error
    return engine


@pytest.mark.parametrize("reading_at_change", [500.0, 3.0], ids=["the new meter reads higher", "the new meter reads lower"])
def test_a_new_meter_counts_from_its_own_reading_long_after_the_last_entry(monkeypatch, reading_at_change: float) -> None:
    """12 h after the last entry the charger was replaced: 2.208 kWh charged at 16:00 are booked from the new meter's reading at the
    change, at the price of 16:00 (3.0), not as the old meter's 100.0 -> 102.208 nor as a negative value."""
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, OLD_STORED, reading=reading_at_change)
    assert _book(engine, reading_at_change + 2.208) is True
    [(key, entry)] = _new_entries(engine)
    assert key == _at(16, 0)
    assert entry["kWh"] == pytest.approx(2.208) and entry["unit"] == pytest.approx(3.0)
    assert (entry["start_charger_meter"], entry["end_charger_meter"]) == (pytest.approx(reading_at_change), pytest.approx(reading_at_change + 2.208))


def test_the_change_survives_a_restart_before_the_first_new_entry(monkeypatch) -> None:
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, OLD_STORED, reading=500.0)
    stored = dict(engine.charger_meter_source)
    restarted = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(restarted, stored, now=_at(16, 0), reading=502.208)  # no change: the record is the new meter
    assert restarted.charger_meter_source["since"] == CHANGE and restarted.charger_meter_source["baseline"] == pytest.approx(500.0)
    assert _book(restarted, 502.208) is True
    [(_, entry)] = _new_entries(restarted)
    assert entry["start_charger_meter"] == pytest.approx(500.0) and entry["kWh"] == pytest.approx(2.208)


@pytest.mark.parametrize("reading_at_change", [500.0, 3.0], ids=["higher", "lower"])
def test_the_first_session_after_the_change_counts_from_the_new_meter(monkeypatch, reading_at_change: float) -> None:
    """The session starts from the newest entry's end meter, which is the old meter's: it starts from the new meter's reading instead
    (the 2.208 kWh before it are booked first, as an entry of their own)."""
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, OLD_STORED, reading=reading_at_change)
    snap = snapshot(LATER, **PLUGGED_IN)
    snap.states[NEW_METER] = str(reading_at_change + 2.208)
    result = engine.run_job(snap, engine.charging_history, SESSION_DATA, "planned")
    assert result.error is None, result.error
    assert engine.current_charging_session["start_charger_meter"] == pytest.approx(reading_at_change + 2.208)


@pytest.mark.parametrize("reading_at_change", [3.0, 500.0], ids=["lower", "higher: 400 kWh of the old meter without the change"])
def test_a_session_after_the_change_with_nothing_charged_before_it_starts_at_the_new_reading(monkeypatch, reading_at_change: float) -> None:
    """The chaining of the session start (combine.py) takes the new meter's reading at the change, not the old end meter 100.0."""
    engine = _changed_engine(monkeypatch, burst=None, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, OLD_STORED, reading=reading_at_change)
    snap = snapshot(LATER, **PLUGGED_IN)
    snap.states[NEW_METER] = str(reading_at_change)
    result = engine.run_job(snap, engine.charging_history, SESSION_DATA, "planned")
    assert result.error is None, result.error
    assert engine.current_charging_session["start_charger_meter"] == pytest.approx(reading_at_change)


def test_a_change_while_no_reading_is_possible_is_pending_until_the_first_reading_and_counts_from_it(monkeypatch) -> None:
    """Pending: nothing is booked against the old meter, and the record stays the old one. The first reading of the new meter is the
    start of the count (its time and its value), not the time the change was noticed."""
    engine = _changed_engine(monkeypatch, unread=True, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, OLD_STORED, reading=None)
    assert engine.charger_meter_pending() and engine.charger_meter_source["since"] is None
    assert _run(engine, LATER, engine.book_unbooked_charging, False, False) is False
    assert not _new_entries(engine)
    _sync(engine, dict(engine.charger_meter_source), now=_at(16, 10), reading=500.0)  # the first reading of the new meter
    assert not engine.charger_meter_pending()
    assert engine.charger_meter_source["since"] == _at(16, 10) and engine.charger_meter_source["baseline"] == pytest.approx(500.0)
    assert _book(engine, 502.0) is True
    [(_, entry)] = _new_entries(engine)
    assert entry["start_charger_meter"] == pytest.approx(500.0) and entry["kWh"] == pytest.approx(2.0)


def test_a_session_open_at_the_change_counts_from_the_new_meter(monkeypatch) -> None:
    """A session that started before the change (restored from its entry after a reload) has the old meter's start: it is set to the
    new meter's reading, so its kWh are counted from there."""
    session_start = _at(15, 0)
    entries = {_at(2, 0): _entry(), LAST_KEY: _entry(), session_start: _entry(ended=">")}
    engine = _changed_engine(monkeypatch, entries=entries)
    engine.current_charging_session = {"charging_type": "planned", "start": session_start, "start_charger_meter": 100.0, "emoji": "", "data": {}}
    _sync(engine, OLD_STORED, reading=500.0)
    assert engine.current_charging_session["start_charger_meter"] == pytest.approx(500.0)


def test_an_open_session_is_updated_from_the_new_reading_after_the_change_and_closes_with_its_kwh(monkeypatch) -> None:
    """The change is committed at 16:20 with the reading 500.0: the session open since 16:00 counts from there. At 16:25 it is updated,
    at 16:30 (the charger stopped) it closes: the entry is kept with the kWh of the new meter (2.2), not 402 from the old start."""
    session_start = _at(16, 0)
    session = {"charging_type": "planned", "start": session_start, "start_charger_meter": 100.0, "emoji": "", "data": {}}
    engine = _changed_engine(monkeypatch, entries={LAST_KEY: _entry(), session_start: _entry(ended=">", charging_session=session)})
    engine.current_charging_session = dict(session)
    _sync(engine, OLD_STORED, now=_at(16, 20), reading=500.0)
    assert engine.current_charging_session["start_charger_meter"] == pytest.approx(500.0)
    _run(engine, _at(16, 25), engine.charging_history, SESSION_DATA, "planned", reading=501.0)
    assert engine.current_charging_session["start"] == session_start  # still open
    _run(engine, _at(16, 30), engine.charging_history, SESSION_DATA, "", reading=502.208)  # another charging type: the session ends
    entry = engine.charging_history_db.get(session_start)
    assert entry is not None and entry["ended"] != ">"
    assert entry["start_charger_meter"] == pytest.approx(500.0) and entry["kWh"] == pytest.approx(2.2, abs=0.05)


def test_a_session_open_when_the_meter_is_unavailable_at_the_change_does_not_stay_stuck_after_restarts(monkeypatch) -> None:
    """Reload with the new meter unavailable (the change is pending), then the meter is read after a restart: the change is committed
    and the restored session is closed by that start, nothing is left at None, and the next restart starts cleanly."""
    session = {"charging_type": "planned", "start": _at(16, 0), "start_charger_meter": 100.0, "emoji": "", "data": {}}
    databases = {
        "charging_history": {LAST_KEY: _entry(), _at(16, 0): _entry(ended=">", charging_session=session)},
        "runtime": {"charger_meter": {"entity_id": METER, "since": None, "baseline": None}},
    }
    first = _boot(databases, _at(16, 20), None, status="charging")  # the new meter is unavailable
    assert first.charger_meter_pending()
    saved = decode(encode({"runtime": first._databases()["runtime"], "charging_history": first.charging_history_db, "charging_loss": first.charging_loss_db}))
    second = _boot(saved, _at(16, 30), 500.0, status="charging")  # read now: committed at the start, the session is closed there
    assert not second.charger_meter_pending() and second.charger_meter_source["since"] == _at(16, 30)
    assert second.current_charging_session["start"] is None
    assert _at(16, 0) not in second.charging_history_db or second.charging_history_db[_at(16, 0)]["ended"] != ">"
    saved = decode(encode({"runtime": second._databases()["runtime"], "charging_history": second.charging_history_db, "charging_loss": second.charging_loss_db}))
    third = _boot(saved, _at(16, 40), 502.208, status="awaiting_start")  # a later restart: clean
    assert third.current_charging_session["start"] is None and not third.charger_meter_pending()


def test_the_waiting_measurements_of_a_virtual_ev_are_dropped_at_the_change(monkeypatch) -> None:
    """A virtual EV's charge measured against the old meter (waiting for its finished level) is not learned from the new meter."""
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    engine.charging_loss_db["virtual_soc_power_pending"] = [{"time": 1.0, "meter": 100.0, "level": 40.0}]
    _sync(engine, OLD_STORED, reading=500.0)
    assert engine.charging_loss_db["virtual_soc_power_pending"] == []


def test_a_recorded_meter_that_is_the_same_entity_changes_nothing(monkeypatch) -> None:
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, {"entity_id": NEW_METER, "since": None, "baseline": None}, reading=102.0)
    assert engine.charger_meter_source["since"] is None
    assert _book(engine, LAST_END_METER + 2.208) is True  # the ordinary chain: 100.0 -> 102.208
    [(_, entry)] = _new_entries(engine)
    assert entry["start_charger_meter"] == pytest.approx(LAST_END_METER) and entry["kWh"] == pytest.approx(2.208)


@pytest.mark.parametrize("stored", [None, "garbage", {}, {"entity_id": 7}, {"entity_id": METER, "since": "x", "baseline": "y"},
                                    {"entity_id": METER, "since": 5, "baseline": None}, {"entity_id": METER, "baseline": float("nan")}],
                         ids=["no key", "not a dict", "empty", "entity not text", "since and baseline wrong", "since not a time",
                              "baseline not finite"])
def test_a_missing_or_malformed_record_records_the_configured_meter_and_changes_nothing(monkeypatch, stored) -> None:
    """Existing users, backups and the PyScript import have no record: it is the configured meter from now on, nothing changes."""
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, stored, reading=102.0)
    assert engine.charger_meter_source == {"entity_id": NEW_METER, "registry_id": None, "since": None, "baseline": None}
    assert _book(engine, LAST_END_METER + 2.208) is True  # counted from the old chain, as before
    [(_, entry)] = _new_entries(engine)
    assert entry["start_charger_meter"] == pytest.approx(LAST_END_METER)


def test_an_unconfigured_meter_changes_nothing_and_a_later_configuration_is_recorded_without_a_change(monkeypatch) -> None:
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"] = ""
    _sync(engine, {"entity_id": "", "since": None, "baseline": None}, reading=None)
    assert engine.charger_meter_source["since"] is None and engine.charger_meter_source["entity_id"] == ""
    engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"] = NEW_METER
    _sync(engine, dict(engine.charger_meter_source), reading=102.0)  # configured later: recorded, no change
    assert engine.charger_meter_source["since"] is None and engine.charger_meter_source["entity_id"] == NEW_METER


def test_a_change_restarts_the_virtual_level_count_from_the_new_meter(monkeypatch) -> None:
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    engine.virtual_charge_anchor = {"meter": 100.0, "level": 50.0, "base": 40.0}
    _sync(engine, OLD_STORED, reading=500.0)
    assert engine.virtual_charge_anchor == {"meter": None, "level": 50.0, "base": 40.0}


def test_a_change_while_charging_loss_is_measured_stops_the_measurement(monkeypatch) -> None:
    """As when the charger's meter is unavailable: the measurement is reset, the setting is switched off, and it never completes."""
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    engine.charging_loss_charging_completed = True
    engine.charging_loss_charger_begin_kwh = 100.0
    settings, messages = [], []
    monkeypatch.setattr(engine, "is_calculating_charging_loss", lambda: True)
    monkeypatch.setattr(engine, "set_setting", lambda key, value: settings.append((key, value)))
    monkeypatch.setattr(engine, "my_notify", lambda message, **kwargs: messages.append(message))
    _sync(engine, OLD_STORED, reading=500.0)
    assert ("calculate_charging_loss", False) in settings
    # in the user's language, all of it
    assert messages == [f"{engine.t('ui.calculate_charging_loss.failed')}:\n{engine.t('ui.calculate_charging_loss.meter_changed')}"]
    assert engine.t("ui.calculate_charging_loss.meter_changed") == "Laderens kWh-måler er skiftet. Start beregningen igen."
    assert engine.charging_loss_charger_begin_kwh == pytest.approx(0.0) and engine.charging_loss_charging_completed is False


def test_the_loss_is_not_completed_against_a_meter_that_is_not_read_yet(monkeypatch) -> None:
    engine = _changed_engine(monkeypatch, unread=True, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, OLD_STORED, reading=None)
    engine.charging_loss_charging_completed = True
    engine.charging_loss_charger_begin_kwh = 100.0
    monkeypatch.setattr(engine, "is_calculating_charging_loss", lambda: True)
    monkeypatch.setattr(engine, "is_entity_available", lambda entity_id: True)
    engine.charger_meter_loaded = False  # no commit at the job's start: the change is still pending in this job
    snap = snapshot(LATER, **PLUGGED_IN)
    snap.states[NEW_METER] = "502.0"
    result = engine.run_job(snap, engine.calculate_charging_loss, "kwh_meter")
    assert result.error is None and result.value is None
    assert engine.charging_loss_charger_begin_kwh == pytest.approx(100.0)


def test_the_recalculation_leaves_the_entry_when_the_meter_is_lower_than_its_start(monkeypatch) -> None:
    """A meter that shows less than the entry's start meter (a new meter read lower): nothing is written, not a negative kWh."""
    hour = _at(16, 0)
    entries = {_at(2, 0): _entry(), LAST_KEY: _entry(), hour: _entry(ended="16:05", start_charger_meter=502.0, end_charger_meter=502.0, kWh=0.0)}
    engine = _changed_engine(monkeypatch, entries=entries)
    before = dict(engine.charging_history_db[hour])
    _run(engine, _at(16, 30), engine.charging_history_recalc_price, reading=500.0)
    assert engine.charging_history_db[hour] == before


def test_the_recalculation_writes_the_entry_when_the_meter_is_higher_than_its_start(monkeypatch) -> None:
    hour = _at(16, 0)
    entries = {_at(2, 0): _entry(), LAST_KEY: _entry(), hour: _entry(ended="16:05", start_charger_meter=502.0, end_charger_meter=502.0, kWh=0.0)}
    engine = _changed_engine(monkeypatch, entries=entries)
    _run(engine, _at(16, 30), engine.charging_history_recalc_price, reading=504.0)  # its return value is no change flag here
    assert engine.charging_history_db[hour]["kWh"] == pytest.approx(2.0)
    assert engine.charging_history_db[hour]["end_charger_meter"] == pytest.approx(504.0)


def test_the_recalculation_waits_while_the_change_is_pending(monkeypatch) -> None:
    hour = _at(16, 0)
    entries = {_at(2, 0): _entry(), LAST_KEY: _entry(), hour: _entry(ended="16:05", start_charger_meter=502.0, end_charger_meter=502.0, kWh=0.0)}
    engine = _changed_engine(monkeypatch, unread=True, entries=entries)
    _sync(engine, OLD_STORED, reading=None)
    before = dict(engine.charging_history_db[hour])
    _run(engine, _at(16, 30), engine.charging_history_recalc_price, reading=504.0)
    assert engine.charging_history_db[hour] == before


def test_a_charge_that_started_before_the_change_is_not_recalculated_against_the_new_meter(monkeypatch) -> None:
    """An entry keyed before the change holds the old meter's start: the recalculation leaves it alone."""
    hour = _at(16, 0)
    entries = {_at(2, 0): _entry(), LAST_KEY: _entry(), hour: _entry(ended="16:05", start_charger_meter=100.0, end_charger_meter=100.0, kWh=0.0)}
    engine = _changed_engine(monkeypatch, entries=entries)
    engine.charger_meter_source = {"entity_id": NEW_METER, "registry_id": None, "since": _at(16, 10), "baseline": 500.0}
    before = dict(engine.charging_history_db[hour])
    _run(engine, _at(16, 30), engine.charging_history_recalc_price, reading=504.0)
    assert engine.charging_history_db[hour] == before


def test_the_unbooked_entry_of_the_new_meter_is_keyed_no_earlier_than_the_change(monkeypatch) -> None:
    """The power window of the new meter starts at the change: the charging the power shows before it (the old meter's time) is not in
    the price split, and the entry is keyed at the change, not before it."""
    engine = _changed_engine(monkeypatch, burst=(_at(15, 45), _at(15, 55)), entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, OLD_STORED, reading=500.0)
    assert _book(engine, 502.208) is True
    [(key, entry)] = _new_entries(engine)
    assert key == CHANGE  # only the 5 minutes from the change count in the power window
    assert entry["start_charger_meter"] == pytest.approx(500.0) and entry["kWh"] == pytest.approx(2.208)


def test_the_old_meter_is_still_the_chain_of_the_old_history(monkeypatch) -> None:
    """The entries closed before the change keep their old meter values (nothing is rewritten): only the chain from them changes."""
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, OLD_STORED, reading=500.0)
    assert engine.charging_history_db[LAST_KEY]["end_charger_meter"] == pytest.approx(LAST_END_METER)


def test_a_reload_records_the_change_once_and_drops_the_old_meters_waiting_measurements(monkeypatch) -> None:
    """The real start path: the old record and the virtual EV's waiting measurement come from the stored databases. The change is
    recorded at the start (after the charging-loss database is loaded: its old meter values are dropped, not restored)."""
    databases = {
        "charging_history": {_at(2, 0): _entry(), LAST_KEY: _entry()},
        "runtime": {"charger_meter": {"entity_id": METER, "since": None, "baseline": None}},
        "charging_loss": {"segments": [], "virtual_soc_power_pending": [{"time": 1.0, "meter": 100.0, "level": 40.0}]},
    }
    engine = _boot(databases, CHANGE, 500.0)
    assert engine.charger_meter_source == {"entity_id": NEW_METER, "registry_id": None, "since": CHANGE, "baseline": pytest.approx(500.0)}
    assert engine.charging_loss_db["virtual_soc_power_pending"] == []
    # saved, and started again (a reload, a restart): the change is kept, not recorded anew
    saved = decode(encode({"runtime": engine._databases()["runtime"], "charging_history": engine.charging_history_db, "charging_loss": engine.charging_loss_db}))
    restarted = _boot(saved, _at(16, 0), 502.208)
    assert restarted.charger_meter_source["since"] == CHANGE and restarted.charger_meter_source["baseline"] == pytest.approx(500.0)
    assert restarted.charger_meter_chain(LAST_KEY, restarted.charging_history_db[LAST_KEY]) == pytest.approx(500.0)


# --- a renamed entity of the same sensor (the entity registry id) ---------------------------------------------------------------

RENAMED = {"entity_id": METER, "registry_id": "registry-1", "since": None, "baseline": None}


def test_a_renamed_entity_of_the_same_sensor_keeps_the_chain_also_across_a_restart(monkeypatch) -> None:
    """Same registry id on both sides: the record takes the new entity id and nothing else changes (no restart of the count)."""
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, RENAMED, now=CHANGE, reading=LAST_END_METER + 0.0, registry="registry-1")
    assert engine.charger_meter_source == {"entity_id": NEW_METER, "registry_id": "registry-1", "since": None, "baseline": None}
    restarted = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(restarted, dict(engine.charger_meter_source), now=_at(16, 0), reading=LAST_END_METER, registry="registry-1")
    assert restarted.charger_meter_source["since"] is None
    assert _book(restarted, LAST_END_METER + 2.208, registry="registry-1") is True
    [(_, entry)] = _new_entries(restarted)
    assert entry["start_charger_meter"] == pytest.approx(LAST_END_METER) and entry["kWh"] == pytest.approx(2.208)


@pytest.mark.parametrize("registry", ["registry-2", None], ids=["another registry id", "registry id not known"])
def test_another_or_unknown_registry_id_restarts_the_count(monkeypatch, registry) -> None:
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, RENAMED, now=CHANGE, reading=500.0, registry=registry)
    assert engine.charger_meter_source == {"entity_id": NEW_METER, "registry_id": registry, "since": CHANGE, "baseline": pytest.approx(500.0)}


def test_a_record_without_the_registry_id_restarts_the_count_as_before(monkeypatch) -> None:
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    _sync(engine, OLD_STORED, now=CHANGE, reading=500.0, registry="registry-1")
    assert engine.charger_meter_source["since"] == CHANGE and engine.charger_meter_source["baseline"] == pytest.approx(500.0)


def test_the_same_entity_with_another_registry_id_is_no_change_and_a_known_id_is_never_replaced_by_none(monkeypatch) -> None:
    """Re-adding the same integration: the same entity id is never a change, the stored registry id follows the registry when it is
    known, and a registry that has not loaded the entity yet (None) does not overwrite it."""
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    stored = {"entity_id": NEW_METER, "registry_id": "registry-1", "since": None, "baseline": None}
    _sync(engine, stored, reading=102.0, registry="registry-2")
    assert engine.charger_meter_source == {"entity_id": NEW_METER, "registry_id": "registry-2", "since": None, "baseline": None}
    _sync(engine, dict(engine.charger_meter_source), reading=102.0, registry=None)
    assert engine.charger_meter_source["registry_id"] == "registry-2" and engine.charger_meter_source["since"] is None


# --- the virtual EV's level and the change of the kWh meter: nothing mixes the old meter with the new one --------------------------

OLD_PENDING = {"entity_id": METER, "registry_id": None, "since": None, "baseline": None}


def _virtual_engine(now: datetime.datetime = CHANGE) -> CJPEngine:
    """A virtual EV (no car) started at a reload where the new meter is unavailable: the change is pending. Its virtual level counted
    the old meter (anchor meter 100.0 kWh, level 40 %)."""
    config = const.build_config({**OPTIONS, "refund": 0.0})
    config["charger"]["entity_ids"]["kwh_meter_entity_id"] = NEW_METER
    config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"] = ""  # no car: the virtual level is counted
    engine = CJPEngine(config, "cjp_test", TEXTS)
    databases = {
        "charging_history": {LAST_KEY: _entry()},
        "runtime": {"charger_meter": OLD_PENDING, "virtual_charge_anchor": {"meter": 100.0, "level": 40.0, "base": 40.0}},
    }
    result = engine.run_job(snapshot(now, **PLUGGED_IN), engine.startup, databases)
    assert result.error is None, result.error
    assert engine.charger_meter_pending()
    return engine


def _virtual_cron(engine: CJPEngine, now: datetime.datetime, reading: float | None, level: float = 40.0):
    """A cron of a charging virtual EV: charge_trigger calls the virtual level before it plans, as here."""
    snap = snapshot(now, status="charging", port="on", settings={"battery_level": level})
    if reading is not None:
        snap.states[NEW_METER] = str(reading)
    snap.buffers = {POWER: _rows((now - datetime.timedelta(minutes=30), 3000.0), (now - datetime.timedelta(minutes=1), 3000.0))}

    def job() -> None:
        if not engine.current_charging_session.get("start"):
            engine.current_charging_session = {"charging_type": "planned", "start": now - datetime.timedelta(minutes=30),
                                               "start_charger_meter": 100.0, "emoji": "", "data": {}}
        engine.charging_power_to_emulated_battery_level()

    result = engine.run_job(snap, job)
    assert result.error is None, result.error
    return result


def test_the_cron_commits_the_meter_change_before_the_virtual_level_counts_the_meter(monkeypatch) -> None:
    """The new meter reads 500 kWh (above the old 100) at the first cron after the reload: the job commits the change first, so the level
    counts from the new reading (no jump to a full level from the old meter's kWh) and the anchor is the new meter's."""
    engine = _virtual_engine()
    result = _virtual_cron(engine, LATER, 500.0)
    assert engine.charger_meter_source["entity_id"] == NEW_METER and not engine.charger_meter_pending()
    assert result.settings.get("battery_level", 40.0) == pytest.approx(40.0)
    assert engine.virtual_charge_anchor["meter"] == pytest.approx(500.0)


def test_the_virtual_level_waits_while_the_change_is_pending_even_when_the_meter_reads(monkeypatch) -> None:
    """Without the commit at the job's start (the guard alone): the old anchor is not counted against the new meter."""
    engine = _virtual_engine()
    engine.charger_meter_loaded = False  # the job does not commit the change first
    result = _virtual_cron(engine, LATER, 500.0)
    assert result.settings.get("battery_level", 40.0) == pytest.approx(40.0)
    assert engine.virtual_charge_anchor["meter"] == pytest.approx(100.0)


def test_the_chain_of_a_pending_change_is_unknown(monkeypatch) -> None:
    """Before the commit the old entry's end meter must not be used against the new meter (the chain is None)."""
    engine = _changed_engine(monkeypatch, entries={_at(2, 0): _entry(), LAST_KEY: _entry()})
    engine.charger_meter_source = dict(OLD_PENDING)
    engine.charger_meter_loaded = False  # no commit at the job's start: the change is still pending in this job
    chain = _run(engine, LATER, lambda: engine.charger_meter_chain(LAST_KEY, engine.charging_history_db[LAST_KEY]), reading=500.0)
    assert chain is None


def test_an_open_session_of_a_pending_change_is_not_updated_from_the_new_meter(monkeypatch) -> None:
    """The open session still has the old meter's start: while the change is pending its entry is not updated against the new meter."""
    session_start = _at(16, 0)
    session = {"charging_type": "planned", "start": session_start, "start_charger_meter": 100.0, "emoji": "", "data": {}}
    manual = emoji_parse({"manual": True})  # an open manual charge is the kind the update of an open session counts
    entries = {LAST_KEY: _entry(), session_start: _entry(ended=">", emoji=manual, charging_session=session)}
    engine = _changed_engine(monkeypatch, entries=entries)
    engine.current_charging_session = dict(session)
    engine.charger_meter_source = dict(OLD_PENDING)
    engine.charger_meter_loaded = False
    snap = snapshot(_at(16, 30), **PLUGGED_IN)
    snap.states[NEW_METER] = "502.208"
    result = engine.run_job(snap, engine.charging_history, SESSION_DATA, "planned")
    assert result.error is None, result.error
    assert engine.charging_history_db[session_start]["end_charger_meter"] == pytest.approx(100.0)
    assert engine.current_charging_session["start_charger_meter"] == pytest.approx(100.0)
