"""The Smart charging method: to the max recommended level in the cheapest priced hours before the next departure.

The departure is the earliest of the work plan's, the trip's and the next 07:00 (smart_deadline); the buffer before the
departure applies to all of them. The prices are the plan's own (published, then the price provider's forecast, then the
price database): an hour with no price is never planned.
"""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.planner.future.smart import smart_deadline

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, _price_rows, _quarters, charge_hours, snapshot

TOMORROW = DAY + datetime.timedelta(days=1)
SMART = {"charging_method": "smart"}
UTC = datetime.timezone.utc


def _at(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute))


def _plan(hour: int, minute: int = 30, *, day: datetime.date = DAY, level: float = 40.0, settings: dict | None = None, options: dict | None = None, edit=None, **car):
    """An engine started and planned once at <hour>:<minute> on `day`; edit(snapshot) changes the prices."""
    now = _at(day, hour, minute)
    engine = CJPEngine(const.build_config({**OPTIONS, **(options or {})}), "cjp_test", TEXTS)
    snap = snapshot(now, level=level, settings=settings or {}, **{**PLUGGED_IN, **car})
    if edit:
        edit(snap)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def _smart_hours(engine: CJPEngine) -> list[datetime.datetime]:
    return [timestamp for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("smart")]


def _set_prices(snap, day: datetime.date, price_of_hour) -> None:
    """The published prices of `day` (today's or tomorrow's rows) with price_of_hour(hour)."""
    key = "raw_today" if day == snap.now.date() else "raw_tomorrow"
    rows = snap.attributes["sensor.price"][key]
    for row in rows:
        hour = datetime.datetime.fromisoformat(row["hour"]).hour
        row["price"] = round(price_of_hour(hour), 3)


# --- the deadline ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("work", "trip", "expected"),
    [
        (None, None, datetime.time(7)),  # 07:00, no departure told
        (datetime.time(6, 15), None, datetime.time(6, 15)),  # the work plan leaves earlier
        (datetime.time(8, 30), None, datetime.time(8, 30)),  # later: a work day is charged to the work departure, not to 07:00
        (None, datetime.time(5), datetime.time(5)),  # a trip
        (None, datetime.time(9), datetime.time(7)),  # a day without work: 07:00 before a later trip
        (datetime.time(6, 30), datetime.time(5, 45), datetime.time(5, 45)),  # a trip before work
        (datetime.time(6, 30), datetime.time(9), datetime.time(6, 30)),
        (datetime.time(8, 30), datetime.time(7, 30), datetime.time(7, 30)),
        (datetime.time(7), None, datetime.time(7)),
    ],
)
@pytest.mark.parametrize("day", [DAY, datetime.date(2026, 10, 25), datetime.date(2027, 3, 28), datetime.date(2027, 10, 31)], ids=["ordinary", "clocks back", "clocks forward", "clocks back 2027"])
def test_the_deadline_is_the_work_departure_or_seven_and_an_earlier_trip(day: datetime.date, work, trip, expected: datetime.time) -> None:
    deadline = smart_deadline(day, None if work is None else _at(day, work.hour, work.minute), None if trip is None else _at(day, trip.hour, trip.minute))
    assert deadline == datetime.datetime.combine(day, expected)
    assert deadline.tzinfo is None


def test_the_deadline_is_the_clock_time_of_the_plan_also_when_the_departures_carry_a_time_zone() -> None:
    zoned = datetime.datetime(2026, 10, 25, 5, 30, tzinfo=UTC)
    assert smart_deadline(datetime.date(2026, 10, 25), zoned, None) == datetime.datetime(2026, 10, 25, 5, 30)


# --- the plan --------------------------------------------------------------------------------------------------------------


def test_smart_charges_to_the_max_level_in_the_cheapest_hours_before_seven() -> None:
    """At 21:30 with 40 %: tomorrow night (base 0.8) is cheaper than tonight (1.2). It fills to 90 % by 07:00, the buffer of
    2 hours means the last hour is 04:00, and nothing is booked in the hours before 07:00 that are dearer."""
    engine, result = _plan(21, settings=SMART)
    hours = _smart_hours(engine)
    assert hours and not [timestamp for timestamp in hours if timestamp.date() == DAY], hours
    assert all(timestamp.hour <= 4 for timestamp in hours if timestamp.date() <= TOMORROW), "the first departure is 07:00 tomorrow"
    assert sorted(timestamp.hour for timestamp in hours if timestamp.date() == TOMORROW) == [0, 1, 2, 3]  # 50 % less the little of today that is left to drive: four hours of 14 %
    # the level at 07:00: what is left after the day's driving (taken off the day's levels) and that driving
    assert engine.charging_plan[1]["battery_level_after_work_sum"] + engine.charging_plan[1]["offday_battery_level_needed"] == pytest.approx(90.0, abs=1.0)
    assert engine.charger_action == "stop", "the cheap hours are not now"
    assert not result.states["current_charging_rule"].startswith("⛔"), "Smart is a charging rule"


