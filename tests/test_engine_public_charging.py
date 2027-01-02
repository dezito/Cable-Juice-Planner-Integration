"""Public charging sessions in the engine without Home Assistant: started, measured, waiting for a cost and booked."""
from __future__ import annotations

import datetime
from copy import deepcopy

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import DAY, OPTIONS, TEXTS, TZ, _as_utc, _loss_engine, snapshot


def test_a_manual_public_charging_session_start_with_an_offset_is_converted() -> None:
    """A start given in UTC ({{ utcnow() }}) is stored as Home Assistant's local time."""
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12)))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    start = datetime.datetime.combine(DAY, datetime.time(10, 30))
    result = engine.run_job(snap, engine.manual_add_public_charging_session, _as_utc(start), battery_level_added=10.0, total_charging_cost=25.0)
    assert result.error is None, result.error
    assert result.value["status"] == "success", result.value
    assert result.value["data"]["Charging Session Start"] == start.isoformat()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"battery_level_added": float("nan"), "total_charging_cost": 25.0},
        {"battery_kwh_added": float("inf"), "total_charging_cost": 25.0},
        {"battery_level_begin": 10.0, "battery_level_end": float("nan"), "total_charging_cost": 25.0},
        {"battery_level_added": 10.0, "total_charging_cost": float("nan")},
        {"battery_level_added": 10.0, "total_charging_cost": float("inf")},
        {"battery_level_added": 10.0, "total_charging_cost": True},
    ],
)
def test_a_manual_public_charging_session_refuses_nan_inf_and_booleans_in_the_engine(kwargs) -> None:
    """The service schema is the first gate, the engine is the second: nan and inf pass every `<= 0` check."""
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12)))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    start = datetime.datetime.combine(DAY, datetime.time(10, 30))
    result = engine.run_job(snap, engine.manual_add_public_charging_session, _as_utc(start), add_to_history=True, **kwargs)
    assert result.error is None, result.error
    assert result.value["status"] == "error", result.value
    assert not engine.charging_history_db


@pytest.mark.parametrize(
    "kwargs",
    [
        {"battery_kwh_added": 1e-300, "total_charging_cost": 1e9},
        {"battery_kwh_added": 0.0004, "total_charging_cost": 50.0},
        {"battery_level_added": 1e-300, "total_charging_cost": 50.0},
    ],
)
def test_a_manual_public_charging_session_of_almost_no_energy_is_refused(kwargs) -> None:
    """The energy is stored with 3 decimals and the cost per kWh is divided by it: a hair of energy must not book the full price (or inf)."""
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12)))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    start = datetime.datetime.combine(DAY, datetime.time(10, 30))
    result = engine.run_job(snap, engine.manual_add_public_charging_session, _as_utc(start), add_to_history=True, **kwargs)
    assert result.error is None, result.error
    assert result.value["status"] == "error", result.value
    assert not engine.charging_history_db


