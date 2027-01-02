"""The charging decision of a planning run without Home Assistant: the rules, manual charging, plugging in and waking the car."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.utils.formatting import emoji_parse
from custom_components.cable_juice_planner.engine.control.preheat import preheat_lead_time
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import (
    DAY,
    EXPENSIVE_HOURS,
    MAX_WATT,
    OPTIONS,
    PLUGGED_IN,
    TEXTS,
    TZ,
    _as_utc,
    _charger_amps,
    _circuit_amps,
    charge_hours,
    run,
    snapshot,
)


@pytest.mark.parametrize(("thawing", "expected"), [(False, 15), (True, 30)])
def test_preheat_lead_time_doubles_for_frost(thawing: bool, expected: int) -> None:
    assert preheat_lead_time(15, thawing) == expected


@pytest.mark.parametrize("status", ["awaiting_start", "disconnected"])
def test_no_charging_mode_does_not_charge(status: str) -> None:
    """Every charging rule off (and no typical daily distance, which Foresighted AI charging charges for): nothing is charged,
    whether a car is plugged in or not."""
    engine, result = run(3, status=status, port="on", settings={"typical_daily_distance": 0.0})
    assert engine.charger_action == "stop"
    assert _charger_amps(result) == [0, 0, 0]
    assert min(_circuit_amps(result)) > 0, "the plan's stop leaves the circuit open"
    assert result.states["current_charging_rule"] == "⛔" + TEXTS["ui.charge_if_needed.no_charging_modes_active"]
    assert result.attributes["charger_action"]["mode"] == "normal"


def test_forced_charging_alone_is_a_charging_rule() -> None:
    """Forced charging is a rule the user turned on: with only it on, a battery under the daily minimum is charged."""
    engine, result = run(3, level=10, settings={"forced_charging_daily_battery_level": True, "typical_daily_distance": 0.0}, **PLUGGED_IN)
    assert engine.charger_action == "charge"
    assert result.states["charging_watts"] == MAX_WATT


def test_no_charging_mode_does_not_charge_after_the_restarts_gave_up() -> None:
    """The fail-safe after the restarts gave up charges whatever the plan says, but not with every rule turned off."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"typical_daily_distance": 0.0}, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine._charger_restart_gave_up = True
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "stop"
    assert _charger_amps(result) == [0, 0, 0]


def test_unplugged_stops() -> None:
    engine, result = run(3, settings={"charging_method": "weekly"})
    assert engine.charger_action == "stop"
    assert result.states["charger_phase_1_amps"] == 0