def test_smart_charges_now_in_the_hours_that_are_cheapest_and_limits_the_car_to_the_max_level() -> None:
    engine, result = _plan(3, settings=SMART)
    assert engine.charger_action == "charge"
    assert result.states["charging_limit"] == pytest.approx(90.0)
    assert {timestamp.hour for timestamp in _smart_hours(engine) if timestamp.date() == DAY} == {3, 4}, "05:00 and 06:00 are inside the buffer"


def test_after_the_seven_of_today_the_next_seven_is_the_departure() -> None:
    engine, _ = _plan(8, settings=SMART)
    hours = _smart_hours(engine)
    assert hours and not [timestamp for timestamp in hours if timestamp.date() == DAY]
    assert max(timestamp for timestamp in hours if timestamp.date() == TOMORROW).hour == 4


@pytest.mark.parametrize("buffer", [0, 1, 2, 3])
def test_the_buffer_before_the_departure_applies_to_seven_too(buffer: int) -> None:
    """The last hour is the one that ends `buffer` hours before 07:00, and it is used when the need is that large."""
    engine, _ = _plan(21, level=5.0, settings=SMART, options={"last_charging_hour_before_departure_buffer": buffer})
    tomorrow = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW and timestamp.hour <= 6]
    assert max(timestamp.hour for timestamp in tomorrow) == 6 - buffer


def test_nothing_is_booked_when_the_battery_is_at_the_max_level_already() -> None:
    engine, _ = _plan(21, level=90.0, settings={**SMART, "typical_daily_distance": 0.0})
    assert not _smart_hours(engine)


def test_an_earlier_work_departure_is_the_deadline() -> None:
    """The work plan leaves at 06:00 on Friday (earlier than 07:00): the last hour is 03:00 (buffer 2 hours)."""
    work = {"workplan_charging": True, "workday_friday": True, "workday_departure_friday": datetime.time(6), "workday_homecoming_friday": datetime.time(15), "workday_distance_needed_friday": 40.0}
    engine, _ = _plan(21, settings={**SMART, **work})
    friday = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW and timestamp.hour < 12]
    assert friday and max(timestamp.hour for timestamp in friday) <= 3


def test_a_later_work_departure_is_the_deadline_of_a_work_day() -> None:
    """The work plan leaves at 08:30: on a work day Smart charges to the work departure (not to 07:00), so the last hour is 06:00."""
    work = {"workplan_charging": True, "workday_friday": True, "workday_departure_friday": datetime.time(8, 30), "workday_homecoming_friday": datetime.time(15), "workday_distance_needed_friday": 40.0}
    engine, _ = _plan(21, level=5.0, settings={**SMART, **work})
    friday = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW and timestamp.hour < 12]
    assert friday and max(timestamp.hour for timestamp in friday) >= 5, "hours after 04:00 are used: the deadline is 08:30"


def test_an_earlier_trip_departure_is_the_deadline() -> None:
    trip = {"trip_date_time": _at(TOMORROW, 5, 30), "trip_homecoming_date_time": _at(TOMORROW + datetime.timedelta(days=2), 18), "trip_range_needed": 20.0}
    engine, _ = _plan(21, settings={**SMART, **trip})
    before_trip = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW and timestamp.hour < 12]
    assert before_trip and max(timestamp.hour for timestamp in before_trip) <= 2, before_trip  # 05:30 less 2 hours: 03:30, the hour before it is 02:00


def test_a_departure_that_is_not_on_the_hour_is_respected() -> None:
    """06:10 less 2 hours is 04:10: the last hour is the one before the hour that holds it, as for 06:00 (03:00)."""
    work = {"workplan_charging": True, "workday_friday": True, "workday_departure_friday": datetime.time(6, 10), "workday_homecoming_friday": datetime.time(15), "workday_distance_needed_friday": 40.0}
    engine, _ = _plan(21, settings={**SMART, **work})
    friday = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW and timestamp.hour < 12]
    assert friday and max(timestamp.hour for timestamp in friday) <= 3


