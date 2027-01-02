"""The control with no current hour price: the charge starts as it does with a price (the decision does not read the price), and
the charge is kept with its kWh and no price (kWh_unpriced), not as a price of 0. Each charging path that books a charge."""
from __future__ import annotations

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .test_charging_always_off import _amps
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, snapshot
from .test_smart_charging import _at, _plan

LOW_BATTERY = {"charging_method": "smart", "forced_charging_daily_battery_level": True}
SCENARIOS = {
    "always": ({"charging_method": "always"}, 40.0),
    "manual": ({"charging_method": "off", "allow_manual_charging_now": True}, 40.0),
    "charging_loss": ({"charging_method": "off", "calculate_charging_loss": True}, 40.0),
    "low_battery": (LOW_BATTERY, 5.0),
}


def _run(monkeypatch, settings: dict, level: float, price):
    monkeypatch.setattr(CJPEngine, "get_current_hour_price", lambda self: price)
    if price is None:  # no price anywhere: not the hour price, not the hour history, not the window
        monkeypatch.setattr(CJPEngine, "calc_kwh_price", lambda self, *args, **kwargs: None)
        monkeypatch.setattr(CJPEngine, "_highest_buy_price", lambda self, start, now: None)
    return _plan(12, level=level, settings=settings)


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_the_charge_starts_without_a_current_price_as_it_does_with_one(monkeypatch, name: str) -> None:
    settings, level = SCENARIOS[name]
    engine_none, result_none = _run(monkeypatch, settings, level, None)
    engine_price, result_price = _run(monkeypatch, settings, level, 3.0)
    assert engine_none.charger_action == engine_price.charger_action == "charge"
    assert _amps(result_none) == _amps(result_price) and sum(_amps(result_none)) > 0
    assert engine_none.current_charging_session.get("charging_type") == engine_price.current_charging_session.get("charging_type")


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_the_charge_booked_without_a_current_price_keeps_its_kwh_unpriced_and_is_not_a_price_of_0(monkeypatch, name: str) -> None:
    settings, level = SCENARIOS[name]
    engine, _ = _run(monkeypatch, settings, level, None)
    entries = [entry for key, entry in engine.charging_history_db.items()]
    assert entries, name
    for entry in entries:
        assert entry.get("unit", 0.0) == 0.0 and entry.get("cost", 0.0) == 0.0
        assert "kWh_unpriced" in entry, entry
        assert entry["kWh_unpriced"] == pytest.approx(entry.get("kWh", 0.0) or 0.0)


def test_the_error_path_without_a_current_price_writes_its_entry_and_does_not_fail(monkeypatch) -> None:
    """The error entry (a start with no kWh) is written with no price, no TypeError; its marker is 0 (nothing charged yet)."""
    monkeypatch.setattr(CJPEngine, "get_current_hour_price", lambda self: None)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(_at(DAY, 12, 30), **PLUGGED_IN)
    result = engine.run_job(snap, engine.charging_history, {"Price": None, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "error": True}, "error")
    assert result.error is None, result.error
    [entry] = engine.charging_history_db.values()
    assert entry["unit"] == 0.0 and entry["cost"] == 0.0 and entry["kWh_unpriced"] == 0.0