@pytest.mark.parametrize(
    ("status", "location"),
    [("disconnected", "home"), ("awaiting_start", "not_home"), ("unavailable", "home")],
    ids=["charger unplugged", "own car away", "charger status unavailable"],
)
def test_planned_solar_hour_when_not_ready_stops(monkeypatch: pytest.MonkeyPatch, status: str, location: str) -> None:
    """A solar surplus in a planned charge hour sets the amps to max before the branches are chosen: whatever makes the
    car not ready (the plan's not-ready branch), the action must still be stop at 0 A, like the rule says."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    hour = now.replace(minute=0)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"charging_method": "weekly"}, status=status)
    snap.states["device_tracker.ev"] = location
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.charge_hours = {hour: {"Price": 1.0, "Cost": 1.0, "kWh": 3.0, "battery_level": 10.0, "ChargingAmps": 16}}
    patches = {
        "cheap_grid_charge_hours": lambda *args, **kwargs: None,
        "max_local_energy_available_remaining_period": lambda: (5000.0, 5000.0),
        "current_hour_in_charge_hours": lambda: hour,
    }
    for name, func in patches.items():
        monkeypatch.setattr(engine, name, func)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "stop"
    assert _charger_amps(result) == [0, 0, 0]
    assert min(_circuit_amps(result)) > 0, "the plan's stop leaves the circuit open"


@pytest.mark.parametrize("hour", [3, 12, 18])
def test_fill_up_only_charges_in_planned_hours(hour: int) -> None:
    engine, result = run(hour, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    hours = charge_hours(engine)
    assert hours, "fill up from 40 % should plan charging hours"
    assert not [ts for ts in hours if ts.hour in EXPENSIVE_HOURS]
    in_plan = any(ts.date() == DAY and ts.hour == hour for ts in hours)
    assert (engine.charger_action == "charge") is in_plan


def test_fill_up_plans_the_cheapest_night() -> None:
    """Tomorrow's night (base 0.8) is cheaper than the rest of tonight (base 1.0)."""
    engine, _ = run(3, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    first = charge_hours(engine)[0]
    assert first.date() == DAY + datetime.timedelta(days=1)
    assert first.hour < 7


def test_low_battery_charges_unless_expensive() -> None:
    settings = {"charging_method": "weekly", "forced_charging_daily_battery_level": True}
    engine, result = run(12, level=10, settings=settings, **PLUGGED_IN)
    assert engine.charger_action == "charge"
    assert result.states["charging_limit"] == pytest.approx(90.0)

    engine, _ = run(18, level=10, settings=settings, **PLUGGED_IN)
    assert engine.charger_action == "stop"


def test_charging_without_rule_asks_for_stop_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The car/charger starts by itself when plugged in while the action already is stop.

    The action doesn't change, so the charger automation would never run: each forced stop
    counts stop_request up, which changes the decision the blueprint triggers on.
    """
    from custom_components.cable_juice_planner.engine.history.history import History
    from custom_components.cable_juice_planner.sensor import charger_decision

    monkeypatch.setattr(History, "get_average_value", lambda self, *args, **kwargs: 3000.0)
    kwargs = {"level": 80, "settings": {"charging_method": "weekly"}, "status": "charging", "port": "on", "power": 3000}
    engine, result = run(18, **kwargs)
    assert engine.charger_action == "stop"
    now = datetime.datetime.combine(DAY, datetime.time(18, 35))
    requests = [result.attributes["charger_action"]["stop_request"]]
    for _ in range(3):
        result = engine.run_job(snapshot(now, **kwargs), engine.charge_if_needed, True)
        assert result.error is None, result.error
        requests.append(result.attributes["charger_action"]["stop_request"])

    assert engine.charger_action == "stop"
    # first only counted (startup + the first plan), then a forced stop on every run while it charges
    assert requests == [0, 1, 2, 3]
    attributes = result.attributes["charger_action"]
    assert charger_decision("stop", attributes).endswith(", stop request 3")

    # not charging any more: nothing more is asked for
    kwargs = {**kwargs, "status": "awaiting_start", "power": 0}
    monkeypatch.setattr(History, "get_average_value", lambda self, *args, **kwargs: 0.0)
    result = engine.run_job(snapshot(now, **kwargs), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_stop_request == 3


def _no_rule_engine(monkeypatch: pytest.MonkeyPatch, start: datetime.datetime) -> tuple[CJPEngine, dict]:
    """An engine whose charger gives 3000 W (now and on average)."""
    from custom_components.cable_juice_planner.engine.history.history import History

    monkeypatch.setattr(History, "get_average_value", lambda self, *args, **kwargs: 3000.0)
    kwargs = {"level": 80, "status": "charging", "port": "on", "power": 3000, "settings": {"typical_daily_distance": 0.0}}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(start, **kwargs), engine.startup, {}).error is None
    return engine, kwargs


def _check_no_rule(engine: CJPEngine, at: datetime.datetime, kwargs: dict) -> bool:
    result = engine.run_job(snapshot(at, **kwargs), engine.charging_without_rule)
    assert result.error is None, result.error
    return result.value


def test_charging_with_every_rule_off_says_that_no_rules_are_active(monkeypatch: pytest.MonkeyPatch) -> None:
    """A car that starts by itself with every rule off: the alarm stays (stop again, its own rule text), and the rule
    sensor also says that no charging rules are active, before the alarm and with it."""
    start = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine, kwargs = _no_rule_engine(monkeypatch, start)
    no_rules = "⛔" + TEXTS["ui.charge_if_needed.no_charging_rules"]
    rules = []
    for cron in range(7):
        result = engine.run_job(snapshot(start + datetime.timedelta(minutes=5 * cron), **kwargs), engine.charge_if_needed, True)
        assert result.error is None, result.error
        assert engine.charger_action == "stop"
        rules.append(engine.last_charging_rule_text)
    assert rules[0].startswith(no_rules)
    alarm, reason = rules[-1].split("\n")
    assert alarm == f"{emoji_parse({'no_rule': True})}{TEXTS['ui.charging_without_rule.charging_no_rule'].format(watt=3000)}"
    assert reason == no_rules
    assert engine.charger_stop_request > 0


@pytest.mark.parametrize("minute", [0, 2, 4])
def test_charging_without_rule_is_seen_at_the_start_of_the_hour(monkeypatch: pytest.MonkeyPatch, minute: int) -> None:
    """No blind minutes after the hour: the car that started by itself is counted at once."""
    start = datetime.datetime.combine(DAY, datetime.time(12, minute))
    engine, kwargs = _no_rule_engine(monkeypatch, start)
    engine.charging_no_rule_count = 0
    assert _check_no_rule(engine, start, kwargs) is False
    assert engine.charging_no_rule_count == 1


def test_charging_just_after_a_stop_is_not_without_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """A planned hour ended: the charger still gives power until the stop has reached it."""
    stopped = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, kwargs = _no_rule_engine(monkeypatch, stopped - datetime.timedelta(hours=1))
    engine.run_job(snapshot(stopped - datetime.timedelta(hours=1), **kwargs), engine.start_charging)
    engine.run_job(snapshot(stopped, **kwargs), engine.stop_charging)
    assert engine.charger_stopped_at == stopped
    engine.charging_no_rule_count = 0

    # within the average's window (5 min): not counted
    for minutes in (0, 2, 4):
        assert _check_no_rule(engine, stopped + datetime.timedelta(minutes=minutes), kwargs) is False
    assert engine.charging_no_rule_count == 0

    # still charging after the window: it is
    assert _check_no_rule(engine, stopped + datetime.timedelta(minutes=5), kwargs) is False
    assert engine.charging_no_rule_count == 1

    # a stop that was already stop doesn't start a new window
    engine.run_job(snapshot(stopped + datetime.timedelta(minutes=6), **kwargs), engine.stop_charging)
    assert engine.charger_stopped_at == stopped


def test_stop_before_the_clock_went_back_does_not_hide_charging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local time: after the clock went back an hour, a stop at 02:58 lies "in the future"."""
    stopped = datetime.datetime.combine(DAY, datetime.time(2, 58))
    engine, kwargs = _no_rule_engine(monkeypatch, stopped)
    engine.charger_action = "charge"
    engine.run_job(snapshot(stopped, **kwargs), engine.stop_charging)
    engine.charging_no_rule_count = 0
    assert _check_no_rule(engine, datetime.datetime.combine(DAY, datetime.time(2, 10)), kwargs) is False
    assert engine.charging_no_rule_count == 1


def test_a_charging_without_rule_is_noted_once_per_run_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The alarm runs on every cron of one run of charging without a rule: the health checks count the run once."""
    start = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, kwargs = _no_rule_engine(monkeypatch, start)
    engine.charging_no_rule_count = 0
    noted: list[str] = []

    def crons(first: int, count: int, **power) -> None:
        for step in range(count):
            at = start + datetime.timedelta(minutes=first + 5 * step)
            result = engine.run_job(snapshot(at, **{**kwargs, **power}), engine.charging_without_rule)
            assert result.error is None, result.error
            noted.extend(result.charger_problems)

    crons(0, 8)  # the alarm from the fifth cron on, every cron after it too
    assert engine.charging_no_rule_count == 4 and noted == ["no_rule"]

    crons(40, 2, power=0)  # the charger stops using power: the run is over
    assert engine.charging_no_rule_count == 0
    crons(50, 8)  # a new run is one event again
    assert noted == ["no_rule", "no_rule"]


def test_a_charger_problem_is_not_noted_during_a_test_or_the_hour_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, kwargs = _no_rule_engine(monkeypatch, now)

    def problems() -> list[str]:
        return engine.run_job(snapshot(now, **kwargs), lambda: engine._note_charger_problem("gave_up")).charger_problems

    assert problems() == ["gave_up"]
    engine._charger_test_released_at = now - datetime.timedelta(minutes=59)
    assert problems() == [], "the charger may still charge from the test"
    engine._charger_test_released_at = now - datetime.timedelta(minutes=60)
    assert problems() == ["gave_up"]
    engine._charger_hold = {"entity_id": "sensor.charger_action"}
    assert problems() == [], "a test holds the charger"
    engine._charger_hold = None
    engine._note_charger_problem("gave_up")  # outside a job there is nothing to publish to: no error
    assert engine.run_job(snapshot(now, **kwargs), engine.stop_charging).charger_problems == []


def test_charger_decision_without_stop_request_is_unchanged() -> None:
    from custom_components.cable_juice_planner.sensor import charger_decision

    attributes = {"mode": "normal", "charger_enabled": True, "phase_1_amps": 0, "charging_limit": 80, "stop_request": 0}
    assert charger_decision("stop", attributes) == "stop, enabled, mode normal, 0/0/0 A, circuit 0/0/0 A, limit 80 %"


def test_manual_charging() -> None:
    engine, result = run(12, settings={"allow_manual_charging_now": True}, **PLUGGED_IN)
    assert engine.charger_action == "charge"
    assert result.states["charging_watts"] == MAX_WATT


@pytest.mark.parametrize("switch", ["allow_manual_charging_now", "allow_manual_charging_solar"])
def test_manual_charging_with_the_charger_unplugged_does_not_charge(switch: str) -> None:
    """The switch can be on with nothing plugged into the charger (turned on before the plug-in). The action must be stop
    then: a charge that never starts made the charger automation restart the charger and send its "not charging" notice."""
    engine, result = run(12, settings={switch: True}, status="disconnected")
    assert engine.charger_action == "stop"
    assert _charger_amps(result) == [0, 0, 0]
    assert min(_circuit_amps(result)) > 0, "the plan's stop leaves the circuit open"
    assert result.states["current_charging_rule"] == TEXTS["ui.ready_to_charge.cable_disconnected"]


def test_manual_charging_with_the_charger_unplugged_ignores_a_planned_solar_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """A solar surplus in a planned charge hour sets the amps to max before the branches are chosen: with nothing plugged
    in, the unplugged branch must still publish stop at 0 A."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    hour = now.replace(minute=0)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"allow_manual_charging_now": True}, status="disconnected")
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.charge_hours = {hour: {"Price": 1.0, "Cost": 1.0, "kWh": 3.0, "battery_level": 10.0, "ChargingAmps": 16}}
    patches = {
        "cheap_grid_charge_hours": lambda *args, **kwargs: None,
        "max_local_energy_available_remaining_period": lambda: (5000.0, 5000.0),
        "current_hour_in_charge_hours": lambda: hour,
    }
    for name, func in patches.items():
        monkeypatch.setattr(engine, name, func)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "stop"
    assert [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)] == [0, 0, 0]