def test_smart_does_not_book_a_notification_for_the_seven_it_chose_itself() -> None:
    """Level 5 % at 05:30: nothing can be reached before 07:00 and no shortfall is recorded for it."""
    engine, result = _plan(5, level=5.0, settings=SMART)
    assert all(engine.charging_plan[day]["departure_shortfall"] is None for day in range(8))
    assert not result.mobile_notifications


# --- the car is away ------------------------------------------------------------------------------------------------------


def test_nothing_is_booked_while_the_car_is_at_work() -> None:
    """Friday's cheapest hours (10-15) are the work day: Smart leaves them and charges where the car is at home."""
    work = {"workplan_charging": True, "workday_friday": True, "workday_departure_friday": datetime.time(7, 30), "workday_homecoming_friday": datetime.time(16), "workday_distance_needed_friday": 40.0}

    def cheap_work_hours(snap) -> None:
        _set_prices(snap, TOMORROW, lambda hour: 0.1 if 10 <= hour <= 15 else 1.0 + hour / 100)

    engine, _ = _plan(21, settings={**SMART, **work}, edit=cheap_work_hours)
    away = [timestamp for timestamp in charge_hours(engine) if _at(TOMORROW, 7, 30) <= timestamp < _at(TOMORROW, 16)]
    assert not away, away
    assert _smart_hours(engine)


def test_nothing_is_booked_while_the_car_is_on_a_trip() -> None:
    trip = {"trip_date_time": _at(TOMORROW, 8), "trip_homecoming_date_time": _at(TOMORROW + datetime.timedelta(days=2), 18), "trip_range_needed": 50.0}

    def cheap_saturday(snap) -> None:
        for row in snap.attributes["sensor.price"]["forecast"]:
            if datetime.datetime.fromisoformat(row["hour"]).date() == TOMORROW + datetime.timedelta(days=1):
                row["price"] = 0.05

    engine, _ = _plan(21, settings={**SMART, **trip}, edit=cheap_saturday)
    away = [timestamp for timestamp in charge_hours(engine) if _at(TOMORROW, 8) <= timestamp < _at(TOMORROW + datetime.timedelta(days=2), 18)]
    assert not away, away


def test_the_plan_does_not_charge_a_car_that_is_away_now() -> None:
    """03:30 is one of the cheap hours: a plugged in car charges, one that is away does not."""
    assert _plan(3, settings=SMART)[0].charger_action == "charge"
    engine, _ = _plan(3, settings=SMART, status="disconnected", port="off")
    assert engine.charger_action == "stop"


# --- the prices --------------------------------------------------------------------------------------------------------------


def _tomorrow_from_the_forecast(snap, *, night: float) -> None:
    """Before the prices of tomorrow are published (about 13:00): none in raw_tomorrow, the forecast has them."""
    attributes = snap.attributes["sensor.price"]
    forecast_rows = _price_rows(TOMORROW, 0.8)
    for row in forecast_rows:
        if datetime.datetime.fromisoformat(row["hour"]).hour <= 6:
            row["price"] = night
    attributes["raw_tomorrow"] = []
    attributes["tomorrow_valid"] = False
    attributes["forecast"] = forecast_rows + attributes["forecast"]


def test_smart_uses_the_price_forecast_for_tomorrow_before_the_prices_are_published() -> None:
    engine, _ = _plan(11, settings=SMART, edit=lambda snap: _tomorrow_from_the_forecast(snap, night=0.2))
    hours = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW]
    assert hours and max(timestamp.hour for timestamp in hours) <= 4
    assert all(engine.charge_hours[timestamp]["Price"] < 0.6 for timestamp in hours), "the forecast night is the cheap one"


def test_the_forecast_is_replaced_by_the_real_prices_when_they_come() -> None:
    now = _at(DAY, 11, 30)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    forecast_only = snapshot(now, settings=SMART, **PLUGGED_IN)
    _tomorrow_from_the_forecast(forecast_only, night=0.2)
    assert engine.run_job(forecast_only, engine.startup, {}).error is None
    assert engine.run_job(forecast_only, engine.charge_if_needed, True).error is None
    before = {timestamp: engine.charge_hours[timestamp]["Price"] for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW}
    assert before

    published = snapshot(_at(DAY, 13, 30), settings=SMART, **PLUGGED_IN)
    _set_prices(published, TOMORROW, lambda hour: 1.5 if hour <= 6 else 0.9 + hour / 100)  # the real night is not cheap
    assert engine.run_job(published, engine.price_update).error is None
    assert engine.run_job(published, engine.charge_if_needed, True).error is None
    after = {timestamp: engine.charge_hours[timestamp]["Price"] for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW}
    assert after
    assert all(price >= 0.9 for price in after.values()), after
    assert max(after.values()) > max(before.values())


