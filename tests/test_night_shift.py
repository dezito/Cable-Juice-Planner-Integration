"""A night shift (22:00-06:00) ends the next morning: the car is away from the departure until then. The hours before
the homecoming on the shift's own day are at home, unless the shift of the day before is still going on."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .test_departure_readiness import VIRTUAL
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, _forecast, charge_hours, snapshot

FRIDAY = DAY + datetime.timedelta(days=1)  # DAY is a Thursday
AWAY = {"status": "disconnected", "port": "off"}


def _at(hour: int, minute: int = 0, day: datetime.date = DAY) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute))


def _plan(
    now: datetime.datetime, *, shifts: tuple[str, ...] = ("thursday",), km: float = 90.0, level: float = 20,
    away: bool = False, phases: float = 3.0, cheap: tuple[tuple[str, int], ...] = (),
    times: tuple[datetime.time, datetime.time] = (datetime.time(22), datetime.time(6)), options: dict | None = None,
    location: str | None = None, **extra,
) -> tuple[CJPEngine, object]:
    """cheap: ("raw_today" or "raw_tomorrow", hour) with a price near 0. 90 km are 30 %."""
    settings = {"workplan_charging": True, "max_recommended_charge_limit_battery_level": 100.0, "typical_daily_distance": 0.0, **extra}
    for day in shifts:
        settings.update({
            f"workday_{day}": True, f"workday_departure_{day}": times[0], f"workday_homecoming_{day}": times[1],
            f"workday_distance_needed_{day}": km,
        })
    snap = snapshot(now, level=level, settings=settings, **(AWAY if away else PLUGGED_IN))
    snap.states["device_tracker.ev"] = location or ("not_home" if away else "home")
    prices = snap.price_data["attributes"]["sensor.price"]
    for key in ("raw_today", "raw_tomorrow"):
        prices[key] = [
            {**row, "price": 0.01} if (key, datetime.datetime.fromisoformat(row["hour"]).hour) in cheap else row
            for row in prices[key]
        ]
    engine = CJPEngine(const.build_config({**OPTIONS, **(options or {}), "charging_phases": phases}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def _booked(engine: CJPEngine, start: datetime.datetime, end: datetime.datetime) -> list[datetime.datetime]:
    return sorted(stamp for stamp in charge_hours(engine) if start <= stamp < end and engine.charge_hours[stamp]["kWh"] > 0)


def _trip_friday(hour: int, target: float = 90.0) -> dict:
    return {"trip_date_time": _at(hour, day=FRIDAY), "trip_homecoming_date_time": _at(23, day=FRIDAY), "trip_charge_procent": target}


def test_nothing_is_booked_while_the_car_is_on_the_night_shift() -> None:
    """Thursday 12:00, the shift that evening and a trip Friday 10:00: the cheap night hours are during the shift, so the
    charging lies before it and after the homecoming."""
    engine, result = _plan(_at(12), cheap=(("raw_tomorrow", 2), ("raw_tomorrow", 3)), **_trip_friday(10))
    assert not _booked(engine, _at(22), _at(6, day=FRIDAY)), sorted(charge_hours(engine))
    assert _forecast(result)[_at(10, day=FRIDAY)] >= 89.0


def test_a_trip_the_night_shift_leaves_no_time_for_is_told() -> None:
    """1 phase from 5 %: what the night would have given is missing at the trip."""
    engine, _ = _plan(_at(18), level=5, phases=1.0, **_trip_friday(10))
    assert not _booked(engine, _at(22), _at(6, day=FRIDAY)), sorted(charge_hours(engine))
    assert [day for day in range(8) if engine.charging_plan[day].get("departure_shortfall")]


@pytest.mark.parametrize("shifts", [("thursday",), ("wednesday", "thursday")])
def test_the_part_above_the_max_level_is_not_booked_during_the_night_shift(shifts: tuple[str, ...]) -> None:
    engine, _ = _plan(_at(12), shifts=shifts, max_recommended_charge_limit_battery_level=80.0, **_trip_friday(8, 100.0))
    assert not _booked(engine, _at(22), _at(6, day=FRIDAY)), sorted(charge_hours(engine))


def test_the_early_hours_before_the_shift_day_are_at_home() -> None:
    """Thursday 00:30 plugged in, the first shift that evening: the cheap hours 02-04 are used."""
    engine, _ = _plan(_at(0, 30), cheap=(("raw_today", 2), ("raw_today", 3)))
    assert _booked(engine, _at(2), _at(4)) == [_at(2), _at(3)], sorted(charge_hours(engine))


def test_away_on_yesterdays_shift_leaves_todays_whole_shift_ahead() -> None:
    """03:00 with the car away on Wednesday's shift: Thursday's shift is still all ahead, and nothing is booked before the
    car is home at 06:00."""
    engine, _ = _plan(_at(3), shifts=("wednesday", "thursday"), km=180.0, level=40, away=True)
    today = engine.charging_plan[0]
    assert today["workday"] and today["work_goto"] == _at(22)
    assert today["work_battery_level_needed"] == pytest.approx(60.0)
    assert not _booked(engine, _at(3), _at(6)), sorted(charge_hours(engine))
    assert _booked(engine, _at(6), _at(22))


@pytest.mark.parametrize("away", [True, False])
def test_yesterdays_shift_counts_only_while_the_car_is_away(away: bool) -> None:
    """01:00 on the day after a shift: away, the hours to 06:00 are the shift's; plugged in at home (no work that night),
    they are charged in as any other hours."""
    engine, _ = _plan(_at(1), shifts=("wednesday",), level=20, away=away, cheap=(("raw_today", 2),),
                      workplan_charging=True, workday_friday=True, workday_departure_friday=datetime.time(22),
                      workday_homecoming_friday=datetime.time(6), workday_distance_needed_friday=240.0)
    booked = _booked(engine, _at(1), _at(6))
    assert (not booked) if away else (_at(2) in booked), sorted(charge_hours(engine))


def test_away_after_the_departure_of_the_night_shift_is_on_the_shift() -> None:
    """23:00 with the car away: it is on tonight's shift, half the drive is left, and nothing is booked until 06:00."""
    engine, _ = _plan(_at(23), km=180.0, level=40, away=True)
    assert engine.charging_plan[0]["workday"]
    assert engine.charging_plan[0]["work_battery_level_needed"] == pytest.approx(30.0)
    assert not _booked(engine, _at(23), _at(6, day=FRIDAY)), sorted(charge_hours(engine))


