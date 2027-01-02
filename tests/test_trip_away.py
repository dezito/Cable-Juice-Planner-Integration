"""A trip the plan remembers after its settings are reset (engine/control/events.py): the car counts as away until the
homecoming, unless it never left or is seen home again."""
from __future__ import annotations

import datetime
import json

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.utils.codec import decode, encode

from .test_departure_readiness import VIRTUAL, _rows
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, _clock, _quarters, _work_and_trip_settings, charge_hours, snapshot

FRIDAY = DAY + datetime.timedelta(days=1)
SATURDAY = DAY + datetime.timedelta(days=2)
BACK = datetime.datetime.combine(SATURDAY, datetime.time(16, 50))
AWAY = {"status": "disconnected", "port": "off"}


def _settings(**changes) -> dict:
    """A trip from today 18:00 to <BACK>, and work 07:00-16:00 on Friday."""
    return {
        **_work_and_trip_settings(datetime.time(18), 60.0), "workday_thursday": False,
        "workday_friday": True, "workday_departure_friday": datetime.time(7), "workday_homecoming_friday": datetime.time(16),
        "workday_distance_needed_friday": 60.0, "trip_homecoming_date_time": BACK,
        "max_recommended_charge_limit_battery_level": 80.0, **changes,
    }


class _Trip:
    """An engine started at 01:00 on the day of the trip, plugged in at home."""

    def __init__(self, options: dict | None = None, cheap_hour: int | None = None, **settings) -> None:
        self.cheap_hour = cheap_hour  # an hour of today with a price near 0
        self.settings = _settings(**settings)
        self.options = {**OPTIONS, **(options or {})}
        self.engine = CJPEngine(const.build_config(self.options), "cjp_test", TEXTS)
        assert self.engine.run_job(self._snap(_clock(1), PLUGGED_IN), self.engine.startup, {}).error is None

    def _snap(self, now: datetime.datetime, car: dict, location: str | None = None):
        snap = snapshot(now, level=30, settings=self.settings, **car)
        if location:
            snap.states["device_tracker.ev"] = location
        if self.cheap_hour is not None:
            prices = snap.price_data["attributes"]["sensor.price"]
            prices["raw_today"] = [
                {**row, "price": 0.01} if datetime.datetime.fromisoformat(row["hour"]).hour == self.cheap_hour else row
                for row in prices["raw_today"]
            ]
        # the charger status has been as it is for two hours: without a location the last 15 minutes count
        snap.buffers = {**(snap.buffers or {}), "sensor.charger_status": _rows(now, (120, snap.states["sensor.charger_status"]))}
        return snap

    def plan(self, now: datetime.datetime, car: dict = AWAY, location: str | None = "not_home"):
        snap = self._snap(now, car, location)
        result = self.engine.run_job(snap, self.engine.charge_if_needed, True)
        assert result.error is None, result.error
        # what the job changed (the reset of the trip) holds for the next runs, as in Home Assistant
        self.settings = {**self.settings, **result.settings}
        return result

    def booked(self, start: datetime.datetime, end: datetime.datetime) -> list[datetime.datetime]:
        return sorted(
            stamp for stamp in charge_hours(self.engine)
            if start <= stamp < end and self.engine.charge_hours[stamp]["kWh"] > 0
        )


NIGHT = datetime.datetime.combine(FRIDAY, datetime.time())
MORNING = datetime.datetime.combine(FRIDAY, datetime.time(7))


def test_the_car_counts_as_away_after_the_trip_is_reset() -> None:
    trip = _Trip()
    trip.plan(_clock(20, 5))
    assert not trip.engine.is_trip_planned(), "the settings are reset two hours after the departure"
    assert trip.engine.trip_away == {"departure": _clock(18), "homecoming": BACK, "left": True}
    assert not trip.booked(_clock(21), BACK)
    assert trip.engine.charging_plan[1].get("departure_shortfall") is None


