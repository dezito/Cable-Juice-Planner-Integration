"""Cable Juice Planner's algorithm without Home Assistant: the worker jobs on a hand made Snapshot.

The scenarios set the time of day, the car's battery level, the charger status and the
dashboard settings directly, so a whole day can be checked in milliseconds.
"""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.utils.codec import decode
from custom_components.cable_juice_planner.engine import CJPEngine, Snapshot

from .engine_helpers import (
    DAY,
    DEFAULT_ON_SWITCHES,
    OPTIONS,
    PLUGGED_IN,
    TEXTS,
    TZ,
    _distance_engine,
    _loss_engine,
    _loss_job,
    run,
    snapshot,
)


def test_the_switches_whose_default_was_changed_are_on_by_default() -> None:
    for key in (*DEFAULT_ON_SWITCHES, "solar_charging", "learn_driving_distance", "temperature_efficiency"):
        assert const.SWITCH_SETTINGS[key]["default"] is True, key


def test_hour_end_records_power_values_without_solar() -> None:
    """ev.py only recorded them with solar + Solcast; now the house consumption entity is enough."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 59))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {}).error is None
    hour_end = snapshot(now)
    # the house used 650 W the whole last two hours (recorder buffer: timestamp, state)
    two_hours_ago = (now - datetime.timedelta(hours=2)).replace(tzinfo=TZ).timestamp()
    hour_end.buffers = {"sensor.consumption": [(two_hours_ago, "650")]}
    result = engine.run_job(hour_end, engine.hour_end)
    assert result.error is None, result.error
    assert "power_values" in result.db_saves
    hour = decode(result.db_saves["power_values"])[12]
    assert hour["power_consumption"][0] == [now, 650.0]
    assert hour["solar_production"][0][1] == 0.0


def test_hour_end_does_not_subtract_battery_charging_twice() -> None:
    """The consumption sensor without battery charging: the charging is not taken off the house again."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 59))
    options = {**OPTIONS, "powerwall_watt_flow_entity_id": "sensor.battery_flow", "invert_powerwall_watt_flow_entity_id": True}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {}).error is None
    hour_end = snapshot(now)
    two_hours_ago = (now - datetime.timedelta(hours=2)).replace(tzinfo=TZ).timestamp()
    hour_end.buffers = {"sensor.consumption": [(two_hours_ago, "1000")], "sensor.battery_flow": [(two_hours_ago, "500")]}
    result = engine.run_job(hour_end, engine.hour_end)
    assert result.error is None, result.error
    hour = decode(result.db_saves["power_values"])[12]
    assert hour["powerwall_charging_consumption"][0][1] == 500.0
    assert hour["power_consumption_without_all_exclusion"][0][1] == hour["power_consumption_without_ignored_ev"][0][1]
    assert hour["power_consumption_without_all_exclusion"][0][1] > 0.0


def test_hour_end_without_consumption_entity_records_nothing() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 59))
    engine = CJPEngine(const.build_config({**OPTIONS, "power_consumption_entity_id": ""}), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {}).error is None
    result = engine.run_job(snapshot(now), engine.hour_end)
    assert result.error is None, result.error
    assert "power_values" not in result.db_saves


def test_existing_power_values_are_loaded_without_solar() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    stamp = now - datetime.timedelta(days=1)
    database = {"version": 1.0, 12: {"power_consumption": [[stamp, 900.0]]}}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {"power_values": database}).error is None
    assert engine.power_values_db[12]["power_consumption"] == [[stamp, 900.0]]


def test_startup_saves_every_database() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snapshot(now), engine.startup, {})
    assert set(result.db_saves) == set(const.DB_NAMES)
    assert decode(result.db_saves["runtime"])["charging_loss"] == OPTIONS["charging_loss"]


def test_startup_migrates_price_history_before_provider_is_available(caplog: pytest.LogCaptureFixture) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snapshot(now), engine.startup, {"kwh_avg_prices": {}})
    assert result.error is None, result.error
    assert "Can't append KWH avg prices" not in caplog.text