def test_hours_without_a_price_are_never_planned() -> None:
    """No price for tomorrow and no forecast: the hours of tomorrow are priced from the price database or left out, never invented."""

    def none_tomorrow(snap) -> None:
        attributes = snap.attributes["sensor.price"]
        attributes["raw_tomorrow"] = []
        attributes["tomorrow_valid"] = False
        attributes["forecast"] = []

    engine, _ = _plan(11, settings=SMART, edit=none_tomorrow)
    known = engine.run_job(snapshot(_at(DAY, 11, 30), settings=SMART, **PLUGGED_IN), engine.get_grid_prices).value
    booked = _smart_hours(engine)
    assert all(timestamp in known for timestamp in booked), [timestamp for timestamp in booked if timestamp not in known]


def test_smart_plans_the_same_energy_on_quarter_hour_prices() -> None:
    def quarters(snap) -> None:
        prices = snap.attributes["sensor.price"]
        for key in ("raw_today", "raw_tomorrow"):
            prices[key] = _quarters(prices[key])

    hourly, _ = _plan(21, settings=SMART)
    quarter, _ = _plan(21, settings=SMART, edit=quarters)
    assert sum(quarter.charge_hours[timestamp]["kWh"] for timestamp in _smart_hours(quarter) if timestamp.date() == TOMORROW) == pytest.approx(
        sum(hourly.charge_hours[timestamp]["kWh"] for timestamp in _smart_hours(hourly) if timestamp.date() == TOMORROW), rel=0.05
    )
    assert all(timestamp.hour <= 4 and timestamp.minute in (0, 15, 30, 45) for timestamp in _smart_hours(quarter) if timestamp.date() == TOMORROW)


# --- the clock changes ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "day", [datetime.date(2026, 10, 24), datetime.date(2027, 3, 27)], ids=["the night the clock goes back", "the night it goes forward"]
)
def test_smart_charges_before_seven_on_the_night_the_clock_changes(day: datetime.date) -> None:
    engine, _ = _plan(21, day=day, settings=SMART)
    next_day = day + datetime.timedelta(days=1)
    hours = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == next_day and timestamp.hour < 12]
    assert hours and max(timestamp.hour for timestamp in hours) <= 4, hours


# --- the other methods --------------------------------------------------------------------------------------------------------


def test_the_other_methods_never_plan_smart_hours() -> None:
    for method in ("fremsynet", "weekly"):
        engine, _ = _plan(21, settings={"charging_method": method})
        assert not _smart_hours(engine), method


WORK_FRIDAY = {"workplan_charging": True, "workday_friday": True, "workday_departure_friday": datetime.time(7, 30), "workday_homecoming_friday": datetime.time(16), "workday_distance_needed_friday": 40.0}


def test_smart_and_the_work_plan_combine() -> None:
    """The work plan charges for the work day, Smart tops the battery up to the max level by 07:00."""
    engine, _ = _plan(21, settings={**SMART, **WORK_FRIDAY})
    assert _smart_hours(engine)
    assert engine.charging_plan[1]["battery_level_before_work_sum"] == pytest.approx(90.0, abs=1.0)
    assert any(engine.charge_hours[timestamp].get("first_workday_preparation") for timestamp in charge_hours(engine))


def test_a_work_day_is_driven_by_its_own_distance_not_also_the_typical_one() -> None:
    """Friday's 40 km is taken off once: the day is a work day, not also a day without work, so Saturday's charging refills
    Friday's 40 km (13 %) and not 90 km."""
    engine, _ = _plan(21, settings={**SMART, **WORK_FRIDAY, "typical_daily_distance": 50.0})
    friday = engine.charging_plan[1]
    assert friday["workday"] and not friday["offday"]
    assert friday["emoji"] != "🎯"
    saturday = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW + datetime.timedelta(days=1) and timestamp.hour < 12]
    assert sum(engine.charge_hours[timestamp]["battery_level"] for timestamp in saturday) == pytest.approx(friday["work_battery_level_needed"], abs=1.5)
    assert not [row for row in engine.planned_driving(engine.charging_plan, _at(DAY, 21, 30)) if row["spread"] and row["start"].date() == TOMORROW]


