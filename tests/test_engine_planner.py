"""The plan without Home Assistant: which hours are chosen before a departure, for a fill up and in cheap hours, and the forecast that follows it."""
from __future__ import annotations

import datetime
import math
import re
from types import SimpleNamespace

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.utils.codec import decode
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.planner.charge_plan import ChargePlan
from custom_components.cable_juice_planner.engine.planner.planner import Planner
from custom_components.cable_juice_planner.engine.pricing import Pricing
from custom_components.cable_juice_planner.engine.control.schedule import ControlSchedule

from .engine_helpers import (
    DAY,
    EXPENSIVE_HOURS,
    MAX_WATT,
    OPTIONS,
    PLUGGED_IN,
    TEXTS,
    TZ,
    _clock,
    _forecast,
    _price_history,
    _quarters,
    _short_of_hours_engine,
    charge_hours,
    run,
    snapshot,
)


def test_workday_departure_plans_before_departure() -> None:
    """Workplan: Friday 07:00 departure with 150 km needs charging before Friday morning."""
    settings = {
        "workplan_charging": True,
        "workday_friday": True,
        "workday_distance_needed_friday": 150.0,
    }
    engine, result = run(12, level=20, settings=settings, **PLUGGED_IN)
    friday_morning = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(7))
    assert [ts for ts in charge_hours(engine) if ts < friday_morning]
    # the dashboard chart: the 150 km on Friday, each planned charging with its end
    plan = result.attributes["current_charging_rule"]
    friday = [d for d in plan["distance_forecast"] if d["time"].startswith(str(DAY + datetime.timedelta(days=1)))]
    assert [d["km"] for d in friday] == [150]
    assert all(p["end"] > p["time"] for p in plan["charge_plan"])
    # BattMind reads the cost of each planned hour (its "Elbiler i perioden" table)
    assert sum(p["cost"] for p in plan["charge_plan"]) == pytest.approx(engine.charge_hours["total_cost"], abs=0.05)


def _assert_drive_halves(flow: dict, goto: datetime.datetime, homecoming: datetime.datetime, used: float) -> None:
    """Half the driving on the way out, the level stays while away, the other half on the way home."""
    half_hour = datetime.timedelta(minutes=30)
    assert flow[goto] - flow[goto + half_hour] == pytest.approx(used / 2, abs=0.2)
    assert flow[homecoming - half_hour] == pytest.approx(flow[goto + half_hour], abs=0.1)
    assert flow[homecoming - half_hour] - flow[homecoming] == pytest.approx(used / 2, abs=0.2)


def test_battery_forecast_follows_the_plan_hour_by_hour() -> None:
    """The chart: a point every hour, charging up before the departure and the driving split in two."""
    settings = {
        "workplan_charging": True,
        "workday_friday": True,
        "workday_distance_needed_friday": 150.0,
    }
    engine, result = run(12, level=20, settings=settings, **PLUGGED_IN)
    flow = _forecast(result)
    times = sorted(flow)
    assert times[0] == datetime.datetime.combine(DAY, datetime.time(12, 30))
    assert flow[times[0]] == 20.0
    assert all(later - earlier <= datetime.timedelta(hours=1) for earlier, later in zip(times, times[1:]))
    friday = engine.charging_plan[1]
    # charged up to the planner's level before work, then the 150 km half out and half home
    assert flow[friday["work_goto"]] == pytest.approx(friday["battery_level_before_work_sum"], abs=0.5)
    _assert_drive_halves(flow, friday["work_goto"], friday["work_homecoming"], friday["work_battery_level_needed"])
    plan = result.attributes["current_charging_rule"]
    # the bars start and end at the plan's times: a point at each charging start/end and drive
    for entry in plan["charge_plan"] + plan["distance_forecast"]:
        for key in ("time", "end"):
            time = datetime.datetime.fromisoformat(entry[key])
            assert time < times[0] or time in flow
    # the work day's drive, and the typical daily distance on every day without work (today only what is left of it)
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    expected = []
    for day in range(8):
        plan_day = engine.charging_plan[day]
        if plan_day["workday"]:
            expected.append((plan_day["work_goto"].isoformat(), plan_day["work_homecoming"].isoformat()))
        else:
            expected.append((max(plan_day["start_of_day"].replace(hour=6), now).isoformat(), plan_day["end_of_day"].isoformat()))
    assert [(d["time"], d["end"]) for d in plan["distance_forecast"]] == expected


TRIP_GOTO = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(9))
TRIP_HOMECOMING = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(18))


@pytest.mark.parametrize("trip", [{"trip_range_needed": 300.0}, {"trip_charge_procent": 80.0}])
def test_battery_forecast_shows_charging_for_a_trip_tomorrow(trip: dict) -> None:
    settings = {"trip_date_time": TRIP_GOTO, "trip_homecoming_date_time": TRIP_HOMECOMING, **trip}
    engine, result = run(12, level=30, settings=settings, **PLUGGED_IN)
    flow = _forecast(result)
    plan_day = engine.charging_plan[1]
    assert plan_day["trip"]
    used = plan_day["trip_battery_level_needed"] + plan_day["trip_battery_level_above_max"] - engine.get_min_trip_battery_level()
    assert used > 0.0
    # charged up to the trip before leaving, not only at the end of the day
    # (not exactly: a day without work after the trip can have its charge planned in a cheaper night before it)
    assert flow[TRIP_GOTO] >= min(plan_day["trip_battery_level_needed"] + plan_day["trip_battery_level_above_max"], 100.0) - 1.0
    assert flow[TRIP_GOTO] > 30.0
    _assert_drive_halves(flow, TRIP_GOTO, TRIP_HOMECOMING, used)
    # the bar: the trip's distance, also for a trip set as a battery level
    km = trip.get("trip_range_needed") or round(engine.calc_battery_level_to_distance(used), 0)
    # the trip, and the typical daily distance on the days without work or trip (today only what is left of it)
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    expected = []
    for day in range(8):
        day_plan = engine.charging_plan[day]
        if day_plan["trip"]:
            expected.append({"time": TRIP_GOTO.isoformat(), "end": TRIP_HOMECOMING.isoformat(), "km": km})
        else:
            driving = day_plan["start_of_day"].replace(hour=6)
            part = 1.0 if now < driving else (day_plan["end_of_day"] - now) / (day_plan["end_of_day"] - day_plan["start_of_day"])  # (after noon)
            expected.append({"time": max(driving, now).isoformat(), "end": day_plan["end_of_day"].isoformat(), "km": round(50.0 * part, 0), "spread": True})
    assert result.attributes["current_charging_rule"]["distance_forecast"] == expected