@pytest.mark.parametrize("final_source", ["kwh_meter", "timeout"])
def test_charging_loss_measurement(final_source: str) -> None:
    """20% -> 80% of 75 kWh = 45 kWh in the car, 50 kWh from the charger: 11.1% loss."""
    engine = _loss_engine()
    _loss_job(engine, 1, "switch", True, level=20, kwh=100)
    assert _loss_job(engine, 6, "status", "completed", "charging", level=80, kwh=148, status="completed").value == "wait_for_meter"
    # the slow meter reports the rest later (or the coordinator's timeout reads it)
    args = ("150", "148") if final_source == "kwh_meter" else ()
    result = _loss_job(engine, 6, final_source, *args, level=80, kwh=150, status="completed")
    assert result.config_updates["charging_loss"] == pytest.approx(-0.1111, abs=1e-4)
    assert result.settings["calculate_charging_loss"] is False
    # the stored loss converts the car's 45 kWh back into the 50 kWh from the charger
    assert engine.percentage_to_kwh(60, include_charging_loss=True) == pytest.approx(50, abs=0.01)


def test_charging_loss_resumed_charging_keeps_measuring() -> None:
    engine = _loss_engine()
    _loss_job(engine, 1, "switch", True, level=20, kwh=100)
    _loss_job(engine, 5, "status", "completed", "charging", level=79, kwh=147, status="completed")
    _loss_job(engine, 5, "status", "charging", "completed", level=79, kwh=147)
    # a meter update while charging again does not finish the measurement
    assert "charging_loss" not in _loss_job(engine, 5, "kwh_meter", "148", "147", level=80, kwh=148).config_updates
    assert engine.charging_loss_car_begin_battery_level == 20


def test_charging_loss_needs_enough_charged() -> None:
    engine = _loss_engine()
    _loss_job(engine, 1, "switch", True, level=60, kwh=100)
    _loss_job(engine, 3, "status", "completed", "charging", level=80, kwh=117, status="completed")
    result = _loss_job(engine, 3, "timeout", level=80, kwh=117, status="completed")
    assert "charging_loss" not in result.config_updates
    assert result.settings["calculate_charging_loss"] is False
    assert engine.charging_loss_charger_begin_kwh == 0.0


def test_charging_loss_with_the_charger_unplugged_stops() -> None:
    """The measurement charges a car that is plugged in; with nothing plugged in the action must be stop."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"calculate_charging_loss": True}, status="disconnected")
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "stop"
    assert [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)] == [0, 0, 0]


def test_charging_loss_charges_to_the_car_limit() -> None:
    """A car limit above the recommended max is published, not the daily range level."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"calculate_charging_loss": True}, **PLUGGED_IN)
    snap.states["number.ev_charge_limit"] = "100"
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "charge"
    assert result.states["charging_limit"] == 100


def _distance_run(engine: CJPEngine, settings: dict | None = None):
    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)), settings=settings), engine.update_learned_distances)
    assert result.error is None, result.error
    return result


def test_learned_distance_is_only_suggested_by_default() -> None:
    engine = _distance_engine({0: 42, 1: 42, 2: 42, 3: 42, 4: 120, 5: 10, 6: 0})
    result = _distance_run(engine)
    assert result.attributes["workday_distance_needed_monday"]["learned_distance"] == 45
    assert result.attributes["workday_distance_needed_friday"]["learned_distance"] == 120
    assert result.attributes["workday_distance_needed_sunday"]["learned_distance"] == 0
    # 75th percentile of all days as the buffered typical day
    assert result.attributes["typical_daily_distance"]["learned_distance"] == 45
    assert not result.settings


def test_learned_distance_never_changes_the_numbers() -> None:
    engine = _distance_engine({0: 42, 1: 42, 2: 42, 3: 42, 4: 120, 5: 10, 6: 0})
    result = _distance_run(engine, {"learn_driving_distance": True})
    assert not result.settings
    assert engine.learned_distances["workday_distance_needed_friday"] == 120
    assert engine.learned_distances["typical_daily_distance"] == 45


