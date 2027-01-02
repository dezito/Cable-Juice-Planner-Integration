"""A charger several cars use: what it measures while a car is away from it is never that car's (engine/charger_meter/)."""
from __future__ import annotations

import datetime

import pytest

from .engine_helpers import PLUGGED_IN, snapshot
from .test_unbooked_charging import LAST_END_METER, METER, NOW, POWER, TZ, _engine, _entry, _new_entries, _rows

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


def _planned_session_cut_short(monkeypatch, rows=True, price=True):
    """A planned session of 10 minutes whose meter can't be read when the car loses the charger."""
    engine = _engine(monkeypatch, burst=None)
    if not price:
        monkeypatch.setattr(engine, "_highest_buy_price", lambda start, now: None)
    start = NOW - datetime.timedelta(minutes=10)
    engine.charging_history_db[start] = {
        "ended": ">", "kWh": 11.0, "emoji": "", "start_charger_meter": LAST_END_METER, "end_charger_meter": LAST_END_METER,
    }
    engine.current_charging_session.update(start=start, charging_type="planned", start_charger_meter=LAST_END_METER)
    snap = snapshot(NOW)
    snap.states[METER], snap.charger_away = "unavailable", True
    snap.buffers = {POWER: _rows((start, 11040.0))} if rows else {}
    assert engine.run_job(snap, engine.book_unbooked_charging, True).error is None
    return engine, start


def _later_job(engine, start, *, minutes: int, rows=True):
    now = NOW + datetime.timedelta(minutes=minutes)
    snap = snapshot(now, **{**PLUGGED_IN, "status": "disconnected"})
    snap.states[METER], snap.charger_away = "unavailable", True
    snap.buffers = {POWER: _rows((start, 11040.0))} if rows else {}
    result = engine.run_job(snap, engine.book_unbooked_charging, True)
    assert result.error is None, result.error


@pytest.mark.parametrize("problem", ["no_price", "no_power"])
def test_a_session_that_could_not_be_booked_is_tried_again_at_the_next_jobs(monkeypatch, caplog, problem: str) -> None:
    engine, start = _planned_session_cut_short(monkeypatch, rows=problem != "no_power", price=problem != "no_price")
    assert start not in engine.charging_history_db  # nothing is booked on no price or no readings
    assert [(record["start"], record["tried"]) for record in engine.unbooked_sessions] == [(start.isoformat(), NOW.isoformat())]
    assert "could not be booked" in caplog.text
    # the price or the readings are there at the next job (the window is the session's own: it ended at NOW)
    monkeypatch.undo()
    monkeypatch.setattr(engine, "_highest_buy_price", lambda start, now: 2.0)
    _later_job(engine, start, minutes=15)
    entry = engine.charging_history_db[start]
    assert entry["kWh"] == pytest.approx(1.84, abs=0.01) and entry["cost"] == pytest.approx(3.68, abs=0.02)
    assert entry["left_charger"] is True and entry["ended"] == NOW.strftime("%H:%M")
    assert engine.unbooked_sessions == []


def test_a_session_that_still_cannot_be_booked_is_tried_every_ten_minutes_and_booked_without_a_price_after_a_day(monkeypatch, caplog) -> None:
    engine, start = _planned_session_cut_short(monkeypatch, price=False)
    _later_job(engine, start, minutes=5)  # under ten minutes since it was kept: not tried
    assert engine.unbooked_sessions[0]["tried"] == NOW.isoformat()
    _later_job(engine, start, minutes=12)
    assert engine.unbooked_sessions[0]["tried"] == (NOW + datetime.timedelta(minutes=12)).isoformat()
    _later_job(engine, start, minutes=15)  # three minutes after the last try: not tried
    assert engine.unbooked_sessions[0]["tried"] == (NOW + datetime.timedelta(minutes=12)).isoformat()
    _later_job(engine, start, minutes=60 * 24 + 5)
    # the power was known, the price never came: the kWh are kept, all of them without a price (not dropped, not free)
    assert engine.unbooked_sessions == [] and start in engine.charging_history_db
    booked = engine.charging_history_db[start]
    assert booked["kWh"] > 0.1 and booked["kWh_unpriced"] == pytest.approx(booked["kWh"])
    assert "is dropped" not in caplog.text


