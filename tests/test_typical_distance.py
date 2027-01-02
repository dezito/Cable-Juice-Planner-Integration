"""The typical daily distance (Non-workday) in every charging method: the car is driven that far on every day without work, with
or without the work plan, and what charges for it (a work day after the days off, a trip) counts the lower levels.

The solar forecast counts in every method too, and a trip on a day without work is charged to its target, not above it."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import DAY, PLUGGED_IN, _distance_engine, snapshot
from .test_shadow_plan import SOLAR, SOLAR_NOW, _started, _with_the_sun
from .test_smart_charging import _at, _plan, _set_prices

METHODS = const.PLANNING_METHODS
MONDAY = {
    "workplan_charging": True, "workday_monday": True, "workday_departure_monday": datetime.time(7),
    "workday_homecoming_monday": datetime.time(16), "workday_distance_needed_monday": 40.0,
}


def _days(engine) -> list[dict]:
    return [engine.charging_plan[day] for day in range(8)]


@pytest.mark.parametrize("workplan", [False, True], ids=["no work plan", "work plan"])
@pytest.mark.parametrize("method", METHODS)
def test_every_day_without_work_is_driven_the_typical_distance_in_every_method(method: str, workplan: bool) -> None:
    settings = {"charging_method": method, "typical_daily_distance": 50.0, **(MONDAY if workplan else {})}
    engine, _ = _plan(12, settings=settings)
    for day, plan_day in enumerate(_days(engine)):
        if plan_day["workday"]:
            assert not plan_day["offday"] and plan_day["offday_range_needed"] == 0.0, day
            continue
        assert plan_day["offday"], day
        if day > 0 or method == "weekly":  # (today only what is left of it, but with weekly charging)
            assert plan_day["offday_range_needed"] == pytest.approx(50.0), (day, plan_day["offday_range_needed"])
        assert plan_day["offday_battery_level_needed"] > 0.0
    assert any(plan_day["workday"] for plan_day in _days(engine)) is workplan


def test_the_mark_of_a_day_without_work_is_the_methods_own() -> None:
    marks = {}
    for method in METHODS:
        engine, _ = _plan(12, settings={"charging_method": method})
        marks[method] = engine.charging_plan[2]["emoji"]
    assert marks == {"fremsynet": "🚙", "smart": "🎯", "weekly": "📈"}
    engine, _ = _plan(12, settings={"charging_method": "fremsynet", "typical_daily_distance": 0.0})
    assert engine.charging_plan[2]["emoji"] == "", "no distance, nothing charged for it, no mark"


@pytest.mark.parametrize("method", ["fremsynet", "smart"])
def test_today_counts_only_what_is_left_of_the_day_except_with_weekly_charging(method: str) -> None:
    """At 21:30 the day's driving is done (the car is home): Foresighted AI charging and Smart count a little of it. Weekly
    charging plans for tomorrow and counts the whole day, as it always did."""
    engine, _ = _plan(21, settings={"charging_method": method, "typical_daily_distance": 50.0})
    # 2.5 of the day's 24 hours are left: 50 km x 2.5 / 24
    assert engine.charging_plan[0]["offday_range_needed"] == pytest.approx(50.0 * 2.5 / 24.0, abs=0.3)
    engine, _ = _plan(21, settings={"charging_method": "weekly", "typical_daily_distance": 50.0})
    assert engine.charging_plan[0]["offday_range_needed"] == pytest.approx(50.0)


def _left_today(now: datetime.datetime, method: str = "fremsynet", **kwargs) -> float:
    engine, _ = _plan(now.hour, now.minute, day=now.date(), settings={"charging_method": method, "typical_daily_distance": 50.0}, **kwargs)
    return engine.charging_plan[0]["offday_range_needed"]


@pytest.mark.parametrize("method", ["fremsynet", "smart"])
def test_the_whole_days_driving_is_still_to_come_until_it_starts(method: str) -> None:
    """Regression: the day's distance was taken off from midnight (at 03:00 an eighth of it), hours before the car drives."""
    for hour, minute in ((0, 0), (3, 0), (5, 55), (6, 0)):
        assert _left_today(_at(DAY, hour, minute), method) == pytest.approx(50.0), (hour, minute)
    # from then on it falls evenly to half at noon, and from there to nothing at midnight, when the next day's begins
    for hour, minute, left in ((6, 5, 50.0 * 715 / 720), (9, 0, 37.5), (11, 55, 50.0 * 365 / 720), (12, 0, 25.0), (18, 0, 12.5), (23, 55, 50.0 * 5 / 1440)):
        assert _left_today(_at(DAY, hour, minute), method) == pytest.approx(left, abs=0.01), (hour, minute)