def test_a_waiting_public_charge_is_not_booked_with_a_cost_that_is_nan() -> None:
    """nan is neither below the minimum nor above the maximum (the entity refuses it, this is a second guard): the charge keeps waiting."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off")
    assert engine.sensor_states["public_charging_session_done"] == "on"
    _public_job(engine, 45, engine.add_public_charging_session, level=65, port="on", cost=float("nan"))
    assert not [row for row in engine.charging_history_db.values() if row.get("public_cost") is not None]
    assert engine.sensor_states["public_charging_session_done"] == "on"
    assert len(engine.public_charging_sessions) >= 1


def _public_job(engine: CJPEngine, minute: int, func, *args, level: float, port: str, cost: float = 0.0, location: str = "not_home",
                location_history: list | None = None, odometer: float | str | None = None, when: datetime.datetime | None = None,
                charger_meter: float | None = None):
    now = when or datetime.datetime.combine(DAY, datetime.time(12, minute))
    snap = snapshot(now, level=level, port=port, settings={"public_charging_session_cost": cost})
    snap.states["device_tracker.ev"] = location
    if odometer is not None:
        snap.states["sensor.ev_odometer"] = str(odometer)
    if charger_meter is not None:
        snap.states["sensor.charger_kwh"] = str(charger_meter)
    if location_history is not None:
        # (minutes before now, state)
        snap.buffers = {"device_tracker.ev": [(now.replace(tzinfo=TZ).timestamp() - ago * 60, value) for ago, value in location_history]}
    result = engine.run_job(snap, func, *args)
    assert result.error is None, result.error
    return result


def test_public_charging_session_still_charging_is_not_in_the_queue() -> None:
    """A second public charge starts before the first one's cost is entered: only finished charges wait for a cost."""
    engine = _loss_engine()
    queue = lambda: engine.sensor_attrs.get("public_charging_session_done", {}).get("public_charging_session")  # noqa: E731
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off")
    assert engine.sensor_states["public_charging_session_done"] == "on"
    # plugged in again away from home, the first charge's cost not entered yet
    _public_job(engine, 40, engine.public_charging_session, "on", level=65, port="on")
    assert len(engine.public_charging_sessions) == 2
    assert [s["added_percentage"] for s in queue()] == [40]
    # a restart while charging: the queue still leaves out the charge in progress
    restarted = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    runtime = {"public_charging_session_done": "on", "public_charging_session": deepcopy(engine.public_charging_sessions)}
    assert _public_job(restarted, 41, restarted.startup, {"runtime": runtime}, level=66, port="on")
    assert [s["added_percentage"] for s in restarted.sensor_attrs["public_charging_session_done"]["public_charging_session"]] == [40]
    assert restarted.sensor_states["public_charging_session_done"] == "on"
    # entering the first cost adds it and keeps the charge in progress
    _public_job(engine, 45, engine.add_public_charging_session, level=65, port="on", cost=120.0)
    assert engine.sensor_states["public_charging_session_done"] == "off"
    assert engine.public_charging_sessions == [{"start_battery_level": 65.0, "start_odometer": 25000.0}]
    assert queue() is None
    public = [row for row in engine.charging_history_db.values() if row.get("public_cost")]
    assert [(row["percentage"], row["public_cost"]) for row in public] == [(40.0, 120.0)]
    # the second charge ends and waits for its cost
    _public_job(engine, 50, engine.public_charging_session, "off", level=90, port="off")
    assert engine.sensor_states["public_charging_session_done"] == "on"
    assert [s["added_percentage"] for s in queue()] == [25]


def _public_queue(engine: CJPEngine) -> list | None:
    return engine.sensor_attrs.get("public_charging_session_done", {}).get("public_charging_session")


def test_a_public_charging_session_left_open_at_home_is_not_reused_later() -> None:
    """The car integration reported the port before the location turned home (one update, 3 ms apart): a session
    started at home. Its end at home must drop it, so a port opened by mistake away from home days later doesn't
    measure from that old level (59 % -> 76 % without any charging)."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=59, port="on", odometer=25000)  # still not_home
    assert len(engine.public_charging_sessions) == 1
    _public_job(engine, 5, engine.public_charging_session, "off", level=59, port="off", location="home", odometer=25000)
    assert engine.public_charging_sessions == []
    # two days later: charged at home, driven 200 km, the port opened and closed by mistake at someone else's home
    later = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(10, 37, 16))
    _public_job(engine, 0, engine.public_charging_session, "on", level=76, port="on", odometer=25200, when=later)
    result = _public_job(engine, 0, engine.public_charging_session, "off", level=76, port="off", odometer=25200, when=later + datetime.timedelta(seconds=10))
    assert engine.public_charging_sessions == []
    assert engine.sensor_states.get("public_charging_session_done") != "on"
    assert not result.mobile_notifications


def test_a_session_still_open_when_plugged_in_at_home_is_dropped() -> None:
    """Plugged in at home while a session away from home is still open: the car charges at home, not away."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=59, port="on")
    _public_job(engine, 30, engine.public_charging_session, "on", level=59, port="on", location="home")
    assert engine.public_charging_sessions == []


@pytest.mark.parametrize(
    ("location", "location_history", "dropped"),
    [
        ("unknown", [], False),
        ("unavailable", [], False),
        ("unavailable", [(60, "not_home")], False),  # the last known location is away: the charge ends there
        ("unavailable", [(60, "home")], True),  # the last known location of the past day is home, like _is_not_home
    ],
)
def test_a_session_still_open_is_only_dropped_when_the_car_is_known_to_be_home(location: str, location_history: list, dropped: bool) -> None:
    """Only a car known to be home drops an open session; an unknown location changes nothing."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", location=location, location_history=location_history)
    if dropped:
        assert engine.public_charging_sessions == []
    elif location_history:
        assert [s["added_percentage"] for s in _public_queue(engine)] == [40]
    else:
        assert engine.public_charging_sessions == [{"start_battery_level": 30.0, "start_odometer": 25000.0}]


def test_only_the_open_session_is_dropped_at_home() -> None:
    """A charge waiting for its cost and a newer one still open: a port change at home drops only the open one."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off")
    waiting = deepcopy(_public_queue(engine))
    _public_job(engine, 40, engine.public_charging_session, "on", level=65, port="on")  # started away, location late
    result = _public_job(engine, 45, engine.public_charging_session, "off", level=65, port="off", location="home")
    assert engine.public_charging_sessions == waiting
    assert _public_queue(engine) == waiting
    assert engine.sensor_states["public_charging_session_done"] == "on"
    assert "runtime" in result.db_saves