def test_away_in_the_afternoon_before_a_night_shift_is_not_the_shift() -> None:
    """15:00 away on an errand: the shift at 22:00 is not under way, so all of its drive is still needed."""
    engine, _ = _plan(_at(15), km=180.0, level=40, away=True)
    assert engine.charging_plan[0]["work_goto"] == _at(22)
    assert engine.charging_plan[0]["work_battery_level_needed"] == pytest.approx(60.0)


def test_a_shift_that_ends_at_midnight() -> None:
    """16:00-00:00: away until midnight, home from then."""
    engine, _ = _plan(_at(12), km=90.0, times=(datetime.time(16), datetime.time(0)), cheap=(("raw_today", 18), ("raw_tomorrow", 1)),
                      **_trip_friday(10))
    assert not _booked(engine, _at(16), _at(0, day=FRIDAY)), sorted(charge_hours(engine))


@pytest.mark.parametrize(("now", "shifts", "hour"), [
    (_at(1), ("wednesday",), 2),  # the early hours after yesterday's shift
    (_at(22, 30), ("thursday",), 23),  # just after tonight's departure, the car has not left
])
def test_a_virtual_car_plugged_in_is_not_on_the_shift_whatever_its_location_says(
    now: datetime.datetime, shifts: tuple[str, ...], hour: int,
) -> None:
    """A car without its integration is charged whatever a stale location says: plugged into the charger it is home."""
    engine, _ = _plan(
        now, shifts=shifts, options=VIRTUAL, location="not_home", cheap=(("raw_today", hour),),
        workday_friday=True, workday_departure_friday=datetime.time(22), workday_homecoming_friday=datetime.time(6),
        workday_distance_needed_friday=240.0,
    )
    assert _at(hour) in _booked(engine, _at(now.hour), _at(0, day=FRIDAY)), sorted(charge_hours(engine))


