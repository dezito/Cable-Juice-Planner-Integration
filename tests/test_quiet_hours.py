"""Quiet hours (switch quiet_hours): nothing is planned or charged from the grid in them (engine/planner/hour_rules.py), and a
departure the car would not be ready for may use as few of them as it takes (quiet_hours_charge_when_needed)."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.control import readiness
from custom_components.cable_juice_planner.engine.planner.hour_rules import QUIET, HourRules, in_window, quiet_window

from .test_departure_readiness import NOT_READY, Car, _at, _workday
from .test_departure_totals import TRIP, WORK
from .engine_helpers import DAY, MAX_WATT, OPTIONS, PLUGGED_IN, TEXTS, TZ, _charger_amps, charge_hours, run, snapshot

TIME = datetime.time


def quiet(start: int | TIME, end: int | TIME, **settings) -> dict:
    start, end = (value if isinstance(value, TIME) else TIME(value) for value in (start, end))
    return {"quiet_hours": True, "quiet_hours_start": start, "quiet_hours_end": end, **settings}


def _hours(engine) -> set[tuple[datetime.date, int]]:
    return {(ts.date(), ts.hour) for ts in charge_hours(engine)}


# ---------------------------------------------------------------------- #
# the window
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (TIME(17), TIME(21), {17, 18, 19, 20}),
        (TIME(22), TIME(2), {22, 23, 0, 1}),  # over midnight
        (TIME(20), TIME(0), {20, 21, 22, 23}),
        (TIME(17, 30), TIME(19, 1), {17, 18, 19}),  # an hour the times only touch is quiet
        (TIME(17), TIME(17, 30), {17}),
        (TIME(17), TIME(17), set()),  # the same time is no quiet hours, never the whole day
        (TIME(17, 30), TIME(17, 10), set(range(24)) - {17}),  # nor when every hour is touched
        ("22:00:00", "06:00:00", {22, 23, 0, 1, 2, 3, 4, 5}),
        (None, TIME(6), set()),
        ("?", TIME(6), set()),
    ],
)
def test_the_quiet_hours_are_whole_clock_hours(start, end, expected: set[int]) -> None:
    window = quiet_window(True, start, end)
    assert {hour for hour in range(24) if in_window(window, hour)} == expected
    assert quiet_window(False, start, end) is None and quiet_window(None, start, end) is None


@pytest.mark.parametrize(
    ("day", "utc_hours", "expected"),
    [
        # 25/10 2026: 02 is there twice (00 and 01 UTC), and quiet both times
        (datetime.date(2026, 10, 25), range(-1, 4), [None, QUIET, QUIET, None, None]),
        # 29/3 2026: 02 is not there (01 UTC is 03)
        (datetime.date(2026, 3, 29), range(-1, 4), [None, None, None, None, None]),
    ],
)
def test_the_quiet_hours_follow_the_clock_over_a_change_of_it(day: datetime.date, utc_hours, expected: list) -> None:
    midnight = datetime.datetime.combine(day, TIME(0), tzinfo=datetime.UTC)
    rules = HourRules(TZ, midnight - datetime.timedelta(days=1), quiet_window(True, TIME(2), TIME(3)))
    assert [rules.at(midnight + datetime.timedelta(hours=hour, minutes=20)) for hour in utc_hours] == expected


# ---------------------------------------------------------------------- #
# the plan
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize("settings", [{"charging_method": "weekly"}, {"charging_method": "smart"}, _workday(TIME(8), 200.0)])
def test_switched_off_the_plan_is_the_one_without_quiet_hours(settings: dict) -> None:
    """The times alone change nothing, nor the switch with the same time twice."""
    plans = []
    for extra in ({}, {**quiet(0, 6), "quiet_hours": False}, quiet(5, 5)):
        engine, result = run(3, settings={**settings, **extra}, **PLUGGED_IN)
        plans.append((engine.charge_hours, engine.charging_plan, engine.charger_action, result.states["current_charging_rule"], result.attributes["overview"]))
    assert charge_hours(engine)
    assert plans[0] == plans[1] == plans[2]


@pytest.mark.parametrize(
    "settings",
    [
        {"charging_method": "weekly"},
        {"charging_method": "smart"},
        {"typical_daily_distance": 200.0},
        {**_workday(TIME(8), 200.0), "typical_daily_distance": 0.0},
        {"full_charge_recommended": True},
        {"cheap_grid_charging": True, "charging_method": "weekly"},
    ],
    ids=["weekly", "smart", "typical distance", "work plan", "full charge", "cheap"],
)
def test_no_rule_plans_in_the_quiet_hours(settings: dict) -> None:
    free, _ = run(3, settings=settings, **PLUGGED_IN)
    night = {(date, hour) for date, hour in _hours(free) if hour < 6}
    assert night, "the cheap night is where the plan charges without quiet hours"
    engine, _ = run(3, settings={**settings, **quiet(23, 6, quiet_hours_charge_when_needed=False)}, **PLUGGED_IN)
    assert _hours(engine) and not [hour for _, hour in _hours(engine) if hour >= 23 or hour < 6]


def test_a_charge_stops_when_the_quiet_hours_begin_and_starts_when_they_end() -> None:
    """Always charge has no plan at all: the live control asks the same rule."""
    car = Car(_at(16), settings={"charging_method": "always", **quiet(17, 21)}, **PLUGGED_IN)
    actions = []
    for moment in (_at(16, 55), _at(17, 0), _at(17, 5), _at(20, 55), _at(21, 0)):
        result = car.run(moment, car.engine.charge_if_needed, True)
        actions.append(car.engine.charger_action)
        if moment == _at(17, 5):
            assert result.states["current_charging_rule"] == "\U0001f515" + TEXTS["ui.charge_if_needed.quiet_hours"]
            assert _charger_amps(result) == [0, 0, 0]
    assert actions == ["charge", "stop", "stop", "stop", "charge"]


def test_a_low_battery_waits_for_the_quiet_hours_to_end() -> None:
    settings = {"charging_method": "weekly", "forced_charging_daily_battery_level": True}
    engine, _ = run(12, level=10, settings=settings, **PLUGGED_IN)
    assert engine.charger_action == "charge"
    engine, _ = run(12, level=10, settings={**settings, **quiet(12, 14)}, **PLUGGED_IN)
    assert engine.charger_action == "stop"


def test_manual_charging_is_above_the_quiet_hours() -> None:
    engine, result = run(12, settings={"charging_method": "weekly", "allow_manual_charging_now": True, **quiet(10, 14)}, **PLUGGED_IN)
    assert engine.charger_action == "charge" and result.states["charging_watts"] == MAX_WATT


# ---------------------------------------------------------------------- #
# a departure that needs them
# ---------------------------------------------------------------------- #


def _needed(when_needed: bool, km: float = 100.0, level: float = 20, window: tuple[int, int] = (0, 6)) -> Car:
    """At 23:30 the day before, a departure at 07:00 on DAY."""
    now = _at(23, 30, DAY - datetime.timedelta(days=1))
    settings = {"typical_daily_distance": 0.0, **_workday(TIME(7), km), **quiet(*window, quiet_hours_charge_when_needed=when_needed)}
    car = Car(now, settings=settings, level=level, **PLUGGED_IN)
    car.cron(now)
    return car


def test_a_departure_uses_as_few_quiet_hours_as_it_takes_the_cheapest_first() -> None:
    car = _needed(True)
    hours = charge_hours(car.engine)
    needed = [ts for ts in hours if ts.hour < 6]
    free = [ts for ts in hours if ts not in needed]
    # the hours that are open (23 the day before and 06) are used first, though they are dearer
    assert {ts.hour for ts in free} == {23, 6}
    # night prices rise by the hour: the cheapest are the first ones, and there are fewer than the six
    assert [ts.hour for ts in needed] == list(range(len(needed))) and 0 < len(needed) < 6
    assert all(car.engine.charge_hours[ts]["quiet_needed"] is True for ts in needed)
    assert not any("quiet_needed" in car.engine.charge_hours[ts] for ts in free)
    assert car.engine.charging_plan[1]["departure_shortfall"] is None and not car.titled(NOT_READY)
    # the live control charges in the quiet hour the plan took, and in no other
    car.run(_at(0), car.engine.charge_if_needed, True)
    assert car.engine.charger_action == "charge"
    car.run(_at(5), car.engine.charge_if_needed, True, level=80)
    assert car.engine.charger_action == "stop"


def test_kept_quiet_hours_leave_the_car_short_and_the_user_is_told_once() -> None:
    car = _needed(False)
    assert not [ts for ts in charge_hours(car.engine) if ts.hour < 6]
    shortfall = car.engine.charging_plan[1]["departure_shortfall"]
    assert shortfall["reason"] == readiness.REASON_QUIET and shortfall["missing"] > 0
    for moment in (_at(0), _at(1), _at(3), _at(5, 0), _at(6, 40)):
        car.cron(moment)
    [notice] = car.titled(NOT_READY)
    assert TEXTS["ui.notify_departure.reason_quiet_hours"] in notice["message"]


def test_a_departure_that_is_reached_without_them_uses_no_quiet_hours() -> None:
    car = _needed(True, km=60.0, level=40)
    assert charge_hours(car.engine) and not [ts for ts in charge_hours(car.engine) if ts.hour < 6]


def test_a_trip_uses_them_only_when_needed() -> None:
    now = _at(23, 30, DAY - datetime.timedelta(days=1))
    trip = {"typical_daily_distance": 0.0, "trip_date_time": _at(7, 0), "trip_homecoming_date_time": _at(20, 0), "trip_range_needed": 180.0}
    for when_needed in (True, False):
        car = Car(now, settings={**trip, **quiet(0, 6, quiet_hours_charge_when_needed=when_needed)}, level=20, **PLUGGED_IN)
        car.cron(now)
        used = [ts for ts in charge_hours(car.engine) if ts.date() == DAY and ts.hour < 6]
        assert bool(used) is when_needed


def _quiet_kwh(car: Car) -> float:
    return sum(value["kWh"] for value in (car.engine.charge_hours[ts] for ts in charge_hours(car.engine)) if value.get("quiet_needed"))


@pytest.mark.parametrize("limit", [10.0, 45.0])
def test_the_kwh_limit_goes_to_the_open_hours_first(limit: float) -> None:
    """The plan without the limit opens quiet hours for the whole need, and they are the cheapest: what is left of the limit still
    goes to the open hours, though they are dearer."""
    settings = {"typical_daily_distance": 0.0, **_workday(TIME(7), 200.0), **quiet(0, 4)}
    now = _at(23, 30, DAY - datetime.timedelta(days=1))
    free = Car(now, settings=settings, level=5, **PLUGGED_IN)
    free.cron(now)
    open_kwh = sum(free.engine.charge_hours[ts]["kWh"] for ts in charge_hours(free.engine)) - _quiet_kwh(free)
    assert _quiet_kwh(free) > 5.0 and 10.0 < open_kwh < 45.0
    car = Car(now, settings=settings, level=5, options={"max_kwh_per_charge": limit}, **PLUGGED_IN)
    car.cron(now)
    assert sum(car.engine.charge_hours[ts]["kWh"] for ts in charge_hours(car.engine)) == pytest.approx(limit, abs=0.1)
    assert _quiet_kwh(car) == pytest.approx(max(limit - open_kwh, 0.0), abs=0.1)


def test_the_kwh_limit_goes_to_the_open_hours_first_for_a_later_trip_on_the_charging_curve() -> None:
    """Saturday's trip needs far more than the max level, and only 15 and 09 are open between Friday's work and it. With the
    learned power the hours are booked in the order of the clock: the quiet ones between them must not take the limit from 09."""
    settings = {**WORK, **TRIP, "learn_soc_charge_power": True, "max_recommended_charge_limit_battery_level": 50.0, **quiet(16, 9)}
    car = Car(_at(12), settings=settings, level=50, options={"max_kwh_per_charge": 15.0}, **PLUGGED_IN)
    car.cron(_at(12))
    friday = datetime.datetime(2026, 10, 23, 15, 0)
    hours = {ts: car.engine.charge_hours[ts] for ts in charge_hours(car.engine) if friday <= ts < TRIP["trip_date_time"]}
    assert sum(value["kWh"] for value in hours.values()) == pytest.approx(15.0, abs=0.1)
    assert {ts.hour for ts in hours} == {15, 9}, hours


def test_only_the_departure_that_is_short_opens_them() -> None:
    """Thursday is short of hours, Friday has a whole evening and night."""
    now = _at(23, 30, DAY - datetime.timedelta(days=1))
    friday = {"workday_friday": True, "workday_departure_friday": TIME(7), "workday_distance_needed_friday": 100.0}
    car = Car(now, settings={"typical_daily_distance": 0.0, **_workday(TIME(7), 100.0), **friday, **quiet(0, 6)}, level=20, **PLUGGED_IN)
    car.cron(now)
    opened = [ts for ts in charge_hours(car.engine) if ts.hour < 6]
    assert opened and {ts.date() for ts in opened} == {DAY}
    assert [ts for ts in charge_hours(car.engine) if ts > _at(16)], "Friday is charged for in the open hours"
    assert [car.engine.charging_plan[day]["departure_shortfall"] for day in (1, 2)] == [None, None]


@pytest.mark.parametrize("when_needed", [True, False])
def test_a_trip_after_work_opens_the_hours_between_them(when_needed: bool) -> None:
    """Home at 15 or later, away again at 21: only the hours in between can give the trip what the work day used."""
    now = _at(5)
    settings = {
        "typical_daily_distance": 0.0, **_workday(TIME(7), 60.0), "workday_homecoming_thursday": TIME(15), "trip_date_time": _at(21, 0),
        "trip_homecoming_date_time": _at(23, 0), "trip_range_needed": 180.0, **quiet(16, 21, quiet_hours_charge_when_needed=when_needed),
    }
    car = Car(now, settings=settings, level=50, **PLUGGED_IN)
    car.cron(now)
    used = [ts for ts in charge_hours(car.engine) if 16 <= ts.hour < 21]
    assert bool(used) is when_needed, charge_hours(car.engine)
    shortfall = car.engine.charging_plan[0]["departure_shortfall"]
    if when_needed:
        assert shortfall is None and all(car.engine.charge_hours[ts]["quiet_needed"] is True for ts in used)
        assert {ts for ts in charge_hours(car.engine) if ts.hour == 15}, "the open hour is used first"
    else:
        assert (shortfall["kind"], shortfall["reason"]) == (readiness.TRIP, readiness.REASON_QUIET)


def test_a_rest_that_is_no_shortfall_opens_no_quiet_hour() -> None:
    """Under 2 % is rounding and never told as a shortfall: a quiet hour is not opened for it either."""
    opened = []
    for km in range(30, 46):
        car = _needed(True, km=float(km), level=20)
        opened.append(sum(value["battery_level"] for value in (car.engine.charge_hours[ts] for ts in charge_hours(car.engine)) if value.get("quiet_needed")))
        assert not car.titled(NOT_READY)
    assert opened[0] == 0.0 and opened[-1] > readiness.MIN_SHORTFALL_PERCENT, "the distances go over the edge"
    # (rounded to a tenth, as the shortfall is)
    assert not [percent for percent in opened if 0.0 < round(percent, 1) < readiness.MIN_SHORTFALL_PERCENT], opened


def _prices(monkeypatch: pytest.MonkeyPatch, price, minutes: tuple = (0,)) -> None:
    """The plan's prices are price(start), one for each of the minutes of an hour."""
    grid_prices = CJPEngine.get_grid_prices
    monkeypatch.setattr(CJPEngine, "get_grid_prices", lambda self, *args, **kwargs: {
        start.replace(minute=minute): price(start.replace(minute=minute)) for start in grid_prices(self, *args, **kwargs) for minute in minutes
    })