@pytest.mark.parametrize("method", const.PLANNING_METHODS)
@pytest.mark.parametrize("trip_day", [1, 3])
def test_planned_driving_shows_every_active_rule(method: str, trip_day: int) -> None:
    """Every active rule, added up on the same day: the typical daily distance over each day without work or trip (today only
    the part that is left), the work plan and the trip (on a day off or a workday). Every charging method, with the work plan."""
    trip_goto = TRIP_GOTO + datetime.timedelta(days=trip_day - 1)
    trip_homecoming = TRIP_HOMECOMING + datetime.timedelta(days=trip_day - 1)
    settings = {
        "trip_date_time": trip_goto, "trip_homecoming_date_time": trip_homecoming, "trip_range_needed": 300.0,
        "typical_daily_distance": 40.0, "charging_method": method,
        "workplan_charging": True, "workday_saturday": True, "workday_distance_needed_saturday": 100.0,
        "workday_sunday": True, "workday_distance_needed_sunday": 60.0,
    }
    engine, result = run(12, level=30, settings=settings, **PLUGGED_IN)
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    today = engine.charging_plan[0]
    part = (today["end_of_day"] - now) / (today["end_of_day"] - today["start_of_day"])
    expected = []
    for day in range(8):  # Thursday to Thursday, Saturday and Sunday are workdays
        plan_day = engine.charging_plan[day]
        if not plan_day["workday"] and not plan_day["trip"]:  # (a work day and a trip's day are driven by their own distance)
            expected.append({"time": max(plan_day["start_of_day"].replace(hour=6), now).isoformat(), "end": plan_day["end_of_day"].isoformat(), "km": round(40.0 * (part if day == 0 else 1.0), 0), "spread": True})
        if day in (2, 3):
            expected.append({"time": plan_day["work_goto"].isoformat(), "end": plan_day["work_homecoming"].isoformat(), "km": 100.0 if day == 2 else 60.0})
        if day == trip_day:
            expected.append({"time": trip_goto.isoformat(), "end": trip_homecoming.isoformat(), "km": 300.0})
    assert result.attributes["current_charging_rule"]["distance_forecast"] == expected
    # the battery level drives today's part before tonight's charging
    flow = _forecast(result)
    assert flow[engine.charging_plan[1]["start_of_day"]] == pytest.approx(30.0 - engine.calc_distance_to_battery_level(40.0) * part, abs=0.1)


@pytest.mark.parametrize("hour", [6, 12])
def test_battery_forecast_away_on_a_workday_only_drives_home(hour: int) -> None:
    """Away from home: the way out is already in the battery level, the rest comes on the way home."""
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    settings = {"workplan_charging": True, "workday_thursday": True, "workday_distance_needed_thursday": 100.0}
    snap = snapshot(now, level=60, settings=settings)
    snap.states["device_tracker.ev"] = "not_home"
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None
    flow = _forecast(result)
    today = engine.charging_plan[0]
    homecoming = today["work_homecoming"]
    assert flow[homecoming - datetime.timedelta(minutes=30)] == 60.0
    assert flow[homecoming] == pytest.approx(60.0 - today["work_battery_level_needed"], abs=0.1)


def test_cheap_grid_charging_alone_charges_to_the_cheap_levels() -> None:
    """Only "charge on cheap power": cheap hours up to the very/ultra cheap level, nothing else."""
    settings = {"cheap_grid_charging": True, "very_cheap_grid_charging_max_battery_level": 70.0, "ultra_cheap_grid_charging_max_battery_level": 80.0, "typical_daily_distance": 0.0}
    engine, result = run(12, settings=settings, **PLUGGED_IN)
    hours = charge_hours(engine)
    assert hours, "cheap hours should be planned from 40 %"
    assert not [ts for ts in hours if ts.hour in EXPENSIVE_HOURS]
    for ts in hours:
        hour = engine.charge_hours[ts]
        assert "under_min_avg_price" in hour or "half_min_avg_price" in hour, (ts, hour)
        assert "fill_up" not in hour
    # no hour is ultra cheap in the test prices: exactly up to the very cheap level, also
    # with the hours just after midnight (they once went uncounted and overcharged)
    assert 40 + engine.charge_hours["total_procent"] == pytest.approx(70, abs=0.5)
    assert not result.states["current_charging_rule"].startswith("⛔")


def test_cheap_rules_do_not_stick_to_later_hours() -> None:
    """The price rules of one hour used to leak into every later fill up hour."""
    engine, _ = run(3, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    prices = sorted(engine.get_grid_prices().values())[: engine.config["database"]["kwh_avg_prices_db_data_to_save"]]
    very_cheap = round(sum(prices) / len(prices), 3)
    for ts in charge_hours(engine):
        hour = engine.charge_hours[ts]
        assert ("under_min_avg_price" in hour or "half_min_avg_price" in hour) == (round(hour["Price"], 3) <= very_cheap), (ts, hour)


def test_fill_up_fills_to_max_in_the_cheapest_night_and_keeps_the_floor() -> None:
    """40 %: tonight only the floor would be needed, the cheap night tomorrow fills up to 90 %."""
    engine, _ = run(3, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    plan = engine.charging_plan
    tomorrow_night = [ts for ts in charge_hours(engine) if ts.date() == DAY + datetime.timedelta(days=1) and ts.hour < 7]
    assert tomorrow_night
    # day 1 reaches the max recommended level before its driving
    assert plan[1]["battery_level_at_midnight_sum"] + engine.charging_plan[1]["offday_battery_level_needed"] == pytest.approx(90, abs=0.5)
    # never below the daily minimum at midnight (the test has prices for 4 days)
    for day in range(4):
        assert plan[day]["battery_level_at_midnight_sum"] >= 30 - 0.5, day


def test_fill_up_follows_the_prices_not_the_clock() -> None:
    """Solar days: tomorrow's cheapest hours are at noon, not at night."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    snap = snapshot(now, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    price = snap.attributes["sensor.price"]
    for row in price["raw_tomorrow"]:
        hour = datetime.datetime.fromisoformat(row["hour"]).hour
        row["price"] = round((0.3 if 10 <= hour <= 15 else 1.2) + hour / 100, 3)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    hours = charge_hours(engine)
    today = [ts for ts in hours if ts.date() == DAY]
    tomorrow = [ts for ts in hours if ts.date() == DAY + datetime.timedelta(days=1)]
    # today only the floor: 40 % does not cover today's 16.7 % driving + the 30 % minimum
    assert sum(engine.charge_hours[ts]["battery_level"] for ts in today) == pytest.approx(46.67 - 40, abs=0.5)
    # filling up waits for tomorrow's cheap noon
    assert tomorrow and all(10 <= ts.hour <= 15 for ts in tomorrow), tomorrow


def test_full_charge_recommended_charges_to_100() -> None:
    """Every 7 days, last full charge 10 days ago: tomorrow's plan reaches 100 %, above the max recommended 90 %."""
    last = datetime.datetime.combine(DAY - datetime.timedelta(days=10), datetime.time(8, 0))
    engine, _ = run(12, {"runtime": {"sensors": {"last_full_charge": last}}}, settings={"full_charge_recommended": 7.0, "typical_daily_distance": 0.0}, **PLUGGED_IN)
    hours = charge_hours(engine)
    assert hours and all("battery_health" in engine.charge_hours[ts] for ts in hours)
    assert 40 + engine.charge_hours["total_procent"] == pytest.approx(100, abs=0.5)


def test_full_charge_not_needed_after_a_recent_one() -> None:
    last = datetime.datetime.combine(DAY - datetime.timedelta(days=2), datetime.time(8, 0))
    engine, _ = run(12, {"runtime": {"sensors": {"last_full_charge": last}}}, settings={"full_charge_recommended": 7.0, "typical_daily_distance": 0.0}, **PLUGGED_IN)
    assert not [ts for ts in charge_hours(engine) if "battery_health" in engine.charge_hours[ts]]


def test_full_charge_is_registered_at_100() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(6, 0)), level=100), engine.is_battery_fully_charged)
    assert result.error is None
    assert "last_full_charge" in result.states
    assert "runtime" in result.db_saves
    assert "last_full_charge" not in result.settings