def test_the_plan_is_made_again_when_a_virtual_car_is_plugged_in_without_forcing_it() -> None:
    """01:00 away on yesterday's shift, plugged in at 01:10 while the location is stale: the ordinary run (nothing forces a
    new plan) must see that the car is home. The charger status alone changes."""
    settings = {
        "typical_daily_distance": 0.0,
        "workplan_charging": True, "workday_wednesday": True, "workday_departure_wednesday": datetime.time(22),
        "workday_homecoming_wednesday": datetime.time(6), "workday_distance_needed_wednesday": 90.0,
        "workday_friday": True, "workday_departure_friday": datetime.time(22), "workday_homecoming_friday": datetime.time(6),
        "workday_distance_needed_friday": 240.0, "max_recommended_charge_limit_battery_level": 100.0,
    }

    def snap(now: datetime.datetime, car: dict):
        made = snapshot(now, level=20, settings=settings, **car)
        made.states["device_tracker.ev"] = "not_home"
        prices = made.price_data["attributes"]["sensor.price"]
        prices["raw_today"] = [
            {**row, "price": 0.01} if datetime.datetime.fromisoformat(row["hour"]).hour == 2 else row for row in prices["raw_today"]
        ]
        return made

    engine = CJPEngine(const.build_config({**OPTIONS, **VIRTUAL}), "cjp_test", TEXTS)
    assert engine.run_job(snap(_at(1), AWAY), engine.startup, {}).error is None
    assert engine.run_job(snap(_at(1), AWAY), engine.charge_if_needed, False).error is None
    assert not _booked(engine, _at(1), _at(6))
    assert engine.run_job(snap(_at(1, 10), PLUGGED_IN), engine.charge_if_needed, False).error is None
    assert _at(2) in _booked(engine, _at(1), _at(6)), sorted(charge_hours(engine))


DAY_SHIFT = (datetime.time(7), datetime.time(16))


@pytest.mark.parametrize(("times", "cheap", "start", "end"), [
    (DAY_SHIFT, (("raw_today", 10), ("raw_today", 11)), _at(7), _at(16)),
    ((datetime.time(22), datetime.time(6)), (("raw_tomorrow", 2), ("raw_tomorrow", 3)), _at(22), _at(6, day=FRIDAY)),
])
def test_cheap_grid_charging_is_not_booked_while_the_car_is_at_work(
    times: tuple[datetime.time, datetime.time], cheap: tuple, start: datetime.datetime, end: datetime.datetime,
) -> None:
    """Cheap grid charging books nearly free hours as any other time, but not those the car is at work."""
    engine, _ = _plan(_at(1), km=30.0, level=60, times=times, cheap=cheap, cheap_grid_charging=True)
    assert not _booked(engine, start, end), sorted(charge_hours(engine))


def test_cheap_grid_charging_uses_the_work_hours_of_a_car_that_stayed_home() -> None:
    """10:00 on a work day with the car still plugged in at home, long after the departure: it can be charged."""
    engine, _ = _plan(_at(10), km=30.0, level=40, times=DAY_SHIFT, cheap=(("raw_today", 12),), cheap_grid_charging=True)
    assert _at(12) in _booked(engine, _at(10), _at(16)), sorted(charge_hours(engine))


@pytest.mark.parametrize("shifts", [
    ("thursday",),
    ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"),  # the last one ends after the graph
])
def test_the_forecast_has_the_way_home_from_a_night_shift_the_next_morning(shifts: tuple[str, ...]) -> None:
    """From 95 % with nothing to charge before the first shift (90 km are 30 %): half is driven out at 22:00 and half
    home before 06:00 the next morning, and nothing is driven in the night before it."""
    engine, result = _plan(_at(12), shifts=shifts if len(shifts) == 1 else shifts[3:4] + shifts[:3] + shifts[4:], level=95)
    flow = _forecast(result)
    charged = [stamp for stamp in _booked(engine, _at(12), _at(8, day=FRIDAY))]
    if len(shifts) == 1:
        assert not charged, charged
        assert flow[_at(21)] == pytest.approx(95.0, abs=0.2)
        assert flow[_at(23)] == pytest.approx(80.0, abs=0.5)
        assert flow[_at(5, day=FRIDAY)] == pytest.approx(80.0, abs=0.5)
        assert flow[_at(7, day=FRIDAY)] == pytest.approx(65.0, abs=0.5)
    times = sorted(flow)
    assert times[-1] <= max(plan_day["end_of_day"] for key, plan_day in engine.charging_plan.items() if isinstance(key, int))
    assert all(0.0 <= flow[time] <= 100.0 for time in times)


