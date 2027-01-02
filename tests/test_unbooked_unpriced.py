"""A session booked from the charger's power when its price is missing: its marker (kWh_unpriced) is set and reset on a known
price, and a session given up with the power known but no price is booked with its kWh unpriced, not dropped."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import PLUGGED_IN, snapshot
from .test_unbooked_charging import LAST_END_METER, _at, _engine, _entry


def _seeded(monkeypatch, *, price, marker=None):
    engine = _engine(monkeypatch, burst=None)
    history = SimpleNamespace(get_average_value=lambda *args, **kwargs: 5.0, get_values=lambda *args, **kwargs: [5.0])  # 5 kW
    monkeypatch.setattr(CJPEngine, "history", property(lambda self: history))  # a job may build its own history object: the class keeps the stub
    monkeypatch.setattr(engine, "_highest_buy_price", lambda start, now: price)
    entry = {"unit": 0.0, "cost": 0.0, "ended": ">", "start_charger_meter": LAST_END_METER, "end_charger_meter": LAST_END_METER}
    if marker is not None:
        entry["kWh_unpriced"] = marker
    return engine, entry


def test_a_known_price_clears_the_marker_a_planned_entry_carried(monkeypatch) -> None:
    engine, entry = _seeded(monkeypatch, price=3.0, marker=11.0)
    kwh, problem = engine._book_from_power(_at(16, 0), entry, _at(16, 30))
    assert problem is None and kwh == pytest.approx(2.5)
    assert entry["kWh_unpriced"] == 0.0 and entry["unit"] == pytest.approx(3.0) and entry["cost"] == pytest.approx(7.5)


def test_no_price_is_a_problem_unless_the_session_is_given_up(monkeypatch) -> None:
    engine, entry = _seeded(monkeypatch, price=None)
    assert engine._book_from_power(_at(16, 0), entry, _at(16, 30)) == (0.0, "no_price")
    kwh, problem = engine._book_from_power(_at(16, 0), entry, _at(16, 30), allow_unpriced=True)
    assert problem is None and kwh == pytest.approx(2.5)
    assert entry["kWh_unpriced"] == pytest.approx(2.5) and entry["unit"] == 0.0 and entry["cost"] == 0.0


def test_a_session_given_up_with_the_power_known_is_booked_unpriced(monkeypatch) -> None:
    engine, _ = _seeded(monkeypatch, price=None)
    engine.charger_meter_loaded = True  # the job runs the retries only once the meter's record is loaded
    start, end = _at(16, 0), _at(16, 30)
    # loaded as after a restart (the runtime record): the reason it was kept must survive the load
    engine.unbooked_sessions_load([{
        "start": start.isoformat(), "end": end.isoformat(), "tried": end.isoformat(), "power_entity": engine._configured_power_entity(),
        "problem": "no_price", "entry": _entry(kWh=0.0, cost=0.0, unit=0.0, ended=">", start_charger_meter=LAST_END_METER, end_charger_meter=LAST_END_METER),
    }])
    # given up: a job more than the give-up hours after the end
    result = engine.run_job(snapshot(end + datetime.timedelta(hours=25), **PLUGGED_IN), engine.retry_unbooked_sessions)
    assert result.error is None, result.error
    entry = engine.charging_history_db[start]
    assert entry["kWh"] == pytest.approx(2.5) and entry["kWh_unpriced"] == pytest.approx(2.5) and entry["unit"] == 0.0
    assert engine.unbooked_sessions == []
