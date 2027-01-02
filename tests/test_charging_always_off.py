"""The charging methods "Always charge" and "Do not charge": the plan books no hours with them, the control decides alone.

Always charge: full current whenever a car is plugged in, to the max recommended level (a planned trip can raise it), whatever
the price. Do not charge: nothing, whatever rule is on; only what the user starts by hand (manual charging) still charges."""
from __future__ import annotations

import datetime
import logging

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.analysis.helpers import CHARGING_KINDS
from custom_components.cable_juice_planner.engine.history.deviations import DEVIATION_KINDS
from custom_components.cable_juice_planner.utils.helpers import reset_datetime

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, snapshot
from .test_smart_charging import _at, _plan

MAX_WATT_AMPS = [16, 16, 16]
BOTH = ["always", "off"]
EVERY_RULE = {
    "workplan_charging": True, "workday_thursday": True, "workday_departure_thursday": datetime.time(7),
    "workday_homecoming_thursday": datetime.time(16), "workday_distance_needed_thursday": 150.0,
    "workday_friday": True, "workday_departure_friday": datetime.time(7), "workday_homecoming_friday": datetime.time(16),
    "workday_distance_needed_friday": 150.0,
    "cheap_grid_charging": True, "forced_charging_daily_battery_level": True, "typical_daily_distance": 100.0,
    "full_charge_recommended": 7.0,
}


def _booked(engine) -> list:
    return [key for key in engine.charge_hours if isinstance(key, datetime.datetime)]


def _amps(result) -> list:
    return [result.states[f"charger_phase_{phase}_amps"] for phase in (1, 2, 3)]


def test_the_two_methods_are_in_the_select_and_are_not_planning_methods() -> None:
    assert const.CHARGING_METHODS == ["fremsynet", "smart", "weekly", "always", "off"]
    assert const.PLANNING_METHODS == ["fremsynet", "smart", "weekly"]


@pytest.mark.parametrize("method", BOTH)
def test_the_plan_books_no_hours_whatever_rules_are_on(method: str) -> None:
    engine, result = _plan(3, level=10.0, settings={"charging_method": method, **EVERY_RULE})
    assert not _booked(engine), _booked(engine)
    assert not result.mobile_notifications, "no notification about a departure that nothing is planned for"


def test_do_not_charge_charges_nothing_with_every_rule_on() -> None:
    engine, result = _plan(3, level=10.0, settings={"charging_method": "off", **EVERY_RULE})
    assert engine.charger_action == "stop"
    assert _amps(result) == [0, 0, 0]
    assert result.states["current_charging_rule"].startswith("⛔")
    assert "Lad ikke" in result.states["current_charging_rule"] or "Do not charge" in result.states["current_charging_rule"]


@pytest.mark.parametrize("switch", ["allow_manual_charging_now", "allow_manual_charging_solar"])
def test_manual_charging_still_works_with_do_not_charge(switch: str) -> None:
    engine, result = _plan(3, level=40.0, settings={"charging_method": "off", switch: True})
    assert not result.states["current_charging_rule"].startswith("⛔")
    if switch == "allow_manual_charging_now":
        assert engine.charger_action == "charge" and _amps(result) == MAX_WATT_AMPS


@pytest.mark.parametrize("hour", [3, 18])
def test_always_charge_charges_at_full_current_whatever_the_price(hour: int) -> None:
    """03:30 is cheap and 18:30 the dearest time of the day: both charge, to the max recommended level (90 %)."""
    engine, result = _plan(hour, level=40.0, settings={"charging_method": "always"})
    assert engine.charger_action == "charge"
    assert _amps(result) == MAX_WATT_AMPS
    assert result.states["charging_limit"] == pytest.approx(90.0)


@pytest.mark.parametrize(("days", "hour", "limit"), [(0, 14, 100.0), (0, 23, 90.0), (6, 9, 90.0)], ids=["in 1.5 hours", "in 10 hours", "in 6 days"])
def test_always_charge_goes_higher_for_a_planned_trip_only_close_to_its_departure(days: int, hour: int, limit: float) -> None:
    """At 12:30: the 10 % above the max level take under an hour at full power, plus 2 hours' buffer. A trip further away does
    not hold the battery at 100 % until then."""
    departure = _at(DAY + datetime.timedelta(days=days), hour)
    trip = {"trip_date_time": departure, "trip_homecoming_date_time": departure + datetime.timedelta(minutes=45), "trip_charge_procent": 100.0}
    _, result = _plan(12, level=40.0, settings={"charging_method": "always", **trip})
    assert result.states["charging_limit"] == pytest.approx(limit)


