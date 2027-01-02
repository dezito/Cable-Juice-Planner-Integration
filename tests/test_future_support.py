"""The helpers the future-charging rules share: where a booked charge is counted in the days' battery levels."""
from __future__ import annotations

import datetime
import re
from types import SimpleNamespace

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.utils.helpers import round_up

from .engine_helpers import DAY, OPTIONS, TEXTS
from .test_shadow_plan import SOLAR, SOLAR_NOW, _snap, _started, _with_the_sun
from .test_smart_charging import _plan, _set_prices

LEVEL_LISTS = ("battery_level_before_work", "battery_level_after_work", "battery_level_at_midnight")


def _days(count: int) -> dict:
    return {day: {key: [] for key in LEVEL_LISTS} for day in range(count)}


@pytest.mark.parametrize(
    ("day", "what_day", "midnight"),
    [
        (0, 0, [1]),  # today's charge for today
        (1, 0, [1, 1]),  # today's hours before work, booked for tomorrow: once in today's midnight level, not twice
        (2, 0, [1, 1, 1]),
        (1, 1, [1, 1]),  # tomorrow's hours before work: also in today's midnight level (the day before)
        (2, 1, [1, 1, 1]),
        (2, 2, [0, 1, 1]),
    ],
)
def test_a_charge_before_work_counts_once_in_each_midnight_level(day: int, what_day: int, midnight: list[int]) -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    ctx = SimpleNamespace(charging_plan=_days(3), sub_func_name="test")

    engine.add_charging_to_days(ctx, day, what_day, "battery_level_before_work", 5.0)

    booked = [ctx.charging_plan[i]["battery_level_at_midnight"] for i in range(len(midnight))]
    assert booked == [[5.0] * count for count in midnight]


def test_todays_hours_booked_for_tomorrow_count_once_and_leave_room_for_the_rest() -> None:
    """Thursday 00:30, work at 07:00 today and tomorrow. Today's level covers today, tomorrow's does not, and today's cheap
    night hours before work are booked for it, all it needs (and some for a later day). Today's level at midnight is then
    the level after today's work: nothing else changes it (no solar, no trip, no day off). Counted twice, the level looked
    full at the max recommended one, the rest was refused and tomorrow's departure was short."""
    work = {"workplan_charging": True, "typical_daily_distance": 0.0}
    for day, distance in (("thursday", 30.0), ("friday", 100.0)):
        work.update({
            f"workday_{day}": True,
            f"workday_departure_{day}": datetime.time(7),
            f"workday_homecoming_{day}": datetime.time(15),
            f"workday_distance_needed_{day}": distance,
        })

    def cheap_night(snap) -> None:
        _set_prices(snap, DAY, lambda hour: 0.05 if 1 <= hour < 6 else 2.0)

    engine, _ = _plan(0, 30, level=40.0, settings=work, edit=cheap_night)

    today = engine.charging_plan[0]
    booked_before_work = today["battery_level_before_work_sum"] - 40.0
    assert booked_before_work > 40.0, booked_before_work
    assert today["battery_level_at_midnight_sum"] == pytest.approx(today["battery_level_after_work_sum"])
    tomorrow = engine.charging_plan[1]
    assert tomorrow.get("departure_shortfall") is None, tomorrow["departure_shortfall"]
    assert tomorrow["battery_level_before_work_sum"] >= tomorrow["work_battery_level_needed"] + engine.get_min_daily_battery_level() - 0.5


# --- sun in the booked hours: the charger gives its full power, the sun a part of it, the grid only the rest ------------

SUN_HOUR = datetime.datetime.combine(DAY, datetime.time(11))