def test_a_session_dropped_after_a_drive_is_saved_while_another_waits() -> None:
    """Dropping the open session after a drive is saved, also when a finished charge still waits for its cost."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", odometer=25000)
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", odometer=25000)
    waiting = deepcopy(_public_queue(engine))
    _public_job(engine, 40, engine.public_charging_session, "on", level=65, port="on", odometer=25010)
    result = _public_job(engine, 50, engine.public_charging_session, "off", level=80, port="off", odometer=25200)
    assert engine.public_charging_sessions == waiting
    assert engine.sensor_states["public_charging_session_done"] == "on"
    assert "runtime" in result.db_saves


def test_an_unavailable_odometer_at_the_end_is_not_its_last_known_value() -> None:
    """The odometer must be read live at both ends: a last known value from before the drive is not a drive."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", odometer=25200)
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, level=70, port="off")
    snap.states["device_tracker.ev"] = "not_home"
    snap.states["sensor.ev_odometer"] = "unavailable"
    snap.buffers = {"sensor.ev_odometer": [(now.replace(tzinfo=TZ).timestamp() - 3600, "25000")]}
    assert engine.run_job(snap, engine.public_charging_session, "off").error is None
    assert [s["added_percentage"] for s in _public_queue(engine)] == [40]


def test_a_public_charging_session_is_not_measured_across_a_drive() -> None:
    """A car can't drive while it charges: a moved odometer means the session's end was missed."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=59, port="on", odometer=25000)
    # the end was never seen (the car was offline); later it ends away from home after a drive
    result = _public_job(engine, 30, engine.public_charging_session, "off", level=76, port="off", odometer=25200)
    assert engine.public_charging_sessions == []
    assert engine.sensor_states.get("public_charging_session_done") != "on"
    assert not result.mobile_notifications
    # plugged in away while an old session is still open: the drive since starts a new session from the level now
    _public_job(engine, 35, engine.public_charging_session, "on", level=59, port="on", odometer=25200)
    _public_job(engine, 40, engine.public_charging_session, "on", level=50, port="on", odometer=25300)
    assert engine.public_charging_sessions == [{"start_battery_level": 50.0, "start_odometer": 25300.0}]
    _public_job(engine, 50, engine.public_charging_session, "off", level=80, port="off", odometer=25300.4)  # within the tolerance
    assert [s["added_percentage"] for s in _public_queue(engine)] == [30]


@pytest.mark.parametrize("odometer", ["unavailable", "not a number"])
def test_a_public_charging_session_without_an_odometer_is_measured(odometer: str) -> None:
    """No odometer reading is not a drive: the session counts like before."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", odometer=odometer)
    assert engine.public_charging_sessions == [{"start_battery_level": 30.0}]
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", odometer=25000)
    assert [s["added_percentage"] for s in _public_queue(engine)] == [40]


