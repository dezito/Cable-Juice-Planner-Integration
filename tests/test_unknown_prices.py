"""A price that can't be calculated is never booked or valued as free."""
from __future__ import annotations

import datetime

import pytest

from .test_engine import PLUGGED_IN, SAT, _solar_engine, _solcast_rows, snapshot
from .test_unbooked_charging import LAST_END_METER, METER, _at, _engine


def _fails(*args, **kwargs):
    raise RuntimeError("no reading")


def _session(engine, when, meter: float, data: dict | None, charging_type: str) -> None:
    snap = snapshot(when, **PLUGGED_IN)
    snap.states[METER] = str(meter)
    result = engine.run_job(snap, engine.charging_history, data, charging_type)
    assert result.error is None, result.error


DATA = {"Price": 3.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0}


def test_a_session_whose_price_cannot_be_calculated_is_booked_at_the_highest_price_of_its_window(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)  # hourly prices: 3.9 at 12:00, 3.0 around it
    _session(engine, _at(11, 30), LAST_END_METER, DATA, "planned")
    monkeypatch.setattr(engine, "local_energy_available", _fails)
    _session(engine, _at(12, 30), LAST_END_METER + 5.0, None, "")
    entry = engine.charging_history_db[_at(11, 30)]
    assert entry["unit"] == pytest.approx(3.9) and entry["cost"] == pytest.approx(19.5)


