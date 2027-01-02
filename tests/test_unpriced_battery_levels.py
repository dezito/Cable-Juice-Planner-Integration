"""The battery unit at several battery levels: kWh with no known price never make the unit 0 (free) or a rounding residue."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import OPTIONS, TEXTS

KEY = datetime.datetime(2026, 3, 2, 12, 0)


def _engine(monkeypatch, entry: dict, battery: float) -> CJPEngine:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.charging_history_db = {KEY: {"kWh": 40.0, "kWh_from_local_energy": 0.0, "percentage": 100.0, "cost": 12.0, "ended": "13:00", **entry}}
    monkeypatch.setattr(engine, "battery_level", lambda: battery)
    return engine


@pytest.mark.parametrize("battery", [100.0, 60.0, 40.0, 20.0])
def test_a_battery_with_only_unpriced_kwh_has_no_unit_at_any_level(monkeypatch, battery) -> None:
    engine = _engine(monkeypatch, {"cost": 0.0, "kWh_unpriced": 40.0}, battery)
    expenses = engine.current_battery_level_expenses()
    assert expenses["battery_level_expenses_unit"] is None


@pytest.mark.parametrize("battery", [100.0, 60.0, 40.0, 20.0])
def test_sixty_percent_unpriced_never_turns_the_unit_into_free(monkeypatch, battery) -> None:
    engine = _engine(monkeypatch, {"kWh_unpriced": 24.0}, battery)
    unit = engine.current_battery_level_expenses()["battery_level_expenses_unit"]
    assert unit is None or unit > 0.0  # 0 would read as a free battery