def test_a_finished_public_charge_waits_for_its_cost_at_home_and_days_later() -> None:
    """A charge that ended away from home keeps waiting for its cost: driving home, port changes at home and an
    end away from home without an open session don't change it, and its cost can be entered days later."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", odometer=25000)
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", odometer=25000, charger_meter=500)
    waiting = deepcopy(_public_queue(engine))
    assert [s["added_percentage"] for s in waiting] == [40]
    # driven home: plugged in and unplugged at home
    _public_job(engine, 50, engine.public_charging_session, "on", level=65, port="on", location="home", odometer=25040)
    _public_job(engine, 55, engine.public_charging_session, "off", level=80, port="off", location="home", odometer=25040)
    # a port closing away from home that never opened there (its opening came with an unknown location)
    _public_job(engine, 59, engine.public_charging_session, "off", level=75, port="off", odometer=25060)
    assert _public_queue(engine) == waiting
    assert engine.sensor_states["public_charging_session_done"] == "on"
    # the cost entered at home two days later
    later = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(19, 0))
    _public_job(engine, 0, engine.add_public_charging_session, level=60, port="on", location="home", odometer=25100, cost=120.0, when=later,
                charger_meter=530)
    assert engine.sensor_states["public_charging_session_done"] == "off"
    public = {key: row for key, row in engine.charging_history_db.items() if row.get("public_cost")}
    assert [(row["percentage"], row["public_cost"]) for row in public.values()] == [(40.0, 120.0)]
    # booked when the charge ended, with its own odometer and charger meter, not those of two days later
    ended = datetime.datetime.combine(DAY, datetime.time(12, 30))
    assert list(public) == [ended]
    assert public[ended]["ended"] == "12:30"
    assert public[ended]["odometer"] == 25000
    assert (public[ended]["start_charger_meter"], public[ended]["end_charger_meter"]) == (500.0, 500.0)


def test_a_waiting_public_charge_stored_without_odometer_is_booked_at_its_own_time() -> None:
    """A charge waiting from before its odometer and charger meter were stored (or restored from PyScript with an
    ISO time): booked at its own end time without the odometer of today, which the history fills in on start."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    waiting = [{"start_battery_level": 30.0, "end_battery_level": 70.0, "added_percentage": 40.0, "timestamp": "2026-10-20T18:15:00"}]
    runtime = {"public_charging_session_done": "on", "public_charging_session": waiting}
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {"runtime": runtime}).error is None
    _public_job(engine, 0, engine.add_public_charging_session, level=60, port="on", location="home", odometer=25100, cost=90.0)
    public = {key: row for key, row in engine.charging_history_db.items() if row.get("public_cost")}
    assert list(public) == [datetime.datetime(2026, 10, 20, 18, 15)]
    assert "odometer" not in public[datetime.datetime(2026, 10, 20, 18, 15)]


