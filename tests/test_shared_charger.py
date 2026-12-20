"""A charger several cars use: what it measures while a car is away from it is never that car's (engine/charger_meter.py)."""
from __future__ import annotations

import datetime

import pytest

from .test_engine import PLUGGED_IN, snapshot
from .test_unbooked_charging import LAST_END_METER, METER, NOW, POWER, _engine, _entry, _new_entries, _rows

LATER = NOW + datetime.timedelta(hours=1)


def _job(engine, func, *args, meter: float, away: bool = False, now: datetime.datetime = NOW, status: str = "awaiting_start"):
    snap = snapshot(now, **{**PLUGGED_IN, "status": "disconnected" if away else status})
    snap.states[METER] = str(meter)
    snap.charger_away = away
    result = engine.run_job(snap, func, *args)
    assert result.error is None, result.error
    return result


def _book(engine, meter: float, **kwargs) -> bool:
    return _job(engine, engine.book_unbooked_charging, True, meter=meter, **kwargs).value


def test_another_cars_energy_is_never_booked_also_not_when_the_car_gets_the_charger_back(monkeypatch) -> None:
    own = (NOW + datetime.timedelta(minutes=10), NOW + datetime.timedelta(minutes=22))
    engine = _engine(monkeypatch, burst=own)
    assert _book(engine, LAST_END_METER, away=True) is False
    assert _book(engine, LAST_END_METER + 5.0, away=True) is False  # another car charges
    assert not _new_entries(engine)

    # chosen again: the count starts at the meter now, not at the end of this car's last charge
    assert _book(engine, LAST_END_METER + 5.0) is False
    assert not engine.charger_was_away and not _new_entries(engine)
    assert _book(engine, LAST_END_METER + 7.2, now=LATER) is True
    [(_, entry)] = _new_entries(engine)
    assert entry["kWh"] == pytest.approx(2.2)


def test_the_cars_own_charge_is_booked_when_it_loses_the_charger(monkeypatch) -> None:
    engine = _engine(monkeypatch)
    _book(engine, LAST_END_METER + 2.2, away=True)
    [(_, entry)] = _new_entries(engine)
    assert entry["kWh"] == pytest.approx(2.2)
    _book(engine, LAST_END_METER + 9.0, away=True, now=LATER)
    assert len(_new_entries(engine)) == 1