def test_full_charge_at_99_requires_30_minutes_stopped() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    started = datetime.datetime.combine(DAY, datetime.time(6, 0))
    first = engine.run_job(snapshot(started, level=99, status="awaiting_start"), engine.is_battery_fully_charged)
    assert first.error is None
    assert "last_full_charge" not in first.states
    assert engine.full_charge_99_since == started
    assert decode(first.db_saves["runtime"])["full_charge_99_since"] == started

    after_29_minutes = started + datetime.timedelta(minutes=29)
    waiting = engine.run_job(snapshot(after_29_minutes, level=99, status="awaiting_start"), engine.is_battery_fully_charged)
    assert waiting.error is None
    assert "last_full_charge" not in waiting.states

    after_30_minutes = started + datetime.timedelta(minutes=30)
    completed = engine.run_job(snapshot(after_30_minutes, level=99, status="awaiting_start"), engine.is_battery_fully_charged)
    assert completed.error is None
    assert completed.states["last_full_charge"] == after_30_minutes
    assert engine.full_charge_99_since is None


def test_full_charge_at_99_does_not_start_wait_while_charging() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.full_charge_99_since = datetime.datetime.combine(DAY, datetime.time(5, 45))
    result = engine.run_job(
        snapshot(datetime.datetime.combine(DAY, datetime.time(6, 0)), level=99, status="charging"),
        engine.is_battery_fully_charged,
    )
    assert result.error is None
    assert "last_full_charge" not in result.states
    assert engine.full_charge_99_since is None


def test_full_charge_at_99_is_not_retried_during_wait() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    since = now - datetime.timedelta(minutes=15)
    last = now - datetime.timedelta(days=10)
    engine, _ = run(
        12,
        {
            "runtime": {
                "sensors": {"last_full_charge": last},
                "full_charge_99_since": since,
            }
        },
        level=99,
        status="awaiting_start",
        settings={"full_charge_recommended": 7.0},
    )
    assert engine.full_charge_99_since == since
    assert not [ts for ts in charge_hours(engine) if "battery_health" in engine.charge_hours[ts]]
    assert engine.charger_action == "stop"


def test_an_hour_the_price_integrations_lack_is_planned_at_its_price_from_the_history() -> None:
    """With a stored price history the missing hour has a price (the same hour of the weekday), so it is planned like any other."""
    engine = _short_of_hours_engine(datetime.time(8, 0), missing_hours=(5,), databases={"kwh_avg_prices": _price_history()})
    timestamp = datetime.datetime.combine(DAY, datetime.time(5))
    assert engine.grid_price_cache["sources"][timestamp] == "database"
    assert timestamp in charge_hours(engine)
    assert engine.charge_hours[timestamp]["Price"] == pytest.approx(engine.grid_price_cache["prices"][timestamp], abs=0.011)
    assert engine.charge_hours[timestamp]["Price"] == pytest.approx(2.0 + DAY.weekday() / 10, abs=0.011)


@pytest.mark.parametrize("departure", [datetime.time(8, 0), datetime.time(7, 30)])
def test_hours_added_when_charging_falls_short_use_their_own_price(departure: datetime.time, caplog: pytest.LogCaptureFixture) -> None:
    """The last hours before departure are added without a price search: each keeps the price of its hour, not a price left over from the search.

    With a departure at 07:30 those hours are planned at :30 (the fallback does not align to clock hours),
    so the price must be looked up by the hour they are in. Do not assert those :30 slots themselves."""
    engine = _short_of_hours_engine(departure)
    prices = engine.grid_price_cache["prices"]
    hours = charge_hours(engine)
    assert hours
    # the planner reached the "add every hour until departure" step
    assert "Not enought charging planned" in caplog.text
    for timestamp in hours:
        price = prices[timestamp.replace(minute=0)]
        data = engine.charge_hours[timestamp]
        assert data["Price"] == pytest.approx(price, abs=0.011), timestamp
        assert data["Cost"] == pytest.approx(data["kWh"] * price, abs=0.02), timestamp


def test_an_hour_without_a_price_is_skipped_and_its_neighbours_keep_their_price() -> None:
    """One published hour is missing (no price database): it is not planned, the hours around it are."""
    engine = _short_of_hours_engine(datetime.time(8, 0), missing_hours=(5,))
    prices = engine.grid_price_cache["prices"]
    hours = charge_hours(engine)
    assert datetime.datetime.combine(DAY, datetime.time(5)) not in prices
    assert datetime.datetime.combine(DAY, datetime.time(5)) not in hours
    for hour in (4, 6, 7):
        timestamp = datetime.datetime.combine(DAY, datetime.time(hour))
        assert timestamp in hours
        assert engine.charge_hours[timestamp]["Price"] == pytest.approx(prices[timestamp], abs=0.011), timestamp


