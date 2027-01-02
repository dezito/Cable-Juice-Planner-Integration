"""The consumption forecast replayed on the stored history (engine/analysis/backtest.py): the planner's forecast, the
sanitized stored result, once a day, DST, and that the dashboard figures never change the plan or the forecast types."""
from __future__ import annotations

import copy
import datetime
import logging

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.analysis import forecast as forecast_module
from custom_components.cable_juice_planner.engine.energy.forecast import planner_consumption
from custom_components.cable_juice_planner.utils.consumption_history import weekday_rows
from custom_components.cable_juice_planner.engine.analysis.backtest import (
    CONSUMPTION_KEY,
    clean_consumption_backtest,
    planner_forecasters,
    planner_rows,
    replay,
)

from .engine_helpers import DAY, OPTIONS, TEXTS, snapshot

KINDS = ("ema", "trend", "average")
HOUR = 12


def _engine(hour: int = 12):
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(hour, 0)))
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


def _rows(hour: int, watts_newest_first: list[float], first: datetime.date = DAY) -> list:
    """[[naive time, W], ...] newest first: one row per day back, index 0 is first."""
    return [[datetime.datetime.combine(first - datetime.timedelta(days=back), datetime.time(hour)), watt] for back, watt in enumerate(watts_newest_first)]


def _history(engine, watts_newest_first: list[float], hour: int = HOUR) -> None:
    engine.power_values_db[hour][CONSUMPTION_KEY] = _rows(hour, watts_newest_first)


def test_the_forecasters_are_the_planners_functions() -> None:
    engine, _ = _engine()
    # oldest first in the backtest; the planner reads the same rows newest first
    series = {
        "falling": [5000.0, 3000.0, 1000.0],  # the trend extrapolates to -1000 W: max(..., 0.0) clips it to 0
        "decimals": [500.5, 500.0, 499.9, 500.005],  # rounded to 2 decimals by get_forecast_value
        "flat": [500.0] * 9,
        "rising": [100.0, 200.0, 400.0, 800.0, 1600.0],
    }
    forecasters = planner_forecasters(engine.get_forecast_value)
    for name, oldest_first in series.items():
        newest_first = list(reversed(oldest_first))
        for kind in KINDS:
            planner = engine.get_forecast_value(_rows(HOUR, newest_first), kind)
            assert forecasters[kind](oldest_first) == max(planner, 0.0), (name, kind)
    assert engine.get_forecast_value(_rows(HOUR, list(reversed(series["falling"]))), "trend") == -1000.0
    assert forecasters["trend"](series["falling"]) == 0.0
    # rounded to 2 decimals like the planner: (500 + 500.004 + 500.009) / 3 = 500.0043
    assert forecasters["average"]([500.0, 500.004, 500.009]) == 500.0


def test_planner_rows_keep_only_the_float_watts_of_the_weekday_rule() -> None:
    rows = [[datetime.datetime(2026, 12, 18, 12), 500.0], [datetime.datetime(2026, 12, 17, 12), 0], [datetime.datetime(2026, 12, 16, 12), 400.0]]
    assert planner_rows(rows, datetime.datetime(2026, 12, 19, 12)) == [rows[0], rows[2]]


def test_the_weekday_rule_reads_only_the_weekday_once_there_are_four_rows() -> None:
    """Saturday 19 December 2026: four Saturdays are read alone, three are not enough and every row is read."""
    saturday = datetime.datetime(2026, 12, 19, 12)
    saturdays = [[saturday - datetime.timedelta(days=7 * week), 900.0] for week in range(1, 5)]
    others = [[saturday - datetime.timedelta(days=day), 500.0] for day in range(1, 7)]
    four = sorted(saturdays + others, key=lambda row: row[0], reverse=True)
    assert planner_rows(four, saturday) == saturdays
    three = sorted(saturdays[:3] + others, key=lambda row: row[0], reverse=True)
    assert planner_rows(three, saturday) == three