@pytest.mark.parametrize(
    ("ended", "expected"),
    [
        ("2026-10-22T08:15:00+00:00", datetime.datetime(2026, 10, 22, 10, 15)),  # aware: converted to local time (CEST)
        ("2026-10-23T09:00:00", None),  # in the future: booked now
        ("not a time", None),
        (None, None),
    ],
)
def test_the_booking_time_of_a_waiting_public_charge(ended: str | None, expected: datetime.datetime | None) -> None:
    """Without a usable end time the charge is booked when its cost is entered, like before; the charger meter then
    comes from now too."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    waiting = [{"start_battery_level": 30.0, "end_battery_level": 70.0, "added_percentage": 40.0, "timestamp": ended}]
    runtime = {"public_charging_session_done": "on", "public_charging_session": waiting}
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {"runtime": runtime}).error is None
    _public_job(engine, 40, engine.add_public_charging_session, level=60, port="on", location="home", cost=90.0, charger_meter=777)
    public = {key: row for key, row in engine.charging_history_db.items() if row.get("public_cost")}
    assert list(public) == [expected or datetime.datetime.combine(DAY, datetime.time(12, 40))]
    assert next(iter(public.values()))["start_charger_meter"] == 777.0


def test_the_recalculation_of_this_hour_leaves_a_public_charge_alone() -> None:
    """A public charge that ended earlier in the hour of a charge at home is not merged into it."""
    engine = _loss_engine()
    public_key = datetime.datetime.combine(DAY, datetime.time(12, 5))
    home_key = datetime.datetime.combine(DAY, datetime.time(12, 30))
    public_row = {
        "percentage": 40.0, "kWh": 30.0, "kWh_from_public": 30.0, "kWh_from_local_energy": 0.0, "solar_kwh_of_local_energy": 0.0,
        "powerwall_kwh_of_local_energy": 0.0, "cost": 120.0, "public_cost": 120.0, "unit": 4.0, "emoji": "🧾",
        "start_charger_meter": 500.0, "end_charger_meter": 500.0, "ended": "12:05", "charging_type": "public_charging",
    }
    engine.charging_history_db[public_key] = deepcopy(public_row)
    engine.charging_history_db[home_key] = {
        "percentage": 5.0, "kWh": 4.0, "cost": 8.0, "unit": 2.0, "emoji": "", "ended": "12:50",
        "start_charger_meter": 500.0, "end_charger_meter": 504.0, "charging_type": ["planned"],
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 59)))
    snap.states["sensor.charger_kwh"] = "504"
    assert engine.run_job(snap, engine.charging_history_recalc_price).error is None
    assert engine.charging_history_db[public_key] == public_row
    assert engine.charging_history_db[home_key]["start_charger_meter"] == 500.0


def test_a_public_charge_never_overwrites_a_history_entry_at_the_same_time() -> None:
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off")
    ended = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine.charging_history_db[ended] = {"percentage": 5.0, "kWh": 4.0, "cost": 8.0, "unit": 2.0, "emoji": "", "ended": "12:45"}
    _public_job(engine, 40, engine.add_public_charging_session, level=70, port="off", cost=120.0)
    assert engine.charging_history_db[ended]["cost"] == 8.0
    assert engine.charging_history_db[ended + datetime.timedelta(seconds=1)]["public_cost"] == 120.0


def _public_job_with_level(engine: CJPEngine, minute: int, state: str, *, level: str, port: str) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, minute))
    snap = snapshot(now, port=port)
    snap.states["sensor.ev_battery_level"] = level
    snap.states["device_tracker.ev"] = "not_home"
    result = engine.run_job(snap, engine.public_charging_session, state)
    assert result.error is None, result.error


def test_a_car_driven_down_to_0_percent_counts_in_a_public_charging_session() -> None:
    engine = _loss_engine()
    _public_job_with_level(engine, 0, "on", level="0", port="on")
    _public_job_with_level(engine, 30, "off", level="60", port="off")
    assert [s["added_percentage"] for s in engine.sensor_attrs["public_charging_session_done"]["public_charging_session"]] == [60]


def test_a_public_charging_session_without_a_battery_level_is_not_measured() -> None:
    """No level at all (car integration down, nothing in the last day) is not a 0 % level."""
    engine = _loss_engine()
    _public_job_with_level(engine, 0, "on", level="unavailable", port="on")
    _public_job_with_level(engine, 30, "off", level="60", port="off")
    assert engine.public_charging_sessions == []
    assert engine.sensor_states.get("public_charging_session_done") != "on"
    _public_job_with_level(engine, 40, "on", level="30", port="on")
    _public_job_with_level(engine, 50, "off", level="unavailable", port="off")
    assert engine.public_charging_sessions == []
    assert engine.sensor_states.get("public_charging_session_done") != "on"


@pytest.mark.parametrize(
    ("location_entity", "location", "location_history", "detected"),
    [
        ("device_tracker.ev", "not_home", None, True),
        ("device_tracker.ev", "Work", None, True),  # another zone is away too
        ("device_tracker.ev", "home", None, False),
        ("", "not_home", None, False),  # no location entity: the charger can't tell, its status comes minutes after the car's port
        ("device_tracker.missing", "not_home", None, False),  # the configured entity is gone from Home Assistant
        ("device_tracker.ev", "unknown", None, False),
        ("device_tracker.ev", "unavailable", [], False),
        ("device_tracker.ev", "unavailable", [(60, "home")], False),
        ("device_tracker.ev", "unavailable", [(60, "not_home")], True),  # the last known location
    ],
)
def test_public_charging_session_needs_a_known_location(location_entity: str, location: str, location_history: list | None, detected: bool) -> None:
    """Only a car known to be away gets a public charge; no or an unknown location never starts or ends one."""
    engine = CJPEngine(const.build_config({**OPTIONS, "location_entity_id": location_entity}), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {}).error is None
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", location=location, location_history=location_history)
    assert bool(engine.public_charging_sessions) is detected
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", location=location, location_history=location_history)
    assert (engine.sensor_states.get("public_charging_session_done") == "on") is detected
    assert bool(engine.sensor_attrs.get("public_charging_session_done", {}).get("public_charging_session")) is detected


def test_no_public_charging_without_a_location() -> None:
    """The location removed: a waiting session isn't restored (no entity to enter its cost), the port starts none."""
    engine = CJPEngine(const.build_config({**OPTIONS, "location_entity_id": ""}), "cjp_test", TEXTS)
    waiting = [{"start_battery_level": 30.0, "end_battery_level": 70.0, "added_percentage": 40.0, "timestamp": datetime.datetime.combine(DAY, datetime.time(0, 30))}]
    runtime = {"public_charging_session_done": "on", "public_charging_session": waiting}
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {"runtime": runtime}).error is None
    assert engine.public_charging_sessions == []
    assert not engine.get_public_charging_session_done()
    assert "public_charging_session_done" not in engine.sensor_states
    _public_job(engine, 0, engine.ev_port_changed, "on", "off", level=30, port="on")
    _public_job(engine, 30, engine.ev_port_changed, "off", "on", level=70, port="off")
    assert engine.public_charging_sessions == []
    assert "public_charging_session_done" not in engine.sensor_states