def test_always_charge_does_not_charge_an_unplugged_car() -> None:
    engine, _ = _plan(3, level=40.0, settings={"charging_method": "always"}, status="disconnected", port="off")
    assert engine.charger_action == "stop"
    assert PLUGGED_IN["status"] == "awaiting_start"


@pytest.mark.parametrize("method", BOTH)
def test_the_overview_says_what_the_method_does_and_has_no_comparison(method: str) -> None:
    _, result = _plan(12, level=40.0, settings={"charging_method": method})
    overview = result.attributes["overview"]["overview"]
    assert ("Lad altid" if method == "always" else "Lad ikke") in overview
    assert "Skøn med" not in overview and "Estimate" not in overview


@pytest.mark.parametrize("status", ["awaiting_start", "completed", "charging"])
def test_always_charge_gives_no_current_to_a_car_that_is_full(status: str) -> None:
    """At the max recommended level (90 %): no current, also when the charger goes back to waiting for the car, and no restart,
    alarm or fail-safe follows from it."""
    engine, result = _plan(12, level=90.0, settings={"charging_method": "always"}, status=status)
    assert engine.charger_action == "stop" and _amps(result) == [0, 0, 0]
    assert "fuld" in result.states["current_charging_rule"]
    assert not result.mobile_notifications and engine._charger_restart_gave_up is False


def _at_time(engine, hour: int, minute: int, *, level: float, status: str, settings: dict | None = None):
    snap = snapshot(_at(DAY, hour, minute), level=level, status=status, port="on", settings={"charging_method": "always", **(settings or {})})
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return result


def test_always_charge_believes_done_below_the_limit_only_after_offering_current() -> None:
    """A car with a lower limit of its own (or a charger still saying done from before) gets current and the new limit first;
    a whole interval later still done: then it is full."""
    engine, result = _plan(12, level=70.0, settings={"charging_method": "always"}, status="completed")
    assert engine.charger_action == "charge" and _amps(result) == MAX_WATT_AMPS
    assert result.states["charging_limit"] == pytest.approx(90.0)
    result = _at_time(engine, 13, 5, level=70.0, status="completed")
    assert engine.charger_action == "stop" and _amps(result) == [0, 0, 0]
    assert "70%" in result.states["current_charging_rule"], result.states["current_charging_rule"]


@pytest.mark.parametrize("what", ["a trip", "a drop"])
def test_always_charge_starts_again_although_the_charger_still_says_done(what: str) -> None:
    """Full at 90 % and the charger keeps saying done after the stop: a trip that needs 100 % shortly, or a level 3 % lower,
    gives current again."""
    engine, _ = _plan(12, level=90.0, settings={"charging_method": "always"}, status="completed")
    assert engine.charger_action == "stop"
    departure = _at(DAY, 15)
    trip = {"trip_date_time": departure, "trip_homecoming_date_time": departure + datetime.timedelta(minutes=45), "trip_charge_procent": 100.0}
    level, settings = (90.0, trip) if what == "a trip" else (87.0, {})
    result = _at_time(engine, 13, 5, level=level, status="completed", settings=settings)
    assert engine.charger_action == "charge" and _amps(result) == MAX_WATT_AMPS, result.states["current_charging_rule"]
    assert result.states["charging_limit"] == pytest.approx(100.0 if what == "a trip" else 90.0)


def test_always_charge_does_not_restart_for_a_small_drop_and_does_for_a_larger_one() -> None:
    engine, _ = _plan(12, level=90.0, settings={"charging_method": "always"})
    for level, action in ((89.0, "stop"), (88.5, "stop"), (87.0, "charge"), (89.0, "charge"), (90.0, "stop")):
        snap = snapshot(_at(DAY, 12, 40), level=level, settings={"charging_method": "always"}, **PLUGGED_IN)
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        assert engine.charger_action == action, level


def test_always_charge_stops_a_virtual_car_just_under_the_level_it_is_done_at() -> None:
    """Without a car integration the level only counts to completed - 1: waiting for the max recommended level would never end."""
    virtual = {"usable_battery_level_entity_id": "", "estimated_battery_range_entity_id": "", "odometer_entity_id": ""}
    settings = {"charging_method": "always", "battery_level": 79.0, "completed_battery_level": 80.0}
    engine, result = _plan(12, settings=settings, options=virtual)
    assert engine.charger_action == "stop", result.states["current_charging_rule"]
    engine, _ = _plan(12, settings={**settings, "battery_level": 50.0}, options=virtual)
    assert engine.charger_action == "charge"