@pytest.mark.parametrize(
    ("location", "port"),
    [("not_home", "on"), ("home", "off"), ("not_home", "off")],
    ids=["own car away", "own car home, port closed", "own car away, port closed"],
)
def test_manual_charging_for_a_guest_whatever_the_own_car_does(location: str, port: str) -> None:
    """Manual charging is also for a guest's car: it only needs something plugged into the charger (its status), not the
    own car at home with its port open."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, settings={"allow_manual_charging_now": True}, status="awaiting_start", port=port)
    snap.states["device_tracker.ev"] = location
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "charge"
    assert result.states["charging_watts"] == MAX_WATT


def test_unplugging_the_charger_turns_the_manual_charging_off() -> None:
    """Manual charging ends with the connection, also a guest's: the switches go off when the charger is unplugged, and
    the forced charging switch is left to the plug-in."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    settings = {"allow_manual_charging_now": True, "allow_manual_charging_solar": True, "forced_charging_daily_battery_level": True}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now, settings=dict(settings), **PLUGGED_IN), engine.startup, {}).error is None
    result = engine.run_job(snapshot(now, settings=dict(settings), status="disconnected"), engine.charger_status_changed, "disconnected", "awaiting_start")
    assert result.error is None, result.error
    assert result.settings["allow_manual_charging_now"] is False
    assert result.settings["allow_manual_charging_solar"] is False
    assert "forced_charging_daily_battery_level" not in result.settings


