"""The helpers the future-charging rules share: where a booked charge is counted in the days' battery levels."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.utils.helpers import round_up

from .test_engine import DAY, OPTIONS, TEXTS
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

def _trip_day(level: float, departure: int, homecoming: int, target: float = 90.0, solar: bool = True, more: dict | None = None) -> CJPEngine:
    """Saturday 01:30, sunny (the sun hours are 09-17, none while the car is away), a trip the same day."""
    def tweak(snap) -> None:
        _with_the_sun(snap)
        snap.states["sensor.ev_battery_level"] = str(level)
        snap.states["sensor.ev_range"] = str(level * 4.5)

    saturday = SOLAR_NOW.date()
    settings = {
        "solar_charging": solar, "typical_daily_distance": 0.0, "trip_charge_procent": target,
        "trip_date_time": datetime.datetime.combine(saturday, datetime.time(departure)),
        "trip_homecoming_date_time": datetime.datetime.combine(saturday, datetime.time(homecoming)),
        **(more or {}),
    }
    engine, snap = _started(settings, SOLAR, SOLAR_NOW, tweak)
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    return engine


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
    assert engine.sun_share_after_departure(plan_day) == pytest.approx(share)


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