@pytest.mark.parametrize("change", [datetime.date(2026, 10, 25), datetime.date(2027, 3, 28)], ids=["autumn", "spring"])
def test_a_night_the_clock_changes_in_drives_no_more_and_no_less(change: datetime.date) -> None:
    assert [_left_today(_at(change, *at)) for at in ((1, 55), (3, 5), (6, 0), (9, 0), (15, 0))] == pytest.approx([50.0, 50.0, 50.0, 37.5, 18.75], abs=0.01)


def test_a_car_home_at_noon_waits_for_the_night() -> None:
    """Regression: 100 km driven in the morning and home at noon with 20 %. Half of the day (16.7 %) is still counted, which the level
    covers, so the charging waits for the cheap night: with two thirds of it (22.2 %) the dear hours of today were bought."""
    def prices(snap) -> None:
        for day in (DAY, DAY + datetime.timedelta(days=1)):
            _set_prices(snap, day, lambda hour: 0.5 if hour < 6 else 1.2 if 11 <= hour <= 15 else 2.5)

    settings = {"typical_daily_distance": 100.0, "min_daily_battery_level": 20.0}
    engine, _ = _plan(12, 0, level=20.0, settings=settings, edit=prices)
    booked = [key for key in engine.charge_hours if isinstance(key, datetime.datetime)]
    assert booked and min(booked) >= _at(DAY + datetime.timedelta(days=1), 0)


def test_the_evening_of_a_day_off_does_not_tell_that_the_work_day_is_short() -> None:
    """Regression: Sunday 18:00, the day's 100 km driven, 20 % left, and Monday 07:00 needs what the hours until then just give on
    1 phase at 10 A. What the plan still counts of Sunday (a quarter, not a third) must not make it tell a shortfall."""
    sunday = DAY + datetime.timedelta(days=3)
    settings = {**MONDAY, "typical_daily_distance": 100.0, "workday_distance_needed_monday": 90.0, "min_daily_battery_level": 20.0}
    engine, _ = _plan(18, 0, day=sunday, level=20.0, settings=settings, options={"charging_phases": 1.0, "charging_max_amp": 10.0})
    assert engine.charging_plan[1]["workday"]
    shortfall = engine.charging_plan[1]["departure_shortfall"]
    assert shortfall is None or shortfall["missing"] < const.MIN_SHORTFALL_PERCENT, shortfall


def test_the_plan_of_the_night_asks_for_what_the_evening_before_planned() -> None:
    """Saturday 23:55, and Sunday 00:05, 03:00 and 05:00 at the level the charging has reached: the car is planned to the same level at
    06:00 every time (the daily minimum is left after Sunday's drive), not to less and less of it."""
    sunday = DAY + datetime.timedelta(days=3)
    monday = sunday + datetime.timedelta(days=1)
    # away from Monday on, so the days after Sunday ask for nothing
    settings = {
        "typical_daily_distance": 120.0, "trip_date_time": _at(monday, 7), "trip_homecoming_date_time": _at(monday + datetime.timedelta(days=8), 7),
        "trip_charge_procent": 10.0,
    }

    def prices(snap) -> None:  # the night is cheap, 05:00 most of all
        for day in {snap.now.date(), sunday}:
            _set_prices(snap, day, lambda hour: 0.2 if hour == 5 else 0.4 if hour < 5 else 2.0)

    def level_at_six(now: datetime.datetime, level: float) -> float:
        engine, _ = _plan(now.hour, now.minute, day=now.date(), level=level, settings=settings, edit=prices)
        return level + sum(hour["battery_level"] for key, hour in engine.charge_hours.items() if isinstance(key, datetime.datetime) and key < _at(sunday, 6))

    needed = 120.0 / 300.0 * 100.0 + 30.0  # 75 kWh at 4 km/kWh, and the daily minimum
    for now, level in ((_at(sunday - datetime.timedelta(days=1), 23, 55), 40.0), (_at(sunday, 0, 5), 40.0), (_at(sunday, 3), 55.0), (_at(sunday, 5), 65.0)):
        assert level_at_six(now, level) == pytest.approx(needed, abs=0.5), now


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("now", [_at(DAY, 20), _at(DAY + datetime.timedelta(days=1), 3)], ids=["evening", "night"])
def test_the_battery_graph_drives_nothing_before_the_driving_starts(method: str, now: datetime.datetime) -> None:
    """The graph has the plan's level when the car leaves: flat from midnight to 06:00 but for the charging, and all of the day's
    distance from there."""
    tomorrow = DAY + datetime.timedelta(days=1)
    # (80 %: weekly charging fills up to it on top of the whole of today's distance, and the graph ends at 100 %)
    settings = {"charging_method": method, "typical_daily_distance": 50.0, "max_recommended_charge_limit_battery_level": 80.0}
    engine, result = _plan(now.hour, now.minute, day=now.date(), settings=settings)
    published = result.attributes["current_charging_rule"]
    flow = {row["time"]: row["battery_level"] for row in published["battery_forecast"]}
    first = max(_at(tomorrow, 0), now)
    charged = sum(hour["battery_level"] for key, hour in engine.charge_hours.items() if isinstance(key, datetime.datetime) and first <= key < _at(tomorrow, 6))
    assert flow[_at(tomorrow, 6).isoformat()] - flow[first.isoformat()] == pytest.approx(charged, abs=0.3)
    bar = next(row for row in published["distance_forecast"] if row["time"].startswith(tomorrow.isoformat()))
    assert bar["time"] == _at(tomorrow, 6).isoformat() and bar["km"] == 50