@pytest.mark.parametrize("plan_first", [False, True], ids=["status event first", "a plan saw the plug-in first"])
def test_plugging_in_keeps_the_manual_charging_turned_on_before_it(plan_first: bool) -> None:
    """A switch turned on while nothing is plugged in (a guest is on the way) stays on at the plug-in, and charges then;
    the forced charging is still turned off at the plug-in."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    settings = {"allow_manual_charging_now": True, "forced_charging_daily_battery_level": True}
    snap = snapshot(now, settings=settings, **PLUGGED_IN)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    # started unplugged, or with a plan that saw the new status before the status event came
    before = PLUGGED_IN if plan_first else {"status": "disconnected"}
    assert engine.run_job(snapshot(now, settings=dict(settings), **before), engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charger_status_changed, "awaiting_start", "disconnected")
    assert result.error is None, result.error
    assert "allow_manual_charging_now" not in result.settings
    assert result.settings["forced_charging_daily_battery_level"] is False
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "charge"


def _plugged_in_engine(action: str = "stop") -> tuple[CJPEngine, datetime.datetime]:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now, status="disconnected"), engine.startup, {}).error is None
    engine.charger_action = action
    return engine, now


@pytest.mark.parametrize("value", ["awaiting_start", "charging", "completed"])
def test_plugging_in_asks_for_the_stop_again_while_the_plan_says_stop(value: str) -> None:
    """Easee resets the charger's own limit at the plug-in, so the car may charge although the action is stop. The action
    does not change, so the charger automation would not run: stop_request counts up, which the decision shows."""
    from custom_components.cable_juice_planner.sensor import charger_decision

    engine, now = _plugged_in_engine()
    assert engine.charger_stop_request == 0
    result = engine.run_job(snapshot(now, status=value, port="on"), engine.charger_status_changed, value, "disconnected")
    assert result.error is None, result.error
    assert result.value == "wait"
    assert engine.charger_action == "stop" and engine.charger_stop_request == 1
    attributes = result.attributes["charger_action"]
    assert attributes["stop_request"] == 1
    assert charger_decision("stop", attributes).endswith(", stop request 1")
    # another plug-in asks again
    result = engine.run_job(snapshot(now, status="disconnected"), engine.charger_status_changed, "disconnected", value)
    assert engine.charger_stop_request == 1  # the unplug asks for nothing
    result = engine.run_job(snapshot(now, status=value, port="on"), engine.charger_status_changed, value, "disconnected")
    assert engine.charger_stop_request == 2


def test_plugging_in_does_not_ask_for_a_stop_when_the_plan_charges() -> None:
    engine, now = _plugged_in_engine("charge")
    result = engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", "disconnected")
    assert result.error is None, result.error
    assert engine.charger_action == "charge" and engine.charger_stop_request == 0


@pytest.mark.parametrize(("value", "old"), [("completed", "charging"), ("charging", "awaiting_start"), ("disconnected", "awaiting_start")])
def test_only_a_plug_in_asks_for_the_stop_again(value: str, old: str) -> None:
    """Done, charging started and an unplug are no plug-in: the stop is not asked for (charging without a rule has its own)."""
    engine, now = _plugged_in_engine()
    result = engine.run_job(snapshot(now, status=value, port="on"), engine.charger_status_changed, value, old)
    assert result.error is None, result.error
    assert engine.charger_stop_request == 0


@pytest.mark.parametrize("old", ["unavailable", "unknown"])
def test_a_status_coming_back_from_unavailable_is_no_plug_in(old: str) -> None:
    """A charger integration that reloads (or a restart of Home Assistant) is no plug-in: nothing is asked for."""
    engine, now = _plugged_in_engine()
    result = engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", old)
    assert result.error is None, result.error
    assert result.value is None and engine.charger_stop_request == 0


def test_a_charger_the_restart_disabled_coming_back_is_no_plug_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """off/disconnected while the restart has the charger disabled is not an unplug, and the way back is no plug-in."""
    engine, now = _plugged_in_engine()
    monkeypatch.setattr(engine, "_charger_restart_disabling", lambda: True)
    result = engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", "off")
    assert result.error is None, result.error
    assert result.value is None and engine.charger_stop_request == 0


def test_plugging_in_does_not_ask_for_a_stop_while_the_charger_test_holds_the_charger() -> None:
    """The test decides what is published until it ends."""
    engine, now = _plugged_in_engine()
    held = engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_test_hold, "charge", 10, 3, 600)
    assert held.error is None, held.error
    engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", "disconnected")
    assert engine.charger_stop_request == 0


def test_a_plug_in_with_a_plan_that_charges_now_stops_and_then_charges() -> None:
    """The stop asked for at the plug-in is followed by the plan's own charge in the same minute."""
    engine, now = _plugged_in_engine()
    settings = {"allow_manual_charging_now": True}
    engine.run_job(snapshot(now, settings=dict(settings), **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", "disconnected")
    assert engine.charger_stop_request == 1
    result = engine.run_job(snapshot(now, settings=dict(settings), **PLUGGED_IN), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "charge"


MANUAL_BOTH = {"allow_manual_charging_now": True, "allow_manual_charging_solar": True}


def _started(runtime: dict | None = None, **kwargs) -> tuple[CJPEngine, object, object]:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, **kwargs)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snap, engine.startup, {"runtime": runtime} if runtime is not None else {})
    assert result.error is None, result.error
    return engine, snap, result


def test_an_unplug_not_seen_before_a_restart_turns_the_manual_charging_off() -> None:
    """Plugged in before the restart, unplugged after it: no status event says so, the first plan must see it."""
    _, _, result = _started(runtime={"charger_plugged": True}, settings=dict(MANUAL_BOTH), status="disconnected")
    assert result.settings["allow_manual_charging_now"] is False
    assert result.settings["allow_manual_charging_solar"] is False


@pytest.mark.parametrize("hole", ["unavailable", "unknown"])
def test_an_unplug_across_an_unknown_status_turns_the_manual_charging_off(hole: str) -> None:
    """The charger's integration reloads while the car leaves: charging -> unavailable -> disconnected."""
    engine, _, _ = _started(settings=dict(MANUAL_BOTH), status="charging", port="on")
    now = datetime.datetime.combine(DAY, datetime.time(12, 35))
    for value, old in ((hole, "charging"), ("disconnected", hole)):
        result = engine.run_job(snapshot(now, settings=dict(MANUAL_BOTH), status=value), engine.charger_status_changed, value, old)
        assert result.error is None, result.error
    assert result.settings["allow_manual_charging_now"] is False
    assert result.settings["allow_manual_charging_solar"] is False


@pytest.mark.parametrize(("value", "old"), [("off", "disconnected"), ("disconnected", None), ("disconnected", "unavailable")])
def test_manual_charging_stays_on_while_nothing_was_plugged_in(value: str, old: str | None) -> None:
    """Turned on for a guest on the way: a change between two not-ready states (or from no state) is no unplug."""
    engine, snap, started = _started(runtime={"charger_plugged": False}, settings=dict(MANUAL_BOTH), status=value)
    result = engine.run_job(snap, engine.charger_status_changed, value, old)
    assert result.error is None, result.error
    for outcome in (started, result):
        assert "allow_manual_charging_now" not in outcome.settings
        assert "allow_manual_charging_solar" not in outcome.settings


def test_a_charger_the_restart_disabled_does_not_turn_the_manual_charging_off(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _, _ = _started(settings=dict(MANUAL_BOTH), status="awaiting_start", port="on")
    monkeypatch.setattr(engine, "_charger_restart_disabling", lambda: True)
    now = datetime.datetime.combine(DAY, datetime.time(12, 35))
    result = engine.run_job(snapshot(now, settings=dict(MANUAL_BOTH), status="disconnected"), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert "allow_manual_charging_now" not in result.settings


@pytest.mark.parametrize(("stored", "restored"), [(True, True), (False, False), ("yes", None), (1, None), (None, None)])
def test_the_plugged_state_survives_a_restart(stored, restored) -> None:
    # an unknown status: the first plan learns nothing, so what was restored is what is kept
    engine, _, _ = _started(runtime={"charger_plugged": stored}, status="unavailable")
    assert engine._runtime_state()["charger_plugged"] is restored


@pytest.mark.parametrize("status", ["unavailable", "unknown"])
def test_manual_charging_keeps_charging_while_the_charger_status_is_not_known(status: str) -> None:
    """Without any known status (no history) manual charging goes on: only a status that says unplugged stops it."""
    engine, result = run(12, settings={"allow_manual_charging_now": True}, status=status)
    assert engine.charger_action == "charge"
    assert result.states["charging_watts"] == MAX_WATT


@pytest.mark.parametrize(("last_known", "action"), [("awaiting_start", "charge"), ("charging", "charge"), ("disconnected", "stop")])
def test_manual_charging_follows_the_last_known_status_while_unavailable(last_known: str, action: str) -> None:
    """The status entity drops out for seconds when the charger's integration reloads: a charge for a guest goes on, and
    an unplugged charger does not start one (the charger automation would restart a charge that never starts)."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, settings={"allow_manual_charging_now": True}, status="unavailable")
    snap.buffers = {"sensor.charger_status": [(now.replace(tzinfo=TZ).timestamp() - 60, last_known)]}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == action
    assert "allow_manual_charging_now" not in result.settings, "only a known status turns the switch off"


def test_plug_in_under_daily_level_notifies_once() -> None:
    """The charger status and the car's charge port both report the plug-in: one notification."""
    now = datetime.datetime.combine(DAY, datetime.time(16, 30))
    snap = snapshot(now, level=20, **PLUGGED_IN)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None

    def daily_level_notifications(result) -> list[dict]:
        assert result.error is None, result.error
        return [n for n in result.mobile_notifications if TEXTS["ui.notify_battery_under_daily_battery_level.title"] in n["title"]]

    assert len(daily_level_notifications(engine.run_job(snap, engine.charger_connected, "awaiting_start"))) == 1
    assert not daily_level_notifications(engine.run_job(snap, engine.ev_port_changed, "on", "off"))


@pytest.mark.parametrize(
    ("status", "status_history", "cable", "cable_history", "home"),
    [
        ("awaiting_start", [], None, [], True),
        ("disconnected", [(10, "completed")], None, [], True),  # unplugged 2 hours after charging completed
        ("disconnected", [(11, "charging"), (11.95, "disconnected")], None, [], True),  # unplugged 3 minutes ago
        ("disconnected", [(10, "charging"), (11, "disconnected")], None, [], False),
        ("unavailable", [], None, [], False),
        ("disconnected", [(10, "disconnected")], "on", [], True),  # the cable says plugged in
        ("disconnected", [(10, "disconnected")], "off", [(11, "on"), (11.95, "off")], True),
        ("disconnected", [(10, "disconnected")], "off", [(10, "off")], False),
        (None, [], "off", [(10, "off")], False),  # cable only
        (None, [], "on", [], True),
        (None, [], None, [], True),  # nothing to go by
    ],
)
def test_without_location_home_follows_charger_status_and_cable(status, status_history, cable, cable_history, home: bool) -> None:
    options = {**OPTIONS, "location_entity_id": "", "status_entity_id": "sensor.charger_status" if status else "", "cable_connected_entity_id": "binary_sensor.charger_cable" if cable else ""}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))

    def rows(history: list[tuple[float, str]]) -> list[tuple[float, str]]:
        return [(now.replace(tzinfo=TZ).timestamp() - (12 - hour) * 3600, value) for hour, value in history]

    snap = snapshot(now, status=status or "disconnected")
    snap.states.pop("device_tracker.ev")
    if status is None:
        snap.states.pop("sensor.charger_status")
    if cable:
        snap.states["binary_sensor.charger_cable"] = cable
    snap.buffers = {"sensor.charger_status": rows(status_history), "binary_sensor.charger_cable": rows(cable_history)}
    result = engine.run_job(snap, engine.is_ev_home)
    assert result.error is None
    assert result.value is home


def test_wake_up_when_the_cars_last_update_is_not_a_time() -> None:
    """A last update that cannot be read means unknown: the car is woken up, not skipped for ever."""
    options = {**OPTIONS, "last_update_entity_id": "sensor.car_last_update"}
    now = datetime.datetime.combine(DAY, datetime.time(12, 10))
    snap = snapshot(now)
    snap.states["sensor.car_last_update"] = "garbage"
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    requests: list = []
    engine.fire_ev_request = requests.append
    result = engine.run_job(snap, engine.wake_up_ev)
    assert result.error is None, result.error
    assert requests == ["wake_up"]


@pytest.mark.parametrize(("minutes_ago", "wakes_up"), [(5, False), (30, True)])
def test_wake_up_reads_the_cars_last_update_in_the_home_assistant_time_zone(minutes_ago: int, wakes_up: bool) -> None:
    """The car's timestamp sensor is in UTC (2 hours behind in CEST): an update 5 minutes ago is recent, not 125 minutes old."""
    options = {**OPTIONS, "last_update_entity_id": "sensor.car_last_update"}
    now = datetime.datetime.combine(DAY, datetime.time(12, 10))
    snap = snapshot(now)
    snap.states["sensor.car_last_update"] = _as_utc(now - datetime.timedelta(minutes=minutes_ago)).isoformat()
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    requests: list = []
    engine.fire_ev_request = requests.append
    result = engine.run_job(snap, engine.wake_up_ev)
    assert result.error is None, result.error
    assert requests == (["wake_up"] if wakes_up else [])