def test_an_int_watt_counts_for_the_weekday_rule_but_is_no_history() -> None:
    """As the planner: the weekday rule counts a row with an int W (four Saturdays: the rule applies), then get_list_values drops it."""
    saturday = datetime.datetime(2026, 12, 19, 12)
    rows = [[saturday - datetime.timedelta(days=7 * week), 900.0] for week in range(1, 5)]
    rows[1][1] = 900  # an int
    rows += [[saturday - datetime.timedelta(days=day), 500.0] for day in range(1, 7)]
    rows.sort(key=lambda row: row[0], reverse=True)
    assert len(weekday_rows(rows, saturday)) == 4
    assert planner_rows(rows, saturday) == [row for row in weekday_rows(rows, saturday) if isinstance(row[1], float)]
    assert len(planner_rows(rows, saturday)) == 3


def test_the_planner_consumption_reads_the_weekday_once_there_are_four_rows() -> None:
    """Four Saturdays at 900 W and six other days at 500 W: the planner's consumption of a Saturday is the Saturdays' 900 W (the
    average of all ten rows would be 660 W)."""
    engine, _ = _engine()
    saturday = datetime.datetime(2026, 12, 19, 12)
    rows = [[saturday - datetime.timedelta(days=7 * week), 900.0] for week in range(1, 5)]
    rows += [[saturday - datetime.timedelta(days=day), 500.0] for day in range(1, 7)]
    rows.sort(key=lambda row: row[0], reverse=True)
    assert planner_consumption(rows, saturday, "average", engine.get_forecast_value) == 900.0
    assert planner_consumption(rows[:0] + [row for row in rows if row[1] == 500.0], saturday, "average", engine.get_forecast_value) == 500.0

def test_a_replayed_target_is_the_planners_own_consumption_forecast() -> None:
    """Eight days of history make exactly one target (index 0). Its bias is the planner's own forecast (planner_consumption, the
    function the solar surplus calls) minus the measurement, so the replay is bound to the planner's call site."""
    engine, _ = _engine()
    _history(engine, [600.0, 500.0, 520.0, 480.0, 510.0, 490.0, 505.0, 495.0])  # newest first
    result = replay(engine.power_values_db, engine.get_forecast_value)
    assert result["n"] == 1
    rows = engine.power_values_db[HOUR][CONSUMPTION_KEY]
    for kind in KINDS:
        planner = planner_consumption(rows[1:], rows[0][0], kind, engine.get_forecast_value)
        assert result["kinds"][kind]["bias"] == pytest.approx((planner - 600.0) / 1000.0, abs=0.0005), kind

def test_a_flat_history_against_one_higher_day_has_literal_figures() -> None:
    """Index 0 (the newest day) is 600 W, the 20 days before it are 500 W. Every forecast of an older day reads 500 W only, so
    each forecast is 500 W; the newest day is 100 W below its actual (a forecast error of -0.1 kWh) and the other targets are
    exact. Targets need 7 earlier rows and both baselines: 14 targets (index 0 to 13)."""
    engine, _ = _engine()
    _history(engine, [600.0] + [500.0] * 20)
    result = replay(engine.power_values_db, engine.get_forecast_value)
    assert (result["n"], result["days"], result["min_history"]) == (14, 14, 7)
    for kind in KINDS:
        assert result["kinds"][kind]["mae"] == pytest.approx(0.007, abs=0.0005)
        assert result["kinds"][kind]["bias"] == pytest.approx(-0.007, abs=0.0005)
        assert result["kinds"][kind]["rmse"] == pytest.approx(0.027, abs=0.0005)
        assert result["kinds"][kind]["skill_yesterday"] is None  # 14 targets are fewer than MIN_PAIRS (30)
    assert result["baselines"]["yesterday"]["mae"] == pytest.approx(0.007, abs=0.0005)


def test_an_hour_without_history_is_skipped_not_scored() -> None:
    engine, _ = _engine()
    result = replay(engine.power_values_db, engine.get_forecast_value)
    assert (result["n"], result["days"]) == (0, 0)
    assert all(result["kinds"][kind]["mae"] is None for kind in KINDS)
    assert result["baselines"]["yesterday"]["mae"] is None