@pytest.mark.parametrize(("departure", "now", "moved"), [
    (datetime.time(22), _at(22, 30), _at(0, day=FRIDAY)),
    (datetime.time(20), _at(20, 30), _at(22)),
    (datetime.time(23), _at(23, 10), _at(0, day=FRIDAY)),  # at midnight the next day's plan takes over: it ends there
])
def test_a_car_still_plugged_in_after_a_night_shift_departure_charges_for_two_hours_more(
    departure: datetime.time, now: datetime.datetime, moved: datetime.datetime,
) -> None:
    """As after a day shift's departure: the shift stays in the plan, and what it lacks is charged until two hours after
    the departure, not after."""
    engine, _ = _plan(now, km=180.0, level=20, times=(departure, datetime.time(6)))
    today = engine.charging_plan[0]
    assert today["workday"] and today["work_goto"] == moved and today["work_departure"] == _at(departure.hour)
    booked = _booked(engine, now.replace(minute=0), _at(6, day=FRIDAY))
    assert booked and max(booked) < moved, booked


def test_the_extension_of_a_night_shift_ends_two_hours_after_the_departure() -> None:
    engine, _ = _plan(_at(22, 30), km=180.0, level=20, times=(datetime.time(20), datetime.time(6)))
    assert not engine.charging_plan[0]["workday"]


def test_a_virtual_car_at_home_in_the_work_hours_gets_the_cheap_hours_whatever_its_location_says() -> None:
    """10:05 on a work day, plugged into the charger at home while the location is stale: it did not go to work."""
    engine, _ = _plan(_at(10, 5), km=30.0, level=40, times=DAY_SHIFT, options=VIRTUAL, location="not_home",
                      cheap=(("raw_today", 11),), cheap_grid_charging=True)
    assert _at(11) in _booked(engine, _at(10), _at(16)), sorted(charge_hours(engine))


def test_the_forecast_has_the_way_home_from_yesterdays_night_shift() -> None:
    """03:00 with the car away on Wednesday's shift (180 km are 60 %): half of it is still to be driven, before 06:00."""
    _, result = _plan(_at(3), shifts=("wednesday",), km=180.0, level=80, away=True)
    flow = _forecast(result)
    assert flow[_at(5)] == pytest.approx(80.0, abs=0.5)
    assert flow[_at(6)] == pytest.approx(50.0, abs=0.5)


def _booked_kwh(engine: CJPEngine, start: datetime.datetime, end: datetime.datetime) -> float:
    return sum(engine.charge_hours[stamp]["kWh"] for stamp in _booked(engine, start, end))


def test_the_plan_counts_the_way_home_from_yesterdays_night_shift() -> None:
    """03:00 with the car away on Wednesday's shift on 80 %: it comes home with 50 %, and tonight's shift needs 90 %.
    The plan charges for that, as the graph shows it."""
    engine, result = _plan(_at(3), shifts=("wednesday", "thursday"), km=180.0, level=80, away=True)
    flow = _forecast(result)
    assert flow[_at(6)] == pytest.approx(50.0, abs=0.5)
    assert flow[_at(22)] >= 89.3
    assert engine.charging_plan[0].get("departure_shortfall") is None
    # 40 % of 75 kWh with the charging loss
    assert _booked_kwh(engine, _at(6), _at(22)) == pytest.approx(31.5, abs=0.5)


def test_a_shift_out_of_reach_after_yesterdays_way_home_is_told_at_night() -> None:
    """1 phase from 40 %: home with 10 %, and the hours to 22:00 don't reach 90 %. Told at once, not first at 06:00."""
    engine, result = _plan(_at(3), shifts=("wednesday", "thursday"), km=180.0, level=40, away=True, phases=1.0)
    shortfall = engine.charging_plan[0]["departure_shortfall"]
    assert shortfall["missing"] == pytest.approx(90.0 - _forecast(result)[_at(22)], abs=1.5)


