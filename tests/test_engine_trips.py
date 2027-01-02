"""The plan for a trip without Home Assistant: before, during and after a workday, and over the night."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import (
    DAY,
    MAX_WATT,
    OPTIONS,
    PLUGGED_IN,
    TEXTS,
    TZ,
    _clock,
    _forecast,
    _quarters,
    _work_and_trip_settings,
    charge_hours,
    run,
    snapshot,
)


def test_a_trip_after_work_is_not_charged_while_the_car_is_at_work() -> None:
    """Work 07:00-16:00 and a trip at 17:00 to 100 % (max level 60 %), planned at 05:30: no trip hour while the car is away."""
    settings = {
        "workplan_charging": True,
        "workday_thursday": True,
        "trip_date_time": datetime.datetime.combine(DAY, datetime.time(17)),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(21)),
        "trip_charge_procent": 100.0,
        "max_recommended_charge_limit_battery_level": 60.0,
    }
    engine, _ = run(5, level=40, settings=settings, **PLUGGED_IN)
    trip_hours = [timestamp for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("trip")]
    assert trip_hours
    at_work = [timestamp for timestamp in trip_hours if datetime.datetime.combine(DAY, datetime.time(7)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(16))]
    assert not at_work, at_work


def test_a_trip_before_the_workday_homecoming_is_charged_to_full_before_work() -> None:
    """Work 07:00-14:00 (20 %) and a trip at 13:00 to 100 %: the car cannot charge in between, so it is
    full at 07:00, work uses its 20 % and the trip leaves with the 80 % that is left."""
    engine, _ = run(1, level=30, settings=_work_and_trip_settings(datetime.time(13), 60.0), **PLUGGED_IN)
    plan = engine.charging_plan[0]
    hours = [timestamp for timestamp in charge_hours(engine) if timestamp.date() == DAY]
    assert plan["work_battery_level_needed"] == pytest.approx(20.0, abs=0.1)
    assert sum(plan["battery_level_before_work"]) == pytest.approx(100.0, abs=0.5)
    assert hours and max(hours) < datetime.datetime.combine(DAY, datetime.time(7))
    # the cost of the hours before work is split by the level each one gets: 20 % work, the rest the trip
    assert plan["work_total_cost"] / (plan["work_total_cost"] + plan["trip_total_cost"]) == pytest.approx(20 / 70, abs=0.01)


def test_a_trip_after_the_workday_homecoming_charges_the_rest_between_homecoming_and_departure() -> None:
    """Work 07:00-14:00 and a trip at 18:00 to 100 %: whatever is not reached before work is charged
    after the homecoming, up to the trip."""
    engine, _ = run(1, level=30, settings=_work_and_trip_settings(datetime.time(18), 100.0), **PLUGGED_IN)
    after_homecoming = [
        timestamp
        for timestamp in charge_hours(engine)
        if datetime.datetime.combine(DAY, datetime.time(14)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(18))
    ]
    assert after_homecoming
    assert all(engine.charge_hours[timestamp].get("trip") for timestamp in after_homecoming)
    assert not [
        timestamp
        for timestamp in charge_hours(engine)
        if datetime.datetime.combine(DAY, datetime.time(7)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(14))
    ]


def test_the_buffer_before_a_trip_is_used_when_the_target_is_not_reached_before_work() -> None:
    """Work 07:00-14:00 and a trip at 16:00 to 100 %: what the night cannot reach is charged after the
    homecoming, also inside the buffer before the trip."""
    engine, _ = run(1, level=5, settings=_work_and_trip_settings(datetime.time(16), 60.0), **PLUGGED_IN)
    after_homecoming = [
        timestamp
        for timestamp in charge_hours(engine)
        if datetime.datetime.combine(DAY, datetime.time(14)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(16))
    ]
    assert after_homecoming


def test_the_part_above_the_max_level_is_charged_after_the_homecoming_when_the_trip_is_later() -> None:
    """Work 07:00-14:00 and a trip at 16:00 to 100 % with a max recommended level of 80 %: the 20 % above it
    is charged after the homecoming (inside the buffer), not before work where the battery is already full."""
    settings = _work_and_trip_settings(datetime.time(16), 60.0)
    settings["max_recommended_charge_limit_battery_level"] = 80.0
    engine, _ = run(1, level=30, settings=settings, **PLUGGED_IN)
    after_homecoming = [
        timestamp
        for timestamp in charge_hours(engine)
        if datetime.datetime.combine(DAY, datetime.time(14)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(16))
    ]
    assert len(after_homecoming) == 2


def _trip_after_work(*, homecoming: datetime.time, trip: datetime.time, quarters: bool) -> tuple[CJPEngine, object]:
    """From 40 % at 01:00: work 07:00 to <homecoming> using 20 %, then a trip to 100 % at <trip> the same day, with a max
    recommended level of 80 %. 11 kW into 75 kWh."""
    settings = {
        **_work_and_trip_settings(trip, 60.0), "workday_homecoming_thursday": homecoming,
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=40, settings=settings, **PLUGGED_IN)
    if quarters:
        prices = snap.price_data["attributes"]["sensor.price"]
        for key in ("raw_today", "raw_tomorrow"):
            prices[key] = _quarters(prices[key])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def _booked_today(engine: CJPEngine) -> list[datetime.datetime]:
    return sorted(stamp for stamp in charge_hours(engine) if stamp.date() == DAY and engine.charge_hours[stamp]["kWh"] > 0)


@pytest.mark.parametrize("quarters", [False, True])
def test_a_trip_after_work_with_too_little_time_at_home_is_charged_to_full_before_work(quarters: bool) -> None:
    """User decision: what does not fit between the homecoming and the trip lies before work, to 100 % there if that is
    needed (above the max recommended level), and the rest right before the trip. Two hours at 11 kW give 29 %, less than
    the 20 % work uses plus the 20 % above the max level."""
    engine, result = _trip_after_work(homecoming=datetime.time(16), trip=datetime.time(18), quarters=quarters)
    flow = _forecast(result)
    assert flow[_clock(7)] == pytest.approx(100.0, abs=0.7)
    assert flow[_clock(18)] == pytest.approx(100.0, abs=0.7)
    booked = _booked_today(engine)
    assert not [stamp for stamp in booked if _clock(7) <= stamp < _clock(16)], booked
    assert [stamp for stamp in booked if _clock(16) <= stamp < _clock(18)], booked


def test_the_periods_of_the_departure_hour_that_end_in_time_are_used() -> None:
    """Home at 16:00, the trip at 16:30: the quarters from 16:00 and 16:15 end before the departure."""
    engine, _ = _trip_after_work(homecoming=datetime.time(16), trip=datetime.time(16, 30), quarters=True)
    booked = _booked_today(engine)
    assert [stamp for stamp in booked if stamp >= _clock(16)] == [_clock(16), _clock(16, 15)], booked


@pytest.mark.parametrize("quarters", [False, True])
def test_an_hour_the_car_comes_home_in_gives_only_the_time_at_home(quarters: bool) -> None:
    """Home at 16:30: the 16:00 hour counts with the half hour the car is at home (5.5 of 11 kWh), on hourly prices as on
    quarters, so what no longer fits after the homecoming is booked elsewhere."""
    engine, _ = _trip_after_work(homecoming=datetime.time(16, 30), trip=datetime.time(18), quarters=quarters)
    in_the_hour = [engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine) if stamp.hour == 16]
    assert sum(in_the_hour) == pytest.approx(11.04 / 2, abs=0.05), _booked_today(engine)


@pytest.mark.parametrize("quarters", [False, True])
def test_a_later_trip_still_uses_the_hour_the_car_comes_home_in(quarters: bool) -> None:
    """Home at 16:30, the trip at 20:00: the last charging hour (17:00) is after the homecoming, so the walk back from it
    passes the 16:00 hour, where the car is at work at the full hour but at home from 16:30."""
    engine, _ = _trip_after_work(homecoming=datetime.time(16, 30), trip=datetime.time(20), quarters=quarters)
    booked = _booked_today(engine)
    in_the_hour = sum(engine.charge_hours[stamp]["kWh"] for stamp in booked if stamp.hour == 16)
    assert 0 < in_the_hour <= 11.04 / 2 + 0.05, booked  # the 17:00 hour holds the rest of what is above the max level
    assert not [stamp for stamp in booked if _clock(7) <= stamp < _clock(16)], booked
    at_home = sum(engine.charge_hours[stamp]["kWh"] for stamp in booked if _clock(16) <= stamp < _clock(20))
    assert at_home >= const.build_config(OPTIONS)["ev_car"]["battery_size"] * 0.2, booked


@pytest.mark.parametrize("quarters", [False, True])
def test_the_half_hour_at_home_is_not_booked_twice(quarters: bool) -> None:
    """Home at 16:30, the trip at 20:00, work done with what the battery holds and 16:00 the cheapest hour: the normal
    planner books the hour from the homecoming (16:30), and the part above the max level must use that same booking, or the
    half hour holds twice what the charger can give."""
    settings = {
        **_work_and_trip_settings(datetime.time(20), 60.0), "workday_homecoming_thursday": datetime.time(16, 30),
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=80, settings=settings, **PLUGGED_IN)
    prices = snap.price_data["attributes"]["sensor.price"]
    prices["raw_today"] = [
        {**row, "price": 0.01} if datetime.datetime.fromisoformat(row["hour"]).hour == 16 else row
        for row in prices["raw_today"]
    ]
    if quarters:
        for key in ("raw_today", "raw_tomorrow"):
            prices[key] = _quarters(prices[key])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    in_the_hour = {stamp: engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine) if stamp.hour == 16}
    assert 0 < sum(in_the_hour.values()) <= 11.04 / 2 + 0.05, in_the_hour


@pytest.mark.parametrize("quarters", [False, True])
def test_a_later_days_trip_homecoming_does_not_move_todays_homecoming_booking(quarters: bool) -> None:
    """The trip comes home two days later at 16:50. Its minutes must not count today, where work ends at 16:30: the rest
    of the plan would book from 16:50 beside the booking from 16:30 and fill the same time twice."""
    settings = {
        **_work_and_trip_settings(datetime.time(20), 60.0), "workday_homecoming_thursday": datetime.time(16, 30),
        "max_recommended_charge_limit_battery_level": 80.0,
        "trip_homecoming_date_time": datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(16, 50)),
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=10, settings=settings, **PLUGGED_IN)
    if quarters:
        prices = snap.price_data["attributes"]["sensor.price"]
        for key in ("raw_today", "raw_tomorrow"):
            prices[key] = _quarters(prices[key])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    in_the_hour = {stamp: engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine) if stamp.hour == 16}
    assert 0 < sum(in_the_hour.values()) <= 11.04 / 2 + 0.05, in_the_hour


def test_only_the_quarters_after_the_homecoming_are_used() -> None:
    engine, _ = _trip_after_work(homecoming=datetime.time(16, 30), trip=datetime.time(18), quarters=True)
    assert not [stamp for stamp in _booked_today(engine) if _clock(7) <= stamp < _clock(16, 30)], _booked_today(engine)


@pytest.mark.parametrize("quarters", [False, True])
def test_in_the_departure_hour_nothing_after_the_departure_is_booked(quarters: bool) -> None:
    """07:05, a trip at 07:30 to 100 % from 95 %: the car charges now. Nothing from 07:30 on, and no more than the minutes
    that are left give."""
    departure = _clock(7, 30)
    settings = {
        "trip_date_time": departure, "trip_homecoming_date_time": _clock(18), "trip_charge_procent": 100.0,
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(_clock(7, 5), level=95, settings=settings, **PLUGGED_IN)
    if quarters:
        prices = snap.price_data["attributes"]["sensor.price"]
        prices["raw_today"] = _quarters(prices["raw_today"])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    booked = _booked_today(engine)
    assert booked and all(stamp < departure for stamp in booked), booked
    assert booked[0] <= _clock(7, 5), booked  # it charges now
    assert sum(engine.charge_hours[stamp]["kWh"] for stamp in booked) <= MAX_WATT / 1000 * 25 / 60 + 0.05, booked


def test_a_late_trip_after_work_has_its_part_above_the_max_level_after_the_homecoming() -> None:
    """Work 07:00-16:00 and a trip at 19:00 to 100 % from a max level of 80 %: the three hours at home hold the 20 % above
    it, as with a trip at 18:00. Before, the hours before work came ahead of the two hours inside the buffer, so part of
    it lay before work. (The charge to 100 % before work is the cheap one the plan chooses either way: work uses 20 %.)"""
    def booked(trip: datetime.time) -> dict:
        engine, _ = _trip_after_work(homecoming=datetime.time(16), trip=trip, quarters=False)
        return {stamp: engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine)}

    late = booked(datetime.time(19))
    assert late == booked(datetime.time(18))
    battery = const.build_config(OPTIONS)["ev_car"]["battery_size"]
    assert sum(kwh for stamp, kwh in late.items() if _clock(16) <= stamp < _clock(19)) >= battery * 0.2


def _work_then_trip(
    start: float, work_km: float, target: float, *, trip: int = 20, cheap: tuple[int, ...] = (),
) -> tuple[dict, float, float]:
    """From <start> % at 01:00: work 07:00-16:00 (60 km are 20 %), then a trip to <target> % the same day, max
    recommended 80 %, daily minimum 30 %. 11 kW into 75 kWh. cheap: hours with a price near 0.
    Returns (the plan day, the forecast level at 07:00, at the trip)."""
    settings = {
        **_work_and_trip_settings(datetime.time(trip), work_km), "workday_homecoming_thursday": datetime.time(16),
        "trip_charge_procent": target, "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=start, settings=settings, **PLUGGED_IN)
    prices = snap.price_data["attributes"]["sensor.price"]
    prices["raw_today"] = [
        {**row, "price": 0.01} if datetime.datetime.fromisoformat(row["hour"]).hour in cheap else row
        for row in prices["raw_today"]
    ]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    flow = _forecast(result)
    return engine.charging_plan[0], flow[_clock(7)], flow[_clock(trip)]


@pytest.mark.parametrize(("start", "work_km", "target"), [(40, 60.0, 60.0), (40, 60.0, 70.0), (40, 60.0, 80.0), (70, 60.0, 70.0)])
def test_a_trip_after_work_is_not_charged_with_the_work_day_twice(start: float, work_km: float, target: float) -> None:
    """The charge before work serves the work day and the trip: the plan arrives at the trip on its target, not on the
    target plus what the work day still lacked, and reports no shortfall."""
    plan_day, at_work, at_trip = _work_then_trip(start, work_km, target)
    assert at_work >= 49.5
    assert at_trip == pytest.approx(target, abs=0.7)
    assert plan_day.get("departure_shortfall") is None


@pytest.mark.parametrize(("start", "work_km"), [(20, 60.0), (40, 120.0)])
def test_a_trip_after_work_that_the_plan_reaches_has_no_shortfall(start: float, work_km: float) -> None:
    """Here the max level before work and the hours after it leave the car above the 70 % target."""
    plan_day, _, at_trip = _work_then_trip(start, work_km, 70.0)
    assert at_trip >= 69.3
    assert plan_day.get("departure_shortfall") is None


def test_a_trip_to_full_after_work_that_the_plan_reaches_has_no_shortfall() -> None:
    engine, _ = _trip_after_work(homecoming=datetime.time(16), trip=datetime.time(18), quarters=False)
    assert engine.charging_plan[0].get("departure_shortfall") is None


def test_cheap_hours_after_work_leave_the_work_day_its_charge_before_work() -> None:
    """From 46 % the work day lacks 4 %, and the hours after the homecoming are nearly free with room for all of the trip's
    charge: they take it less those 4 %, which are charged before work and count for the trip too."""
    plan_day, at_work, at_trip = _work_then_trip(46, 60.0, 80.0, trip=22, cheap=(16, 17, 18, 19))
    assert at_work == pytest.approx(50.0, abs=0.7)
    assert at_trip == pytest.approx(80.0, abs=0.7)
    assert plan_day.get("departure_shortfall") is None


@pytest.mark.parametrize(("start", "gap"), [(40, 22.0), (10, 27.8)])
def test_a_trip_after_work_that_is_out_of_reach_misses_what_the_forecast_lacks(start: float, gap: float) -> None:
    """A work day using 50 % and a trip to 100 % two hours after it: what is missing is the trip's gap, and the reason is
    the hours, as 100 % is not above the limit."""
    plan_day, _, at_trip = _work_then_trip(start, 150.0, 100.0, trip=18)
    shortfall = plan_day["departure_shortfall"]
    assert shortfall["kind"] == "trip"
    assert shortfall["missing"] == pytest.approx(100.0 - at_trip, abs=1.5)
    assert shortfall["missing"] == pytest.approx(gap, abs=1.5)
    assert shortfall["reason"] == "hours"


def _trip_over_the_night(back: datetime.datetime) -> tuple[CJPEngine, list[datetime.datetime]]:
    """From 10 % at 01:00: work 07:00-16:00 today and on Friday, and a trip to 100 % from 18:00 today until <back>.
    Returns the engine and the booked hours."""
    settings = {
        **_work_and_trip_settings(datetime.time(18), 60.0), "workday_homecoming_thursday": datetime.time(16),
        "workday_friday": True, "workday_departure_friday": datetime.time(7), "workday_homecoming_friday": datetime.time(16),
        "workday_distance_needed_friday": 60.0, "trip_homecoming_date_time": back,
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=10, settings=settings, **PLUGGED_IN)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    return engine, sorted(stamp for stamp in charge_hours(engine) if engine.charge_hours[stamp]["kWh"] > 0)


def test_nothing_is_booked_while_the_car_is_on_a_trip_over_a_workday() -> None:
    """Friday is a workday, and the car is away on the trip until Saturday: nothing to charge for it, and no notice that
    the car won't be ready for that work day."""
    back = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(16, 50))
    engine, booked = _trip_over_the_night(back)
    assert not [stamp for stamp in booked if datetime.datetime.combine(DAY, datetime.time(18)) <= stamp < back], booked
    assert engine.charging_plan[1].get("departure_shortfall") is None