def test_a_car_that_never_left_is_planned_as_at_home() -> None:
    trip = _Trip()
    trip.plan(_clock(20, 5), car=PLUGGED_IN, location="home")
    assert trip.engine.trip_away["left"] is False
    assert trip.booked(NIGHT, MORNING), "Friday's work is charged for as usual"


@pytest.mark.parametrize(("options", "location"), [({}, "home"), ({"location_entity_id": ""}, None)])
def test_a_car_seen_home_again_ends_the_trip(options: dict, location: str | None) -> None:
    """Back early and plugged in: charged as usual. With a location entity, and without one by the charger alone."""
    trip = _Trip(options=options)
    trip.plan(_clock(20, 5), location=location and "not_home")
    assert trip.engine.trip_away["left"] is True
    assert not trip.booked(NIGHT, MORNING)
    trip.plan(datetime.datetime.combine(FRIDAY, datetime.time(1)), car=PLUGGED_IN, location=location)
    assert trip.engine.trip_away is None
    assert trip.booked(NIGHT, MORNING)


def test_the_remembered_trip_ends_at_the_homecoming() -> None:
    trip = _Trip()
    trip.plan(_clock(20, 5))
    trip.plan(BACK + datetime.timedelta(minutes=20))
    assert trip.engine.trip_away is None


def test_reset_trip_charging_forgets_the_trip() -> None:
    trip = _Trip()
    trip.plan(_clock(20, 5))
    snap = trip._snap(_clock(20, 10), AWAY, "not_home")
    assert trip.engine.run_job(snap, trip.engine.trips_changed, "trip_reset", None).error is None
    assert trip.engine.trip_away is None


def test_the_remembered_trip_survives_a_restart() -> None:
    trip = _Trip()
    trip.plan(_clock(20, 5))
    # as the storage writes and reads it
    saved = decode(json.loads(json.dumps(encode(trip.engine._runtime_state()))))
    assert saved["trip_away"] == trip.engine.trip_away
    restarted = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = trip._snap(_clock(21), AWAY, "not_home")
    assert restarted.run_job(snap, restarted.startup, {"runtime": saved}).error is None
    assert restarted.trip_away == saved["trip_away"]
    broken = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert broken.run_job(snap, broken.startup, {"runtime": {**saved, "trip_away": {"departure": "soon"}}}).error is None
    assert broken.trip_away is None


@pytest.mark.parametrize("quarters", [False, True])
def test_cheap_and_fill_up_charging_is_not_booked_while_the_car_is_away(quarters: bool) -> None:
    """The unplanned charging (fill up, cheap hours) follows the trip too, while it is planned and after its reset."""
    trip = _Trip(workplan_charging=False, charging_method="weekly", trip_charge_procent=60.0)
    for now, car, location in [(_clock(1), PLUGGED_IN, "home"), (_clock(20, 5), AWAY, "not_home")]:
        snap = trip._snap(now, car, location)
        if quarters:
            prices = snap.price_data["attributes"]["sensor.price"]
            for key in ("raw_today", "raw_tomorrow"):
                prices[key] = _quarters(prices[key])
        result = trip.engine.run_job(snap, trip.engine.charge_if_needed, True)
        assert result.error is None, result.error
        trip.settings = {**trip.settings, **result.settings}
        assert not trip.booked(_clock(21), BACK), now


def test_a_virtual_car_plugged_in_is_charged_whatever_its_location_says() -> None:
    """A car without its integration is charged whatever a stale location says: plugged into the charger it is home."""
    trip = _Trip(options=VIRTUAL)
    trip.plan(_clock(20, 5))
    assert not trip.booked(NIGHT, MORNING)
    trip.plan(datetime.datetime.combine(FRIDAY, datetime.time(1)), car=PLUGGED_IN, location="not_home")
    assert trip.engine.trip_away is None
    assert trip.booked(NIGHT, MORNING)