def test_no_hour_is_planned_without_a_price() -> None:
    """Only published price rows are planned; absent intervals are never priced as another hour."""
    now = datetime.datetime.combine(DAY, datetime.time(21, 30))
    snap = snapshot(now, **PLUGGED_IN, settings={"workplan_charging": True, "workday_friday": True})
    rows = snap.price_data["attributes"]["sensor.price"]["raw_today"]
    snap.price_data["attributes"]["sensor.price"].update(
        raw_today=[row for row in rows if int(row["hour"][11:13]) < 3], raw_tomorrow=[], tomorrow_valid=False, forecast=[]
    )
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    prices = engine.grid_price_cache["prices"]
    assert not [timestamp for timestamp in charge_hours(engine) if timestamp not in prices]
    assert not charge_hours(engine)


def test_price_period_capacity_tracks_each_interval_and_current_time() -> None:
    start = datetime.datetime.combine(DAY, datetime.time(12))
    prices = {
        start: 1.0,
        start + datetime.timedelta(minutes=15): 2.0,
        start + datetime.timedelta(minutes=45): 3.0,
        start + datetime.timedelta(hours=1): 4.0,
    }
    engine = SimpleNamespace(
        get_grid_prices=lambda: prices,
        now=lambda: start - datetime.timedelta(hours=1),
        hour_kwh_capacity=lambda _timestamp: MAX_WATT / 1000,
        period_solar_kwh=lambda _timestamp, _hours: 0.0,
    )
    engine.price_period_end = lambda timestamp: ChargePlan.price_period_end(engine, timestamp)
    engine.charge_plan_start = lambda timestamp: ChargePlan.charge_plan_start(engine, timestamp)
    engine.period_charge_capacity = lambda timestamp, battery_level=None: ChargePlan.period_charge_capacity(engine, timestamp, battery_level)

    assert ChargePlan.period_kwh_capacity(engine, start) == pytest.approx(MAX_WATT / 1000 * 0.25)
    assert ChargePlan.period_kwh_capacity(engine, start + datetime.timedelta(minutes=15)) == pytest.approx(MAX_WATT / 1000 * 0.5)

    engine.now = lambda: start + datetime.timedelta(minutes=30)
    assert ChargePlan.period_kwh_capacity(engine, start + datetime.timedelta(minutes=15)) == pytest.approx(MAX_WATT / 1000 * 0.25)
    assert ChargePlan.charge_plan_start(engine, start + datetime.timedelta(minutes=15)) == start + datetime.timedelta(minutes=30)
    assert ChargePlan.charge_plan_end(engine, start + datetime.timedelta(minutes=15), MAX_WATT / 1000 * 0.25) == start + datetime.timedelta(minutes=45)
    engine.now = lambda: start + datetime.timedelta(minutes=50)
    assert ChargePlan.period_kwh_capacity(engine, start + datetime.timedelta(minutes=15)) == 0.0


def test_charge_overview_merges_only_contiguous_actual_charging_periods() -> None:
    start = datetime.datetime.combine(DAY, datetime.time(12))
    timestamps = [start + datetime.timedelta(minutes=15 * index) for index in range(3)]
    now = start + datetime.timedelta(minutes=7)
    ends = {
        timestamps[0]: timestamps[1],
        timestamps[1]: timestamps[2],
        timestamps[2]: timestamps[2] + datetime.timedelta(minutes=15),
    }
    planner = SimpleNamespace(
        charge_plan_start=lambda timestamp: max(timestamp, now),
        charge_plan_end=lambda timestamp, _kwh: ends[timestamp],
    )
    periods = [
        (timestamp, {"kWh": 1.0, "Cost": index + 1.0, "Price": index + 1.0, "battery_level": 5.0})
        for index, timestamp in enumerate(timestamps)
    ]

    merged, has_combined = Planner.merge_charge_intervals(planner, periods)

    assert has_combined
    assert len(merged) == 1
    assert merged[0]["start"] == now
    assert merged[0]["end"] == ends[timestamps[-1]]
    assert merged[0]["unit"] == pytest.approx(2.0)

    ends[timestamps[0]] = start + datetime.timedelta(minutes=10)
    separated, has_combined = Planner.merge_charge_intervals(planner, periods[:2])
    assert has_combined is False
    assert len(separated) == 2
    assert separated[0]["start"] == now


def test_current_charging_slot_follows_the_active_price_interval() -> None:
    start = datetime.datetime.combine(DAY, datetime.time(12))
    prices = {
        start: 1.0,
        start + datetime.timedelta(minutes=15): 2.0,
        start + datetime.timedelta(minutes=45): 3.0,
    }
    active = start + datetime.timedelta(minutes=15)
    engine = SimpleNamespace(
        get_grid_prices=lambda: prices,
        now=lambda: start + datetime.timedelta(minutes=20),
        charge_hours={active: {"kWh": 1.0}},
    )

    assert ControlSchedule.current_hour_in_charge_hours(engine) == active


def test_expensive_hours_and_cheap_average_remain_hour_based() -> None:
    prices = {
        datetime.datetime.combine(DAY, datetime.time(hour, minute)): float(hour)
        for hour in range(24)
        for minute in (0, 15, 30, 45)
    }
    engine = SimpleNamespace(
        now=lambda: datetime.datetime.combine(DAY, datetime.time(11, 30)),
        get_grid_prices=lambda: prices,
        config={"database": {"kwh_avg_prices_db_data_to_save": 15}},
        buy_value=lambda price: price,
        open_hours=lambda hours: hours,  # no quiet or chosen hours
    )

    expensive = Pricing.get_expensive_hours(engine)
    assert len(expensive) == 4
    assert list(expensive) == [datetime.datetime.combine(DAY, datetime.time(hour)) for hour in (23, 22, 21, 20)]
    assert ChargePlan.cheap_price_check(engine, [], prices, 5.0) == [True, True]

    mixed_interval_prices = {
        datetime.datetime.combine(DAY, datetime.time(hour, minute)): float(hour)
        for hour in range(10)
        for minute in (0, 15, 30, 45)
    }
    mixed_interval_prices.update(
        {datetime.datetime.combine(DAY, datetime.time(hour)): float(hour) for hour in range(10, 24)}
    )
    assert ChargePlan.fill_up_price_limit(engine, [], mixed_interval_prices) == pytest.approx(6.0)


def test_scheduled_planner_books_quarter_hour_price_periods() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12))
    settings = {
        "workplan_charging": True,
        "workday_friday": True,
        "workday_distance_needed_friday": 150.0,
    }
    snap = snapshot(now, level=10, settings=settings, **PLUGGED_IN)
    rows = snap.price_data["attributes"]["sensor.price"]["raw_today"]
    snap.price_data["attributes"]["sensor.price"]["raw_today"] = [
        row for row in rows if int(row["hour"][11:13]) != 12
    ] + [
        {"hour": (now + datetime.timedelta(minutes=minute)).replace(tzinfo=TZ).isoformat(), "price": 0.1 + minute / 100}
        for minute in (0, 15, 30, 45)
    ]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None

    planned_periods = [timestamp for timestamp in charge_hours(engine) if timestamp.hour == 12]
    assert planned_periods
    assert any(timestamp.minute for timestamp in planned_periods)
    assert all(
        engine.charge_hours[timestamp]["kWh"] <= engine.hour_kwh_capacity(timestamp) * 0.25 + 0.01
        for timestamp in planned_periods
    )