@pytest.mark.parametrize("method", BOTH)
def test_the_two_methods_log_no_warning_about_a_plan_they_do_not_make(method: str, caplog: pytest.LogCaptureFixture) -> None:
    """With every rule on and a trip above the max level: no rule is run, so no warning about hours that are not enough, and no
    booking that fails and is swallowed."""
    trip = {
        "trip_date_time": _at(DAY + datetime.timedelta(days=1), 9), "trip_homecoming_date_time": _at(DAY + datetime.timedelta(days=1), 18),
        "trip_charge_procent": 100.0,
    }
    with caplog.at_level(logging.WARNING):
        engine, _ = _plan(12, level=10.0, settings={"charging_method": method, **EVERY_RULE, **trip})
    about_a_plan = ("Not enought charging", "could not fullfill", "Date not yet")
    warned = [message for message in (record.getMessage() for record in caplog.records) if any(part in message for part in about_a_plan)]
    assert not warned, warned[:3]
    assert not _booked(engine)


def test_a_charge_with_always_charge_is_booked_as_its_own_kind() -> None:
    """Not manual charging: it is the chosen method, so the analysis does not count it as unplanned and the monthly summary does
    not tell it as a deviation. The running session is updated on the next runs, like a manual one."""
    engine, _ = _plan(12, level=40.0, settings={"charging_method": "always"})
    session = engine.current_charging_session
    assert session["charging_type"] == "always" and session["emoji"].startswith("🔛")
    assert "always" in CHARGING_KINDS and "always" not in DEVIATION_KINDS


@pytest.mark.parametrize(("method", "asks"), [("off", False), ("fremsynet", True)])
def test_do_not_charge_neither_wakes_the_car_nor_turns_the_charger_on(method: str, asks: bool, caplog: pytest.LogCaptureFixture) -> None:
    """Every rule on and a disabled charger: with Do not charge nothing is asked of the car or the charger (the default method,
    as the control, does both)."""
    def disabled(snap) -> None:
        snap.states["switch.charger_enabled"] = "off"

    with caplog.at_level(logging.WARNING):
        engine, result = _plan(7, level=40.0, settings={"charging_method": method, **EVERY_RULE}, options={"enabled_entity_id": "switch.charger_enabled"}, edit=disabled)
    assert ("Charger was off" in caplog.text) is asks
    assert (engine.last_wake_up_datetime != reset_datetime()) is asks


@pytest.mark.parametrize("method", BOTH)
def test_a_virtual_battery_level_starts_over_at_an_unplug(method: str) -> None:
    virtual = {"usable_battery_level_entity_id": "", "estimated_battery_range_entity_id": "", "odometer_entity_id": ""}
    settings = {"charging_method": method, "battery_level": 60.0, "completed_battery_level": 80.0}
    snapshots: list = []  # (the reset is made by the first job and stays in the settings it shares with the next)
    _plan(12, settings=settings, options=virtual, status="disconnected", edit=snapshots.append)
    assert snapshots[0].settings["battery_level"] == 0.0


def _run_again(engine, settings: dict, *, level: float = 40.0, minute: int = 40, edit=None, **car):
    snap = snapshot(_at(DAY, 12, minute), level=level, settings=settings, **{**PLUGGED_IN, **car})
    if edit:
        edit(snap)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return result


def test_switching_to_do_not_charge_stops_a_running_charge_and_ends_its_session() -> None:
    engine, _ = _plan(12, level=40.0, settings={"charging_method": "always"})
    assert engine.charger_action == "charge" and engine.current_charging_session["charging_type"] == "always"
    result = _run_again(engine, {"charging_method": "off"}, status="charging", power=11000)
    assert engine.charger_action == "stop" and _amps(result) == [0, 0, 0]
    assert engine.current_charging_session["charging_type"] is None


def test_do_not_charge_stops_also_the_fail_safe_and_a_planned_trip() -> None:
    """After the restarts were given up the other methods charge at full power whatever the plan says; this one does not, and a
    trip that needs 100 % in an hour and a half does not charge either."""
    departure = _at(DAY, 14)
    trip = {"trip_date_time": departure, "trip_homecoming_date_time": departure + datetime.timedelta(minutes=45), "trip_charge_procent": 100.0}
    engine, _ = _plan(12, level=10.0, settings={"charging_method": "off", **trip})
    assert engine.charger_action == "stop"
    engine._charger_restart_gave_up = True
    result = _run_again(engine, {"charging_method": "off", **trip}, level=10.0)
    assert engine.charger_action == "stop" and _amps(result) == [0, 0, 0]


