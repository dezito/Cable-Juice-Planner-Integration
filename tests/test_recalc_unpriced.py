"""The current hour's charge recalculated when its price is known (the marker goes) or is not (the entry stays as booked)."""
from __future__ import annotations

import pytest

from .test_charger_meter_change import LAST_KEY, _changed_engine, _run
from .test_unbooked_charging import _at, _entry


def _unpriced_hour(monkeypatch, price):
    hour = _at(16, 0)
    entries = {_at(2, 0): _entry(), LAST_KEY: _entry(), hour: _entry(ended="16:05", start_charger_meter=502.0, end_charger_meter=502.0, kWh=0.0, unit=0.0, cost=0.0, kWh_unpriced=0.0)}
    engine = _changed_engine(monkeypatch, entries=entries)
    engine.charging_history_db[hour]["kWh_unpriced"] = 2.0  # the charge of this hour so far has no known price
    monkeypatch.setattr(engine, "calc_local_energy_kwh", lambda *args, **kwargs: (0.0, 0.0, 0.0))
    monkeypatch.setattr(engine, "calc_kwh_price", lambda *args, **kwargs: price)
    return engine, hour


def test_the_recalculation_clears_the_unpriced_marker_when_the_price_is_known_in_the_same_hour(monkeypatch) -> None:
    engine, hour = _unpriced_hour(monkeypatch, 3.0)
    assert _run(engine, _at(16, 30), engine.charging_history_recalc_price, reading=504.0) is True
    entry = engine.charging_history_db[hour]
    assert entry["kWh"] == pytest.approx(2.0)
    assert entry["unit"] == pytest.approx(3.0)
    assert entry["kWh_unpriced"] == 0.0


def test_the_recalculation_keeps_the_unpriced_marker_when_the_price_is_still_not_known(monkeypatch) -> None:
    engine, hour = _unpriced_hour(monkeypatch, None)
    before = dict(engine.charging_history_db[hour])
    assert _run(engine, _at(16, 30), engine.charging_history_recalc_price, reading=504.0) is False
    assert engine.charging_history_db[hour] == before
    assert engine.charging_history_db[hour]["kWh_unpriced"] == pytest.approx(2.0)


@pytest.mark.parametrize("counted", [True, False])
def test_the_job_at_minute_59_gives_the_price_to_a_session_the_deviations_have_counted(monkeypatch, counted: bool) -> None:
    engine, hour = _unpriced_hour(monkeypatch, 3.0)
    engine.charging_history_db[hour]["kWh"] = 2.0  # (an entry of 0 kWh is removed as unfinished)
    if counted:
        engine.charging_history_db[hour]["deviation"] = {"month": "2026-10", "kind": "manual", "kwh": 2.0, "cost": 0.0, "kwh_unpriced": 2.0}
    calls: list = []
    monkeypatch.setattr(engine, "record_session_deviation", lambda start, entry: calls.append((start, entry["cost"], entry["kWh_unpriced"])))
    _run(engine, _at(16, 59), engine.charging_history, reading=504.0)
    assert calls == ([(hour, pytest.approx(6.0), 0.0)] if counted else [])


@pytest.mark.parametrize("second_kind", ["manual", "low_battery"])
def test_two_sessions_of_the_hour_that_become_one_entry_get_the_price_and_are_not_counted_again(monkeypatch, second_kind: str) -> None:
    engine, hour = _unpriced_hour(monkeypatch, 3.0)
    second = _at(16, 20)
    base = {"kWh": 1.0, "unit": 0.0, "cost": 0.0, "kWh_unpriced": 1.0}
    engine.charging_history_db[hour].update(base, end_charger_meter=503.0, charging_type=["manual"])
    engine.charging_history_db[second] = _entry(ended="16:25", start_charger_meter=503.0, end_charger_meter=504.0, charging_type=[second_kind], **base)
    for key in (hour, second):
        engine.record_session_deviation(key, engine.charging_history_db[key])
    month = engine.economy_db["deviations"]["months"][hour.strftime("%Y-%m")]
    assert sum(slot["kwh_unpriced"] for slot in month.values()) == pytest.approx(2.0)

    def check() -> None:
        assert sum(slot["kwh"] for slot in month.values()) == pytest.approx(2.0)
        assert sum(slot.get("kwh_unpriced", 0.0) for slot in month.values()) == 0.0

    _run(engine, _at(16, 59), engine.charging_history, reading=504.0)
    assert second not in engine.charging_history_db and engine.charging_history_db[hour]["kWh"] == pytest.approx(2.0)
    check()
    assert sum(slot["cost"] for slot in month.values()) == pytest.approx(6.0)
    # called again in the same minute (the cable is taken out) with another share of sun: still counted once
    monkeypatch.setattr(engine, "calc_local_energy_kwh", lambda *args, **kwargs: (0.5, 0.5, 0.0))
    _run(engine, _at(16, 59), engine.charging_history, reading=504.0)
    assert engine.charging_history_db[hour]["kWh_from_local_energy"] == pytest.approx(0.5)
    check()