def test_the_evening_before_is_used_when_it_is_the_cheapest_time_before_the_next_departure() -> None:
    """Friday's 21:00-23:00 cost 0.05 and Saturday's night 0.90: Saturday's departure is charged for on Friday evening."""

    def cheap_friday_evening(snap) -> None:
        _set_prices(snap, TOMORROW, lambda hour: 0.05 if 21 <= hour <= 23 else 1.0 + hour / 100)
        for row in snap.attributes["sensor.price"]["forecast"]:
            hour = datetime.datetime.fromisoformat(row["hour"])
            if hour.date() == TOMORROW + datetime.timedelta(days=1) and hour.hour <= 6:
                row["price"] = 0.9

    engine, _ = _plan(21, settings=SMART, edit=cheap_friday_evening)
    friday_evening = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW and timestamp.hour >= 21]
    assert friday_evening, sorted(_smart_hours(engine))


def test_what_is_left_of_today_is_driven_not_the_whole_day() -> None:
    """At 21:30 the car stands at 90 %: only the last 2.5 hours of the day are left to drive, not 50 km."""
    engine, _ = _plan(21, level=90.0, settings={**SMART, "typical_daily_distance": 50.0})
    assert sum(engine.charge_hours[timestamp]["kWh"] for timestamp in _smart_hours(engine) if timestamp.date() == TOMORROW and timestamp.hour < 12) < 3.0


def test_a_departure_later_today_is_the_next_one_when_seven_has_passed() -> None:
    """10:30 and a trip at 15:00: Smart fills the battery before it (the last hour is 12:00 with the buffer of 2 hours)."""
    trip = {"trip_date_time": _at(DAY, 15), "trip_homecoming_date_time": _at(TOMORROW, 18), "trip_range_needed": 20.0}
    engine, _ = _plan(10, settings={**SMART, **trip})
    today = [timestamp for timestamp in _smart_hours(engine) if timestamp.date() == DAY]
    assert today and max(timestamp.hour for timestamp in today) <= 12


def test_the_deadline_with_a_time_to_start_from_leaves_out_the_departures_that_have_passed() -> None:
    work = _at(DAY, 8, 30)
    assert smart_deadline(DAY, work, None, after=_at(DAY, 7, 30)) == work
    assert smart_deadline(DAY, None, None, after=_at(DAY, 7, 30)) is None
    assert smart_deadline(DAY, work, None, after=_at(DAY, 6)) == work
    assert smart_deadline(DAY, None, None, after=_at(DAY, 6)) == _at(DAY, 7)
    assert smart_deadline(DAY, work, None, after=_at(DAY, 9)) is None


def test_smart_with_load_balancing_gets_less_power_and_uses_more_hours() -> None:
    free, _ = _plan(21, level=20.0, settings=SMART)
    limited, _ = _plan(21, level=20.0, settings=SMART, site={"live": [6.0, 6.0, 6.0], "hour_capacity": {}, "urgent_hours": 12.0})
    assert len(_smart_hours(limited)) >= len(_smart_hours(free))


@pytest.mark.parametrize(
    ("plugged", "buffer", "charges"), [((6, 5), 2, False), ((3, 30), 2, True), ((6, 5), 0, True)],
    ids=["plugged in inside the buffer", "plugged in before it", "no buffer"],
)
def test_the_seven_smart_chose_itself_does_not_make_a_car_plugged_in_late_charge_at_once(plugged: tuple, buffer: int, charges: bool) -> None:
    """A day without work, planned at 06:10 with the hours until 07:00 the dearest. Plugged in at 06:05 with a 2 hour buffer
    the car waits for the next departure; one plugged in at 03:30 goes on charging what is missing, as without a buffer."""
    def dear_morning(snap) -> None:
        _set_prices(snap, DAY, lambda h: 3.0 if h < 7 else 1.0)

    options = {"last_charging_hour_before_departure_buffer": buffer}
    engine, _ = _plan(6, 10, level=40.0, settings=SMART, options=options, edit=dear_morning)
    snap = snapshot(_at(DAY, 6, 10), level=40.0, settings=dict(SMART), status="awaiting_start", port="on")
    dear_morning(snap)

    def plug_in_and_plan() -> None:
        engine.economy_db["windows"] = [{"start": engine._economy_ts(_at(DAY, *plugged)), "end": None}]
        engine.charge_if_needed()  # not forced, like the plug-in's own run: the plug-in must be a change of the plan's input

    assert engine.run_job(snap, plug_in_and_plan).error is None
    assert (engine.charger_action == "charge") is charges, _smart_hours(engine)[:4]