def test_a_day_inside_a_trip_is_not_driven_the_typical_distance_and_the_day_after_it_is() -> None:
    """Away from the departure to the homecoming: the trip's own level is used, not a second drive on every day of it."""
    trip = {
        "trip_date_time": _at(DAY + datetime.timedelta(days=1), 8), "trip_homecoming_date_time": _at(DAY + datetime.timedelta(days=4), 18),
        "trip_range_needed": 80.0,
    }
    engine, _ = _plan(12, settings={"charging_method": "fremsynet", "typical_daily_distance": 50.0, **trip})
    offdays = [plan_day["offday"] for plan_day in _days(engine)]
    # today (0) and the day after the homecoming (5 onwards) are driven; the trip's day (1), the days away (2, 3) and the day
    # of the homecoming (4, the car is away part of it) are not
    assert offdays == [True, False, False, False, False, True, True, True]


@pytest.mark.parametrize("method", METHODS)
def test_a_work_day_whose_departure_has_passed_is_not_driven_a_second_time(method: str) -> None:
    """18:30 on a work day, the car is home again: the work drove today, so today is no day without work, whatever the method."""
    thursday = {
        "workplan_charging": True, "workday_thursday": True, "workday_departure_thursday": datetime.time(7),
        "workday_homecoming_thursday": datetime.time(16), "workday_distance_needed_thursday": 40.0,
    }
    engine, _ = _plan(18, settings={"charging_method": method, "typical_daily_distance": 50.0, **thursday})
    today = engine.charging_plan[0]
    assert not today["offday"] and today["offday_range_needed"] == 0.0 and today["offday_battery_level_needed"] == 0.0
    assert engine.charging_plan[1]["offday"], "the next day, without work, is driven"