def test_a_workday_after_a_trip_home_in_the_night_is_charged_after_the_homecoming() -> None:
    """Back Friday at 05:00, work at 07:00: the charging for work lies in the hours the car is home, also inside the buffer
    before the departure, not in the night it is still away."""
    back = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(5))
    _, booked = _trip_over_the_night(back)
    assert not [stamp for stamp in booked if datetime.datetime.combine(DAY, datetime.time(18)) <= stamp < back], booked
    assert [stamp for stamp in booked if back <= stamp < back + datetime.timedelta(hours=2)] == [back, back + datetime.timedelta(hours=1)], booked


def test_the_part_above_the_max_level_before_work_counts_in_the_charge_before_work() -> None:
    """Work 07:00-17:00 and a trip at 18:00: one hour at home holds 14 % of the 20 % above the max level, the rest lies
    before work. It fills the battery there with the rest of the charge, never past 100 %, and the 6 % the trip then
    lacks are told."""
    engine, _ = _trip_after_work(homecoming=datetime.time(17), trip=datetime.time(18), quarters=False)
    battery = const.build_config(OPTIONS)["ev_car"]["battery_size"]
    before_work = sum(engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine) if stamp < _clock(7))
    # 60 % from 40 to 100, with the charging loss (5 %)
    assert before_work <= battery * 0.6 * 1.05 + 0.1, _booked_today(engine)
    shortfall = engine.charging_plan[0]["departure_shortfall"]
    assert (shortfall["kind"], shortfall["reason"]) == ("trip", "hours")
    assert shortfall["missing"] == pytest.approx(6.0, abs=1.0)