def test_a_recalculation_that_cannot_calculate_the_price_keeps_the_booked_one(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    _session(engine, _at(14, 0), LAST_END_METER, DATA, "planned")
    _session(engine, _at(14, 30), LAST_END_METER + 5.0, None, "")
    before = dict(engine.charging_history_db[_at(14, 0)])
    assert before["unit"] > 0.0
    monkeypatch.setattr(engine, "local_energy_available", _fails)
    snap = snapshot(_at(14, 59), **PLUGGED_IN)
    snap.states[METER] = str(LAST_END_METER + 5.0)
    assert engine.run_job(snap, engine.charging_history_recalc_price).value is False
    assert engine.charging_history_db[_at(14, 0)]["unit"] == before["unit"]


@pytest.mark.parametrize(("production_price", "expected"), [(-1.0, 2.0), (1.25, 1.25), (-0.5, -0.5), (0.0, 0.0)])
def test_the_solar_value_without_any_sell_price_or_price_history(monkeypatch, production_price: float, expected: float) -> None:
    """A fixed price is the settlement with the unknown hourly price counted as 0. Without one the buy price of now is used."""
    engine = _engine(monkeypatch, burst=None, sun=0.0)
    engine.config["solar"]["production_price"] = production_price
    engine.kwh_avg_prices_db = {}
    monkeypatch.setattr(engine, "current_buy_price", lambda: 2.0)
    monkeypatch.setattr(engine, "get_sell_prices", _fails)
    monkeypatch.setattr(engine.price_provider, "get_sell_price", _fails)
    assert engine.run_job(snapshot(_at(13, 0), **PLUGGED_IN), engine.get_solar_sell_price).value == pytest.approx(expected)


@pytest.mark.parametrize(
    ("production_price", "history", "expected"),
    [
        (-1.0, [], 2.0),  # a new installation: no price in the history is the buy price of now, never 0
        (1.25, [], 1.25),
        (-1.0, [0.0, 0.0], 0.0),  # a sell price of 0 that was measured is a price
        (-1.0, [0.8], 0.8),
        (1.25, [0.8], 0.45),  # with a fixed price: the settlement against the price of the history
    ],
)
def test_the_solar_value_from_the_price_history(monkeypatch, production_price: float, history: list, expected: float) -> None:
    engine = _engine(monkeypatch, burst=None, sun=0.0)
    engine.config["solar"]["production_price"] = production_price
    engine.kwh_avg_prices_db = {"history_sell": {hour: {day: list(history) for day in range(7)} for hour in range(24)}}
    monkeypatch.setattr(engine, "current_buy_price", lambda: 2.0)
    monkeypatch.setattr(engine, "get_sell_prices", _fails)
    monkeypatch.setattr(engine.price_provider, "get_sell_price", _fails)
    assert engine.run_job(snapshot(_at(13, 0), **PLUGGED_IN), engine.get_solar_sell_price).value == pytest.approx(expected)


def _quarters(*prices: float) -> dict:
    """Quarter prices for every hour of tomorrow."""
    start = datetime.datetime.combine(SAT + datetime.timedelta(days=1), datetime.time(0))
    return {start + datetime.timedelta(minutes=15 * slot): prices[slot % 4] for slot in range(96)}


@pytest.mark.parametrize(
    ("production_price", "history", "sell", "buy", "expected"),
    [
        # an empty history: the hour's own sell price (the average of its quarters, not the first one)
        (-1.0, [], (1.0, 2.0, 3.0, 4.0), (9.0,) * 4, 2.5),
        (4.0, [], (1.0, 2.0, 3.0, 4.0), (9.0,) * 4, 1.5),  # ... against a fixed price: the settlement
        (4.0, [], None, (9.0,) * 4, 4.0),  # no sell price at all: a fixed price counts as it is
        (-1.0, [], None, (2.0, 3.0, 3.0, 4.0), 2.9),  # ... and without one the hour's buy price, less the refund
        (-1.0, [], None, None, 0.0),  # nothing known
        # a history with this hour is used as before, also a measured 0
        (-1.0, [0.0], (1.0,) * 4, (9.0,) * 4, 0.0),
        (-1.0, [0.8], (1.0,) * 4, (9.0,) * 4, 0.8),
        (4.0, [0.8], (1.0,) * 4, (9.0,) * 4, 3.2),
    ],
)
def test_the_sell_value_of_the_solar_forecast_without_a_price_history(
    monkeypatch, production_price: float, history: list, sell: tuple | None, buy: tuple | None, expected: float,
) -> None:
    engine, snap = _solar_engine("sensor.solcast_today", "solcast_solar", _solcast_rows())
    engine.config["solar"]["production_price"] = production_price
    monkeypatch.setattr(engine.price_provider, "refund", 0.1)
    tomorrow = SAT + datetime.timedelta(days=1)
    for hour in range(24):
        engine.kwh_avg_prices_db["history_sell"][hour][tomorrow.weekday()] = list(history)
    monkeypatch.setattr(engine, "get_sell_prices", lambda *args, **kwargs: _quarters(*sell) if sell else {})
    monkeypatch.setattr(engine, "get_grid_prices", lambda *args, **kwargs: _quarters(*buy) if buy else {})
    result = engine.run_job(snap, engine.local_energy_prediction)
    assert result.error is None, result.error
    values = engine.local_energy_prediction_db["solar_prediction"][1]["home"]["total_database_sell"]
    assert values and values == pytest.approx([expected] * len(values))


@pytest.mark.parametrize(("production_price", "expected"), [(-1.0, 1.0), (1.25, 0.25)])
def test_the_cached_sell_prices_come_before_any_estimate(monkeypatch, production_price: float, expected: float) -> None:
    engine = _engine(monkeypatch, burst=None, sun=0.0)  # a cached sell price of 1.0 in every hour
    engine.config["solar"]["production_price"] = production_price
    engine.kwh_avg_prices_db = {}
    monkeypatch.setattr(engine, "current_buy_price", lambda: 2.0)
    monkeypatch.setattr(engine.price_provider, "get_sell_price", _fails)
    assert engine.run_job(snapshot(_at(13, 0), **PLUGGED_IN), engine.get_solar_sell_price).value == pytest.approx(expected)


def test_a_failed_recalculation_keeps_every_entry_of_the_hour(monkeypatch) -> None:
    """The hour's entries are only merged into one when that one can be priced."""
    engine = _engine(monkeypatch, burst=None)
    _session(engine, _at(14, 0), LAST_END_METER, DATA, "planned")
    _session(engine, _at(14, 20), LAST_END_METER + 3.0, None, "")
    _session(engine, _at(14, 30), LAST_END_METER + 3.0, DATA, "manual")
    _session(engine, _at(14, 45), LAST_END_METER + 5.0, None, "")
    keys = sorted(engine.charging_history_db)
    assert {_at(14, 0), _at(14, 30)} <= set(keys)
    monkeypatch.setattr(engine, "local_energy_available", _fails)
    snap = snapshot(_at(14, 59), **PLUGGED_IN)
    snap.states[METER] = str(LAST_END_METER + 5.0)
    assert engine.run_job(snap, engine.charging_history_recalc_price).value is False
    assert sorted(engine.charging_history_db) == keys


def test_a_session_without_any_price_at_all_is_left_at_zero(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    _session(engine, _at(11, 30), LAST_END_METER, DATA, "planned")
    monkeypatch.setattr(engine, "local_energy_available", _fails)
    monkeypatch.setattr(engine, "_highest_buy_price", lambda start, now: None)
    _session(engine, _at(12, 30), LAST_END_METER + 5.0, None, "")
    entry = engine.charging_history_db[_at(11, 30)]
    assert entry["unit"] == 0.0 and entry["cost"] == 0.0 and entry["kWh"] == pytest.approx(5.0)


def test_a_successful_run_starts_the_error_count_over(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    snap = snapshot(_at(16, 20), **PLUGGED_IN)
    snap.states[METER] = str(LAST_END_METER)
    with monkeypatch.context() as patch:
        patch.setattr(engine, "cheap_grid_charge_hours", _fails)
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert engine.error_count == 1
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert engine.charger_mode == "normal" and engine.error_count == 0