@pytest.mark.parametrize(
    ("hour_kwh", "start", "hours", "now", "expected"),
    [
        (3.0, SUN_HOUR, 1.0, 8, 3.0),
        (3.0, SUN_HOUR + datetime.timedelta(minutes=15), 0.25, 8, 0.75),  # a quarter of the hour's price periods
        (3.0, SUN_HOUR + datetime.timedelta(minutes=30), 0.5, 8, 1.5),  # a booking from the homecoming
        (2.0, SUN_HOUR + datetime.timedelta(minutes=30), 0.5, 11.5, 2.0),  # the current hour's forecast is what is left of it
        (0.0, SUN_HOUR, 1.0, 8, 0.0),
    ],
    ids=["a whole hour", "a quarter", "half", "the current hour", "no sun"],
)
def test_the_sun_of_a_price_period(hour_kwh: float, start: datetime.datetime, hours: float, now: float, expected: float, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.local_energy_prediction_db = {"solar_prediction_timestamps": {SUN_HOUR: hour_kwh}}
    monkeypatch.setattr(CJPEngine, "solar_charging_enabled", lambda self: True)
    monkeypatch.setattr(CJPEngine, "now", lambda self: datetime.datetime.combine(DAY, datetime.time(int(now), int(now % 1 * 60))))
    assert engine.period_solar_kwh(start, hours) == pytest.approx(expected)

    monkeypatch.setattr(CJPEngine, "solar_charging_enabled", lambda self: None)
    assert engine.period_solar_kwh(start, hours) == 0.0, "no solar charging: the grid gives it all"


def _sunny_midday(level: float, settings: dict, midday_price=lambda hour: 0.01) -> CJPEngine:
    """Saturday 01:30, a sunny week, the cheapest prices at midday when the sun shines. Every plan made this way is checked:
    no hour takes more from the grid than the charger gives in it less its sun."""
    def midday_cheap(snap) -> None:
        _with_the_sun(snap)
        snap.states["sensor.ev_battery_level"] = str(level)
        snap.states["sensor.ev_range"] = str(level * 4.5)
        for key in ("raw_today", "raw_tomorrow", "forecast"):
            for row in snap.attributes["sensor.price"][key]:
                hour = datetime.datetime.fromisoformat(row["hour"]).hour
                if 11 <= hour < 15:
                    row["price"] = midday_price(hour)

    engine, snap = _started({"solar_charging": True, **settings}, SOLAR, SOLAR_NOW, midday_cheap)
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    sun = engine.local_energy_prediction_db["solar_prediction_timestamps"]
    for timestamp, hour in engine.charge_hours.items():
        if isinstance(timestamp, datetime.datetime):
            room = engine.max_kwh_charging - sun.get(timestamp.replace(minute=0), 0.0)
            assert hour["kWh"] <= room + 0.01, (timestamp, hour["kWh"], room)
    return engine


@pytest.mark.parametrize(
    "settings",
    [{"charging_method": "smart"}, {"charging_method": "weekly"}, {},
     {"trip_date_time": datetime.datetime(2026, 10, 18, 18), "trip_homecoming_date_time": datetime.datetime(2026, 10, 18, 22), "trip_charge_procent": 100.0}],
    ids=["smart", "weekly", "fremsynet", "a trip above the max level"],
)
def test_a_sunny_hour_books_from_the_grid_only_what_the_sun_leaves(settings: dict) -> None:
    engine = _sunny_midday(20.0, {"typical_daily_distance": 100.0, **settings})
    sun = engine.local_energy_prediction_db["solar_prediction_timestamps"]
    sunny = [t for t in engine.charge_hours if isinstance(t, datetime.datetime) and sun.get(t.replace(minute=0), 0.0) > 0.5]
    assert sunny, "the scenario books sunny hours"
    # the days' own sun stays in the plan: it charges the car in those hours too
    for day in range(3):
        plan_day = engine.charging_plan[day]
        assert plan_day["solar_prediction_sum"] == pytest.approx(sum(x for x in plan_day["solar_prediction"][:2]), abs=0.01), day


def test_a_cheaper_sunny_hour_is_filled_before_a_dearer_one_is_used() -> None:
    """Rising prices over midday: no hour is left with room while a dearer one takes a rest."""
    engine = _sunny_midday(20.0, {"charging_method": "smart", "typical_daily_distance": 100.0}, midday_price=lambda hour: 0.01 * (hour - 10))
    sun = engine.local_energy_prediction_db["solar_prediction_timestamps"]
    today = sorted((hour["Price"], t, hour["kWh"]) for t, hour in engine.charge_hours.items()
                   if isinstance(t, datetime.datetime) and t.date() == SOLAR_NOW.date() and 11 <= t.hour < 15)
    assert len(today) > 1
    for _, timestamp, kwh in today[:-1]:
        assert kwh >= engine.max_kwh_charging - sun.get(timestamp, 0.0) - 1.0, (timestamp, kwh, today)


def test_a_departure_that_gets_its_charge_in_sunny_hours_the_day_before_is_covered() -> None:
    """Sunday is a work day, Saturday's cheap sunny midday is booked for it: Sunday's level before work covers the drive and
    the daily minimum."""
    work = {
        "workplan_charging": True, "typical_daily_distance": 0.0, "workday_sunday": True,
        "workday_departure_sunday": datetime.time(7), "workday_homecoming_sunday": datetime.time(16),
        "workday_distance_needed_sunday": 150.0,
    }
    engine = _sunny_midday(10.0, work)
    sunday = engine.charging_plan[1]
    needed = sunday["work_battery_level_needed"] + engine.get_min_daily_battery_level()
    assert sunday["departure_shortfall"] is None, sunday["departure_shortfall"]
    assert sum(sunday["battery_level_before_work"]) >= needed - 0.5


def test_smart_reaches_the_max_before_work_when_it_buys_in_sunny_hours_the_day_before() -> None:
    work = {
        "charging_method": "smart", "workplan_charging": True, "typical_daily_distance": 0.0, "workday_sunday": True,
        "workday_departure_sunday": datetime.time(7), "workday_homecoming_sunday": datetime.time(16),
        "workday_distance_needed_sunday": 100.0,
    }
    engine = _sunny_midday(10.0, work)
    sunday = engine.charging_plan[1]
    assert sum(sunday["battery_level_before_work"]) >= engine.get_max_recommended_charge_limit_battery_level() - 0.5


@pytest.mark.parametrize("why", ["no forecast", "inverter unavailable"])
def test_an_earlier_runs_sun_does_not_stay_when_a_run_finds_none(why: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The planner takes the hours' sun off the room for grid power, so it must be this run's."""
    engine = _sunny_midday(20.0, {"typical_daily_distance": 100.0})
    assert sum(engine.local_energy_prediction_db["solar_prediction_timestamps"].values()) > 5.0
    if why == "inverter unavailable":
        monkeypatch.setattr(CJPEngine, "inverter_available", lambda self, *args: False)
    snap = _snap(SOLAR_NOW, {"solar_charging": True, "typical_daily_distance": 100.0}, None)
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    assert sum(engine.local_energy_prediction_db["solar_prediction_timestamps"].values()) == 0.0


@pytest.mark.parametrize("home_battery", [False, True])
def test_the_hours_hold_exactly_the_sun_that_is_in_each_days_level(home_battery: bool) -> None:
    """Also on a work day: with a home battery the hours the car is away are forecast too, but they are in no level."""
    options = dict(SOLAR)
    if home_battery:
        options.update({"powerwall_watt_flow_entity_id": "sensor.home_battery_power", "powerwall_battery_level_entity_id": "sensor.home_battery_level"})

    def tweak(snap) -> None:
        _with_the_sun(snap)
        snap.states.update({"sensor.home_battery_power": "0", "sensor.home_battery_level": "100"})

    settings = {
        "solar_charging": True, "workplan_charging": True, "workday_sunday": True,
        "workday_departure_sunday": datetime.time(13), "workday_homecoming_sunday": datetime.time(18),
    }
    engine, snap = _started(settings, options, SOLAR_NOW, tweak)
    assert engine.is_powerwall_configured() is home_battery
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    hours = engine.local_energy_prediction_db["solar_prediction_timestamps"]
    assert sum(hours.values()) > 5.0
    for day in range(6):
        plan_day = engine.charging_plan[day]
        date = plan_day["start_of_day"].date()
        assert sum(kwh for hour, kwh in hours.items() if hour.date() == date) == pytest.approx(plan_day["solar_kwh_prediction"][0], abs=0.02), day


def _sun_engine(monkeypatch: pytest.MonkeyPatch, hour_kwh: float) -> CJPEngine:
    """08:00, `hour_kwh` of sun at 11:00, 11.04 kW charger, hourly prices."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.local_energy_prediction_db = {"solar_prediction_timestamps": {SUN_HOUR: hour_kwh}}
    monkeypatch.setattr(CJPEngine, "solar_charging_enabled", lambda self: True)
    monkeypatch.setattr(CJPEngine, "now", lambda self: datetime.datetime.combine(DAY, datetime.time(8)))
    monkeypatch.setattr(CJPEngine, "price_period_end", lambda self, timestamp: SUN_HOUR + datetime.timedelta(hours=1))
    monkeypatch.setattr(CJPEngine, "hour_kwh_capacity", lambda self, timestamp: 11.04)
    return engine


@pytest.mark.parametrize(
    ("sun", "kwh", "minutes"),
    [(0.0, 5.52, 30), (3.04, 4.0, 30), (3.04, 8.0, 60), (2.137, 8.9, 60), (20.0, 1.0, 60)],
    ids=["no sun", "half of what the sun leaves", "all of it", "all of it, rounded", "more sun than the charger takes"],
)
def test_the_end_of_a_booking_beside_the_sun(sun: float, kwh: float, minutes: int, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _sun_engine(monkeypatch, sun)
    assert engine.charge_plan_end(SUN_HOUR, kwh) == pytest.approx(SUN_HOUR + datetime.timedelta(minutes=minutes), abs=datetime.timedelta(seconds=1))


def test_the_room_for_grid_power_beside_the_sun(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _sun_engine(monkeypatch, 3.04)
    assert engine.period_charge_capacity(SUN_HOUR) == pytest.approx((8.0, 11.04))
    assert engine.period_charge_capacity(SUN_HOUR, 50.0) == pytest.approx((8.0, 11.04))
    # up to a departure half way: half of the charger and half of the sun
    assert engine.period_charge_capacity(SUN_HOUR, until=SUN_HOUR + datetime.timedelta(minutes=30))[0] == pytest.approx(4.0)
    engine.local_energy_prediction_db["solar_prediction_timestamps"][SUN_HOUR] = 20.0
    assert engine.period_kwh_capacity(SUN_HOUR) == 0.0


@pytest.mark.parametrize("near_the_max", [False, True], ids=["room", "near the max level"])
def test_the_charge_limit_of_a_planned_sunny_hour_covers_the_sun_but_not_past_the_max(near_the_max: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """The booked level is the grid's. A limit of the level plus that alone would stop the car when the sun and a part of the
    grid had filled it. The sun lifts the limit no higher than the max recommended level."""
    now = datetime.datetime.combine(SOLAR_NOW.date(), datetime.time(11, 0))
    plan = CJPEngine.cheap_grid_charge_hours
    seen: dict = {}

    def low_plan_top(self, *args, **kwargs):
        result = plan(self, *args, **kwargs)
        if self.charge_hours:
            self.charge_hours["max_charging_level_today"] = 0.0  # the day's planned top is below this hour's own level
            self.range_to_battery_level = lambda *a, **k: 0.0  # and the daily level too
            if near_the_max:  # a max level 1 % above the level and the grid's part
                top = 40.0 + self.charge_hours[now]["battery_level"] + 1.0
                self.get_max_recommended_charge_limit_battery_level = lambda *a, **k: top
        return result

    def tweak(snap) -> None:
        _with_the_sun(snap)
        snap.states.update({"sensor.charger_status": "awaiting_start", "binary_sensor.ev_charge_port": "on",
                            "sensor.ev_battery_level": "40", "sensor.ev_range": "180"})
        for row in snap.attributes["sensor.price"]["raw_today"]:
            if datetime.datetime.fromisoformat(row["hour"]).hour == 11:
                row["price"] = 0.01

    monkeypatch.setattr(CJPEngine, "cheap_grid_charge_hours", low_plan_top)
    engine, snap = _started({"solar_charging": True, "typical_daily_distance": 100.0}, SOLAR, now, tweak)

    def run() -> None:
        engine.charge_if_needed(True)
        booked = engine.charge_hours[now]
        sun = engine.kwh_to_percentage(engine.period_solar_kwh(now, 1.0), include_charging_loss=True)
        seen.update(grid=booked["battery_level"], sun=sun)

    result = engine.run_job(snap, run)
    assert result.error is None, result.error
    assert engine.charger_action == "charge" and seen["sun"] > 1.0, seen
    limit = result.states["charging_limit"]
    if near_the_max:
        assert 40.0 + seen["grid"] <= limit <= round_up(40.0 + seen["grid"] + 1.0), (limit, seen)
    else:
        assert limit >= 40.0 + seen["grid"] + seen["sun"] - 0.01, (limit, seen)


# --- a trip day: the sun before the departure and the sun after the homecoming ------------------------------------------

def _saturday(level: float, settings: dict) -> tuple:
    """(engine, result) of a plan made Saturday 01:30 in a sunny week."""
    def tweak(snap) -> None:
        _with_the_sun(snap)
        snap.states["sensor.ev_battery_level"] = str(level)
        snap.states["sensor.ev_range"] = str(level * 4.5)

    engine, snap = _started(settings, SOLAR, SOLAR_NOW, tweak)
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    return engine, result


def _trip(level: float, departure: int, homecoming: int, target: float = 90.0, solar: bool = True, more: dict | None = None) -> tuple:
    """Saturday 01:30, sunny (the sun hours are 09-17, none while the car is away), a trip the same day."""
    saturday = SOLAR_NOW.date()
    settings = {
        "solar_charging": solar, "typical_daily_distance": 0.0, "trip_charge_procent": target,
        "trip_date_time": datetime.datetime.combine(saturday, datetime.time(departure)),
        "trip_homecoming_date_time": datetime.datetime.combine(saturday, datetime.time(homecoming)),
        **(more or {}),
    }
    return _saturday(level, settings)


def _trip_day(level: float, departure: int, homecoming: int, target: float = 90.0, solar: bool = True, more: dict | None = None) -> CJPEngine:
    return _trip(level, departure, homecoming, target, solar, more)[0]


def _booked_today(engine: CJPEngine, key: str) -> float:
    return sum(hour[key] for timestamp, hour in engine.charge_hours.items()
               if isinstance(timestamp, datetime.datetime) and timestamp.date() == SOLAR_NOW.date())


@pytest.mark.parametrize("departure", [8, 11], ids=["08:00", "11:00"])
def test_sun_that_comes_after_a_trip_does_not_take_room_from_the_charge_before_it(departure: int) -> None:
    """From 35 % to 90 % before a trip home again at 12:00: all the day's sun is after it. The car is charged to the target
    from the grid, as without solar charging, and no shortfall is told."""
    engine = _trip_day(35.0, departure, 12)
    assert engine.charging_plan[0].get("departure_shortfall") is None, engine.charging_plan[0]["departure_shortfall"]
    assert 35.0 + _booked_today(engine, "battery_level") >= 90.0 - 0.5
    assert _booked_today(engine, "kWh") == pytest.approx(_booked_today(_trip_day(35.0, departure, 12, solar=False), "kWh"), abs=0.3)


def test_sun_before_a_trip_counts_towards_it_and_is_not_told_as_missing() -> None:
    """A trip at 17:00: the sun of 09-14 charges the car first, the grid gives the rest, and nothing is missing."""
    engine = _trip_day(35.0, 17, 22)
    assert engine.charging_plan[0].get("departure_shortfall") is None, engine.charging_plan[0]["departure_shortfall"]
    booked = _booked_today(engine, "battery_level")
    sun = engine.charging_plan[0]["solar_prediction_sum"]
    assert sun > 5.0
    assert 35.0 + booked + sun >= 90.0 - 0.5, (booked, sun)
    assert _booked_today(engine, "kWh") == pytest.approx(29.6, abs=0.5)


def test_the_sun_after_a_trip_fills_no_higher_than_the_max_level() -> None:
    """From 88 %, a short trip in the early morning, then a sunny day: the next day does not start above the max level."""
    engine = _trip_day(88.0, 6, 7, target=35.0)
    top = engine.get_max_recommended_charge_limit_battery_level()
    today = engine.charging_plan[0]
    assert today["battery_level_at_midnight_sum"] <= top + 0.05, today["battery_level_at_midnight"]
    assert today["battery_level_at_midnight_sum"] >= top - 6.0, "the sun after the trip does fill the car"
    assert today["solar_prediction_sum"] >= 0.0


def test_a_trip_below_the_max_level_is_charged_from_the_grid_whatever_the_sun_brings() -> None:
    """A trip to 60 % at 17:00, below the max level: there is room for the sun on top, so the trip does not depend on it."""
    engine = _trip_day(35.0, 17, 22, target=60.0)
    assert engine.charging_plan[0].get("departure_shortfall") is None
    assert 35.0 + _booked_today(engine, "battery_level") >= 60.0 - 0.5


def test_smart_leaves_room_for_the_sun_that_will_not_fit_after_a_trip() -> None:
    """A short trip at 06:00 and a sunny day after it: Smart does not fill up before the trip with what the sun would give."""
    engine = _trip_day(50.0, 6, 7, target=35.0, more={"charging_method": "smart", "max_recommended_charge_limit_battery_level": 80.0})
    today = engine.charging_plan[0]
    assert 50.0 + _booked_today(engine, "battery_level") >= 35.0
    assert today["solar_prediction"][0] - today["solar_prediction_sum"] < 0.5, today["solar_prediction"]


@pytest.mark.parametrize(
    ("hours", "departure", "share"),
    [({}, 12, 1.0), ({10: 3.0, 12: 1.0}, 12, 0.25), ({9: 3.0, 10: 1.0}, 12, 0.0), ({13: 2.0}, 12, 1.0)],
    ids=["no hourly sun: never before the departure", "the departure's own hour counts after", "all before", "all after"],
)
def test_the_part_of_a_days_sun_from_the_departure_on(hours: dict, departure: int, share: float) -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.local_energy_prediction_db = {"solar_prediction_timestamps": {datetime.datetime.combine(DAY, datetime.time(h)): kwh for h, kwh in hours.items()}}
    plan_day = {"start_of_day": datetime.datetime.combine(DAY, datetime.time(0)), "trip_goto": datetime.datetime.combine(DAY, datetime.time(departure))}
    assert engine.sun_share_after_departure(plan_day, plan_day["trip_goto"]) == pytest.approx(share)


@pytest.mark.parametrize(("hour", "top"), [({"battery_level": 5.0}, 90.0), ({"battery_level": 5.0, "trip": True}, 95.0),
                                           ({"battery_level": 5.0, "battery_health": True}, 100.0)], ids=["a plain hour", "a trip's hour", "full charge"])
def test_how_high_the_sun_may_lift_a_planned_hours_level(hour: dict, top: float, monkeypatch: pytest.MonkeyPatch) -> None:
    """From 88 % with 5 % from the grid and plenty of sun. A trip planned some days ahead does not raise a plain hour."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    monkeypatch.setattr(CJPEngine, "battery_level", lambda self: 88.0)
    monkeypatch.setattr(CJPEngine, "get_max_recommended_charge_limit_battery_level", lambda self: 90.0)
    monkeypatch.setattr(CJPEngine, "get_trip_target_level", lambda self: 100.0)
    monkeypatch.setattr(CJPEngine, "price_period_end", lambda self, t: SUN_HOUR + datetime.timedelta(hours=1))
    monkeypatch.setattr(CJPEngine, "charge_plan_start", lambda self, t: SUN_HOUR)
    monkeypatch.setattr(CJPEngine, "period_solar_kwh", lambda self, t, hours: 20.0)
    engine.charge_hours = {"max_charging_level_today": 95.0}
    assert engine.planned_hour_level(SUN_HOUR, hour) == pytest.approx(max(top, 93.0))


# --- what the departure plan and the battery graph show, and a work day with much sun after the homecoming ----------------

def _first_row_levels(result) -> tuple:
    """The departure plan's "level at the departure - level after the drive" of its first row."""
    return tuple(int(level) for level in re.search(r"📉(\d+)-(\d+)%", result.attributes["overview"]["overview"]).groups())


def _graph_today(result) -> dict:
    flow = result.attributes["current_charging_rule"]["battery_forecast"]
    return {point["time"][11:16]: point["battery_level"] for point in flow if point["time"].startswith(SOLAR_NOW.date().isoformat())}


@pytest.mark.parametrize(("target", "expected"), [(90.0, (90, 25)), (60.0, (77, 42))], ids=["to the max level", "below the max level"])
def test_the_departure_plan_shows_the_level_with_the_sun_that_has_come_by_an_evening_trip(target: float, expected: tuple) -> None:
    _, result = _trip(35.0, 17, 22, target)
    assert _first_row_levels(result) == expected


@pytest.mark.parametrize(("target", "at_departure"), [(90.0, 90.0), (60.0, 77.4)], ids=["to the max level", "below the max level"])
def test_the_battery_graph_places_the_sun_in_its_forecast_hours(target: float, at_departure: float) -> None:
    """The sun hours are 09-14: flat until 09:00, all of it there by 14:00, the same level at the departure as the row."""
    _, result = _trip(35.0, 17, 22, target)
    graph = _graph_today(result)
    assert graph["09:00"] == pytest.approx(graph["08:00"], abs=0.1)
    assert graph["14:00"] == pytest.approx(at_departure, abs=0.2)
    assert graph["17:00"] == pytest.approx(at_departure, abs=0.2)


def test_the_battery_graph_has_no_sun_before_a_morning_trip_that_comes_after_it() -> None:
    engine, result = _trip(35.0, 11, 12)
    graph = _graph_today(result)
    top = engine.get_max_recommended_charge_limit_battery_level()
    assert max(level for time, level in graph.items() if time <= "11:00") <= top + 0.05, graph
    assert graph["11:00"] == pytest.approx(top, abs=0.2)
    assert graph["17:00"] > graph["12:00"] + 10.0, "the sun after the homecoming"
    assert _first_row_levels(result) == (90, 25)


def _sunny_work_day(solar: bool, more: dict | None = None) -> tuple:
    """Saturday work 07-09 with 45 km, a daily minimum of 75 %: 90 % is needed at 07:00, and the sun after 09:00 is more than
    the room the drive makes under the max level."""
    return _saturday(50.0, {
        "solar_charging": solar, "workplan_charging": True, "typical_daily_distance": 0.0, "workday_saturday": True,
        "workday_departure_saturday": datetime.time(7), "workday_homecoming_saturday": datetime.time(9),
        "workday_distance_needed_saturday": 45.0, "min_daily_battery_level": 75.0, **(more or {}),
    })


def _booked_before_seven(engine: CJPEngine) -> dict:
    return {timestamp: hour["kWh"] for timestamp, hour in engine.charge_hours.items()
            if isinstance(timestamp, datetime.datetime) and timestamp < datetime.datetime.combine(SOLAR_NOW.date(), datetime.time(7))}


@pytest.mark.parametrize("method", ["fremsynet", "smart"])
def test_sun_after_work_does_not_take_room_from_the_charge_before_it(method: str) -> None:
    engine, _ = _sunny_work_day(True, {"charging_method": method})
    today = engine.charging_plan[0]
    assert today.get("departure_shortfall") is None, today["departure_shortfall"]
    assert sum(today["battery_level_before_work"]) >= 90.0 - 0.5
    assert today["battery_level_at_midnight_sum"] <= engine.get_max_recommended_charge_limit_battery_level() + 0.05
    without, _ = _sunny_work_day(False, {"charging_method": method})
    assert _booked_before_seven(engine) == pytest.approx(_booked_before_seven(without), abs=0.05)


def test_sun_between_work_and_a_trip_does_not_take_room_from_the_charge_before_work() -> None:
    """Work 07-09, a trip at 17: the work day's part is charged before work, as without solar, and no shortfall is told."""
    trip = {
        "trip_date_time": datetime.datetime.combine(SOLAR_NOW.date(), datetime.time(17)),
        "trip_homecoming_date_time": datetime.datetime.combine(SOLAR_NOW.date(), datetime.time(22)), "trip_charge_procent": 80.0,
    }
    engine, _ = _sunny_work_day(True, trip)
    today = engine.charging_plan[0]
    assert today["workday"] and today["trip"] and today["sun_departure"] == today["trip_goto"]
    assert today.get("departure_shortfall") is None, today["departure_shortfall"]
    assert sum(today["battery_level_before_work"]) >= 90.0 - 0.5
    without, _ = _sunny_work_day(False, trip)
    assert _booked_before_seven(engine) == pytest.approx(_booked_before_seven(without), abs=0.05)
    assert sum(today["solar_prediction"]) == pytest.approx(15.0, abs=0.3), "the sun between fills up to the max level"


def test_the_value_of_the_sun_goes_with_the_kwh_the_full_battery_cannot_take() -> None:
    engine, _ = _sunny_work_day(True)
    today = engine.charging_plan[0]
    kwh, cost = today["solar_kwh_prediction"], today["solar_cost_prediction"]
    assert len(kwh) > 1 and kwh[-1] < 0.0, "the scenario cuts sun that does not fit"
    assert sum(cost) / sum(kwh) == pytest.approx(cost[0] / kwh[0], rel=0.01)


def test_sun_after_work_leaves_the_room_for_the_recommended_full_charge(monkeypatch: pytest.MonkeyPatch) -> None:
    """The level the other rules see is no higher than the max recommended: the full charge still has its room."""
    seen = []
    original = CJPEngine.unscheduled_planner

    def spy(self, ctx, day):
        if day == 0:
            seen.append(sum(ctx.charging_plan[day]["battery_level_at_midnight"]))
        return original(self, ctx, day)

    monkeypatch.setattr(CJPEngine, "unscheduled_planner", spy)
    engine, _ = _sunny_work_day(True)
    top = engine.get_max_recommended_charge_limit_battery_level()
    assert seen and max(seen) <= top + 0.05, (seen, top)


def test_a_late_shift_shows_no_level_above_the_max_before_the_departure() -> None:
    """Work 20-23 from a level close to the max: the sun of the day does not fit before the departure."""
    engine, result = _saturday(85.0, {
        "solar_charging": True, "workplan_charging": True, "typical_daily_distance": 0.0, "workday_saturday": True,
        "workday_departure_saturday": datetime.time(20), "workday_homecoming_saturday": datetime.time(23),
        "workday_distance_needed_saturday": 45.0,
    })
    top = engine.get_max_recommended_charge_limit_battery_level()
    assert sum(engine.charging_plan[0]["solar_prediction"]) > top - 85.0, "the scenario has more sun than room"
    assert _first_row_levels(result)[0] <= top
    assert max(level for time, level in _graph_today(result).items() if time <= "20:00") <= top + 0.05


def test_the_graph_puts_the_sun_after_work_in_the_hours_at_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """In the last hours before the departure the forecast holds the hours at work too: the graph does not charge then."""
    def at(hour: int) -> datetime.datetime:
        return datetime.datetime.combine(DAY, datetime.time(hour))

    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.local_energy_prediction_db = {"solar_prediction_timestamps": {at(10): 5.0, at(17): 5.0}}
    monkeypatch.setattr(CJPEngine, "solar_charging_enabled", lambda self: True)
    monkeypatch.setattr(CJPEngine, "battery_level", lambda self: 50.0)
    plan = {0: {"start_of_day": at(0), "end_of_day": at(23), "solar_prediction": [20.0], "sun_departure": at(7), "sun_before_departure": 0.0}}
    driving = [{"start": at(7), "end": at(16), "km": 0.0, "battery_level": 0.0, "away": False, "spread": False}]
    flow = {point["time"][11:16]: point["battery_level"] for point in engine.battery_forecast_flow(plan, {}, at(5), driving)}
    assert flow["16:00"] == 50.0 and flow["18:00"] == 70.0, flow


def test_the_recommended_full_charge_stays_in_the_level_after_a_sunny_work_day() -> None:
    """A full charge due tomorrow, a work day with much sun after it: full at the departure, and after the drive the sun fills
    no higher than the max level."""
    engine, _ = _saturday(50.0, {
        "solar_charging": True, "workplan_charging": True, "typical_daily_distance": 0.0, "full_charge_recommended": 7.0,
        "workday_sunday": True, "workday_departure_sunday": datetime.time(7), "workday_homecoming_sunday": datetime.time(9),
        "workday_distance_needed_sunday": 45.0, "min_daily_battery_level": 75.0,
    })
    tomorrow = engine.charging_plan[1]
    full = sum(hour["battery_level"] for t, hour in engine.charge_hours.items()
               if isinstance(t, datetime.datetime) and hour.get("battery_health"))
    assert full > 5.0, engine.charge_hours
    assert tomorrow["battery_level_before_work_sum"] == pytest.approx(100.0, abs=0.5), tomorrow["battery_level_before_work"]
    top = engine.get_max_recommended_charge_limit_battery_level()
    assert tomorrow["battery_level_at_midnight_sum"] == pytest.approx(top, abs=0.5), tomorrow["battery_level_at_midnight"]


def test_the_sun_of_a_late_shift_that_does_not_fit_at_the_departure_is_not_in_the_next_days() -> None:
    """85 %, work 20-23 using 15 %, a sunny day: the sun fills to the 90 % max, so the car is home with 75 %, in the plan as in
    the graph."""
    engine, result = _saturday(85.0, {
        "solar_charging": True, "workplan_charging": True, "typical_daily_distance": 0.0, "workday_saturday": True,
        "workday_departure_saturday": datetime.time(20), "workday_homecoming_saturday": datetime.time(23),
        "workday_distance_needed_saturday": 45.0,
    })
    today = engine.charging_plan[0]
    assert today["battery_level_at_midnight_sum"] == pytest.approx(75.0, abs=0.2), today["battery_level_at_midnight"]
    assert _graph_today(result)["23:00"] == pytest.approx(75.0, abs=0.2)
    assert today["sun_before_departure"] == pytest.approx(5.0, abs=0.2) and today["solar_prediction_sum"] == pytest.approx(5.0, abs=0.2)


def test_sun_the_battery_cannot_take_loses_its_kwh_and_value_by_the_same_share() -> None:
    """A week of sun and a car that is full most of it: what is left of a day's sun is worth per kWh what the day's sun was,
    and a day with nothing left has no value either."""
    engine, _ = _sunny_work_day(True)
    cut = 0
    for day in range(8):
        pct, kwh, cost = (engine.charging_plan[day][key] for key in ("solar_prediction", "solar_kwh_prediction", "solar_cost_prediction"))
        if sum(kwh) <= 0.01:
            assert sum(kwh) >= -0.01 and sum(cost) == pytest.approx(0.0, abs=0.02), (day, kwh, cost)
        else:
            assert sum(cost) / sum(kwh) == pytest.approx(cost[0] / kwh[0], rel=0.01), (day, kwh, cost)
            assert sum(kwh) / sum(pct) == pytest.approx(kwh[0] / pct[0], rel=0.01), (day, kwh, pct)
        cut += len(kwh) > 1
    assert cut >= 3, "the scenario cuts several days"


def test_cut_solar_never_leaves_less_than_no_sun() -> None:
    """A car above the max level: the level is brought down by more than the day's sun, the sun itself ends at nothing."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    day = {"solar_prediction": [10.0], "solar_kwh_prediction": [8.0], "solar_cost_prediction": [12.0]}
    engine.cut_solar(day, -15.0)
    assert (sum(day["solar_prediction"]), sum(day["solar_kwh_prediction"]), sum(day["solar_cost_prediction"])) == (-5.0, 0.0, 0.0)
    engine.cut_solar(day, -2.0)
    assert (sum(day["solar_kwh_prediction"]), sum(day["solar_cost_prediction"])) == (0.0, 0.0)


def test_a_later_departure_is_not_charged_before_a_late_shift_that_the_sun_fills_the_car_for() -> None:
    """Saturday's late shift starts with the car full of sun, Sunday needs a charge. The hours before Saturday's shift are by far
    the cheapest, but a charge there only takes the sun's place: it is booked after the shift."""
    def cheap_before_the_shift(snap) -> None:
        _with_the_sun(snap)
        snap.states["sensor.ev_battery_level"] = "85"
        snap.states["sensor.ev_range"] = str(85 * 4.5)
        for key in ("raw_today", "raw_tomorrow", "forecast"):
            for row in snap.attributes["sensor.price"][key]:
                at = datetime.datetime.fromisoformat(row["hour"])
                if at.date() == SOLAR_NOW.date() and at.hour < 6:
                    row["price"] = 0.01

    settings = {
        "solar_charging": True, "workplan_charging": True, "typical_daily_distance": 0.0, "workday_saturday": True,
        "workday_departure_saturday": datetime.time(20), "workday_homecoming_saturday": datetime.time(23),
        "workday_distance_needed_saturday": 45.0, "workday_sunday": True, "workday_departure_sunday": datetime.time(7),
        "workday_homecoming_sunday": datetime.time(9), "workday_distance_needed_sunday": 150.0,
    }
    engine, snap = _started(settings, SOLAR, SOLAR_NOW, cheap_before_the_shift)
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    sunday = engine.charging_plan[1]
    assert sunday["work_battery_level_needed"] + engine.get_min_daily_battery_level() > 75.0, "the scenario needs a charge"
    assert sunday.get("departure_shortfall") is None, sunday["departure_shortfall"]
    departure = datetime.datetime.combine(SOLAR_NOW.date(), datetime.time(20))
    booked = [t for t in engine.charge_hours if isinstance(t, datetime.datetime)]
    assert booked and min(booked) >= departure, engine.charge_hours


def _late_shift(level: float, more: dict | None = None, price=None) -> tuple:
    """Saturday work 20-23 with 45 km (15 %) and a daily minimum of 75 %: 90 %, the max level, is needed at 20:00."""
    return _saturday(level, {
        "solar_charging": True, "workplan_charging": True, "typical_daily_distance": 0.0, "workday_saturday": True,
        "workday_departure_saturday": datetime.time(20), "workday_homecoming_saturday": datetime.time(23),
        "workday_distance_needed_saturday": 45.0, "min_daily_battery_level": 75.0, **(more or {}),
    })


@pytest.mark.parametrize("method", ["fremsynet", "smart"])
def test_a_late_shift_counts_on_the_sun_the_max_level_leaves_no_room_for_beside_the_grid(method: str) -> None:
    """The need is the max level: the grid buys what the sun does not give before the departure, and no shortfall is told."""
    engine, result = _late_shift(50.0, {"charging_method": method})
    today = engine.charging_plan[0]
    top = engine.get_max_recommended_charge_limit_battery_level()
    sun = today["sun_before_departure"]
    assert 15.0 < sun < 40.0, "the scenario: more sun than the drive, less than the whole need"
    assert today.get("departure_shortfall") is None, today["departure_shortfall"]
    assert sum(today["battery_level_before_work"]) == pytest.approx(top - sun, abs=0.6), today["battery_level_before_work"]
    assert _first_row_levels(result)[0] == pytest.approx(top, abs=1.0)
    assert today["battery_level_at_midnight_sum"] == pytest.approx(top - 15.0, abs=0.6), today["battery_level_at_midnight"]


def test_a_late_shift_that_needs_more_than_the_max_level_is_told_only_what_is_above_it() -> None:
    engine, _ = _late_shift(50.0, {"min_daily_battery_level": 85.0})
    today = engine.charging_plan[0]
    top = engine.get_max_recommended_charge_limit_battery_level()
    shortfall = today["departure_shortfall"]
    assert shortfall["reason"] == "limit", shortfall
    assert shortfall["missing"] == pytest.approx(100.0 - top, abs=0.6), shortfall
    assert sum(today["battery_level_before_work"]) + today["sun_before_departure"] == pytest.approx(top, abs=0.6)


def test_a_late_shift_with_room_for_the_need_and_the_sun_is_charged_as_without_solar() -> None:
    """A need that leaves room under the max level for all the sun: the departure does not depend on the forecast."""
    engine, _ = _late_shift(40.0, {"min_daily_battery_level": 40.0})
    today = engine.charging_plan[0]
    top = engine.get_max_recommended_charge_limit_battery_level()
    assert today["sun_before_departure"] < top - 55.0, "the scenario has room for both"
    assert today.get("departure_shortfall") is None, today["departure_shortfall"]
    assert sum(today["battery_level_before_work"]) == pytest.approx(55.0, abs=0.6), today["battery_level_before_work"]


def test_a_late_shift_below_the_max_level_buys_nothing_when_the_sun_leaves_no_room_for_both() -> None:
    """70 %, 75 % needed, more than 20 % sun before the departure: grid power and all the sun do not both fit."""
    engine, _ = _late_shift(70.0, {"min_daily_battery_level": 60.0})
    today = engine.charging_plan[0]
    assert today["sun_before_departure"] > 15.0, "the scenario has no room for both"
    assert today.get("departure_shortfall") is None, today["departure_shortfall"]
    assert sum(today["battery_level_before_work"]) == pytest.approx(70.0, abs=0.1), today["battery_level_before_work"]


def test_a_late_shift_is_charged_later_in_the_day_when_the_sun_it_counted_on_did_not_come() -> None:
    """The same car as above (nothing bought in the night) still at 70 % at 17:30: the sun of the hours that have passed is no
    longer counted, so what is missing is booked before the departure."""
    def level_unchanged(snap) -> None:
        _with_the_sun(snap)
        snap.states["sensor.ev_battery_level"] = "70"
        snap.states["sensor.ev_range"] = str(70 * 4.5)

    settings = {
        "solar_charging": True, "workplan_charging": True, "typical_daily_distance": 0.0, "workday_saturday": True,
        "workday_departure_saturday": datetime.time(20), "workday_homecoming_saturday": datetime.time(23),
        "workday_distance_needed_saturday": 45.0, "min_daily_battery_level": 60.0,
    }
    engine, snap = _started(settings, SOLAR, SOLAR_NOW.replace(hour=17), level_unchanged)
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    today = engine.charging_plan[0]
    assert today["sun_before_departure"] < 5.0, "the scenario: the sun of the day has passed"
    assert today.get("departure_shortfall") is None, today["departure_shortfall"]
    assert sum(today["battery_level_before_work"]) + today["sun_before_departure"] >= 75.0 - 0.6, today["battery_level_before_work"]


def _trip_before_a_cheap_later_departure(more: dict | None = None, level: int = 85) -> tuple:
    """Saturday a trip at 20:00 that needs less than the car has, with much sun before it; Sunday's long work day needs a
    charge. Saturday's hours before 06:00 are by far the cheapest, but the car is full of sun by the trip."""
    def cheap_early_saturday(snap) -> None:
        _with_the_sun(snap)
        snap.states["sensor.ev_battery_level"] = str(level)
        snap.states["sensor.ev_range"] = str(level * 4.5)
        for key in ("raw_today", "raw_tomorrow", "forecast"):
            for row in snap.attributes["sensor.price"][key]:
                at = datetime.datetime.fromisoformat(row["hour"])
                if at.date() == SOLAR_NOW.date() and at.hour < 6:
                    row["price"] = 0.01

    settings = {
        "solar_charging": True, "workplan_charging": True, "typical_daily_distance": 0.0,
        "trip_date_time": datetime.datetime.combine(SOLAR_NOW.date(), datetime.time(20)),
        "trip_homecoming_date_time": datetime.datetime.combine(SOLAR_NOW.date(), datetime.time(22)), "trip_charge_procent": 45.0,
        "workday_sunday": True, "workday_departure_sunday": datetime.time(7), "workday_homecoming_sunday": datetime.time(9),
        "workday_distance_needed_sunday": 150.0, **(more or {}),
    }
    engine, snap = _started(settings, SOLAR, SOLAR_NOW, cheap_early_saturday)
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    return engine, result


@pytest.mark.parametrize("work_first", [False, True])
def test_a_later_departure_is_not_charged_before_a_trip_that_the_sun_fills_the_car_for(work_first: bool) -> None:
    more = {
        "workday_saturday": True, "workday_departure_saturday": datetime.time(7), "workday_homecoming_saturday": datetime.time(9),
        "workday_distance_needed_saturday": 5.0,
    } if work_first else {}
    engine, _ = _trip_before_a_cheap_later_departure(more)
    today, sunday = engine.charging_plan[0], engine.charging_plan[1]
    assert today["trip"] and today["workday"] is work_first and today["sun_before_departure"] > 5.0
    assert sunday.get("departure_shortfall") is None, sunday["departure_shortfall"]
    top = engine.get_max_recommended_charge_limit_battery_level()
    level = sum(today["battery_level_after_work"])
    assert level + today["sun_before_departure"] <= top + 0.6, (today["battery_level_after_work"], today["sun_before_departure"], engine.charge_hours)


def test_a_trip_is_still_bought_from_the_grid_with_the_sun_of_its_day_on_top() -> None:
    """The max check for later days leaves the trip's own purchase alone."""
    engine, _ = _trip_before_a_cheap_later_departure({"trip_charge_procent": 65.0}, level=40)
    today = engine.charging_plan[0]
    top = engine.get_max_recommended_charge_limit_battery_level()
    assert 1.0 < today["sun_before_departure"] <= top - 65.0, "the scenario has room for the trip and the sun"
    assert sum(today["battery_level_after_work"]) >= 65.0 - 0.6, (today["battery_level_after_work"], engine.charge_hours)


@pytest.mark.parametrize("more", [
    {"charging_method": "weekly"},
    {"workday_departure_saturday": datetime.time(22), "workday_homecoming_saturday": datetime.time(6)},
], ids=["weekly", "night shift"])
def test_the_late_shift_rule_holds_for_weekly_charging_and_a_night_shift(more: dict) -> None:
    engine, _ = _late_shift(50.0, more)
    today = engine.charging_plan[0]
    top = engine.get_max_recommended_charge_limit_battery_level()
    assert today["sun_before_departure"] > 15.0
    assert today.get("departure_shortfall") is None, today["departure_shortfall"]
    assert sum(today["battery_level_before_work"]) + today["sun_before_departure"] == pytest.approx(top, abs=0.6), today["battery_level_before_work"]