def test_learned_distance_median_ignores_one_long_trip() -> None:
    engine = _distance_engine({0: 30})
    # one monday with a 400 km trip
    monday = min(date for date in engine.daily_odometer if datetime.date.fromisoformat(date).weekday() == 0 and date > (DAY - datetime.timedelta(weeks=4)).isoformat())
    for date in engine.daily_odometer:
        if date >= monday:
            engine.daily_odometer[date] += 370
    result = _distance_run(engine)
    assert result.attributes["workday_distance_needed_monday"]["learned_distance"] == 30


def test_learned_distance_needs_enough_days() -> None:
    engine = _distance_engine({0: 42}, weeks=1)
    result = _distance_run(engine, {"learn_driving_distance": True})
    assert result.attributes["workday_distance_needed_monday"]["learned_days"] == 1
    assert engine.learned_distances == {}


@pytest.mark.parametrize(("learn", "entered", "expected"), [(True, 50.0, 120), (True, 150.0, 150), (False, 50.0, 50)])
def test_plan_uses_the_higher_of_entered_and_learned_distance(learn: bool, entered: float, expected: float) -> None:
    """Regression: the chart showed the entered km with learning on; a higher entered day still counts."""
    settings = {"workplan_charging": True, "workday_friday": True, "workday_distance_needed_friday": entered}
    engine, _ = run(12, level=20, settings=settings, **PLUGGED_IN)
    engine.daily_odometer = _distance_engine({4: 120}).daily_odometer
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    assert engine.run_job(snapshot(now, level=20, settings=settings, **PLUGGED_IN), engine.update_learned_distances).error is None
    # turning the switch on recalculates the plan
    result = engine.run_job(snapshot(now, level=20, settings={**settings, "learn_driving_distance": learn}, **PLUGGED_IN), engine.recalculate)
    assert result.error is None, result.error
    assert "workday_distance_needed_friday" not in result.settings
    friday = [d for d in result.attributes["current_charging_rule"]["distance_forecast"] if d["time"].startswith(str(DAY + datetime.timedelta(days=1)))]
    assert [d["km"] for d in friday] == [expected]


def test_daily_odometer_is_recorded_at_the_end_of_the_day() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(23, 59))), engine.hour_end)
    assert result.error is None, result.error
    assert engine.daily_odometer == {DAY.isoformat(): 25000.0}
    assert "runtime" in result.db_saves


def test_distance_backfill_fills_only_the_missing_days() -> None:
    """Evenings CJP did not read itself come from the recorder; its own readings win, and today
    (a partial day), days older than the learning window and bad values are left out."""
    recorded = _distance_engine({0: 42, 1: 42, 2: 42, 3: 42, 4: 120, 5: 10, 6: 0}).daily_odometer
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    own_day = (DAY - datetime.timedelta(days=3)).isoformat()
    engine.daily_odometer = {own_day: recorded[own_day]}
    readings = {
        **recorded,
        own_day: recorded[own_day] + 999,  # the own reading wins
        DAY.isoformat(): recorded[DAY.isoformat()] - 10,  # today is left to hour_end
        (DAY - datetime.timedelta(weeks=9)).isoformat(): 1.0,  # older than the learning window
        (DAY - datetime.timedelta(weeks=5)).isoformat(): "unavailable",
        (DAY - datetime.timedelta(weeks=6)).isoformat(): float("nan"),
        "not a date": 1.0,
    }
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    result = engine.run_job(snapshot(now), engine.distance_backfill, readings)
    assert result.error is None, result.error
    assert engine.daily_odometer == {date: value for date, value in recorded.items() if date != DAY.isoformat()}
    assert "runtime" in result.db_saves
    # 28 evenings up to yesterday give 27 days
    assert result.attributes["typical_daily_distance"]["learned_days"] == 27
    assert result.attributes["workday_distance_needed_friday"]["learned_distance"] == 120

    # nothing new: nothing saved
    result = engine.run_job(snapshot(now), engine.distance_backfill, readings)
    assert result.error is None, result.error
    assert "runtime" not in result.db_saves


