"""The battery's energy cost per kWh: the kWh with no known price are left out of the divisor. All unpriced: no unit (unknown, not free).
Entries without the key give the same numbers as before."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import OPTIONS, TEXTS

KEY = datetime.datetime(2026, 3, 2, 12, 0)


def _engine(monkeypatch, entry: dict, battery: float = 20.0) -> CJPEngine:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.charging_history_db = {KEY: {"kWh": 8.0, "kWh_from_local_energy": 0.0, "percentage": 15.0, "cost": 3.0, "ended": "13:00", **entry}}
    monkeypatch.setattr(engine, "battery_level", lambda: battery)
    return engine


def test_a_charge_with_no_priced_kwh_has_no_unit_and_is_not_free(monkeypatch) -> None:
    engine = _engine(monkeypatch, {"cost": 0.0, "kWh_unpriced": 8.0})
    expenses = engine.current_battery_level_expenses()
    assert expenses["battery_level_expenses_unit"] is None
    assert expenses["battery_level_expenses_kwh"] == pytest.approx(8.0)  # the kWh stay in the totals


def test_the_unit_is_the_cost_per_priced_kwh_only(monkeypatch) -> None:
    """4 priced kWh cost 12 and 4 kWh are unpriced: 3 per kWh, not 1.5 over all 8."""
    engine = _engine(monkeypatch, {"cost": 12.0, "kWh_unpriced": 4.0})
    expenses = engine.current_battery_level_expenses()
    assert expenses["battery_level_expenses_unit"] == pytest.approx(3.0)
    assert expenses["battery_level_expenses_kwh"] == pytest.approx(8.0)


def test_an_entry_without_the_key_gives_the_same_unit_as_before(monkeypatch) -> None:
    engine = _engine(monkeypatch, {})
    expenses = engine.current_battery_level_expenses()
    assert expenses["battery_level_expenses_unit"] == pytest.approx(round(3.0 / 8.0, 3))
    assert expenses[KEY]["unit"] == pytest.approx(round(3.0 / 8.0, 3))
