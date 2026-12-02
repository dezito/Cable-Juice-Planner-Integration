"""The typical daily distance (Non-workday) in every charging method: the car is driven that far on every day without work, with
or without the work plan, and what charges for it (a work day after the days off, a trip) counts the lower levels.

The solar forecast counts in every method too, and a trip on a day without work is charged to its target, not above it."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .test_engine import DAY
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
    from .test_engine import OPTIONS, TEXTS, snapshot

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