def test_the_charging_loss_measurement_still_charges_with_do_not_charge() -> None:
    engine, result = _plan(12, level=40.0, settings={"charging_method": "off", "calculate_charging_loss": True})
    assert engine.charger_action == "charge" and _amps(result) == MAX_WATT_AMPS, result.states["current_charging_rule"]


def test_always_charge_gives_nothing_to_a_car_that_is_not_home() -> None:
    def away(snap) -> None:
        snap.states["device_tracker.ev"] = "not_home"

    engine, result = _plan(12, level=40.0, settings={"charging_method": "always"}, edit=away)
    assert engine.charger_action == "stop" and _amps(result) == [0, 0, 0], result.states["current_charging_rule"]


def test_do_not_charge_does_not_take_a_solar_surplus_in_a_planned_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """A surplus in a planned hour sets the amps to max before the branches are chosen: Do not charge still stops at 0 A."""
    engine, _ = _plan(12, level=40.0, settings={"charging_method": "off", "solar_charging": True})
    hour = _at(DAY, 12)
    engine.charge_hours = {hour: {"Price": 1.0, "Cost": 1.0, "kWh": 3.0, "battery_level": 10.0, "ChargingAmps": 16}}
    for name, function in {
        "cheap_grid_charge_hours": lambda *args, **kwargs: None,
        "max_local_energy_available_remaining_period": lambda: (5000.0, 5000.0),
        "current_hour_in_charge_hours": lambda: hour,
    }.items():
        monkeypatch.setattr(engine, name, function)
    result = _run_again(engine, {"charging_method": "off", "solar_charging": True})
    assert engine.charger_action == "stop" and _amps(result) == [0, 0, 0]


def test_always_charge_does_not_call_a_car_full_that_load_balancing_gave_no_current() -> None:
    """No current is free: the charger keeps saying done after the stop. That is not a full car, also much later, and the car is
    charged as soon as there is current."""
    busy = {"live": [0.0, 0.0, 0.0], "hour_capacity": {}, "urgent_hours": 12.0}
    free = {"live": [16.0, 16.0, 16.0], "hour_capacity": {}, "urgent_hours": 12.0}
    engine = None
    for hour, minute, site in ((12, 30, busy), (13, 5, busy), (13, 40, busy), (14, 0, free)):
        snap = snapshot(_at(DAY, hour, minute), level=40.0, status="completed", port="on", settings={"charging_method": "always"}, site=site)
        if engine is None:
            engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
            assert engine.run_job(snap, engine.startup, {}).error is None
        result = engine.run_job(snap, engine.charge_if_needed, True)
        assert result.error is None, result.error
        assert "fuld" not in result.states["current_charging_rule"], (hour, result.states["current_charging_rule"])
    assert engine.charger_action == "charge" and _amps(result) == MAX_WATT_AMPS


def test_a_new_plug_in_forgets_that_the_car_was_full_before_the_next_run() -> None:
    """Out and in again within a cron interval (no run saw it unplugged): the car now plugged in is looked at from the start."""
    engine, _ = _plan(12, level=90.0, settings={"charging_method": "always"})
    assert engine._always_full is not None
    snap = snapshot(_at(DAY, 12, 31), level=50.0, settings={"charging_method": "always"}, **PLUGGED_IN)
    assert engine.run_job(snap, engine.charger_status_changed, "awaiting_start", "disconnected").error is None
    assert engine._always_full is None and engine._always_offered is None


def test_always_charge_follows_the_load_balancing() -> None:
    """Only one phase has room: the car gets what the site gives, and the rest when there is room again."""
    little = {"live": [6.0, 6.0, 6.0], "hour_capacity": {}, "urgent_hours": 12.0}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(_at(DAY, 12, 30), level=40.0, settings={"charging_method": "always"}, site=little, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "charge" and _amps(result) == [6, 6, 6], _amps(result)


def test_always_charge_takes_the_full_current_also_with_a_solar_surplus(monkeypatch: pytest.MonkeyPatch) -> None:
    """A small surplus does not turn the current down to it: the method is full current, whatever the price or the sun."""
    engine, _ = _plan(12, level=40.0, settings={"charging_method": "always", "solar_charging": True})
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda: (5000.0, 5000.0))
    result = _run_again(engine, {"charging_method": "always", "solar_charging": True})
    assert engine.charger_action == "charge" and _amps(result) == MAX_WATT_AMPS, result.states["current_charging_rule"]
