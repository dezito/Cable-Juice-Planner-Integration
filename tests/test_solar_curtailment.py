"""The curtailment test of the solar charging (engine/control/curtailment.py, setup option solar_export_limited).

A system that limits its export cuts the sun to the load, so the live surplus is 0 although the sun has room. With the switch
on and only when everything says so, the car charges at the lowest step, the next plans judge it from what the sun did not
cover, and a car that works is tried one step higher at a time. A test that fails stops the car and waits (longer after every
failure), and the failed tests may cost 0.5 kWh a day. The readings are replaced here by a number the test chooses (the real
reading has its own tests below); missing, stale or estimated data never counts as a success.
"""
from __future__ import annotations

import datetime

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine.control.curtailment import COOLDOWN, IDLE, PROBING, RIDING, judge_test, step_amps
from custom_components.cable_juice_planner.engine.history.history import History
from custom_components.cable_juice_planner.utils.battmind import BATTMIND_DOMAIN, battmind_export_limited

from .engine_helpers import DAY, PLUGGED_IN, TEXTS, _phase_run, snapshot



def _option(engine, on: bool) -> None:
    """The setup option "the system limits export" (a fixed setup: no switch, no entity)."""
    engine.config["solar"]["export_limited"] = on
STOP = [0, 0, 0]
LOWEST = [6, 0, 0]  # 1380 W: the lowest solar step of the default options
SECOND = [7, 0, 0]  # 1610 W
OK = {"deficit": 40.0, "draw": 1380.0, "solar": 3000.0, "charging": 0.0}  # the sun covers the house and the car
FAILED = {"deficit": 1300.0, "draw": 1380.0, "solar": 1700.0, "charging": 0.0}  # the car runs on bought power


def _text(key: str, **fmt) -> str:
    return TEXTS[f"ui.charge_if_needed.{key}"].format(**fmt)


def _setup(monkeypatch: pytest.MonkeyPatch, options: dict | None = None, fields: dict | None = None):
    """A car waiting on solar charging whose surplus is 0, with a pinned sun that the forecast says has room. Returns the
    engine, run(minute, **settings) -> amps (the setup option is on unless the options say otherwise), and the readings the plan will see."""
    engine, plan = _phase_run(monkeypatch, {"solar_export_limited": True, **(options or {})}, fields)
    seen = {"reading": dict(OK), "forecast": True}
    monkeypatch.setattr(engine, "_curtailment_reading", lambda start, end, aged=None: None if seen["reading"] is None else dict(seen["reading"]))
    monkeypatch.setattr(engine, "_curtailment_forecast_ok", lambda lowest_w: seen["forecast"])

    def run(minute, watt: float = 0.0, **settings) -> list[int]:
        return plan(minute, watt, **settings)

    return engine, run, seen


def _rule_has(engine, key: str, **fmt) -> bool:
    return _text(key, **fmt) in engine.last_charging_rule_text


# --- the pure judgement -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("deficit", "draw", "verdict"),
    [
        (0.0, 1380.0, "ok"),
        (-300.0, 1380.0, "ok"),  # more sun than the load: nothing bought
        (200.0, 1380.0, "ok"),  # the band: 15 % of the car's draw (207 W), but never over 200 W ...
        (200.1, 1380.0, "fail"),
        (230.0, 3000.0, "fail"),  # ... so a step of one amp on 1 phase (230 W) bought whole is never a success
        (150.0, 700.0, "ok"),  # ... but at least 150 W
        (150.1, 700.0, "fail"),
        (1300.0, 1380.0, "fail"),
        (200.0, 3000.0, "ok"),  # 15 % of a car that draws 3 kW would be 450 W: the band stops at 200 W
        (500.0, 3000.0, "fail"),
        (0.0, 100.0, "no_load"),  # under a tenth of the step: the car did not start
        (0.0, 600.0, "ok"),  # a car that draws less than its step is judged by what it draws
        (400.0, 600.0, "fail"),
        (0.0, 690.0, "ok"),
        (None, 1380.0, "unknown"),
        (0.0, None, "unknown"),
        (float("nan"), 1380.0, "unknown"),
        (0.0, float("inf"), "unknown"),
        (True, 1380.0, "unknown"),
        ("0", 1380.0, "unknown"),
    ],
)
def test_the_verdict_on_a_window(deficit, draw, verdict: str) -> None:
    assert judge_test(deficit, draw, 1380.0) == verdict


