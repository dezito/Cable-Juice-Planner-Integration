"""A charger several cars use: what it measures while a car is away from it is never that car's (engine/charger_meter.py)."""
from __future__ import annotations

import datetime

import pytest

from .test_engine import PLUGGED_IN, snapshot
from .test_unbooked_charging import LAST_END_METER, METER, NOW, _engine, _new_entries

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


def test_a_session_that_cannot_be_closed_ends_as_it_was_counted(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    start = NOW - datetime.timedelta(minutes=10)
    engine.charging_history_db[start] = {"ended": ">", "kWh": 1.5, "emoji": "", "end_charger_meter": LAST_END_METER}
    engine.current_charging_session.update(start=start, charging_type="planned", start_charger_meter=LAST_END_METER - 1.5)
    snap = snapshot(NOW)
    snap.states[METER], snap.charger_away = "unavailable", True
    assert engine.run_job(snap, engine.book_unbooked_charging, True).error is None

    assert engine.current_charging_session["start"] is None
    assert engine.charging_history_db[start]["ended"] != ">" and engine.charging_history_db[start]["kWh"] == 1.5


def test_a_car_away_asks_load_balancing_for_nothing(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    monkeypatch.setattr(engine, "site_active", lambda: True)
    monkeypatch.setattr(engine, "site_urgent", lambda: True)
    monkeypatch.setattr(engine, "site_reservation", lambda: {"hour": [16, 16, 16]})
    engine.charger_action, engine.current_charging_amps = "charge", [16, 16, 16]
    result = _job(engine, engine.publish_site, meter=LAST_END_METER, away=True)
    # the plan stays reserved: the site counts the cars of one charger together
    assert result.site == {"reservation": {"hour": [16, 16, 16]}, "request": [0, 0, 0], "urgent": False}


@pytest.mark.parametrize(("away", "expected"), [(False, True), (True, False)])
def test_only_a_real_unplug_is_reported(monkeypatch, away: bool, expected: bool) -> None:
    """The choice of car is dropped at an unplug, not when another car is chosen."""
    engine = _engine(monkeypatch, burst=None)
    _job(engine, engine.track_charger_plugged, "awaiting_start", meter=LAST_END_METER)
    result = _job(engine, engine.track_charger_plugged, "disconnected", meter=LAST_END_METER, away=away)
    assert result.charger_unplugged is expected