def _workday_engine(
    now_time: datetime.time,
    *,
    buffer: int = 2,
    level: float = 25.0,
    km: float = 60.0,
    departure: datetime.time = datetime.time(7, 0),
    prices: dict[int, float] | None = None,
    settings: dict | None = None,
) -> tuple[CJPEngine, object]:
    """Work plan on DAY (a Thursday), planned at `now_time`, car plugged in at home.

    prices: price per hour of DAY for the hours given, every other hour costs 2.0."""
    now = datetime.datetime.combine(DAY, now_time)
    settings = {
        "workplan_charging": True,
        "workday_thursday": True,
        "workday_departure_thursday": departure,
        "workday_distance_needed_thursday": km,
        "typical_daily_distance": 0.0,  # (the days without work are driven by their own tests)
        **(settings or {}),
    }
    snap = snapshot(now, level=level, settings=settings, **PLUGGED_IN)
    if prices is not None:
        snap.price_data["attributes"]["sensor.price"]["raw_today"] = [
            {"hour": datetime.datetime.combine(DAY, datetime.time(hour), tzinfo=TZ).isoformat(), "price": prices.get(hour, 2.0)} for hour in range(24)
        ]
    engine = CJPEngine(const.build_config({**OPTIONS, "last_charging_hour_before_departure_buffer": float(buffer)}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def test_negative_prices_obey_max_recommended_level() -> None:
    engine, _ = _workday_engine(
        datetime.time(1, 30),
        level=25,
        km=300,
        prices={2: -1.0, 3: -0.9, 4: -0.8, 5: -0.7, 6: -0.6},
    )
    work_hours = [engine.charge_hours[timestamp] for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("first_workday_preparation")]
    assert engine.charging_plan[0]["work_battery_level_needed"] + engine.config["ev_car"]["min_daily_battery_level"] > 90
    assert sum(engine.charging_plan[0]["battery_level_before_work"]) == pytest.approx(90, abs=0.1)
    assert max(
        sum(engine.charging_plan[0][key])
        for key in ("battery_level_before_work", "battery_level_after_work", "battery_level_at_midnight")
    ) <= 90.1
    assert sum(hour["battery_level"] for hour in work_hours) == pytest.approx(65, abs=0.1)
    assert sum(hour["kWh"] for hour in work_hours) <= engine.percentage_to_kwh(65, include_charging_loss=True) + 0.1
    assert engine.charging_plan[0]["work_total_cost"] == pytest.approx(sum(hour["Cost"] for hour in work_hours), abs=0.05)
    assert engine.charge_hours["total_cost"] == pytest.approx(
        sum(engine.charge_hours[timestamp]["Cost"] for timestamp in charge_hours(engine)), abs=0.05
    )


def test_negative_prices_do_not_overcharge_when_workday_need_is_below_limit() -> None:
    engine, _ = _workday_engine(
        datetime.time(1, 30),
        level=25,
        km=50,
        prices={2: -1.0, 3: -0.9, 4: -0.8, 5: -0.7, 6: -0.6},
    )
    target = engine.charging_plan[0]["work_battery_level_needed"] + engine.config["ev_car"]["min_daily_battery_level"]
    assert target < 90
    level = sum(engine.charging_plan[0]["battery_level_before_work"])
    assert target <= level <= 90.1


def test_workday_need_above_100_percent_never_plans_past_battery_capacity() -> None:
    engine, _ = _workday_engine(
        datetime.time(1, 30),
        level=25,
        km=500,
        departure=datetime.time(10),
        prices={2: -1.0, 3: -0.9, 4: -0.8, 5: -0.7, 6: -0.6, 7: -0.5, 8: -0.4, 9: -0.3},
        settings={"max_recommended_charge_limit_battery_level": 100.0},
    )
    work_hours = [engine.charge_hours[timestamp] for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("first_workday_preparation")]
    assert engine.charging_plan[0]["work_battery_level_needed"] + engine.config["ev_car"]["min_daily_battery_level"] > 100
    assert sum(engine.charging_plan[0]["battery_level_before_work"]) <= 100.1
    assert sum(hour["battery_level"] for hour in work_hours) <= 75.1
    assert sum(hour["kWh"] for hour in work_hours) <= engine.percentage_to_kwh(75, include_charging_loss=True) + 0.1
    assert engine.charge_hours["total_cost"] == pytest.approx(
        sum(engine.charge_hours[timestamp]["Cost"] for timestamp in charge_hours(engine)), abs=0.05
    )


@pytest.mark.parametrize(
    ("work_need", "trip_need", "expected_work_cost", "expected_trip_cost"),
    [(100.0, 100.0, -30.0, 0.0), (40.0, 20.0, -20.0, -10.0)],
)
@pytest.mark.parametrize("trip_first", [False, True])
def test_scheduled_cost_split_uses_only_capacity_available_to_each_rule(
    monkeypatch: pytest.MonkeyPatch,
    work_need: float,
    trip_need: float,
    expected_work_cost: float,
    expected_trip_cost: float,
    trip_first: bool,
) -> None:
    if trip_first:
        # the earlier departure takes the capacity: an over-capacity trip need leaves nothing for work
        expected_work_cost, expected_trip_cost = (0.0, -30.0) if work_need == trip_need else (expected_work_cost, expected_trip_cost)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    monkeypatch.setattr(engine, "add_charging_session_to_day", lambda *args, **kwargs: "battery_level_before_work")
    monkeypatch.setattr(engine, "add_charging_to_days", lambda *args, **kwargs: None)
    ctx = SimpleNamespace(
        charging_plan={
            0: {
                "trip_battery_level_needed": trip_need,
                "trip_battery_level_above_max": 0.0,
                "work_battery_level_needed": work_need,
                "workday": True,
                "work_goto": datetime.datetime.combine(DAY, datetime.time(8)),
                "trip_goto": datetime.datetime.combine(DAY, datetime.time(6 if trip_first else 9)),
                "rules": ["trip", "first_workday_preparation"],
                "trip_total_cost": 0.0,
                "work_total_cost": 0.0,
                "trip_total_kwh": 0.0,
                "work_total_kwh": 0.0,
            }
        },
    )

    engine.scheduled_charging_added(
        ctx, 0, 0, datetime.datetime.combine(DAY, datetime.time(2)), "battery_level_before_work", 1.0, -30.0, 6.0
    )

    assert ctx.charging_plan[0]["work_total_cost"] == pytest.approx(expected_work_cost)
    assert ctx.charging_plan[0]["trip_total_cost"] == pytest.approx(expected_trip_cost)
    # the bought kWh are split like the cost
    assert ctx.charging_plan[0]["work_total_kwh"] == pytest.approx(expected_work_cost / -30.0 * 6.0)
    assert ctx.charging_plan[0]["trip_total_kwh"] == pytest.approx(expected_trip_cost / -30.0 * 6.0)


@pytest.mark.parametrize("buffer", [0, 1, 2, 3])
def test_charging_is_done_the_set_number_of_hours_before_departure(buffer: int) -> None:
    """Departure 07:00: the last hour that is charged ends `buffer` hours before it, also when a later hour is cheaper."""
    engine, _ = _workday_engine(datetime.time(1, 30), buffer=buffer, prices={6: 0.1, 5: 0.2, 4: 0.3})
    departure = datetime.datetime.combine(DAY, datetime.time(7))
    # the hours planned for this departure (the evening's charging to the daily level has its own hours)
    hours = [timestamp for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("first_workday_preparation")]
    assert hours
    assert max(hours) + datetime.timedelta(hours=1) <= departure - datetime.timedelta(hours=buffer)
    # the cheapest hour that is still allowed is used
    cheapest_allowed = datetime.datetime.combine(DAY, datetime.time(6 - buffer)) if buffer <= 2 else None
    assert cheapest_allowed is None or cheapest_allowed in hours


@pytest.mark.parametrize(
    ("now_time", "action"),
    [(datetime.time(7, 30), "charge"), (datetime.time(8, 30), "charge"), (datetime.time(9, 30), "stop")],
    ids=["30 min after departure", "90 min after departure", "150 min after departure"],
)
def test_charging_continues_up_to_2_hours_after_departure_when_the_target_is_not_reached(now_time: datetime.time, action: str) -> None:
    """The car is still plugged in at home after its departure and is below what the day needs: it keeps charging for 2 hours."""
    engine, _ = _workday_engine(now_time, level=20, km=150)
    assert engine.charger_action == action


@pytest.mark.parametrize("hour", [7, 8], ids=["30 min after", "90 min after"])
def test_trip_charging_continues_up_to_2_hours_after_departure(hour: int) -> None:
    """Trip departure 07:00 today, the car is still plugged in at home and below the trip's target (run() plans at :30).

    The trip is reset 2 hours after the departure, so there is no later case."""
    settings = {
        "trip_date_time": datetime.datetime.combine(DAY, datetime.time(7)),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(18)),
        "trip_charge_procent": 80.0,
    }
    engine, _ = run(hour, level=30, settings=settings, **PLUGGED_IN)
    assert engine.charger_action == "charge"


def test_charging_does_not_stop_in_the_departure_minute() -> None:
    """At 07:00 sharp (the cron runs at whole minutes) the car is still plugged in and below its level: it keeps charging."""
    for now_time in (datetime.time(6, 55), datetime.time(7, 0), datetime.time(7, 5)):
        engine, _ = _workday_engine(now_time, level=20, km=150)
        assert engine.charger_action == "charge", now_time


def test_a_trip_above_the_max_level_is_never_charged_in_hours_that_have_passed() -> None:
    """Trip at 09:00 to 100 % with the max level at 60 %, planned at 06:30 (inside the 2 hour buffer): only hours from now on."""
    settings = {
        "trip_date_time": datetime.datetime.combine(DAY, datetime.time(9)),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(18)),
        "trip_charge_procent": 100.0,
        "max_recommended_charge_limit_battery_level": 60.0,
    }
    engine, _ = run(6, level=40, settings=settings, **PLUGGED_IN)
    trip_hours = [timestamp for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("trip")]
    assert trip_hours
    assert min(trip_hours) >= datetime.datetime.combine(DAY, datetime.time(6)), trip_hours
    # the hours inside the buffer are used, up to the departure hour
    assert max(trip_hours) < datetime.datetime.combine(DAY, datetime.time(9)), trip_hours