def test_a_rest_that_is_no_shortfall_opens_no_dear_quiet_hour_for_a_trip_above_the_max_level(monkeypatch: pytest.MonkeyPatch) -> None:
    """The trip needs 5 % above the max level, and the learned power gives 3 kWh an hour: 04 is the cheapest and leaves a rest of about
    1 %. That opens no second quiet hour, so the dear 03 does not take the place of 04 either."""
    _prices(monkeypatch, lambda start: {3: 2.0, 4: 0.5}.get(start.hour, 3.0))
    monkeypatch.setattr(CJPEngine, "planning_kw_capacity", lambda self, hour, start, end, kw: min(kw, 3.0))
    settings = {
        "typical_daily_distance": 0.0, "workplan_charging": False, "cheap_grid_charging": False, "learn_soc_charge_power": True,
        "max_recommended_charge_limit_battery_level": 80.0, "trip_date_time": _at(7, 0), "trip_homecoming_date_time": _at(20, 0),
        "trip_charge_procent": 85.0, **quiet(0, 7),
    }
    car = Car(_at(0, 5), settings=settings, level=80, **PLUGGED_IN)
    car.cron(_at(0, 5))
    booked = {ts.hour: car.engine.charge_hours[ts]["kWh"] for ts in charge_hours(car.engine) if ts < _at(7, 0)}
    assert booked == {4: pytest.approx(3.0, abs=0.05)}


