"""A guest's car and the car's own never share a charging session, also when both charge "manual"."""
from __future__ import annotations

import datetime

from custom_components.cable_juice_planner.engine import CJPEngine

from .test_charger_meter_change import NEW_METER, _changed_engine
from .engine_helpers import PLUGGED_IN, snapshot
from .test_unbooked_charging import _at

DATA = {"Price": 3.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "manual": True, "solar": False}


def _run(engine: CJPEngine, now: datetime.datetime, reading: float, guest: bool):
    snap = snapshot(now, **PLUGGED_IN)
    snap.states[NEW_METER] = str(reading)
    snap.charger_guest = guest
    data = {**DATA, **({"guest": True} if guest else {})}
    result = engine.run_job(snap, engine.charging_history, data, "manual")
    assert result.error is None, result.error
    return result


def test_a_change_between_the_guest_and_the_car_ends_the_session(monkeypatch) -> None:
    engine = _changed_engine(monkeypatch)
    _run(engine, _at(16, 0), 500.0, guest=False)
    own_start = engine.current_charging_session["start"]
    assert own_start is not None and not engine.current_charging_session.get("guest")
    _run(engine, _at(16, 5), 500.5, guest=False)
    assert engine.current_charging_session["start"] == own_start  # the same kind: still one session
    _run(engine, _at(16, 10), 501.0, guest=True)
    assert engine.current_charging_session["guest"] is True and engine.current_charging_session["start"] != own_start
    _run(engine, _at(16, 15), 501.5, guest=True)
    guest_start = engine.current_charging_session["start"]
    _run(engine, _at(16, 20), 502.0, guest=False)  # and back: another session again
    assert not engine.current_charging_session.get("guest") and engine.current_charging_session["start"] != guest_start