def test_the_displays_show_the_set_departure_while_the_car_is_charged_after_it() -> None:
    """The plan's goto moves up to 2 hours later for a car still plugged in; the overview, the driving forecast and the attribute show the departure as set."""
    departure = datetime.datetime.combine(DAY, datetime.time(7))
    engine, result = _workday_engine(datetime.time(7, 30), level=20, km=150)
    today = engine.charging_plan[0]
    assert today["work_goto"] > departure and today["work_departure"] == departure
    assert str(departure) in str(result.attributes)
    attrs = str(result.attributes)
    moved = f"{today['work_goto']:%H:%M}"
    assert f"{DAY:%d/%m}***<br>***07:00-" in attrs, "today's row shows the departure as set"
    assert f"***{moved}" not in attrs and f"*{moved}*" not in attrs

    settings = {
        "trip_date_time": departure,
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(18)),
        "trip_charge_procent": 80.0,
    }
    engine, result = run(7, level=30, settings=settings, **PLUGGED_IN)
    today = engine.charging_plan[0]
    assert today["trip_goto"] > departure and today["trip_departure"] == departure
    assert str(departure) in str(result.attributes)


def test_the_departure_hour_is_not_booked_as_a_whole_hour() -> None:
    """Departure 09:30 planned at 09:10: only the 20 minutes left before the departure can be charged, not the rest of the 09:00 hour."""
    engine, _ = _workday_engine(datetime.time(9, 10), level=20, km=150, departure=datetime.time(9, 30))
    departure_hour = datetime.datetime.combine(DAY, datetime.time(9))
    assert engine.charge_hours[departure_hour]["kWh"] <= MAX_WATT / 1000 * (20 / 60) + 0.01


def test_a_short_workday_gives_a_shorter_extension_after_the_departure() -> None:
    """Departure 07:00, homecoming 08:30: the extension stops before the homecoming, it is not dropped."""
    settings = {"workday_homecoming_thursday": datetime.time(8, 30)}
    for now_time in (datetime.time(7, 30), datetime.time(8, 15)):
        engine, _ = _workday_engine(now_time, level=20, km=150, settings=settings)
        assert engine.charger_action == "charge", now_time
        plan = engine.charging_plan[0]
        assert plan["work_goto"] < plan["work_homecoming"]