@pytest.mark.parametrize(("options", "location", "kept"), [
    ({"location_entity_id": ""}, None, False),  # nothing says where the car is: the new departure says it is back
    ({}, "not_home", True),  # the location says it is still away: the next leg of the trip, entered on the way
])
def test_a_new_departure_during_the_remembered_trip(options: dict, location: str | None, kept: bool) -> None:
    trip = _Trip(options=options)
    trip.plan(_clock(20, 5), location=location)
    departure = datetime.datetime.combine(FRIDAY, datetime.time(12))
    snap = trip._snap(_clock(20, 10), AWAY, location)
    snap.settings["trip_date_time"] = departure
    assert trip.engine.run_job(snap, trip.engine.trips_changed, "trip_date_time", departure).error is None
    assert (trip.engine.trip_away is not None) is kept


def test_the_next_trips_part_above_the_max_level_is_not_booked_during_the_remembered_one() -> None:
    """A second trip on Saturday evening, set while the car is on the first until 16:50 that day."""
    trip = _Trip()
    trip.plan(_clock(20, 5))
    trip.settings = {
        **trip.settings, "trip_date_time": datetime.datetime.combine(SATURDAY, datetime.time(19)),
        "trip_homecoming_date_time": datetime.datetime.combine(SATURDAY, datetime.time(23)), "trip_charge_procent": 100.0,
    }
    trip.plan(datetime.datetime.combine(FRIDAY, datetime.time(14)))
    assert not trip.booked(datetime.datetime.combine(FRIDAY, datetime.time(14)), BACK)


def test_a_car_still_plugged_in_after_the_departure_gets_the_cheap_hours_too() -> None:
    """18:05, the 18:00 trip has not left: the car is plugged in at home until the moved departure, and the nearly free
    18:00 hour is charged under Cheap grid charging as any other hour at home."""
    trip = _Trip(cheap_hour=18, workplan_charging=False, cheap_grid_charging=True, trip_charge_procent=30.0)
    trip.plan(_clock(18, 5), car=PLUGGED_IN, location="home")
    assert trip.booked(_clock(18), _clock(19))


@pytest.mark.parametrize(("options", "location", "car", "ends"), [
    ({}, "home", AWAY, True),  # the location says home, also unplugged
    ({}, "home", PLUGGED_IN, True),
    ({"location_entity_id": ""}, None, PLUGGED_IN, True),
    # without a location an unplugged car at home looks like one that is away: remembered until it is plugged in
    ({"location_entity_id": ""}, None, AWAY, False),
])
def test_home_hours_before_the_homecoming_entered(options: dict, location: str | None, car: dict, ends: bool) -> None:
    """A trip from 08:00 with the homecoming set to 23:59, and the car home at 18:00: the evening's cheap hour is booked
    once the car is seen home."""
    trip = _Trip(options=options, cheap_hour=19, trip_date_time=_clock(8), trip_homecoming_date_time=_clock(23, 59))
    trip.plan(_clock(10, 5), location=location and "not_home")
    assert trip.engine.trip_away["left"] is True
    trip.plan(_clock(18), car=car, location=location)
    assert (trip.engine.trip_away is None) is ends
    assert bool(trip.booked(_clock(18), _clock(23, 59))) is ends
    if not ends:
        trip.plan(_clock(18, 20), car=PLUGGED_IN, location=None)
        assert trip.engine.trip_away is None and trip.booked(_clock(18), _clock(23, 59))


@pytest.mark.parametrize("method", ["smart", "weekly"])
def test_smart_and_weekly_charging_are_not_booked_while_the_car_is_away_on_a_remembered_trip(method: str) -> None:
    """The trip's settings are reset after the departure, the plan remembers that the car is away: no method charges for it
    before the homecoming."""
    trip = _Trip(workplan_charging=False, charging_method=method, trip_charge_procent=60.0)
    trip.plan(_clock(20, 5))
    assert trip.engine.trip_away is not None
    assert not trip.booked(_clock(21), BACK), method