def test_a_charger_that_drew_nothing_leaves_nothing_to_book_again(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    start = NOW - datetime.timedelta(minutes=10)
    engine.charging_history_db[start] = {"ended": ">", "kWh": 11.0, "emoji": "", "start_charger_meter": LAST_END_METER, "end_charger_meter": LAST_END_METER}
    engine.current_charging_session.update(start=start, charging_type="planned", start_charger_meter=LAST_END_METER)
    snap = snapshot(NOW)
    snap.states[METER], snap.charger_away = "unavailable", True
    snap.buffers = {POWER: _rows((start, 0.0))}  # readings of 0 W: it was idle, which is not a missing reading
    assert engine.run_job(snap, engine.book_unbooked_charging, True).error is None
    assert start not in engine.charging_history_db and not engine.unbooked_sessions


def test_the_sessions_to_book_again_survive_a_restart_and_a_damaged_record_is_left_out(monkeypatch) -> None:
    engine, start = _planned_session_cut_short(monkeypatch, price=False)
    stored = engine.unbooked_sessions_state()
    assert stored and stored[0]["entry"]["kWh"] == 11.0
    engine.unbooked_sessions = None
    engine.unbooked_sessions_load([*stored, {"start": "no date", "end": "x", "entry": {}}, "text", {"start": stored[0]["start"], "end": stored[0]["end"]}])
    assert [record["start"] for record in engine.unbooked_sessions] == [stored[0]["start"]]
    engine.unbooked_sessions_load("not a list")
    assert engine.unbooked_sessions == []


def test_a_failing_urgent_check_counts_as_not_urgent_and_says_so_once(monkeypatch, caplog) -> None:
    engine = _engine(monkeypatch, burst=None)

    def broken() -> float:
        raise ValueError("no level")

    monkeypatch.setattr(engine, "battery_level", broken)
    assert engine.site_urgent() is False and engine.site_urgent() is False
    assert caplog.text.count("Could not tell whether the car is urgent") == 1
    monkeypatch.setattr(engine, "battery_level", lambda: 100.0)
    monkeypatch.setattr(engine, "get_min_daily_battery_level", lambda: 20.0)
    monkeypatch.setattr(engine, "is_trip_planned", lambda: False)
    assert engine.site_urgent() is False
    monkeypatch.setattr(engine, "battery_level", broken)
    caplog.clear()
    assert engine.site_urgent() is False
    assert caplog.text.count("Could not tell whether the car is urgent") == 1  # a working check in between starts a new warning


def test_a_session_is_not_booked_from_the_power_sensor_of_another_charger(monkeypatch, caplog) -> None:
    """The car has been moved to another charger (another power sensor) before the next job: its readings are not the session's."""
    engine, start = _planned_session_cut_short(monkeypatch, price=False)
    assert engine.unbooked_sessions[0]["power_entity"] == POWER
    monkeypatch.undo()
    monkeypatch.setattr(engine, "_highest_buy_price", lambda start, now: 2.0)
    engine.config["charger"]["entity_ids"]["charger_power_entity_id"] = "sensor.other_charger_power"
    _later_job(engine, start, minutes=15)
    assert start not in engine.charging_history_db and engine.unbooked_sessions == []
    assert "power sensor is another one" in caplog.text


def test_a_late_booking_counts_the_states_of_the_session_not_the_hour_it_ended_in(monkeypatch) -> None:
    """The hourly mean of the hour also holds what the next car charged after the session ended: only the readings of the window count."""
    engine, start = _planned_session_cut_short(monkeypatch, price=False)
    monkeypatch.undo()
    monkeypatch.setattr(engine, "_highest_buy_price", lambda start, now: 2.0)
    now = NOW + datetime.timedelta(minutes=70)
    snap = snapshot(now, **{**PLUGGED_IN, "status": "disconnected"})
    snap.states[METER], snap.charger_away = "unavailable", True
    snap.buffers = {POWER: _rows((start, 11040.0), (NOW, 0.0))}
    hour = NOW.replace(minute=0).replace(tzinfo=TZ).timestamp()
    snap.statistics = {POWER: [(hour, 1800.0)]}  # the mean of the whole hour, with the next car's charging
    assert engine.run_job(snap, engine.book_unbooked_charging, True).error is None
    assert engine.charging_history_db[start]["kWh"] == pytest.approx(1.84, abs=0.01)