def test_without_a_meter_reading_the_car_stays_away(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    _book(engine, LAST_END_METER, away=True)
    snap = snapshot(NOW, **PLUGGED_IN)
    snap.states[METER] = "unavailable"
    assert engine.run_job(snap, engine.book_unbooked_charging, True).value is False
    assert engine.charger_was_away
    # also after a restart of the car's entry
    assert engine._runtime_state()["charger_was_away"] is True


def test_a_car_away_from_the_charger_starts_no_session_and_sees_no_charging_without_rule(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    data = {"Price": 1.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 40.0}
    _job(engine, engine.charging_history, data, "planned", meter=LAST_END_METER, away=True)
    assert engine.current_charging_session["start"] is None and not _new_entries(engine)

    snap = snapshot(NOW, power=11000)
    snap.charger_away = True
    assert engine.run_job(snap, engine.charging_without_rule).value is False
    assert engine.charger_action == "stop" and engine.charger_stop_request == 0


def test_the_hourly_price_recalculation_never_reads_the_meter_for_a_car_away(monkeypatch) -> None:
    """The last charge of this hour must not grow by what another car charged after it."""
    engine = _engine(monkeypatch, burst=None)
    _book(engine, LAST_END_METER, away=True)
    entry = {**engine.charging_history_db[next(iter(engine.charging_history_db))], "start_charger_meter": LAST_END_METER - 2.0}
    start = NOW.replace(minute=0)
    engine.charging_history_db = {start: dict(entry)}
    result = _job(engine, engine.charging_history_recalc_price, meter=LAST_END_METER + 4.4, away=True, now=NOW.replace(minute=59))
    assert result.value is False and engine.charging_history_db[start] == entry


@pytest.mark.parametrize(("counted", "kept"), [(1.5, True), (0.0, False)], ids=["counted so far", "a planned hour's own kWh"])
def test_a_session_that_cannot_be_closed_ends_as_the_meter_counted(monkeypatch, counted: float, kept: bool) -> None:
    engine = _engine(monkeypatch, burst=None)
    start = NOW - datetime.timedelta(minutes=10)
    engine.charging_history_db[start] = {
        "ended": ">", "kWh": counted or 11.0, "emoji": "", "start_charger_meter": LAST_END_METER,
        "end_charger_meter": LAST_END_METER + counted,
    }
    engine.current_charging_session.update(start=start, charging_type="planned", start_charger_meter=LAST_END_METER)
    snap = snapshot(NOW)
    snap.states[METER], snap.charger_away = "unavailable", True
    assert engine.run_job(snap, engine.book_unbooked_charging, True).error is None

    assert engine.current_charging_session["start"] is None
    assert (start in engine.charging_history_db) is kept
    if kept:
        entry = engine.charging_history_db[start]
        assert entry["ended"] != ">" and entry["kWh"] == counted and entry["left_charger"] is True


def test_a_planned_session_that_cannot_be_closed_is_booked_from_the_chargers_power(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    start = NOW - datetime.timedelta(minutes=10)
    engine.charging_history_db[start] = {
        "ended": ">", "kWh": 11.0, "emoji": "", "unit": 2.0, "start_charger_meter": LAST_END_METER, "end_charger_meter": LAST_END_METER,
    }
    engine.current_charging_session.update(start=start, charging_type="planned", start_charger_meter=LAST_END_METER)
    snap = snapshot(NOW)
    snap.states[METER], snap.charger_away = "unavailable", True
    snap.buffers = {POWER: _rows((start, 11040.0))}
    assert engine.run_job(snap, engine.book_unbooked_charging, True).error is None

    entry = engine.charging_history_db[start]
    assert entry["kWh"] == pytest.approx(1.84, abs=0.01) and entry["cost"] == pytest.approx(3.68, abs=0.02)
    assert entry["kWh_from_grid"] == entry["kWh"] and entry["ended"] != ">"


def test_a_session_booked_from_the_power_without_any_price_is_not_booked_at_a_cost_of_nothing(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    monkeypatch.setattr(engine, "_highest_buy_price", lambda start, now: None)
    start = NOW - datetime.timedelta(minutes=10)
    engine.charging_history_db[start] = {"ended": ">", "kWh": 11.0, "emoji": "", "start_charger_meter": LAST_END_METER, "end_charger_meter": LAST_END_METER}
    engine.current_charging_session.update(start=start, charging_type="planned", start_charger_meter=LAST_END_METER)
    snap = snapshot(NOW)
    snap.states[METER], snap.charger_away = "unavailable", True
    snap.buffers = {POWER: _rows((start, 11040.0))}
    assert engine.run_job(snap, engine.book_unbooked_charging, True).error is None

    # a cost of 0 would read as free charging: with no price (the entry has none, nor the price history) nothing is booked
    assert start not in engine.charging_history_db
    assert engine.current_charging_session["start"] is None


@pytest.mark.parametrize("priced", [False, True])
def test_an_entry_with_a_unit_of_zero_is_priced_from_the_price_list_or_not_booked(monkeypatch, priced: bool) -> None:
    """A unit of 0 on an open entry is how a failed or unpriced hour is written: it is no price."""
    engine = _engine(monkeypatch, burst=None)
    if not priced:
        monkeypatch.setattr(engine, "_highest_buy_price", lambda start, now: None)
    start = NOW - datetime.timedelta(minutes=10)
    engine.charging_history_db[start] = {
        "ended": ">", "kWh": 11.0, "emoji": "", "unit": 0.0, "start_charger_meter": LAST_END_METER, "end_charger_meter": LAST_END_METER,
    }
    engine.current_charging_session.update(start=start, charging_type="planned", start_charger_meter=LAST_END_METER)
    snap = snapshot(NOW)
    snap.states[METER], snap.charger_away = "unavailable", True
    snap.buffers = {POWER: _rows((start, 11040.0))}
    assert engine.run_job(snap, engine.book_unbooked_charging, True).error is None

    assert (start in engine.charging_history_db) is priced
    if priced:
        assert engine.charging_history_db[start]["cost"] > 0 and engine.charging_history_db[start]["unit"] > 0


def test_the_mark_against_reopening_survives_a_rebuild_of_the_history(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    start = NOW.replace(minute=0)
    engine.charging_history_db = {start: _entry(ended="16:10", left_charger=True)}
    _job(engine, engine.charging_history_combine_and_set, meter=LAST_END_METER)
    assert engine.charging_history_db[start]["left_charger"] is True


@pytest.mark.parametrize(("left", "reopened"), [(False, True), (True, False)])
def test_a_restart_does_not_reopen_a_charge_the_car_left_the_charger_after(monkeypatch, left: bool, reopened: bool) -> None:
    engine = _engine(monkeypatch, burst=None)
    session = {"start": NOW.replace(minute=0), "charging_type": ["planned"], "start_charger_meter": 98.0, "emoji": "2️⃣", "data": {}}
    entry = _entry(ended="16:10", charging_session=session, **({"left_charger": True} if left else {}))
    _job(engine, engine.load_charging_history, {NOW.replace(minute=0): entry}, None, meter=LAST_END_METER)
    assert bool(engine.current_charging_session.get("start")) is reopened


@pytest.mark.parametrize(("end_meter", "kept"), [(103.0, True), (98.0, False)])
def test_a_charge_that_is_open_at_a_start_with_the_car_away_is_closed_with_what_was_counted(monkeypatch, end_meter: float, kept: bool) -> None:
    """The car left the charger while Home Assistant was down: what the meter counted until then is this car's, the rest is not."""
    engine = _engine(monkeypatch, burst=None)
    key = NOW.replace(minute=0)
    session = {"start": key, "charging_type": ["planned"], "start_charger_meter": 98.0, "emoji": "2️⃣", "data": {}}
    entry = _entry(ended=">", charging_session=session, start_charger_meter=98.0, end_charger_meter=end_meter)
    _job(engine, engine.load_charging_history, {key: entry}, None, meter=LAST_END_METER + 20.0, away=True)
    assert not engine.current_charging_session.get("start")
    assert (key in engine.charging_history_db) is kept
    if kept:
        assert engine.charging_history_db[key]["ended"] != ">" and engine.charging_history_db[key]["left_charger"] is True


def test_a_car_away_asks_load_balancing_for_nothing(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    monkeypatch.setattr(engine, "site_active", lambda: True)
    monkeypatch.setattr(engine, "site_urgent", lambda: True)
    monkeypatch.setattr(engine, "site_reservation", lambda: {"hour": [16, 16, 16]})
    engine.charger_action, engine.current_charging_amps = "charge", [16, 16, 16]
    engine.requested_charger_amps = [16, 16, 16]
    result = _job(engine, engine.publish_site, meter=LAST_END_METER, away=True)
    # the plan stays reserved: the site counts the cars of one charger together. No wish either: BattMind keeps room for
    # the car on the charger, not twice
    assert result.site == {"reservation": {"hour": [16, 16, 16]}, "request": [0, 0, 0], "wish": [0, 0, 0], "urgent": False}
    # at the charger it wishes for its plan
    result = _job(engine, engine.publish_site, meter=LAST_END_METER, away=False)
    assert result.site["wish"] == [16, 16, 16]


@pytest.mark.parametrize(("away", "expected"), [(False, True), (True, False)])
def test_only_a_real_unplug_is_reported(monkeypatch, away: bool, expected: bool) -> None:
    """The choice of car is dropped at an unplug, not when another car is chosen."""
    engine = _engine(monkeypatch, burst=None)
    _job(engine, engine.track_charger_plugged, "awaiting_start", meter=LAST_END_METER)
    result = _job(engine, engine.track_charger_plugged, "disconnected", meter=LAST_END_METER, away=away)
    assert result.charger_unplugged is expected