def test_an_opened_quiet_hour_with_two_prices_is_charged_through_when_the_plan_is_made_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The quiet hour 03 has two prices, and the plan is made again in the middle of each half: it stays opened, for no more than the
    departure needs."""
    _prices(monkeypatch, lambda start: {(3, 0): 0.9, (3, 30): 0.5}.get((start.hour, start.minute), 3.0), (0, 30))
    settings = {"typical_daily_distance": 0.0, "cheap_grid_charging": False, **_workday(TIME(7), 60.0), **quiet(0, 6)}
    car = Car(_at(0, 5), settings=settings, level=23, **PLUGGED_IN)
    car.cron(_at(0, 5))
    opened = [ts for ts in charge_hours(car.engine) if ts < _at(6, 0)]
    assert opened == [_at(3, 0), _at(3, 30)] and all(car.engine.charge_hours[ts]["quiet_needed"] is True for ts in opened)
    for hour, minute, level, action in ((2, 55, 23, "stop"), (3, 0, 23, "charge"), (3, 10, 25.5, "charge"), (3, 30, 30, "charge"), (3, 40, 32, "charge"), (4, 0, 36.5, "stop")):
        car.cron(_at(hour, minute), level=level)
        assert car.engine.charger_action == action, (hour, minute, car.engine.charge_hours)
        assert {ts.hour for ts in charge_hours(car.engine) if ts < _at(6, 0)} <= {3}


# ---------------------------------------------------------------------- #
# the live control: the clock changes and the load balancing
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        # 02 is there twice (00 and 01 UTC), and quiet both times
        (datetime.date(2026, 10, 25), {23: "charge", 0: "stop", 1: "stop", 2: "charge"}),
        # 02 is not there: 01 is followed by 03, and nothing is quiet
        (datetime.date(2026, 3, 29), {0: "charge", 1: "charge", 2: "charge"}),
    ],
)
def test_the_charger_follows_the_clock_over_a_change_of_it(day: datetime.date, expected: dict) -> None:
    settings = {"charging_method": "always", **quiet(2, 3)}
    midnight = datetime.datetime.combine(day, TIME(0), tzinfo=datetime.UTC)
    moments = [midnight + datetime.timedelta(hours=hour - 24 if hour == 23 else hour, minutes=20) for hour in expected]
    local = [moment.astimezone(TZ).replace(tzinfo=None) for moment in moments]  # as the snapshot has it: naive, with its fold
    car = Car(local[0], settings=settings, **PLUGGED_IN)
    actions = []
    for now in local:
        car.run(now, car.engine.charge_if_needed, True)
        actions.append(car.engine.charger_action)
    assert actions == list(expected.values())


def test_the_load_balancing_holds_at_both_edges_of_the_quiet_hours() -> None:
    """Outside them the car gets what the house leaves, in them nothing, also when the house suddenly leaves more."""
    car = Car(_at(16), settings={"charging_method": "always", **quiet(17, 21)}, **PLUGGED_IN)
    seen = []
    for moment, amps in ((_at(16, 55), 10), (_at(17, 0), 10), (_at(17, 5), 16), (_at(20, 55), 16), (_at(21, 0), 8), (_at(21, 5), 0)):
        result = car.run(moment, car.engine.charge_if_needed, True, site={"live": [amps] * 3, "circuit_phases": None})
        seen.append((car.engine.charger_action, _charger_amps(result)))
    assert seen == [("charge", [10] * 3), ("stop", [0] * 3), ("stop", [0] * 3), ("stop", [0] * 3), ("charge", [8] * 3), ("stop", [0] * 3)]


# ---------------------------------------------------------------------- #
# the solar surplus
# ---------------------------------------------------------------------- #

SOLAR = {**OPTIONS, "production_entity_id": "sensor.solar"}


def _sun(monkeypatch: pytest.MonkeyPatch, reading: dict | None, options: dict | None = None, **settings):
    """At noon, with a measured sun (the reading of the curtailment test, None when one is missing or old)."""
    now = _at(12)
    engine = CJPEngine(const.build_config({**SOLAR, **(options or {})}), "cjp_test", TEXTS)
    kwargs = {"settings": {"charging_method": "weekly", "typical_daily_distance": 0.0, "solar_charging": True, **quiet(10, 14), **settings}, **PLUGGED_IN}
    assert engine.run_job(snapshot(now, **kwargs), engine.startup, {}).error is None
    monkeypatch.setattr(engine, "_curtailment_reading", lambda *args: reading)
    # what the normal rule makes of the same sun, with its allowance of grid power
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda *args, **kwargs: (3000.0, 3000.0))
    result = engine.run_job(snapshot(now, **kwargs), engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def test_the_sun_charges_in_a_quiet_hour_with_only_what_it_covers(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1600 W are left after the house: 6 A on one phase (1380 W), rounded down, though the normal rule would take 3000 W
    engine, result = _sun(monkeypatch, {"deficit": -1600.0, "draw": 0.0, "solar": 3000.0, "charging": 0.0})
    assert engine.charger_action == "charge" and _charger_amps(result) == [6, 0, 0]


@pytest.mark.parametrize(
    "reading", [None, {"deficit": -1300.0, "draw": 0.0, "solar": 3000.0, "charging": 0.0}], ids=["no reading", "less than the lowest step"]
)
def test_a_sun_that_does_not_cover_the_lowest_step_charges_nothing_in_a_quiet_hour(monkeypatch: pytest.MonkeyPatch, reading: dict | None) -> None:
    engine, result = _sun(monkeypatch, reading)
    assert engine.charger_action == "stop" and _charger_amps(result) == [0, 0, 0]
    # outside the quiet hours the normal rule charges with it
    engine, _ = _sun(monkeypatch, reading, quiet_hours=False)
    assert engine.charger_action == "charge"


def test_manual_charging_on_the_sun_is_as_outside_the_quiet_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = _sun(monkeypatch, None, allow_manual_charging_solar=True)
    assert engine.charger_action == "charge"


def test_without_solar_charging_the_sun_starts_nothing_in_a_quiet_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = _sun(monkeypatch, {"deficit": -5000.0, "draw": 0.0, "solar": 6000.0, "charging": 0.0}, solar_charging=False)
    assert engine.charger_action == "stop"


def test_the_curtailment_test_buys_nothing_in_a_quiet_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = _sun(monkeypatch, None, {"solar_export_limited": True})
    for window, blocked in ((quiet(10, 14), "quiet_hours"), (quiet(13, 14), None)):
        settings = {"charging_method": "weekly", "typical_daily_distance": 0.0, "solar_charging": True, **window}
        assert engine.run_job(snapshot(_at(12), settings=settings, **PLUGGED_IN), engine._curtailment_blocked).value == blocked