def test_a_repeated_hour_of_the_autumn_change_is_one_target_per_date() -> None:
    """The repeated 02:00 of the autumn change comes twice on one date; the replay keeps the first row of a date."""
    engine, _ = _engine()
    _history(engine, [500.0] * 25, hour=2)
    single = replay(engine.power_values_db, engine.get_forecast_value)
    engine.power_values_db[2][CONSUMPTION_KEY].append([datetime.datetime.combine(DAY, datetime.time(2)), 900.0])  # older in the list: the first (newest) row of a date is kept
    repeated = replay(engine.power_values_db, engine.get_forecast_value)
    assert (repeated["n"], repeated["days"]) == (single["n"], single["days"])
    assert repeated["kinds"] == single["kinds"]


def test_a_missing_spring_hour_leaves_its_targets_out_without_an_error() -> None:
    """The spring change has no 02:00: the date without it is no target, and the next day has no yesterday row."""
    engine, _ = _engine()
    _history(engine, [500.0] * 25, hour=2)
    full = replay(engine.power_values_db, engine.get_forecast_value)
    gap = DAY - datetime.timedelta(days=3)
    engine.power_values_db[2][CONSUMPTION_KEY] = [row for row in engine.power_values_db[2][CONSUMPTION_KEY] if row[0].date() != gap]
    result = replay(engine.power_values_db, engine.get_forecast_value)
    assert (full["n"], full["days"]) == (18, 18)  # 25 days: targets 0 to 17 have both naive values
    assert (result["n"], result["days"]) == (16, 16)  # the gap date (3) and the day after it (2, its yesterday) are no targets


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "text",
        {"date": "2026-12-18"},  # missing result keys
        {"date": "not a date", "n": 1, "days": 1, "min_history": 7, "kinds": {}, "baselines": {}},
        {"date": "2026-12-18", "n": True, "days": 1, "min_history": 7, "kinds": {}, "baselines": {}},
        {"date": "2026-12-18", "n": -1, "days": 1, "min_history": 7, "kinds": {}, "baselines": {}},
        {"date": "2026-12-18", "n": 1.5, "days": 1, "min_history": 7, "kinds": {}, "baselines": {}},
    ],
)
def test_a_stored_result_that_is_not_complete_is_dropped(stored) -> None:
    assert clean_consumption_backtest(stored) is None


def _stored(**changes) -> dict:
    kind = {"mae": 0.1, "rmse": 0.2, "bias": -0.1, "skill_yesterday": None, "skill_last_week": 0.5}
    base = {"date": "2026-12-18", "n": 14, "days": 14, "min_history": 7, "kinds": {k: dict(kind) for k in KINDS},
            "baselines": {"yesterday": {"mae": 0.1, "rmse": 0.2, "bias": 0.0}, "last_week": {"mae": 0.1, "rmse": 0.2, "bias": 0.0}}}
    base.update(changes)
    return base


@pytest.mark.parametrize(
    "change",
    [
        {"kinds": {"ema": {"mae": True, "rmse": 0.2, "bias": 0.0, "skill_yesterday": None, "skill_last_week": None}, "trend": {}, "average": {}}},
        {"kinds": {"ema": {"mae": float("nan"), "rmse": 0.2, "bias": 0.0, "skill_yesterday": None, "skill_last_week": None}, "trend": {}, "average": {}}},
        {"kinds": {"ema": {"mae": float("inf"), "rmse": 0.2, "bias": 0.0, "skill_yesterday": None, "skill_last_week": None}, "trend": {}, "average": {}}},
        {"kinds": {"ema": {"mae": "0.1", "rmse": 0.2, "bias": 0.0, "skill_yesterday": None, "skill_last_week": None}, "trend": {}, "average": {}}},
        {"kinds": {"ema": None, "trend": {}, "average": {}}},
        {"baselines": {"yesterday": {"mae": 0.1, "rmse": 0.2, "bias": 0.0}}},
        {"n": True},
        {"days": -1},
        {"min_history": 1.5},
        {"n": "3"},
    ],
)
def test_a_stored_result_with_a_bad_value_is_dropped_whole(change) -> None:
    assert clean_consumption_backtest(_stored(**change)) is None


def test_a_good_stored_result_is_kept_as_numbers() -> None:
    cleaned = clean_consumption_backtest(_stored())
    assert cleaned["date"] == "2026-12-18" and (cleaned["n"], cleaned["days"], cleaned["min_history"]) == (14, 14, 7)
    assert cleaned["kinds"]["ema"]["skill_yesterday"] is None and cleaned["kinds"]["ema"]["skill_last_week"] == 0.5


