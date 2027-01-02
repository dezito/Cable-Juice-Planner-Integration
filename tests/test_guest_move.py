"""A guest's charge that cars handed over is moved to the car that ended it (history/guest_move.py)."""
from __future__ import annotations

import datetime

from .test_charger_meter_change import _changed_engine, _run
from .engine_helpers import PLUGGED_IN, snapshot
from .test_unbooked_charging import LAST_END_METER, LAST_KEY, METER, NOW, _at, _engine


def _guest(start: datetime.datetime, kwh: float, ended: str, meter: float) -> dict:
    return {
        "ended": ended, "emoji": "", "percentage": 0.0, "kWh": kwh, "kWh_from_public": 0.0, "kWh_from_grid": kwh, "kWh_from_local_energy": 0.0,
        "solar_kwh_of_local_energy": 0.0, "powerwall_kwh_of_local_energy": 0.0, "cost": kwh * 2.0, "public_cost": 0.0, "unit": 2.0,
        "start_charger_meter": meter, "end_charger_meter": meter + kwh, "charging_type": ["manual"], "guest": True,
    }


def test_a_car_without_its_guest_entries_counts_from_the_charger_it_has_now(monkeypatch) -> None:
    """The removed entries ended before the car was given the charger it has now: what is left counts from that baseline."""
    engine = _changed_engine(monkeypatch)
    first = _at(14, 0)
    engine.charging_history_db[first] = _guest(first, 5.0, "14:30", 500.0)
    engine.charger_meter_source = {"entity_id": engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"], "registry_id": None, "since": _at(15, 0), "baseline": 700.0}
    assert _run(engine, _at(16, 0), engine.drop_guest_history, [first], reading=700.0)["dropped"] == 1
    assert first not in engine.charging_history_db and LAST_KEY in engine.charging_history_db
    assert engine.charger_meter_chain(LAST_KEY, engine.charging_history_db[LAST_KEY]) == 700.0
    assert engine.charging_history_db[LAST_KEY]["left_charger"] is True  # a restart in the same hour does not reopen it


def test_the_import_is_done_once_and_not_into_an_open_session(monkeypatch) -> None:
    engine = _changed_engine(monkeypatch)
    last = _at(15, 0)
    engine.charging_history_db[last] = _guest(last, 3.0, "15:30", 505.0)
    first = _at(14, 0)
    entries = [(first, _guest(first, 2.0, "14:30", 500.0))]
    since = _at(13, 0)
    assert _run(engine, _at(16, 0), engine.import_guest_history, since, entries, "car_a", reading=700.0)["state"] == "imported"
    merged = engine.charging_history_db[first]
    assert merged["kWh"] == 5.0 and merged["cost"] == 10.0 and merged["ended"] == "15:30" and last not in engine.charging_history_db
    # the same entries again (a retry after a failure): not added twice
    assert _run(engine, _at(16, 1), engine.import_guest_history, since, entries, "car_a", reading=700.0)["state"] == "imported"
    assert engine.charging_history_db[first]["kWh"] == 5.0
    # nothing is moved into a session that is still open
    engine.current_charging_session.update({"start": _at(16, 2), "guest": True})
    assert _run(engine, _at(16, 3), engine.import_guest_history, since, entries, "car_b", reading=700.0)["state"] == "open"
    assert _run(engine, _at(16, 3), engine.export_guest_history, since, reading=700.0)["state"] == "open"
    assert _run(engine, _at(16, 3), engine.drop_guest_history, [first], reading=700.0)["state"] == "open"


def test_a_charge_over_more_than_a_day_is_not_folded(monkeypatch) -> None:
    engine = _changed_engine(monkeypatch)
    last = _at(23, 0)
    engine.charging_history_db[last] = _guest(last, 3.0, "23:30", 505.0)
    first = last - datetime.timedelta(hours=26)
    entries = [(first, _guest(first, 2.0, "14:30", 500.0))]
    assert _run(engine, _at(23, 40), engine.import_guest_history, first, entries, "car_a", reading=700.0)["state"] == "nothing"
    assert engine.charging_history_db[last]["kWh"] == 3.0


def _book_unbooked(engine, meter: float, guest: bool) -> bool:
    snap = snapshot(NOW, **PLUGGED_IN)
    snap.states[METER] = str(meter)
    snap.charger_guest = guest
    result = engine.run_job(snap, engine.book_unbooked_charging, False, False)
    assert result.error is None, result.error
    return result.value


def test_a_guests_charge_booked_late_is_no_deviation(monkeypatch) -> None:
    """The kWh the meter showed after a guest's session (unbooked.py) are the guest's: not counted in the monthly summary."""
    engine = _engine(monkeypatch)
    seen: list = []
    monkeypatch.setattr(engine, "record_entry_deviation", lambda *args, **kwargs: seen.append(args))
    assert _book_unbooked(engine, LAST_END_METER + 2.208, guest=True) is True
    assert not seen and any(entry.get("guest") for entry in engine.charging_history_db.values())
    other = _engine(monkeypatch)
    monkeypatch.setattr(other, "record_entry_deviation", lambda *args, **kwargs: seen.append(args))
    assert _book_unbooked(other, LAST_END_METER + 2.208, guest=False) is True
    assert len(seen) == 1  # a car's own is counted as before