def test_the_days_of_a_remembered_trip_are_not_driven_the_typical_distance() -> None:
    """The trip is reset two hours after the departure, and what is remembered is that the car is away until the homecoming."""
    from .engine_helpers import OPTIONS, TEXTS

    now = _at(DAY, 12)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, level=50.0, settings={"charging_method": "fremsynet", "typical_daily_distance": 50.0}, status="disconnected", port="off")
    snap.states["device_tracker.ev"] = "not_home"  # (a car seen at home is back: the trip is forgotten)
    away = {"departure": _at(DAY, 8), "homecoming": _at(DAY + datetime.timedelta(days=3), 18), "left": True}
    assert engine.run_job(snap, engine.startup, {"runtime": {"trip_away": away}}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    offdays = [plan_day["offday"] for plan_day in _days(engine)]
    # days 0-3 are away (the homecoming's day too), the days after it are driven
    assert offdays == [False, False, False, False, True, True, True, True]


@pytest.mark.parametrize("method", METHODS)
def test_the_drive_of_the_days_off_makes_the_next_work_day_charge_more(method: str) -> None:
    """Thursday 12:30 at 40 %, a work day on Monday: with 100 km on every day off the car is empty by Monday, with none it is not."""
    base = {"charging_method": method, **MONDAY}  # (weekly charging too: it is used together with the work plan)
    without, _ = _plan(12, settings={**base, "typical_daily_distance": 0.0})
    with_drive, _ = _plan(12, settings={**base, "typical_daily_distance": 100.0})
    assert with_drive.charge_hours["total_kwh"] > without.charge_hours["total_kwh"] + 5.0
    # and the extra is charged before the car leaves on Monday
    monday_departure = _at(DAY + datetime.timedelta(days=4), 7)

    def before_monday(engine) -> float:
        return sum(hour["kWh"] for key, hour in engine.charge_hours.items() if isinstance(key, datetime.datetime) and key < monday_departure)

    assert before_monday(with_drive) > before_monday(without) + 5.0


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("typical", [0.0, 50.0, 100.0, 120.0])  # (up to 40 % of the battery a day; see the limit in the report of 150 km)
def test_every_method_covers_the_need_of_the_work_days_with_the_work_plan(method: str, typical: float) -> None:
    """Also Optimal weekly charging: the work plan's need before each departure (the day's driving and the daily minimum on
    coming home) is charged by the work plan whatever the method is, after any number of days off."""
    both_days = {**MONDAY, "workday_friday": True, "workday_departure_friday": datetime.time(7), "workday_homecoming_friday": datetime.time(16), "workday_distance_needed_friday": 60.0}
    engine, _ = _plan(12, level=35.0, settings={"charging_method": method, "typical_daily_distance": typical, **both_days})
    for day in (1, 4):  # Friday and Monday
        plan_day = engine.charging_plan[day]
        assert plan_day["workday"] and plan_day["departure_shortfall"] is None, (day, plan_day["departure_shortfall"])
        needed = plan_day["work_battery_level_needed"] + engine.get_min_daily_battery_level()
        assert sum(plan_day["battery_level_before_work"]) >= needed - 0.5, (method, typical, day, sum(plan_day["battery_level_before_work"]), needed)


@pytest.mark.parametrize("level", [20.0, 30.0, 40.0])
def test_a_trip_on_a_day_without_work_is_charged_to_its_target_also_under_the_daily_minimum(level: float) -> None:
    """The daily minimum (30 %) is no second need on top of the trip's: from 22 % the car is charged to 80 %, not to 88 %."""
    trip = {
        "trip_date_time": _at(DAY + datetime.timedelta(days=1), 9), "trip_homecoming_date_time": _at(DAY + datetime.timedelta(days=1), 18),
        "trip_charge_procent": 80.0, "typical_daily_distance": 0.0,
    }
    engine, _ = _plan(12, level=level, settings={"charging_method": "fremsynet", **trip})
    day = engine.charging_plan[1]
    charged = sum(hour["battery_level"] for key, hour in engine.charge_hours.items() if isinstance(key, datetime.datetime) and hour.get("trip"))
    assert sum(day["battery_level_before_work"]) + charged == pytest.approx(80.0, abs=0.5)


@pytest.mark.parametrize("method", METHODS)
def test_the_solar_forecast_counts_in_every_method(method: str) -> None:
    """Solar charging on, a sunny week: the day's prediction is in the plan whatever the charging method is."""
    settings = {"solar_charging": True, "charging_method": method, "typical_daily_distance": 50.0}
    engine, snap = _started(settings, SOLAR, SOLAR_NOW, _with_the_sun)
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    with_sun = sum(sum(day["solar_kwh_prediction"]) for day in _days(engine))
    assert with_sun > 0, method
    # without the sun forecast the same settings plan on less solar (the forecast is what is read, not a constant)
    other, other_snap = _started(settings, SOLAR, SOLAR_NOW)
    assert other.run_job(other_snap, lambda: other.cheap_grid_charge_hours(force_recalculate=True)).error is None
    assert with_sun > sum(sum(day["solar_kwh_prediction"]) for day in _days(other)), method


def test_foresighted_ai_charging_charges_the_typical_distance_on_a_day_without_work_with_every_rule_off() -> None:
    """No work plan and no other rule: from 20 % the car is charged for the day's drive and the daily minimum, and with a distance
    of 0 nothing is charged."""
    engine, result = _plan(12, level=20.0, settings={"typical_daily_distance": 100.0})
    hours = [value for key, value in engine.charge_hours.items() if isinstance(key, datetime.datetime)]
    assert hours and all(value.get("typical_distance") for value in hours)
    assert not result.states["current_charging_rule"].startswith("⛔")
    tomorrow = engine.charging_plan[1]
    needed = tomorrow["offday_battery_level_needed"] + engine.get_min_daily_battery_level()
    assert sum(tomorrow["battery_level_at_midnight"]) >= engine.get_min_daily_battery_level() - 0.5, "charged back to the minimum after the drive"
    assert needed > engine.get_min_daily_battery_level()
    engine, result = _plan(12, level=20.0, settings={"typical_daily_distance": 0.0})
    assert not [key for key in engine.charge_hours if isinstance(key, datetime.datetime)]
    assert result.states["current_charging_rule"].startswith("⛔")


SATURDAY = DAY + datetime.timedelta(days=2)


def _evening_peak(snap) -> None:
    """Today and tomorrow dear (most from 17 to 21), but tomorrow's 02-05 is cheap. (Today's other hours are dearer than the
    coming days, so what the floors of the later days book does not land on them.)"""
    _set_prices(snap, SATURDAY, lambda hour: 3.0 if 17 <= hour < 21 else 2.0)
    _set_prices(snap, SATURDAY + datetime.timedelta(days=1), lambda hour: 0.2 if 2 <= hour < 5 else 2.0)


def _hours(engine) -> list[datetime.datetime]:
    return sorted(key for key in engine.charge_hours if isinstance(key, datetime.datetime))


def test_todays_floor_waits_for_the_cheap_night_when_the_level_covers_the_rest_of_the_day() -> None:
    """Saturday 17:00 at 10 %: a few percent are left to drive today, so what is charged for Sunday goes to Sunday 02-05, not to
    tonight's dearer hours."""
    engine, _ = _plan(17, day=SATURDAY, level=10.0, settings={"typical_daily_distance": 50.0}, edit=_evening_peak)
    sunday = SATURDAY + datetime.timedelta(days=1)
    assert _hours(engine)[:2] == [_at(sunday, 2), _at(sunday, 3)], _hours(engine)


def test_todays_floor_is_charged_today_when_the_level_does_not_cover_the_days_driving() -> None:
    """Saturday 08:00 at 10 %: the whole day's 50 km (11 %) are still to drive, so it is charged today."""
    engine, _ = _plan(8, day=SATURDAY, level=10.0, settings={"typical_daily_distance": 50.0}, edit=_evening_peak)
    assert [key for key in _hours(engine) if key.date() == SATURDAY], _hours(engine)


def test_just_after_midnight_the_floor_stays_within_the_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sunday 00:05 at 25 % (more than the day's driving), Monday night far cheaper than Sunday night: Sunday's floor is charged
    on Sunday, not moved a day on (and again the night after, every midnight)."""
    sunday = SATURDAY + datetime.timedelta(days=1)
    monday = sunday + datetime.timedelta(days=1)

    def prices(snap) -> None:
        _set_prices(snap, sunday, lambda hour: 1.0 if 2 <= hour < 5 else 2.0)
        _set_prices(snap, monday, lambda hour: 0.1 if 2 <= hour < 5 else 2.0)

    # the hours booked for Sunday's own floor (the floors of the later days land on Sunday's hours too)
    booked: list[datetime.datetime] = []
    book = CJPEngine.add_to_charge_hours

    def spy(self, *args, **kwargs):
        result = book(self, *args, **kwargs)
        if kwargs.get("rules") == ["typical_distance"] and kwargs["check_max_charging_plan"]["day"] == 0 and result[3]:
            booked.append(args[5])
        return result

    monkeypatch.setattr(CJPEngine, "add_to_charge_hours", spy)
    engine, _ = _plan(0, 5, day=sunday, level=25.0, settings={"typical_daily_distance": 50.0}, edit=prices)
    assert engine.charging_plan[0]["offday_battery_level_needed"] < 25.0
    assert booked and all(key.date() == sunday for key in booked), booked


def test_just_after_midnight_with_too_little_for_the_day_a_cheap_noon_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sunday 00:05 at 5 % (less than the day's driving), 12-14 cheapest of all: Sunday's floor is still booked before 06:00."""
    sunday = SATURDAY + datetime.timedelta(days=1)
    booked: list[datetime.datetime] = []
    book = CJPEngine.add_to_charge_hours

    def spy(self, *args, **kwargs):
        result = book(self, *args, **kwargs)
        if kwargs.get("rules") == ["typical_distance"] and kwargs["check_max_charging_plan"]["day"] == 0 and result[3]:
            booked.append(args[5])
        return result

    def prices(snap) -> None:
        _set_prices(snap, sunday, lambda hour: 0.05 if 12 <= hour < 14 else 0.2 if 2 <= hour < 5 else 1.0)

    monkeypatch.setattr(CJPEngine, "add_to_charge_hours", spy)
    _plan(0, 5, day=sunday, level=5.0, settings={"typical_daily_distance": 50.0}, edit=prices)
    assert booked and all(key.date() == sunday and key.hour < 6 for key in booked), booked


# --- learned driving distance: a day without work uses the weekday's own learned distance ---------------------------

# 100 km Monday to Friday, 40 km Saturday, 20 km Sunday: the 75th percentile of all days is 100 km
WEEK_KM = {0: 100, 1: 100, 2: 100, 3: 100, 4: 100, 5: 40, 6: 20}
LEARN = {"learn_driving_distance": True, "typical_daily_distance": 0.0}


def _learned_plan(settings: dict, daily_km: dict | None = None, weeks: int = 4):
    """Planned at DAY 12:30 with <weeks> weeks of odometer readings."""
    engine, _ = _plan(12, level=60.0, settings=settings)
    engine.daily_odometer = _distance_engine(WEEK_KM if daily_km is None else daily_km, weeks).daily_odometer
    snap = snapshot(_at(DAY, 12, 30), level=60.0, settings=settings, **PLUGGED_IN)
    assert engine.run_job(snap, engine.update_learned_distances).error is None
    result = engine.run_job(snap, engine.recalculate)
    assert result.error is None, result.error
    return engine, result, snap


def _offday_km(engine) -> dict[int, float]:
    """km of the whole days without work after today, by weekday (Monday = 0)."""
    return {plan_day["start_of_day"].weekday(): plan_day["offday_range_needed"] for plan_day in _days(engine)[1:] if plan_day["offday"]}


def _chart_km(result, offset: int) -> list[float]:
    date = str(DAY + datetime.timedelta(days=offset))
    return [row["km"] for row in result.attributes["current_charging_rule"]["distance_forecast"] if row["time"].startswith(date)]


@pytest.mark.parametrize("method", METHODS)
def test_a_day_without_work_uses_the_learned_distance_of_its_weekday(method: str) -> None:
    """Regression: Saturday and Sunday got the 75th percentile of all days, which the work days dominate."""
    engine, result, _ = _learned_plan({**LEARN, "charging_method": method})
    km = _offday_km(engine)
    # the work plan is off: every day is a day without work, and each gets its own weekday
    assert km[5] == pytest.approx(40.0) and km[6] == pytest.approx(20.0) and km[0] == pytest.approx(100.0)
    # the chart drives the same (Saturday is DAY + 2, Sunday DAY + 3)
    assert _chart_km(result, 2) == [40] and _chart_km(result, 3) == [20]


@pytest.mark.parametrize(("method", "part"), [("fremsynet", 11.5 / 24.0), ("weekly", 1.0)])
def test_today_uses_the_learned_distance_of_its_weekday(method: str, part: float) -> None:
    engine, _, _ = _learned_plan({**LEARN, "charging_method": method}, {**WEEK_KM, 3: 60})  # DAY is a Thursday
    assert engine.charging_plan[0]["offday_range_needed"] == pytest.approx(60.0 * part, abs=0.3)


@pytest.mark.parametrize(("entered", "learn", "saturday", "sunday"), [(60.0, True, 60.0, 60.0), (30.0, True, 40.0, 30.0), (30.0, False, 30.0, 30.0)])
def test_the_higher_of_the_entered_and_the_weekdays_learned_distance(entered: float, learn: bool, saturday: float, sunday: float) -> None:
    engine, _, _ = _learned_plan({"learn_driving_distance": learn, "typical_daily_distance": entered})
    km = _offday_km(engine)
    assert km[5] == pytest.approx(saturday) and km[6] == pytest.approx(sunday)


def test_a_weekday_with_too_few_days_uses_the_learned_typical_distance() -> None:
    """2 weeks: 14 days are enough for the typical distance, 2 of a weekday are not enough for the weekday."""
    engine, _, _ = _learned_plan(LEARN, weeks=2)
    km = _offday_km(engine)
    assert km[5] == pytest.approx(100.0) and km[6] == pytest.approx(100.0)


def test_a_work_day_with_no_distance_entered_uses_the_weekdays_learned_distance() -> None:
    saturday_work = {"workplan_charging": True, "workday_saturday": True, "workday_departure_saturday": datetime.time(7),
                     "workday_homecoming_saturday": datetime.time(16), "workday_distance_needed_saturday": 0.0}
    engine, _, _ = _learned_plan({**LEARN, **saturday_work})
    saturday = engine.charging_plan[2]
    assert saturday["workday"] and saturday["work_range_needed"] == pytest.approx(40.0)


def test_the_what_if_work_plan_drives_the_weekdays_learned_distance_on_the_days_off() -> None:
    engine, _, snap = _learned_plan(LEARN)
    seen = {}
    assert engine.run_job(snap, lambda: seen.update(engine.what_if_work_plan()["days"])).error is None
    assert seen[5]["km"] == pytest.approx(40.0) and seen[6]["km"] == pytest.approx(20.0)


def test_one_driving_weekday_is_still_a_charging_rule() -> None:
    """Only Saturdays are driven: the 75th percentile of all days is 0, but the plan charges for Saturday, so the default
    method must still count as a rule (else nothing is charged)."""
    engine, _, snap = _learned_plan(LEARN, {5: 150})
    assert engine.learned_distances["typical_daily_distance"] == 0
    assert engine.charging_plan[2]["offday_range_needed"] == pytest.approx(150.0)
    seen = []
    assert engine.run_job(snap, lambda: seen.append(engine.no_planned_charging_rules())).error is None
    assert seen == [False]


def test_a_weekday_that_is_rarely_driven_stays_at_the_entered_distance() -> None:
    """Enough Sundays with a median of 0: that is learned, not missing, so the learned typical distance does not step in."""
    engine, _, _ = _learned_plan({**LEARN, "typical_daily_distance": 15.0}, {**WEEK_KM, 6: 0})
    assert engine.learned_distances["typical_daily_distance"] == 100
    assert _offday_km(engine)[6] == pytest.approx(15.0)


def test_with_every_weekday_learned_as_0_the_default_method_is_no_rule() -> None:
    engine, _, snap = _learned_plan(LEARN, {})
    seen = []
    assert engine.run_job(snap, lambda: seen.append(engine.no_planned_charging_rules())).error is None
    assert seen == [True]


def test_the_charge_limit_keeps_the_typical_distance() -> None:
    """Not tied to one day (user decision): the plan uses the weekday, the charge limit the learned typical distance."""
    engine, _, snap = _learned_plan(LEARN)
    seen = []
    assert engine.run_job(snap, lambda: seen.append(engine.get_entity_daily_distance())).error is None
    assert seen == [100.0]


# --- the switch Driving on days off ---------------------------------------------------------------------------------


@pytest.mark.parametrize("workplan", [False, True], ids=["no work plan", "work plan"])
@pytest.mark.parametrize("method", METHODS)
def test_with_driving_on_days_off_switched_off_no_day_off_is_driven(method: str, workplan: bool) -> None:
    settings = {"charging_method": method, "typical_daily_distance": 50.0, "offday_driving": False, **(MONDAY if workplan else {})}
    engine, result = _plan(12, settings=settings)
    for day, plan_day in enumerate(_days(engine)):
        if plan_day["workday"]:
            assert plan_day["work_range_needed"] == pytest.approx(40.0), day
            continue
        # still a day off for the method (Smart's 07:00, the weekly top), with nothing driven
        assert plan_day["offday"] and plan_day["offday_range_needed"] == 0.0 and plan_day["offday_battery_level_needed"] == 0.0, day
    assert any(plan_day["workday"] for plan_day in _days(engine)) is workplan
    assert _chart_km(result, 2) == [], "Saturday: nothing in the chart"


def test_driving_on_days_off_is_on_by_default() -> None:
    engine, _ = _plan(12, settings={"typical_daily_distance": 50.0})
    assert engine.charging_plan[2]["offday_range_needed"] == pytest.approx(50.0)


def test_switched_off_the_learned_distance_of_the_weekday_does_not_count_either() -> None:
    engine, result, snap = _learned_plan({**LEARN, "offday_driving": False})
    assert set(_offday_km(engine).values()) == {0.0}
    assert _chart_km(result, 2) == []
    seen = {}
    assert engine.run_job(snap, lambda: seen.update(engine.what_if_work_plan()["days"])).error is None
    assert seen[5]["km"] == 0.0 and seen[0]["km"] == 0.0


@pytest.mark.parametrize(("driving", "no_rules"), [(True, False), (False, True)])
def test_switched_off_the_default_method_alone_is_no_charging_rule(driving: bool, no_rules: bool) -> None:
    settings = {"typical_daily_distance": 50.0, "offday_driving": driving}
    engine, _ = _plan(12, level=60.0, settings=settings)
    seen = []
    snap = snapshot(_at(DAY, 12, 30), level=60.0, settings=settings, **PLUGGED_IN)
    assert engine.run_job(snap, lambda: seen.append(engine.no_planned_charging_rules())).error is None
    assert seen == [no_rules]


@pytest.mark.parametrize("learn", [False, True], ids=["entered", "learned"])
def test_switched_off_the_typical_distance_counts_nowhere(learn: bool) -> None:
    """Not for the charge limit and not on a work day with 0 entered (user decision). That work day still has its own
    learned distance; a work day with a distance entered is unchanged."""
    saturday = {"workplan_charging": True, "workday_saturday": True, "workday_departure_saturday": datetime.time(7),
                "workday_homecoming_saturday": datetime.time(16), "workday_distance_needed_saturday": 0.0, **MONDAY}
    settings = {"typical_daily_distance": 50.0, "offday_driving": False, "learn_driving_distance": learn, **saturday}
    engine, _, snap = _learned_plan(settings)
    # learned: Saturday 40 km, Monday 100 km (over the 40 entered), the typical distance 100 km
    saturday_km, monday_km = (40.0, 100.0) if learn else (0.0, 40.0)
    assert engine.charging_plan[2]["workday"] and engine.charging_plan[2]["work_range_needed"] == pytest.approx(saturday_km)
    seen = {}

    def read() -> None:
        seen["distance"] = engine.get_entity_daily_distance()
        seen["limit"] = engine.range_to_battery_level()
        seen["minimum"] = engine.get_min_daily_battery_level()
        seen.update(engine.what_if_work_plan()["days"])

    assert engine.run_job(snap, read).error is None
    assert seen["distance"] == 0.0 and seen["limit"] == seen["minimum"]
    # what-if: Monday and Saturday are work days, Sunday is not
    assert (seen[0]["km"], seen[5]["km"], seen[6]["km"]) == (monday_km, saturday_km, 0.0)


def test_switched_on_a_work_day_with_nothing_entered_drives_the_typical_distance() -> None:
    saturday = {"workplan_charging": True, "workday_saturday": True, "workday_departure_saturday": datetime.time(7),
                "workday_homecoming_saturday": datetime.time(16), "workday_distance_needed_saturday": 0.0}
    engine, _ = _plan(12, settings={"typical_daily_distance": 50.0, **saturday})
    assert engine.charging_plan[2]["workday"] and engine.charging_plan[2]["work_range_needed"] == pytest.approx(50.0)


def test_switched_off_less_is_charged() -> None:
    base = {"typical_daily_distance": 100.0, **MONDAY}
    driven, _ = _plan(12, settings=base)
    parked, _ = _plan(12, settings={**base, "offday_driving": False})
    assert driven.charge_hours["total_kwh"] > parked.charge_hours["total_kwh"] + 5.0


def test_switched_off_smart_still_charges_before_0700_on_a_day_off() -> None:
    engine, _ = _plan(12, settings={"charging_method": "smart", "typical_daily_distance": 50.0, "offday_driving": False})
    tomorrow_0700 = _at(DAY + datetime.timedelta(days=1), 7)
    hours = [key for key, hour in engine.charge_hours.items() if isinstance(key, datetime.datetime) and hour.get("smart")]
    assert any(key < tomorrow_0700 for key in hours), hours


def test_switched_off_weekly_charging_keeps_the_minimum_as_its_floor() -> None:
    """At 10 % with a daily minimum of 30 %: the floor is still charged, with no driving counted."""
    settings = {"charging_method": "weekly", "typical_daily_distance": 50.0, "offday_driving": False, "min_daily_battery_level": 30.0}
    engine, _ = _plan(12, level=10.0, settings=settings)
    assert engine.charge_hours["total_procent"] >= 20.0
    foresighted, _ = _plan(12, level=10.0, settings={**settings, "charging_method": "fremsynet"})
    assert foresighted.charge_hours["total_kwh"] == 0.0


def test_the_spread_driving_is_flagged_and_the_trips_and_work_days_are_not() -> None:
    """A day without work or trip is driven spread over the day: its distance_forecast items carry spread: true (a departure
    check must skip them). The work day and the trip keep the shape they had: no spread key."""
    trip = {
        "trip_date_time": _at(DAY + datetime.timedelta(days=1), 8), "trip_homecoming_date_time": _at(DAY + datetime.timedelta(days=2), 18),
        "trip_range_needed": 80.0,
    }
    _, result = _plan(12, settings={"charging_method": "fremsynet", "typical_daily_distance": 50.0, **MONDAY, **trip})
    items = result.attributes["current_charging_rule"]["distance_forecast"]
    spread = [item for item in items if item.get("spread")]
    other = [item for item in items if "spread" not in item]
    assert spread and other, items
    assert all(item["spread"] is True for item in spread)
    assert len(spread) + len(other) == len(items)
    assert sorted(item["km"] for item in other) == [40.0, 80.0], other