def test_load_cleans_a_stored_result_and_an_old_database_has_none() -> None:
    engine, _ = _engine()
    engine.load_analysis_db({"drives": [], "consumption_backtest": {"date": "2026-12-18", "n": True}})
    assert engine.analysis_db["consumption_backtest"] is None
    engine.load_analysis_db({"drives": []})
    assert engine.analysis_db["consumption_backtest"] is None


def test_the_replay_runs_once_a_day(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    real = forecast_module.replay

    def counting(*args):
        calls.append(args)
        return real(*args)

    monkeypatch.setattr(forecast_module, "replay", counting)
    engine, snap = _engine()
    _history(engine, [500.0] * 12)
    assert engine.run_job(snap, engine.forecast_backtest_update).error is None
    assert engine.run_job(snap, engine.forecast_backtest_update).error is None
    assert len(calls) == 1
    assert engine.analysis_db["consumption_backtest"]["date"] == DAY.isoformat()
    engine.analysis_db["consumption_backtest"]["date"] = (DAY - datetime.timedelta(days=1)).isoformat()
    assert engine.run_job(snap, engine.forecast_backtest_update).error is None
    assert len(calls) == 2


def test_a_failing_replay_is_logged_and_the_hour_end_goes_on(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """hour_end calls the replay before the price record: when the replay fails the price record still runs."""
    calls = []

    def broken(*args):
        calls.append("replay")
        raise RuntimeError("boom")

    monkeypatch.setattr(forecast_module, "replay", broken)
    engine, snap = _engine()
    monkeypatch.setattr(engine, "analysis_record_prices", lambda: calls.append("prices"))
    with caplog.at_level(logging.ERROR):
        assert engine.run_job(snap, engine.forecast_backtest_update).error is None
        calls.clear()
        assert engine.run_job(snap, engine.hour_end).error is None
    assert calls == ["replay", "prices"]
    assert "Replaying the consumption forecast failed" in caplog.text
    assert engine.analysis_db.get("consumption_backtest") is None


def test_the_backtest_never_changes_the_forecast_types_or_the_forecast() -> None:
    """Display only: a stored result, a garbage stored result and none give the same forecast and the same types."""
    engine, snap = _engine()
    _history(engine, [600.0] + [500.0] * 20)
    before = engine.run_job(snap, engine.publish_analysis).attributes["analysis"]["forecast"]
    types = (engine.consumption_forecast_type, engine.drive_forecast_type, dict(engine.forecast_type_auto))
    database = copy.deepcopy({key: value for key, value in engine.analysis_db.items() if key != "consumption_backtest"})
    power, solar = copy.deepcopy(engine.power_values_db), engine.get_solar_kwh_forecast()
    assert engine.run_job(snap, engine.forecast_backtest_update).error is None
    assert {key: value for key, value in engine.analysis_db.items() if key != "consumption_backtest"} == database
    assert engine.power_values_db == power and engine.get_solar_kwh_forecast() == solar
    assert before["consumption"]["backtest"] is None
    shown = engine.run_job(snap, engine.publish_analysis).attributes["analysis"]["forecast"]
    assert shown["consumption"]["backtest"]["n"] == 14
    engine.analysis_db["consumption_backtest"] = {"date": DAY.isoformat(), "n": True}
    garbage = engine.run_job(snap, engine.publish_analysis).attributes["analysis"]["forecast"]
    assert garbage["consumption"]["backtest"] is None
    strip = lambda forecast: {**forecast, "consumption": {k: v for k, v in forecast["consumption"].items() if k != "backtest"}}  # noqa: E731
    assert strip(shown) == strip(before) == strip(garbage)
    assert (engine.consumption_forecast_type, engine.drive_forecast_type, dict(engine.forecast_type_auto)) == types


def test_a_repeated_replay_failure_is_logged_with_its_traceback_once_a_day(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def broken(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(forecast_module, "replay", broken)
    engine, snap = _engine()
    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            assert engine.run_job(snap, engine.forecast_backtest_update).error is None
    errors = [record for record in caplog.records if record.levelno == logging.ERROR and "Replaying" in record.getMessage()]
    assert len(errors) == 1 and errors[0].exc_info is not None