def test_the_trip_is_told_when_the_work_day_has_already_left() -> None:
    """12:00 with the car at work on 35 %: nothing can be charged before that work day any more, and its notice is past.
    The trip at 18:00 is what can still be told."""
    settings = {
        **_work_and_trip_settings(datetime.time(18), 60.0), "workday_homecoming_thursday": datetime.time(16),
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12)), level=15, settings=settings)
    snap.states["device_tracker.ev"] = "not_home"
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    shortfall = engine.charging_plan[0]["departure_shortfall"]
    assert shortfall["kind"] == "trip", shortfall
    assert shortfall["set_departure"] == _clock(18)


def test_the_analysis_saves_one_departure_as_set_while_the_car_is_charged_after_it() -> None:
    """The plan's goto moves up to 2 hours later for a car still plugged in; the analysis saves the set departure once, not a later one too."""
    settings = {"workplan_charging": True, "workday_thursday": True, "workday_distance_needed_thursday": 150.0}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    for index, now_time in enumerate((datetime.time(6, 55), datetime.time(7, 5), datetime.time(9, 0))):
        snap = snapshot(datetime.datetime.combine(DAY, now_time), level=20, settings=settings, **PLUGGED_IN)
        if index == 0:
            assert engine.run_job(snap, engine.startup, {}).error is None
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        assert engine.run_job(snap, engine.analysis_check_departure).error is None
    departures = engine.analysis_db["departures"]
    assert len(departures) == 1
    assert departures[0]["departure"] == datetime.datetime.combine(DAY, datetime.time(7)).replace(tzinfo=TZ).timestamp()