def test_a_step_is_its_amps_on_as_many_phases_as_it_has() -> None:
    assert step_amps({"amp": 6.0, "phase": 1.0, "watt": 1380.0}) == [6.0, 0, 0]
    assert step_amps({"amp": 5.0, "phase": 3.0, "watt": 3450.0}) == [5.0, 5.0, 5.0]


def test_the_option_is_in_the_setup_only_and_off_by_default() -> None:
    assert "solar_curtailment_probe" not in const.SWITCH_SETTINGS  # a fixed setup: only in the config flow, no switch entity
    assert const.default_options()["solar_export_limited"] is False
    assert const.build_config(const.default_options())["solar"]["export_limited"] is False


# --- starting ---------------------------------------------------------------------------------------------------------


def test_with_the_option_off_nothing_is_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch, {"solar_export_limited": False})
    assert run(0) == STOP
    assert engine.curtail_state == IDLE


def test_a_pinned_sun_with_room_starts_a_test_at_the_lowest_step(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    assert run(0) == LOWEST
    assert (engine.charger_action, engine.curtail_state, engine.curtail_step_w) == ("charge", PROBING, 1380.0)
    assert _rule_has(engine, "curtailment_probing", watt=1380)


def test_a_surplus_that_already_gives_a_step_is_not_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    assert run(0, 3000.0) == [13, 0, 0]
    assert engine.curtail_state == IDLE


@pytest.mark.parametrize(
    ("what", "change"),
    [
        ("the forecast has no room", lambda engine, seen, monkeypatch: seen.update(forecast=False)),
        ("no reading", lambda engine, seen, monkeypatch: seen.update(reading=None)),
        ("the sun is not pinned to the load", lambda engine, seen, monkeypatch: seen["reading"].update(deficit=800.0)),
        ("the sun covers a whole step more than the load", lambda engine, seen, monkeypatch: seen["reading"].update(deficit=-1500.0)),
    ],
)
def test_a_test_needs_a_pinned_sun_that_the_forecast_says_has_room(monkeypatch: pytest.MonkeyPatch, what: str, change) -> None:
    """The reading is the start gate too (the real one: ``_curtailment_start_blocked``)."""
    engine, run, seen = _setup(monkeypatch)
    if what == "no reading":
        monkeypatch.setattr(engine, "_curtailment_reading", lambda start, end, aged=None: None)
    else:
        change(engine, seen, monkeypatch)
    assert run(0) == STOP, what
    assert engine.curtail_state == IDLE and engine.curtail_wh == 0.0


def test_a_sun_that_is_not_up_is_not_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    seen["reading"].update(solar=300.0, deficit=0.0)  # a sun under the production trigger
    assert run(0) == STOP


@pytest.mark.parametrize("listed", [None, []], ids=["no list", "an empty list"])
def test_without_knowing_the_expensive_hours_nothing_is_tested(monkeypatch: pytest.MonkeyPatch, listed: list | None) -> None:
    engine, run, _ = _setup(monkeypatch)
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", lambda *_: engine.charge_hours.update(expensive_hours=listed))
    assert run(0) == STOP


def test_in_an_expensive_hour_nothing_is_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    hour = datetime.datetime.combine(DAY, datetime.time(11))
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", lambda *_: engine.charge_hours.update(expensive_hours=[hour]))
    assert run(0) == STOP and engine.curtail_state == IDLE


def test_a_car_the_load_balancing_gives_nothing_is_not_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    assert run(0, site={"live": [0, 0, 0], "circuit_phases": None}) == STOP
    assert engine.curtail_state == IDLE


def test_a_charger_that_cannot_set_the_current_is_not_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    """It would charge at full power while it is tested, mostly on bought power."""
    engine, run, _ = _setup(monkeypatch, fields={"charger_amps_steps": False})
    assert run(0) == STOP and engine.curtail_state == IDLE


def test_without_solar_charging_nothing_is_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    assert run(0, solar_charging=False) == STOP and engine.curtail_state == IDLE


def test_manual_charging_is_not_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    run(0, allow_manual_charging_solar=True)
    assert engine.curtail_state == IDLE


@pytest.mark.parametrize(
    ("declared", "option", "tests"),
    [(None, True, True), (None, False, False), (True, True, True), (True, False, True), (False, True, False), (False, False, False)],
    ids=["no BattMind: option on", "no BattMind: option off", "BattMind limits: option on", "BattMind limits: option off", "BattMind does not: option on", "BattMind does not: option off"],
)
def test_battmind_is_the_master_when_it_is_installed(monkeypatch: pytest.MonkeyPatch, declared, option: bool, tests: bool) -> None:
    """BattMind is the house part: with it installed its option decides and CJP's own is not used; without it CJP's decides."""
    engine, run, _ = _setup(monkeypatch, {"solar_export_limited": option}, fields={"export_limited": declared})
    assert run(0) == (LOWEST if tests else STOP)


def test_battmind_that_stops_saying_the_system_limits_its_export_ends_a_running_test(monkeypatch: pytest.MonkeyPatch) -> None:
    fields = {"export_limited": True}
    engine, run, _ = _setup(monkeypatch, fields=fields)
    _option(engine, False)
    run(0)
    run(5)
    assert engine.curtail_state == RIDING
    fields["export_limited"] = False
    _option(engine, True)
    assert run(7) == STOP and engine.curtail_state == IDLE


# --- the judgement of a running test ----------------------------------------------------------------------------------


def test_a_test_is_not_judged_before_the_inverter_has_had_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """2 minutes of ramp-up: a failing reading at minute 2 is not looked at, one at minute 3 is."""
    engine, run, seen = _setup(monkeypatch)
    assert run(0) == LOWEST
    seen["reading"] = dict(FAILED)
    assert run(2) == LOWEST and engine.curtail_state == PROBING and engine.curtail_failures == 0
    assert run(3) == STOP and engine.curtail_state == COOLDOWN


def test_a_test_that_works_goes_on_as_a_ride_at_the_same_step(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    assert run(0) == LOWEST
    assert run(5) == LOWEST
    assert (engine.curtail_state, engine.curtail_failures) == (RIDING, 0)
    assert engine.curtail_wh == 0.0  # a step that works costs nothing here: the day's limit is for failed tests
    assert _rule_has(engine, "curtailment_riding", watt=1380)


def test_a_ride_keeps_the_step_when_the_surplus_is_only_the_cars_own_draw(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the car running the surplus is the car's draw: the normal solar rules would stop it at the lowest step."""
    engine, run, _ = _setup(monkeypatch)
    run(0)
    assert run(5, 1380.0) == LOWEST and engine.curtail_state == RIDING
    assert run(7, 1300.0) == LOWEST  # a little under the step: the normal rules alone would stop here


def test_a_surplus_that_gives_more_takes_over_from_the_ride(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    run(0)
    run(5)
    assert run(7, 3000.0) == [13, 0, 0]
    assert engine.curtail_state == IDLE and engine.curtail_failures == 0


def test_a_ride_tries_the_next_step_after_ten_minutes_on_this_one(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    run(0)
    assert run(5) == LOWEST
    assert run(9) == LOWEST
    assert run(10) == SECOND
    assert engine.curtail_step_w == 1610.0
    assert run(15) == SECOND  # the new step is judged from here, and the ride goes on
    assert run(20) == [8, 0, 0]


def test_a_ride_never_goes_above_the_solar_steps_the_load_balancing_leaves(monkeypatch: pytest.MonkeyPatch) -> None:
    site = {"live": [6, 6, 6], "circuit_phases": None}
    engine, run, _ = _setup(monkeypatch)
    assert run(0, site=site) == LOWEST
    run(5, site=site)
    assert run(10, site=site) == LOWEST  # 7 A would be limited to 6 A: no room, no step up
    assert engine.curtail_step_w == 1380.0


def test_a_step_that_buys_power_goes_back_to_the_one_that_worked_and_is_not_tried_again_for_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    run(0)
    run(5)
    assert run(10) == SECOND
    seen["reading"] = {"deficit": 230.0, "draw": 1610.0, "solar": 1700.0, "charging": 0.0}  # the whole amp was bought
    assert run(15) == LOWEST  # the 7 A did not work; the 6 A (what the sun covers: 1380 W) did
    assert (engine.curtail_state, engine.curtail_failures) == (RIDING, 0)  # no failed test: the ride goes on
    assert engine.curtail_wh == pytest.approx(230.0 * 5 / 60)
    seen["reading"] = dict(OK)
    assert run(20) == LOWEST
    assert run(25) == LOWEST  # ten minutes on 6 A but 7 A is blocked until minute 30
    assert run(30) == SECOND


def test_a_failed_test_stops_the_car_and_does_not_hold_it_on_bought_power(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    run(0)
    seen["reading"] = dict(FAILED)
    assert run(5) == STOP
    assert (engine.charger_action, engine.curtail_state, engine.curtail_failures) == ("stop", COOLDOWN, 1)
    assert engine.curtail_wh == pytest.approx(1300.0 * 5 / 60)
    assert _rule_has(engine, "curtailment_cooldown", minutes=10)
    # the wait before a solar stop would charge on at the lowest step: not after a failed test, and no start wait follows
    assert not _rule_has(engine, "solar_holding", minutes=10) and engine.solar_stopped_at is None and engine.solar_hold_since is None


def test_the_cost_of_a_failed_test_is_at_most_what_the_car_drew(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    run(0)
    seen["reading"] = {**FAILED, "deficit": 5000.0}  # the house itself took the power: only the car's draw is its cost
    run(5)
    assert engine.curtail_wh == pytest.approx(1380.0 * 5 / 60)


def test_the_next_test_waits_and_waits_longer_after_every_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    minute = 0
    for waited in (10, 20, 40):
        seen["reading"] = dict(OK)
        assert run(minute) == LOWEST, minute
        seen["reading"] = dict(FAILED)
        assert run(minute + 5) == STOP
        assert _rule_has(engine, "curtailment_cooldown", minutes=waited)
        assert run(minute + 5 + waited - 1) == STOP  # still waiting (a test that costs this is no reason to hurry)
        minute += 5 + waited


def test_a_missing_reading_is_a_failed_test_at_its_worst_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    run(0)
    # not the start gate's reading: the window of the running test is the first one asked for after the start
    calls = []

    def reading(start, end, aged=None):
        calls.append(start)
        return None

    monkeypatch.setattr(engine, "_curtailment_reading", reading)
    assert run(5) == STOP
    assert (engine.curtail_state, engine.curtail_failures) == (COOLDOWN, 1)
    assert engine.curtail_wh == pytest.approx(1380.0 * 5 / 60)
    assert calls  # it was looked at


def test_a_car_that_does_not_draw_is_not_a_failed_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """The charger did not start, or the load balancing gave nothing: nothing bought, nothing to learn. It waits a little."""
    engine, run, seen = _setup(monkeypatch)
    run(0)
    seen["reading"] = {**OK, "draw": 0.0}
    assert run(5) == STOP
    assert (engine.curtail_state, engine.curtail_failures, engine.curtail_wh) == (COOLDOWN, 0, 0.0)
    assert run(14) == STOP and run(15) == LOWEST


def test_after_the_cooldown_the_next_test_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    run(0)
    seen["reading"] = dict(FAILED)
    run(5)
    seen["reading"] = dict(OK)
    assert run(14) == STOP
    assert run(15) == LOWEST and engine.curtail_state == PROBING


def test_the_failed_tests_of_a_day_may_cost_half_a_kwh_and_the_next_day_starts_again(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    minute = 0
    for _ in range(12):
        seen["reading"] = dict(OK)
        if run(minute) != LOWEST:
            break
        seen["reading"] = dict(FAILED)
        run(minute + 5)
        minute += 5 + 60
    assert engine.curtail_wh <= const.CURTAILMENT_DAILY_WH
    assert engine.curtail_failures == 3  # a test reserves 1380 W for 8 minutes (184 Wh): the fourth does not fit after 325 Wh
    seen["reading"] = dict(OK)
    assert run(minute) == STOP
    assert _rule_has(engine, "curtailment_day_limit", kwh=0.5)
    assert run(24 * 60) == LOWEST  # the next day at 11:00
    assert (engine.curtail_failures, engine.curtail_wh) == (0, 0.0)


def test_a_step_up_that_could_cost_more_than_the_day_has_left_is_not_tried(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worst case of a step is all of it bought for a planning interval (1610 W for 5 minutes: 134 Wh)."""
    engine, run, _ = _setup(monkeypatch)
    run(0)
    run(5)
    engine.curtail_wh = const.CURTAILMENT_DAILY_WH - 100.0
    assert run(10) == LOWEST and engine.curtail_step_w == 1380.0
    assert engine.curtail_state == RIDING


def test_a_ride_ends_when_the_day_s_limit_is_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cost of a ride counts too: at the limit the car stops, whatever the step bought, and it is no failed test."""
    engine, run, _ = _setup(monkeypatch)
    run(0)
    run(5)
    engine.curtail_wh = const.CURTAILMENT_DAILY_WH
    assert run(10) == STOP
    assert (engine.curtail_state, engine.curtail_failures) == (IDLE, 0)
    assert run(15) == STOP and _rule_has(engine, "curtailment_day_limit", kwh=0.5)


def test_a_ride_judges_only_the_time_since_the_last_judgement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not the whole time on the step: a cloud at the end of a long ride must not be averaged away by the hours before it."""
    engine, run, seen = _setup(monkeypatch)
    windows = []

    def reading(start, end, aged=None):
        windows.append((start, end))
        return dict(seen["reading"])

    monkeypatch.setattr(engine, "_curtailment_reading", reading)
    run(0)
    run(5)
    run(7)
    run(12)
    windows = windows[1:]  # the first one is the start gate's
    assert len(windows) == 3
    assert windows[1][0] >= windows[0][1] and windows[2][0] >= windows[1][1]  # from where the last one ended
    assert (windows[2][1] - windows[2][0]) <= datetime.timedelta(minutes=5)


def test_a_failing_step_goes_down_to_the_step_the_sun_covers_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    run(0)
    run(5)
    assert run(10) == SECOND and run(20) == [8, 0, 0] and run(30) == [9, 0, 0]
    assert engine.curtail_step_w == 2070.0
    seen["reading"] = {"deficit": 600.0, "draw": 2070.0, "solar": 1700.0, "charging": 0.0}  # the sun covers 1470 W, and the band 200 W more
    assert run(35) == SECOND  # 1610 W: the highest step the sun covers, the 1840 W step is skipped
    assert engine.curtail_step_w == 1610.0
    assert 2070.0 in engine.curtail_blocked and 1840.0 not in engine.curtail_blocked
    assert (engine.curtail_state, engine.curtail_failures) == (RIDING, 0)


def test_a_failing_step_goes_back_to_the_step_that_was_judged_to_work_whatever_the_watts_say(monkeypatch: pytest.MonkeyPatch) -> None:
    """The measured watts and the nominal steps never match exactly (the voltage, the car): the step that worked is not given up."""
    engine, run, seen = _setup(monkeypatch)
    run(0)
    run(5)
    assert run(10) == SECOND
    seen["reading"] = {"deficit": 500.0, "draw": 1610.0, "solar": 1700.0, "charging": 0.0}  # the sun covers 1110 W: under the lowest step
    assert run(15) == LOWEST
    assert (engine.curtail_state, engine.curtail_failures, engine.curtail_step_w) == (RIDING, 0, 1380.0)
    assert 1610.0 in engine.curtail_blocked


def test_a_test_that_failed_at_the_lowest_step_is_a_failed_test_whatever_the_ride_did_before(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    run(0)
    seen["reading"] = {"deficit": 500.0, "draw": 1380.0, "solar": 1700.0, "charging": 0.0}
    assert run(5) == STOP
    assert (engine.curtail_state, engine.curtail_failures) == (COOLDOWN, 1)


def test_a_car_that_does_not_start_is_made_to_wait_longer_every_time(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    waits = []
    minute = 0
    for _ in range(3):
        seen["reading"] = dict(OK)
        assert run(minute) == LOWEST
        seen["reading"] = {**OK, "draw": 0.0}
        run(minute + 5)
        waits.append(round((engine.curtail_until - datetime.datetime.combine(DAY, datetime.time(11)) - datetime.timedelta(minutes=minute + 5)).total_seconds() / 60))
        minute += 5 + 60
    assert waits == [10, 20, 40]
    assert (engine.curtail_failures, engine.curtail_wh) == (0, 0.0)  # it costs nothing and is no failure


def test_a_ride_without_a_number_to_judge_by_stops_the_car(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sensor that is gone for an hour must not leave the car charging blind, step by step."""
    engine, run, seen = _setup(monkeypatch)
    run(0)
    run(5)
    seen["reading"] = None
    assert run(10) == STOP
    assert (engine.curtail_state, engine.curtail_failures) == (COOLDOWN, 1)
    assert engine.curtail_wh == pytest.approx(1380.0 * 5 / 60)  # only the time since the last judgement, at the worst case


def test_a_ride_into_an_expensive_hour_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    run(0)
    run(5)
    hour = datetime.datetime.combine(DAY, datetime.time(11))
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", lambda *_: engine.charge_hours.update(expensive_hours=[hour]))
    assert run(7) == STOP
    assert (engine.curtail_state, engine.curtail_failures) == (IDLE, 0)


def test_a_ride_never_changes_the_number_of_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    """The step from 1 phase to 3 is the damping's to make: a ride stays on the phases it started on."""
    engine, run, seen = _setup(monkeypatch)
    run(0)
    steps = []
    for minute in range(5, 200, 5):
        seen["reading"] = dict(OK, draw=engine.curtail_step_w or 1380.0)  # the car draws its step
        run(minute)
        steps.append(engine.curtail_step_w)
    held = [key for key in steps if key is not None]
    one_phase = [key for key, step in engine.charging_power_dict().items() if int(step["phase"]) == 1]
    assert max(held) > 1380.0  # it did step up ...
    assert max(held) <= max(one_phase)  # ... but never into the 3-phase steps


def test_the_day_s_cost_survives_a_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    run(0)
    seen["reading"] = dict(FAILED)
    run(5)
    saved = engine.curtailment_runtime()
    assert saved["failures"] == 1 and saved["wh"] == pytest.approx(1300.0 * 5 / 60, abs=0.1)
    noon = datetime.datetime.combine(DAY, datetime.time(11))
    again, _, _ = _setup(monkeypatch)
    monkeypatch.setattr(again, "now", lambda: noon)
    again.curtailment_restore(saved)
    assert (again.curtail_failures, again.curtail_wh) == (1, saved["wh"])
    for broken in (None, "x", {}, {"day": "no", "wh": 1, "failures": 1}, {**saved, "wh": float("nan")}, {**saved, "wh": -1}, {**saved, "day": "2001-01-01"}):
        fresh, _, _ = _setup(monkeypatch)
        monkeypatch.setattr(fresh, "now", lambda: noon)
        fresh.curtailment_restore(broken)
        assert (fresh.curtail_failures, fresh.curtail_wh) == (0, 0.0)


def test_a_test_that_breaks_does_not_take_the_plan_with_it(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)

    def broken(*_):
        raise RuntimeError("boom")

    monkeypatch.setattr(engine, "_curtailment_start", broken)
    assert run(0) == STOP
    assert engine.curtail_state == COOLDOWN


def test_a_test_ends_without_a_verdict_when_no_rule_uses_its_amps(monkeypatch: pytest.MonkeyPatch) -> None:
    """The start wait after a stop (or any other rule) decides: the car did not charge on the test, so nothing is judged."""
    engine, run, _ = _setup(monkeypatch)
    monkeypatch.setattr(engine, "solar_start_waiting", lambda: True)
    assert run(0) == STOP
    assert (engine.curtail_state, engine.curtail_failures, engine.curtail_wh) == (IDLE, 0, 0.0)


def test_a_gate_that_closes_ends_a_running_test_without_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    run(0)
    run(5)
    _option(engine, False)
    assert run(7) == STOP
    assert (engine.curtail_state, engine.curtail_failures) == (IDLE, 0)


def test_a_cooldown_survives_the_option_being_turned_off_and_on(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, seen = _setup(monkeypatch)
    run(0)
    seen["reading"] = dict(FAILED)
    run(5)
    _option(engine, False)
    run(6)
    _option(engine, True)
    seen["reading"] = dict(OK)
    assert run(7) == STOP and engine.curtail_state == COOLDOWN


def test_a_steps_change_during_a_test_ends_it(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run, _ = _setup(monkeypatch)
    run(0)
    engine.curtail_step_w = 1234.5  # a step that is no step of the options
    assert run(5) == STOP and engine.curtail_state == IDLE


# --- the real reading ------------------------------------------------------------------------------------------------


def _read(monkeypatch: pytest.MonkeyPatch, values: dict, ages: dict | None = None, **settings):
    """The engine's own _curtailment_reading over the averages the history gives (None: the sensor has no number)."""
    engine, _ = _phase_run(monkeypatch)
    now = datetime.datetime.combine(DAY, datetime.time(11, 10))
    snap = snapshot(now, settings={"solar_charging": True, **settings}, **PLUGGED_IN)
    snap.report_ages = {"sensor.consumption": 1.0, "sensor.solar": 1.0, "sensor.charger_power": 1.0, **(ages or {})}  # fresh unless given

    def average(self, entity_id, start, end, convert_to=None, error_state=None):
        return values.get(entity_id, error_state)

    monkeypatch.setattr(History, "get_average_value", average)  # the history of a job is made at its start
    result = engine.run_job(snap, engine._curtailment_reading, now - datetime.timedelta(minutes=3), now)
    assert result.error is None, result.error
    return result.value


READINGS = {"sensor.consumption": 3000.0, "sensor.solar": 3000.0, "sensor.charger_power": 1380.0}


def test_the_reading_is_what_the_sun_does_not_cover_and_what_the_car_drew(monkeypatch: pytest.MonkeyPatch) -> None:
    reading = _read(monkeypatch, READINGS)
    assert reading["deficit"] == pytest.approx(0.0) and reading["draw"] == pytest.approx(1380.0) and reading["solar"] == pytest.approx(3000.0)
    reading = _read(monkeypatch, {**READINGS, "sensor.solar": 1700.0})
    assert reading["deficit"] == pytest.approx(1300.0)


@pytest.mark.parametrize("missing", ["sensor.consumption", "sensor.solar", "sensor.charger_power"])
def test_a_sensor_without_a_number_gives_no_reading_never_a_sun_that_covers_everything(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    """power_values() counts a missing solar sensor as 0 W and a missing consumption as 0 W: both look like a success."""
    assert _read(monkeypatch, {key: value for key, value in READINGS.items() if key != missing}) is None


@pytest.mark.parametrize("entity_id", ["sensor.consumption", "sensor.solar"])
def test_a_stale_sensor_gives_no_reading(monkeypatch: pytest.MonkeyPatch, entity_id: str) -> None:
    assert _read(monkeypatch, READINGS, ages={entity_id: const.CURTAILMENT_MAX_REPORT_SECONDS + 1.0}) is None
    assert _read(monkeypatch, READINGS, ages={entity_id: const.CURTAILMENT_MAX_REPORT_SECONDS - 1.0}) is not None


@pytest.mark.parametrize("entity_id", ["sensor.consumption", "sensor.solar"])
def test_a_sensor_that_has_no_report_age_is_stale_not_fresh(monkeypatch: pytest.MonkeyPatch, entity_id: str) -> None:
    """A removed state has no age: its last number is no measurement of the window."""
    engine, _ = _phase_run(monkeypatch)
    monkeypatch.setattr(History, "get_average_value", lambda self, entity_id, *args, **kwargs: READINGS.get(entity_id))
    now = datetime.datetime.combine(DAY, datetime.time(11, 10))
    snap = snapshot(now, settings={"solar_charging": True}, **PLUGGED_IN)
    snap.report_ages = {key: 1.0 for key in READINGS if key != entity_id}
    assert engine.run_job(snap, engine._curtailment_reading, now - datetime.timedelta(minutes=3), now).value is None


def test_a_charger_that_has_been_quiet_is_no_reason_to_fail_a_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """A charger that pushes its power only on a change reports nothing while it idles (a car that did not start)."""
    assert _read(monkeypatch, READINGS, ages={"sensor.charger_power": 5000.0}) is not None


def test_a_reading_the_charger_s_most_stood_in_for_is_no_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    """A charger on its own meter without a number counts its most in the house: right for a plan, no measurement of a test."""
    engine, _ = _phase_run(monkeypatch)
    monkeypatch.setattr(engine, "power_values", lambda **kwargs: {"estimated": True, "power_consumption": 0.0, "powerwall_charging_consumption": 0.0, "solar_production": 0.0, "ev_used_consumption": 0.0})
    monkeypatch.setattr(History, "get_average_value", lambda self, entity_id, *args, **kwargs: READINGS.get(entity_id))
    now = datetime.datetime.combine(DAY, datetime.time(11, 10))
    snap = snapshot(now, settings={"solar_charging": True}, **PLUGGED_IN)
    assert engine.run_job(snap, engine._curtailment_reading, now - datetime.timedelta(minutes=3), now).value is None


# --- the forecast ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rows", "ok"),
    [
        ({"kwh": 2.0}, True),  # 2000 W of surplus in the hour for a 1380 W step
        ({"kwh": 1.6}, False),  # under 1.2 times the step (1656 W)
        ({"kwh": 1.7}, True),
        ({}, False),  # no row for the hour: no forecast, never 0 and never enough
    ],
)
def test_the_forecast_needs_room_for_the_lowest_step_with_a_margin(monkeypatch: pytest.MonkeyPatch, rows: dict, ok: bool) -> None:
    engine, _ = _phase_run(monkeypatch)
    hour = datetime.datetime.combine(DAY, datetime.time(11))
    monkeypatch.setattr(engine, "get_solar_kwh_forecast", lambda: {hour: (rows["kwh"], 0.5)} if rows else {})
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 10)), settings={"solar_charging": True}, **PLUGGED_IN)
    assert engine.run_job(snap, engine._curtailment_forecast_ok, 1380.0).value is ok


def test_a_forecast_that_fails_is_no_room(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = _phase_run(monkeypatch)

    def broken():
        raise RuntimeError("no rows")

    monkeypatch.setattr(engine, "get_solar_kwh_forecast", broken)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 10)), settings={"solar_charging": True}, **PLUGGED_IN)
    assert engine.run_job(snap, engine._curtailment_forecast_ok, 1380.0).value is False


# --- what BattMind says ------------------------------------------------------------------------------------------------


async def test_battmind_says_whether_the_system_limits_its_export(hass: HomeAssistant) -> None:
    assert battmind_export_limited(hass) is None  # no BattMind: the switch decides
    # the main fuse entry has no solar options: it says nothing
    MockConfigEntry(domain=BATTMIND_DOMAIN, title="Main fuse", data={"site": True}, options={"solar_export_limited": True}).add_to_hass(hass)
    assert battmind_export_limited(hass) is None
    battery = MockConfigEntry(domain=BATTMIND_DOMAIN, title="Battery", data={}, options={})
    battery.add_to_hass(hass)
    assert battmind_export_limited(hass) is False  # its default
    hass.config_entries.async_update_entry(battery, options={"solar_export_limited": True})
    assert battmind_export_limited(hass) is True
    hass.config_entries.async_update_entry(battery, options={"solar_export_limited": "yes"})
    assert battmind_export_limited(hass) is False  # not a bool: its default, never a guess
    other = MockConfigEntry(domain=BATTMIND_DOMAIN, title="Second battery", data={}, options={"solar_export_limited": True})
    other.add_to_hass(hass)
    assert battmind_export_limited(hass) is True  # any of them


async def test_a_battmind_flexible_load_entry_is_no_battery(hass: HomeAssistant) -> None:
    """A flexible-load entry (data.flexible_load) has no solar options: it must never count as a battery with the default off."""
    MockConfigEntry(domain=BATTMIND_DOMAIN, title="Flexible load", data={"flexible_load": True}, options={}).add_to_hass(hass)
    assert battmind_export_limited(hass) is None  # alone: CJP's own setting decides
    MockConfigEntry(domain=BATTMIND_DOMAIN, title="Main fuse", data={"site": True}, options={"solar_export_limited": True}).add_to_hass(hass)
    assert battmind_export_limited(hass) is None  # main fuse + flexible load: still no battery
    battery = MockConfigEntry(domain=BATTMIND_DOMAIN, title="Battery", data={}, options={"solar_export_limited": True})
    battery.add_to_hass(hass)
    assert battmind_export_limited(hass) is True
    hass.config_entries.async_update_entry(battery, options={"solar_export_limited": False})
    assert battmind_export_limited(hass) is False  # the flexible load does not change the battery's own "off"


# --- the texts --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["curtailment_probing", "curtailment_riding", "curtailment_cooldown", "curtailment_day_limit"])
def test_the_rule_texts_have_the_same_placeholders_in_every_language(key: str) -> None:
    import json
    import re
    from pathlib import Path

    folder = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner" / "texts"
    found = {}
    for path in sorted(folder.glob("*.json")):
        text = json.loads(path.read_text(encoding="utf-8"))["ui"]["charge_if_needed"][key]
        found[path.stem] = sorted(re.findall(r"\{(\w+)\}", text))
    assert len({tuple(value) for value in found.values()}) == 1, found
    assert found["en"], key