@pytest.mark.parametrize(("location", "hour", "expected_km"), [("not_home", 12, 50.0), ("not_home", 6, 50.0), ("home", 6, 100.0), ("home", 12, None)])
def test_away_on_a_workday_counts_half_the_distance(location: str, hour: int, expected_km: float | None) -> None:
    """Thursday 07:00-16:00, 100 km: away from home only the way back is left for today."""
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    settings = {"workplan_charging": True, "workday_thursday": True, "workday_distance_needed_thursday": 100.0}
    snap = snapshot(now, level=60, settings=settings)
    snap.states["device_tracker.ev"] = location
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    today = engine.charging_plan[0]
    if expected_km is None:
        # home again after the departure time: no driving left today (as before)
        assert not today["workday"]
    else:
        assert today["workday"]
        assert today["work_range_needed"] == expected_km
        # the day's driving is taken from the level before work (incl. charging planned before the departure)
        assert today["battery_level_after_work_sum"] == pytest.approx(today["battery_level_before_work_sum"] - today["work_battery_level_needed"], abs=0.1)


def test_virtual_car_reports_the_drive_after_unplugging_from_completed() -> None:
    """Without a car integration: unplugged long after charging completed, plugged in again and the level entered."""
    options = {**OPTIONS, **{key: "" for key in ("usable_battery_level_entity_id", "estimated_battery_range_entity_id", "odometer_entity_id", "charge_port_door_entity_id", "charging_limit_entity_id", "location_entity_id")}}
    options["battery_size"] = 9.9
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)

    def at(hour: int) -> datetime.datetime:
        return datetime.datetime.combine(DAY, datetime.time(hour, 0))

    def snap(hour: int, status: str, level: float, history: list[tuple[int, str]]) -> Snapshot:
        result = snapshot(at(hour), status=status, settings={"battery_level": level, "estimated_total_range": 60.0})
        result.buffers = {"sensor.charger_status": [(at(h).replace(tzinfo=TZ).timestamp(), value) for h, value in history]}
        return result

    def drive_notifications(result) -> list[dict]:
        return [n for n in result.mobile_notifications if TEXTS["ui.drive_efficiency.title"] in n["title"]]

    # first drive, unplugged while the charger still waited for the plan: 90 % -> 70 %
    history = [(0, "awaiting_start")]
    assert engine.run_job(snap(1, "awaiting_start", 90.0, history), engine.startup, {}).error is None
    assert engine.run_job(snap(1, "disconnected", 90.0, history), engine.charger_status_changed, "disconnected", "awaiting_start").error is None
    assert drive_notifications(engine.run_job(snap(2, "awaiting_start", 70.0, history), engine.emulated_battery_level_changed, 70.0, 0.0))
    assert engine.last_drive_efficiency_data["reported"] is True

    # charged to 80 %, completed at 05:00 and unplugged at 07:00: the level before the drive is still saved
    history = [(2, "awaiting_start"), (4, "charging"), (5, "completed")]
    assert engine.run_job(snap(7, "disconnected", 80.0, history), engine.charger_status_changed, "disconnected", "completed").error is None
    assert engine.sensor_states["drive_efficiency_last_battery_level"] == 80.0

    plugged = engine.run_job(snap(16, "awaiting_start", 50.0, history), engine.emulated_battery_level_changed, 50.0, 0.0)
    assert plugged.error is None
    assert drive_notifications(plugged)
    assert engine.last_drive_efficiency_data["usedBattery"] == 30.0
    assert engine.last_drive_efficiency_data["distance"] == 18.0

    # a level above the saved one is no drive
    history = [(16, "awaiting_start")]
    assert engine.run_job(snap(17, "disconnected", 50.0, history), engine.charger_status_changed, "disconnected", "awaiting_start").error is None
    higher = engine.run_job(snap(18, "awaiting_start", 60.0, history), engine.emulated_battery_level_changed, 60.0, 0.0)
    assert higher.error is None
    assert not drive_notifications(higher)
