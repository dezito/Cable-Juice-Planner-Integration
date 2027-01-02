"""The what-if's recorded comparison with kWh that have no known price: a period with some unpriced kWh gives no recorded cost (the
cost would leave them out while the kWh count them); a period with every kWh priced is as before."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import OPTIONS, TEXTS

START, END = 1000.0, 5000.0


def _published(sessions: list[dict]) -> dict:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.economy_db = {}
    window = SimpleNamespace(start=START, end=END, grid_kwh=50.0, derived=False, estimated=False, calibrated=False, cost=100.0)
    plan = SimpleNamespace(windows=[window], calibrated=False)
    result = SimpleNamespace(
        model_version=1, status="ok", reason=None, plan=plan, windows_total=1, windows_replayed=1, method="replay", estimated_windows=0,
        price_estimate=None, calibrated_start=None, warnings=(), notes=(), provenance={}, max_conservation_error_kwh=0.0, average_price=2.0,
    )
    settings = SimpleNamespace(reserve=10.0, maximum=90.0)
    engine._plan_policy = lambda result: {}  # the plan's own part is not under test here
    engine._economy_local = lambda ts: datetime.datetime.fromtimestamp(ts, datetime.UTC).replace(tzinfo=None)  # no hass time zone here
    return engine._what_if_no_solar_result(result, {}, END + 1, START, END + 1, settings, sessions, None)


def _session(ts: float, kwh: float, cost: float, unpriced: float = 0.0) -> dict:
    return {"ts": ts, "end": ts + 3600.0, "kwh": kwh, "cost": cost, "cost_valid": True, "kwh_unpriced": unpriced,
            "solar": 0.0, "powerwall": 0.0, "public": False, "public_kwh": 0.0}


def test_a_period_with_unpriced_kwh_gives_no_recorded_cost_but_counts_the_kwh() -> None:
    published = _published([_session(2000.0, 80.0, 160.0), _session(3000.0, 20.0, 0.0, unpriced=20.0)])
    recorded = published["recorded"]
    assert recorded["kwh"] == 100.0
    assert recorded["cost"] is None and recorded["unit"] is None
    assert all(month.get("recorded_valid") is not True for month in published["months"])  # no month counts it as valid


def test_a_period_with_every_kwh_priced_is_as_before() -> None:
    published = _published([_session(2000.0, 80.0, 160.0), _session(3000.0, 20.0, 40.0)])
    recorded = published["recorded"]
    assert recorded["kwh"] == 100.0 and recorded["cost"] == 200.0 and recorded["unit"] == 2.0