@pytest.mark.parametrize(("minutes", "booked", "room"), [
    # 1 phase: 3.68 kWh in an hour, 0.92 kWh in a quarter. A period has room while it has 1 kWh an hour left of it
    (60, 2.6, True),
    (60, 2.8, False),
    (15, 0.1, True),
    (15, 0.6, True),
    (15, 0.7, False),
    (30, 1.3, True),
    (30, 1.4, False),
])
def test_a_partly_booked_period_has_room_by_its_length(minutes: int, booked: float, room: bool) -> None:
    """The room asked for was 1 kWh for any period: a quarter that holds 0.92 kWh could never be topped up."""
    now = datetime.datetime.combine(DAY, datetime.time(1))
    stamp = datetime.datetime.combine(DAY, datetime.time(5))
    engine = CJPEngine(const.build_config({**OPTIONS, "charging_phases": 1.0}), "cjp_test", TEXTS)
    snap = snapshot(now, level=40, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None

    def job() -> list:
        engine.price_period_end = lambda start: start + datetime.timedelta(minutes=minutes)
        return engine.kwh_available_in_hour({stamp: {"kWh": booked}}, stamp)

    result = engine.run_job(snap, job)
    assert result.error is None, result.error
    assert result.value == [True, room]


@pytest.mark.parametrize("quarters", [False, True])
@pytest.mark.parametrize("level", [20, 22, 24, 25, 28, 30, 45])
def test_the_next_need_tops_up_a_cheap_hour_that_is_partly_booked(level: int, quarters: bool) -> None:
    """Plugged in at 22:30 before a long work day: the work day books the cheap hours and only a part of the last one, and
    the Smart method adds a little. What was booked in the last hour was taken from its room twice, so the little lay in the
    dearer hour now, or in the next dearer hour, while the cheap one had room. The live control charges a booked hour to its
    end, so the dear hour then took far more than its part. The quarters passed before
    too (the part is too small to see in one): they only guard the rule."""
    now, departure = _clock(22, 30), _clock(7) + datetime.timedelta(days=1)
    settings = {
        "charging_method": "smart", "workplan_charging": True, "workday_friday": True, "workday_distance_needed_friday": 170.0,
        "workday_departure_friday": datetime.time(7), "workday_homecoming_friday": datetime.time(16),
    }
    snap = snapshot(now, level=level, settings=settings, **PLUGGED_IN)
    if quarters:
        prices = snap.price_data["attributes"]["sensor.price"]
        for key in ("raw_today", "raw_tomorrow"):
            # (each quarter its own price: with the same one the rest lies as cheap in the quarter next to it)
            prices[key] = [
                {**row, "price": round(row["price"] + index % 4 * 0.03, 3)} for index, row in enumerate(_quarters(prices[key]))
            ]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    booked = {stamp: engine.charge_hours[stamp] for stamp in charge_hours(engine) if stamp < departure}
    assert len(booked) > 1
    period = datetime.timedelta(minutes=15 if quarters else 60)
    full = MAX_WATT / 1000 * (period / datetime.timedelta(hours=1))
    for stamp, hour in booked.items():
        # an hour with less than 1 kWh left counts as full, a quarter with less than the rules book (0.375 kWh: half a percent of the battery)
        with_room = [
            other for other, cheap in booked.items()
            if cheap["Price"] < hour["Price"] and cheap["kWh"] < full - (0.38 if quarters else 1.0)
        ]
        assert not with_room, (stamp, with_room, {key: (value["kWh"], value["Price"]) for key, value in booked.items()})
    # the car still leaves with what it needs, and not above the max recommended level
    assert _forecast(result)[departure] == pytest.approx(90.0, abs=0.7)


@pytest.mark.parametrize(("level", "booked", "expected"), [
    # 11.04 kWh in the hour; <level> has the booked kWh in it already. To 90 % in a 75 kWh battery
    (40.0, 0.0, 11.04),
    (40.0, 3.0, 8.04),  # only the free part of the hour
    (88.0, 0.0, 1.58),
    (88.0, 3.0, 1.58),  # the room to the max level, whatever is booked in the hour
    (90.0, 3.0, 0.0),
    (92.0, 3.0, 0.0),
])
def test_a_partly_booked_hour_takes_its_free_part_up_to_the_max_level(level: float, booked: float, expected: float) -> None:
    snap = snapshot(_clock(1), level=40, **PLUGGED_IN)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    stamp = _clock(3)
    plan = {stamp: {"Cost": booked, "kWh": booked, "battery_level": 0.0, "Price": 1.0, "ChargingAmps": 16.0}} if booked else {}

    def job() -> list:
        return engine.add_to_charge_hours(
            plan, {}, 20.0, 0.0, 0.0, stamp, 1.0, False, False, True, battery_level=level, max_recommended_battery_level=90.0,
        )

    result = engine.run_job(snap, job)
    assert result.error is None, result.error
    assert result.value[2] == pytest.approx(expected, abs=0.03)
    assert plan.get(stamp, {"kWh": 0.0})["kWh"] == pytest.approx(booked + expected, abs=0.03)


def test_the_last_pass_does_not_book_an_earlier_days_work_hours() -> None:
    """Friday needs more than the nights hold at 1 phase: the hours the car is at work on Thursday are not for it."""
    settings = {
        "workplan_charging": True,
        "workday_thursday": True, "workday_departure_thursday": datetime.time(7), "workday_homecoming_thursday": datetime.time(16),
        "workday_distance_needed_thursday": 30.0,
        "workday_friday": True, "workday_departure_friday": datetime.time(7), "workday_homecoming_friday": datetime.time(16),
        "workday_distance_needed_friday": 180.0,
        "max_recommended_charge_limit_battery_level": 100.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=5, settings=settings, **PLUGGED_IN)
    engine = CJPEngine(const.build_config({**OPTIONS, "charging_phases": 1.0}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    booked = sorted(stamp for stamp in charge_hours(engine) if engine.charge_hours[stamp]["kWh"] > 0)
    assert not [stamp for stamp in booked if _clock(7) <= stamp < _clock(16)], booked


def test_the_last_pass_books_the_hours_before_a_night_shift() -> None:
    """A shift 22:00-06:00: it ends the next morning, so at 00:30 on its day the car is at home. 180 km at 1 phase need
    the hours before 06:00 too."""
    settings = {
        "workplan_charging": True, "workday_thursday": True, "workday_departure_thursday": datetime.time(22),
        "workday_homecoming_thursday": datetime.time(6), "workday_distance_needed_thursday": 180.0,
        "max_recommended_charge_limit_battery_level": 100.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(0, 30)), level=5, settings=settings, **PLUGGED_IN)
    engine = CJPEngine(const.build_config({**OPTIONS, "charging_phases": 1.0}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    booked = [stamp for stamp in charge_hours(engine) if engine.charge_hours[stamp]["kWh"] > 0]
    assert [stamp for stamp in booked if _clock(1) <= stamp < _clock(6)], sorted(booked)
    assert engine.charging_plan[0].get("departure_shortfall") is None


def test_no_charging_after_departure_when_the_target_is_reached() -> None:
    engine, _ = _workday_engine(datetime.time(7, 30), level=90, km=60)
    assert engine.charger_action == "stop"
    assert not charge_hours(engine)


@pytest.mark.parametrize("departure", [datetime.time(7, 0), datetime.time(7, 30)])
def test_hours_added_when_charging_falls_short_stay_within_the_hour_capacity(departure: datetime.time) -> None:
    """Also with a departure at 07:30 an hour is booked once: no slots at :30 on top of the whole hours (up to 16.5 kWh in one hour)."""
    engine = _short_of_hours_engine(departure)
    hours = [timestamp for timestamp in charge_hours(engine) if timestamp.date() == DAY]
    assert hours
    assert not [timestamp for timestamp in hours if timestamp.minute], hours
    assert max(engine.charge_hours[timestamp]["kWh"] for timestamp in hours) <= MAX_WATT / 1000 + 0.01


def test_an_autumn_night_with_25_price_rows_is_planned_with_one_price_for_the_repeated_hour() -> None:
    """The clock repeats 02:00 once a year: both rows share one naive key, one of them is used and nothing breaks."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, **PLUGGED_IN, settings={"charging_method": "weekly"})
    rows = snap.price_data["attributes"]["sensor.price"]["raw_tomorrow"]
    stamp = [row["hour"] for row in rows if row["hour"][11:13] == "02"][0]
    rows.insert(3, {"hour": stamp, "price": 0.123})
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    tomorrow_2 = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(2))
    assert engine.grid_price_cache["prices"][tomorrow_2] in (pytest.approx(0.12, abs=0.01), pytest.approx(0.82, abs=0.01))
    hours = charge_hours(engine)
    assert hours
    assert math.isfinite(engine.charge_hours["total_cost"])


# --- providers with different price intervals are planned on one common interval ---


def _mixed_provider_engine(hourly: dict[int, float], quarter_price: float, *, level: float = 25.0, km: float = 150.0) -> tuple[CJPEngine, object]:
    """Work plan at 01:30 on DAY: Strømligning has hourly prices for `hourly`, Energi Data Service every
    15 minutes (at quarter_price) for the whole day."""
    now = datetime.datetime.combine(DAY, datetime.time(1, 30))
    settings = {
        "workplan_charging": True,
        "workday_thursday": True,
        "workday_departure_thursday": datetime.time(7),
        "workday_distance_needed_thursday": km,
    }
    snap = snapshot(now, level=level, settings=settings, **PLUGGED_IN)
    eds = snap.price_data["attributes"]["sensor.price"]
    eds["raw_today"] = _quarters([{**row, "price": quarter_price} for row in eds["raw_today"]])
    snap.price_data["attributes"]["sensor.sl"] = {
        "prices": [
            {"start": datetime.datetime.combine(DAY, datetime.time(hour), tzinfo=TZ).isoformat(), "price": price}
            for hour, price in hourly.items()
        ]
    }
    engine = CJPEngine(const.build_config({**OPTIONS, "stromligning_buy_current_price": "sensor.sl"}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None
    return engine, result


def test_an_hourly_provider_is_planned_for_whole_hours_next_to_a_quarter_hour_provider() -> None:
    """The reported case: Strømligning has hourly prices (02-05 cheap), Energi Data Service 15 minute prices that are
    dearer. The cheap hours are charged for the whole hour, not for the first quarter of each hour."""
    engine, result = _mixed_provider_engine({2: 0.5, 3: 0.5, 4: 0.5, 5: 0.5}, 3.0, level=40, km=90.0)
    prices = engine.get_grid_prices()
    assert prices[datetime.datetime.combine(DAY, datetime.time(3, 45))] == pytest.approx(0.5)
    planned = {timestamp: engine.charge_hours[timestamp] for timestamp in charge_hours(engine) if timestamp.date() == DAY}
    assert planned
    assert all(data["Price"] == pytest.approx(0.5) for data in planned.values()), {t: d["Price"] for t, d in planned.items()}
    per_hour: dict[int, float] = {}
    for timestamp, data in planned.items():
        per_hour[timestamp.hour] = per_hour.get(timestamp.hour, 0.0) + data["kWh"]
    # the first hours of the plan are full hours at the charge power
    assert [round(kwh, 2) for kwh in sorted(per_hour.values(), reverse=True)[:2]] == [pytest.approx(MAX_WATT / 1000, abs=0.05)] * 2
    # the overview shows the quarters that follow each other as one window, never as 02:00-02:15
    overview = result.attributes["overview"]["overview"]
    assert re.search(r"02:00-0[3-5]:\d\d", overview), overview
    assert "02:00-02:15" not in overview and "02:15-02:30" not in overview


def _trip_plan(quarter: bool, target: float = 100.0) -> dict[datetime.datetime, float]:
    """The kWh per hour the planner books for a trip above the max level, on hourly or on 15 minute prices."""
    now = datetime.datetime.combine(DAY, datetime.time(6, 30))
    settings = {
        "trip_date_time": datetime.datetime.combine(DAY, datetime.time(9)),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(18)),
        "trip_charge_procent": target,
        "max_recommended_charge_limit_battery_level": 60.0,
    }
    snap = snapshot(now, level=40, settings=settings, **PLUGGED_IN)
    if quarter:
        eds = snap.price_data["attributes"]["sensor.price"]
        eds["raw_today"] = _quarters(eds["raw_today"])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    per_hour: dict[datetime.datetime, float] = {}
    for timestamp in charge_hours(engine):
        if engine.charge_hours[timestamp].get("trip"):
            hour = timestamp.replace(minute=0)
            per_hour[hour] = per_hour.get(hour, 0.0) + engine.charge_hours[timestamp]["kWh"]
    return per_hour


@pytest.mark.parametrize("target", [100.0, 70.0], ids=["more than the hours before departure hold", "less than one hour holds"])
def test_a_trip_is_planned_the_same_on_15_minute_prices_as_on_hourly_prices(target: float) -> None:
    hourly = _trip_plan(quarter=False, target=target)
    quarters = _trip_plan(quarter=True, target=target)
    assert hourly
    assert sum(quarters.values()) == pytest.approx(sum(hourly.values()), abs=0.1)
    assert quarters == pytest.approx(hourly, abs=0.1)