def test_nothing_is_taken_off_once_the_car_is_home_from_the_night_shift() -> None:
    """06:05 and home: the battery level holds the whole drive."""
    engine, result = _plan(_at(6, 5), shifts=("wednesday", "thursday"), km=180.0, level=50)
    assert engine.charging_plan["shift_from_yesterday"] is None
    assert min(engine.charging_plan[0]["battery_level_before_work"][1:], default=0.0) >= 0.0
    assert _forecast(result)[_at(22)] >= 89.3


def test_a_trip_the_same_day_counts_from_the_level_after_the_way_home() -> None:
    """95 % at 03:00 on Wednesday's shift: home with 65 %. A trip that evening to 100 % has all 20 % above the max level
    of 80 % to charge, not the 5 % the level now would leave."""
    engine, _ = _plan(
        _at(3), shifts=("wednesday",), km=180.0, level=95, away=True, max_recommended_charge_limit_battery_level=80.0,
        trip_date_time=_at(20), trip_homecoming_date_time=_at(23), trip_charge_procent=100.0,
    )
    assert engine.charging_plan[0]["trip_battery_level_above_max"] == pytest.approx(20.0)


@pytest.mark.parametrize(("times", "now", "leaves", "home"), [
    (DAY_SHIFT, _at(7, 30), _at(9), _at(16)),
    ((datetime.time(22), datetime.time(6)), _at(22, 30), _at(0, day=FRIDAY), _at(6, day=FRIDAY)),
])
def test_the_forecast_drives_out_at_the_moved_departure_of_a_car_still_plugged_in(
    times: tuple[datetime.time, datetime.time], now: datetime.datetime, leaves: datetime.datetime, home: datetime.datetime,
) -> None:
    """Plugged in after the departure with nothing to charge (95 %): half of the 30 % is driven when the plan expects the
    car to leave, the other half on the way home."""
    _, result = _plan(now, level=95, times=times)
    flow = _forecast(result)
    half_hour = datetime.timedelta(minutes=30)
    assert flow[leaves] == pytest.approx(95.0, abs=0.3)
    assert flow[leaves + half_hour] == pytest.approx(80.0, abs=0.5)
    assert flow[home - half_hour] == pytest.approx(80.0, abs=0.5)
    assert flow[home] == pytest.approx(65.0, abs=0.5)
    bars = result.attributes["current_charging_rule"]["distance_forecast"]
    assert (bars[0]["time"], bars[0]["end"], bars[0]["km"]) == (leaves.isoformat(), home.isoformat(), 90), bars  # today's bar


def test_the_forecast_drives_out_at_the_moved_departure_of_a_trip() -> None:
    """18:30, the 18:00 trip has not left: it is plugged in until 20:00. 50 % at the trip leaves 25 % at the homecoming."""
    _, result = _plan(
        _at(18, 30), shifts=(), level=95, trip_date_time=_at(18), trip_homecoming_date_time=_at(23), trip_charge_procent=50.0,
    )
    flow = _forecast(result)
    assert flow[_at(20)] == pytest.approx(95.0, abs=0.3)
    assert flow[_at(20, 30)] == pytest.approx(82.5, abs=0.5)
    assert flow[_at(23)] == pytest.approx(70.0, abs=0.5)


@pytest.mark.parametrize("now", [_at(5), _at(5, 45)])
def test_the_way_home_is_not_taken_off_twice_when_the_car_may_be_driving_it(now: datetime.datetime) -> None:
    """In the last hour before the homecoming the car may be on its way, and the level it reports may hold the drive
    already (25 % here, 55 % while it was at work): taken off again, the plan would tell of a shift it can't reach."""
    engine, _ = _plan(now, shifts=("wednesday", "thursday"), km=180.0, level=25, away=True, phases=1.0)
    assert engine.charging_plan["shift_from_yesterday"] is not None  # still away on it: nothing is booked
    assert not _booked(engine, now.replace(minute=0), _at(6))
    assert min(engine.charging_plan[0]["battery_level_before_work"][1:], default=0.0) >= 0.0
    assert engine.charging_plan[0].get("departure_shortfall") is None


def test_the_way_home_counts_until_an_hour_before_the_homecoming() -> None:
    engine, _ = _plan(_at(4, 55), shifts=("wednesday", "thursday"), km=180.0, level=80, away=True)
    assert min(engine.charging_plan[0]["battery_level_before_work"]) == pytest.approx(-30.0)
