"""Daylight saving regressions: the repeated hour of the autumn change, the skipped hour of the spring change.

The autumn change runs one clock hour twice (02:00-02:59 fold 0, then again with fold 1). hour_end is scheduled at minute 59
every hour, so it runs twice in that hour; the spring change has no 02:xx at all. The tests lock what the code does today
and fail first where it stores the repeated hour twice.
"""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import EXPENSIVE_HOURS, OPTIONS, PLUGGED_IN, TEXTS, TZ, charge_hours, snapshot

KEY = "power_consumption_without_all_exclusion"
AUTUMN = datetime.date(2026, 10, 25)  # the clock goes back at 03:00 (02:00-02:59 happens twice)


def _started(now: datetime.datetime):
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now)
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


def _first_and_second_pass() -> tuple[datetime.datetime, datetime.datetime]:
    # the production now() is naive local time (coordinator.py), so both passes of the repeated hour read the same time
    first = datetime.datetime(AUTUMN.year, AUTUMN.month, AUTUMN.day, 2, 59)
    return first, first


def test_the_repeated_autumn_hour_stores_one_row_the_second_pass_replaces() -> None:
    """hour_end runs at 02:59 and again at 02:59 (the repeated hour): one row for that clock hour, the second pass's value."""
    first, second = _first_and_second_pass()
    engine, _ = _started(first)
    assert engine.run_job(snapshot(first), engine.power_values_to_db, {KEY: 600.0}).error is None
    assert engine.run_job(snapshot(second), engine.power_values_to_db, {KEY: 900.0}).error is None

    rows = engine.power_values_db[2][KEY]
    assert len(rows) == 1, rows
    assert rows[0][1] == 900.0


def test_the_repeated_hour_counts_both_passes_in_the_day_statistics() -> None:
    """The consumption forecast's day record is an accumulation: both passes are two real hours (hours 2, use 1.5 kWh), while
    the stored row of the hour is replaced. Locked as found; the forecast of the second pass reads the history without its own
    first-pass row (the replaced row is the hour itself)."""
    first, second = _first_and_second_pass()
    engine, _ = _started(first)
    engine.power_values_db[2][KEY] = [[datetime.datetime(2026, 10, 18, 2, 30), 500.0]]
    assert engine.run_job(snapshot(first), engine.power_values_to_db, {KEY: 600.0}).error is None
    assert engine.run_job(snapshot(second), engine.power_values_to_db, {KEY: 900.0}).error is None
    day = engine.analysis_db["consumption_days"][AUTUMN.isoformat()]
    assert (day["hours"], day["use"]) == (2, 1.5)
    # the second pass forecasts from the history without its own first row: 500 W, so both errors are 0.1 and 0.4 kW
    assert day["average"] == [pytest.approx(0.5), pytest.approx(-0.5)]


def test_a_repeated_hour_keeps_the_rows_of_other_days() -> None:
    first, second = _first_and_second_pass()
    engine, _ = _started(first)
    earlier = [datetime.datetime(2026, 10, 18, 2, 30), 500.0]
    engine.power_values_db[2][KEY] = [earlier]
    assert engine.run_job(snapshot(first), engine.power_values_to_db, {KEY: 600.0}).error is None
    assert engine.run_job(snapshot(second), engine.power_values_to_db, {KEY: 900.0}).error is None

    rows = engine.power_values_db[2][KEY]
    assert [row[1] for row in rows] == [900.0, 500.0]
    assert rows[1][0] == earlier[0]


# --- a whole plan across the changes ----------------------------------------------------------------------------------

UTC = datetime.timezone.utc
CHANGE_DAYS = {"clocks forward": datetime.date(2027, 3, 28), "clocks back": datetime.date(2027, 10, 31)}


def dst_price_rows(day: datetime.date, base: float) -> list[dict]:
    """The hourly rows of a local day, stepped in UTC from its midnight: 23 rows on the clocks-forward day, 25 on the
    clocks-back day (the repeated 02:00 appears twice, with its own offset). The test fixture _price_rows builds the local
    time of each hour and so misses the repeated hour and invents a 02:00 that does not exist."""
    moment = datetime.datetime.combine(day, datetime.time(0), tzinfo=TZ).astimezone(UTC)
    rows = []
    while moment.astimezone(TZ).date() == day:
        local = moment.astimezone(TZ)
        price = base + (1.5 if local.hour in EXPENSIVE_HOURS else 0.6 if 7 <= local.hour <= 16 else 0.0) + local.hour / 100
        rows.append({"hour": local.isoformat(), "price": round(price, 3)})
        moment += datetime.timedelta(hours=1)
    return rows


def _dst_plan(now: datetime.datetime) -> CJPEngine:
    """The plan at now with the price rows of today and tomorrow stepped across the change; no error, the plan is returned."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, **PLUGGED_IN)
    prices = snap.attributes["sensor.price"]  # the same dict as snap.price_data
    prices["raw_today"] = dst_price_rows(now.date(), 1.0)
    prices["raw_tomorrow"] = dst_price_rows(now.date() + datetime.timedelta(days=1), 0.8)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine


@pytest.mark.parametrize("day", [CHANGE_DAYS["clocks forward"], CHANGE_DAYS["clocks back"]], ids=list(CHANGE_DAYS))
def test_the_evening_before_a_change_plans_without_errors_and_without_duplicate_hours(day: datetime.date) -> None:
    """21:00 on the evening before the change: the night plan spans the change, so the hours are real hours (no duplicates)."""
    now = datetime.datetime.combine(day - datetime.timedelta(days=1), datetime.time(21))
    engine = _dst_plan(now)
    hours = charge_hours(engine)
    assert hours, "the plan charges somewhere in the night"
    assert len(hours) == len({hour.isoformat() for hour in hours})
    assert all(isinstance(hour, datetime.datetime) and hour.tzinfo is None for hour in hours)
    assert all(hour >= now for hour in hours)
    assert_plan_days_are_clock_days(engine, day - datetime.timedelta(days=1))


def assert_plan_days_are_clock_days(engine: CJPEngine, first: datetime.date) -> None:
    """charging_plan is keyed by day offset from the plan's first day: each day runs from its midnight to 23:59:59 by the clock."""
    days = [engine.charging_plan[key] for key in engine.charging_plan if isinstance(key, int)]
    assert days, "the plan has days"
    for offset, info in enumerate(days):
        assert info["start_of_day"] == datetime.datetime.combine(first + datetime.timedelta(days=offset), datetime.time(0)), offset
        assert info["end_of_day"] == datetime.datetime.combine(first + datetime.timedelta(days=offset), datetime.time(23, 59, 59))


@pytest.mark.parametrize("day", [CHANGE_DAYS["clocks forward"], CHANGE_DAYS["clocks back"]], ids=list(CHANGE_DAYS))
def test_a_plan_on_the_change_day_itself_is_structured_and_has_no_duplicate_hours(day: datetime.date) -> None:
    engine = _dst_plan(datetime.datetime.combine(day, datetime.time(21)))
    hours = charge_hours(engine)
    assert len(hours) == len({hour.isoformat() for hour in hours})
    assert all(hour.date() >= day for hour in hours)
    if day == CHANGE_DAYS["clocks forward"]:
        # the 02:xx that does not exist on the spring day is never charged in
        assert not [hour for hour in hours if hour.date() == day and hour.hour == 2], hours
    assert engine.charging_plan
