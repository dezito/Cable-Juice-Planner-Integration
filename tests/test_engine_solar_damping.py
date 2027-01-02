"""Solar charging without Home Assistant: the waits before the phases switch, before a stop and before the start after it."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import (
    ALL_FREE,
    DAY,
    ONE_PHASE,
    OPEN_CIRCUIT,
    PLUGGED_IN,
    SOLAR_OPTIONS,
    TEXTS,
    THREE_PHASES,
    UNPLUGGED,
    _phase_run,
    _site_snapshot,
    snapshot,
)


# --- solar: damping of the switch from 1 to 3 phases --------------------------------------------------------------
# With the defaults 3900 W is closest to 16 A on 1 phase (3680 W) and 4100 W to 6 A on 3 phases (4140 W).


def test_a_surplus_around_the_phase_boundary_does_not_switch_back_and_forth(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert [run(5 * i, watt) for i, watt in enumerate((3900, 4100, 3900, 4100, 3900, 4100))] == [ONE_PHASE] * 6


def test_a_surplus_that_lasts_switches_to_three_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE  # wanted from here
    assert run(10, 4100) == ONE_PHASE
    assert run(15, 4100) == THREE_PHASES  # 10 minutes later
    assert run(20, 4100) == THREE_PHASES


def test_a_falling_surplus_switches_to_one_phase_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Staying on 3 phases would buy grid power."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 4100) == THREE_PHASES  # nothing to switch from: no wait
    assert run(5, 3000) == [13, 0, 0]


def test_extra_planning_runs_do_not_shorten_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert [run(minute, 4100) for minute in (5, 6, 7, 8, 9, 14)] == [ONE_PHASE] * 6
    assert run(15, 4100) == THREE_PHASES


def test_a_run_a_few_seconds_early_still_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The planning jobs don't start on the same second every time."""
    _, run = _phase_run(monkeypatch)
    run(0, 3900)
    run(5 + 4 / 60, 4100)
    assert run(15, 4100) == THREE_PHASES


def test_an_interrupted_surplus_starts_the_wait_again(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    for minute, watt in ((0, 3900), (5, 4100), (10, 3900), (15, 4100), (20, 4100)):
        assert run(minute, watt) == ONE_PHASE, minute
    assert run(25, 4100) == THREE_PHASES


def test_after_a_stop_there_is_nothing_to_switch_from(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    off = {"solar_start_stop_damping": False}  # the phase damping alone: with it on, a stop is waited out
    assert run(0, 3900, **off) == ONE_PHASE
    assert run(5, 4100, **off) == ONE_PHASE
    assert run(10, 0, **off) == [0, 0, 0]
    assert run(15, 4100, **off) == THREE_PHASES


def test_other_charging_is_not_damped_and_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE
    assert run(10, 4100, allow_manual_charging_now=True) == [16, 16, 16]
    assert run(15, 4100) == THREE_PHASES


def test_manual_solar_charging_is_damped_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    manual = {"allow_manual_charging_solar": True}
    assert run(0, 3900, **manual) == ONE_PHASE
    assert run(5, 4100, **manual) == ONE_PHASE
    assert run(15, 4100, **manual) == THREE_PHASES


def test_the_wait_is_two_planning_intervals_when_that_is_longer(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch, {"cron_interval": 15})
    assert run(0, 3900) == ONE_PHASE
    assert run(15, 4100) == ONE_PHASE
    assert run(30, 4100) == ONE_PHASE
    assert run(45, 4100) == THREE_PHASES


def test_a_charger_without_one_phase_charging_is_not_damped(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch, {"charging_single_phase_max_amp": 0.0})
    assert run(0, 3500) == [5, 5, 5]
    assert run(5, 4800) == [7, 7, 7]
    assert run(10, 3500) == [5, 5, 5]
    assert run(15, 4800) == [7, 7, 7]


def test_the_held_current_stays_under_the_inverter_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {"inverter_discharging_power_limit": 4200.0})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 9000) == ONE_PHASE  # the plan would take 6 A on 3 phases (4140 W): held on the highest 1-phase step
    assert sum(ONE_PHASE) * engine.config["charger"]["power_voltage"] <= 4200


def test_a_shared_circuit_on_three_phases_is_not_held_on_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The car ahead decides the circuit's phases: held on 1 phase, the load balancing would give this car nothing."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100, site={"live": [16, 16, 16], "circuit_phases": 3}) == THREE_PHASES


def test_a_circuit_on_one_phase_stays_on_one_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    site = {"live": [16, 16, 16], "circuit_phases": 1}
    assert run(0, 3900, site=site) == ONE_PHASE
    assert run(5, 4100, site=site) == ONE_PHASE
    assert run(15, 4100, site=site) == ONE_PHASE


def test_a_long_gap_between_plans_starts_the_wait_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two runs an hour apart say nothing about the hour between them."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE
    assert run(65, 4100) == ONE_PHASE
    assert run(70, 4100) == ONE_PHASE
    assert run(75, 4100) == THREE_PHASES


def test_the_wait_is_in_real_minutes_when_the_clock_goes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    day = datetime.datetime(2026, 10, 25)
    assert run(day.replace(hour=2, minute=45), 3900) == ONE_PHASE
    assert run(day.replace(hour=2, minute=50), 4100) == ONE_PHASE
    assert run(day.replace(hour=2, minute=55), 4100) == ONE_PHASE
    assert run(day.replace(hour=2, minute=0, fold=1), 4100) == THREE_PHASES


def test_the_wait_counts_the_planning_runs_that_really_happen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The planning runs at least every 15 minutes, also with a longer interval chosen: two of them is 30 minutes."""
    engine, run = _phase_run(monkeypatch, {"cron_interval": 30})
    assert engine.solar_phase_up_wait() == datetime.timedelta(minutes=30)
    assert run(0, 3900) == ONE_PHASE
    assert [run(minute, 4100) for minute in (15, 30)] == [ONE_PHASE] * 2
    assert run(45, 4100) == THREE_PHASES


def test_a_charger_test_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 6)), settings={"solar_charging": True}, **PLUGGED_IN)
    result = engine.run_job(snap, engine.charger_test_hold, "charge", 6, 1, 120)
    assert result.error is None, result.error
    assert result.value["status"] == "ok"
    assert (engine.solar_phases, engine.solar_phases_up_since) == (0, None)


DAMPING_OFF = {"solar_phase_damping": False}


def test_the_phase_damping_is_a_solar_switch_that_is_on_by_default() -> None:
    """User decision: on unless switched off."""
    assert const.SWITCH_SETTINGS["solar_phase_damping"] == {"default": True, "requires": "solar"}


def test_with_the_damping_off_the_phases_follow_the_surplus_at_every_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    amps = [run(5 * i, watt, **DAMPING_OFF) for i, watt in enumerate((3900, 4100, 3900, 4100))]
    assert amps == [ONE_PHASE, THREE_PHASES, ONE_PHASE, THREE_PHASES]


def test_turning_the_damping_off_switches_at_once_and_on_again_knows_the_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE  # held
    assert run(6, 4100, **DAMPING_OFF) == THREE_PHASES
    assert run(10, 3900, **DAMPING_OFF) == ONE_PHASE
    assert run(11, 4100, solar_phase_damping=True) == ONE_PHASE  # the car is on 1 phase: the wait starts here
    assert run(15, 4100, solar_phase_damping=True) == ONE_PHASE
    assert run(21, 4100, solar_phase_damping=True) == THREE_PHASES


def test_the_charging_steps_leave_the_wait_out_when_the_inverter_stops_below_three_phases() -> None:
    engine = CJPEngine(const.build_config({**SOLAR_OPTIONS, "inverter_discharging_power_limit": 4000.0}), "cjp_test", TEXTS)
    assert TEXTS["ui.charging_amps.phase_wait"].format(minutes=10) not in engine.charging_amps_table()


def test_the_charging_steps_explain_the_wait_only_where_phases_switch() -> None:
    wait = TEXTS["ui.charging_amps.phase_wait"].format(minutes=10)
    options = {**SOLAR_OPTIONS}
    assert wait in CJPEngine(const.build_config(options), "cjp_test", TEXTS).charging_amps_table()
    one_phase_off = CJPEngine(const.build_config({**options, "charging_single_phase_max_amp": 0.0}), "cjp_test", TEXTS)
    assert wait not in one_phase_off.charging_amps_table()


# --- solar: waiting before a stop and before the start after it (user decision: both) ------------------------------
# With the defaults the lowest step is 6 A on 1 phase (1380 W); 1000 W is under it.

LOWEST = [6, 0, 0]
STOP = [0, 0, 0]
START_STOP_OFF = {"solar_start_stop_damping": False}


def _rule_has(engine: CJPEngine, key: str, minutes: int = 10) -> bool:
    return TEXTS[f"ui.charge_if_needed.{key}"].format(minutes=minutes) in engine.last_charging_rule_text


def test_the_start_stop_damping_is_a_solar_switch_that_is_on_by_default() -> None:
    assert const.SWITCH_SETTINGS["solar_start_stop_damping"] == {"default": True, "requires": "solar"}


def test_a_short_lack_of_surplus_does_not_stop_the_solar_charging(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000) == LOWEST  # the lowest step, never what it charged with before: as little bought as possible
    assert (engine.charger_action, _rule_has(engine, "solar_holding")) == ("charge", True)
    assert run(10, 0) == LOWEST
    assert run(15, 1000) == STOP  # too little for 10 minutes
    assert engine.charger_action == "stop"
    assert engine.current_circuit_amps == OPEN_CIRCUIT


@pytest.mark.parametrize(("steps", "first_dip"), [(False, STOP), (True, LOWEST), (None, LOWEST)], ids=["none", "has them", "not known"])
def test_there_is_no_wait_before_a_stop_when_the_automation_cannot_set_the_current(
    monkeypatch: pytest.MonkeyPatch, steps: bool | None, first_dip: list
) -> None:
    """A charger that can only start and stop would charge at full power while CJP waits, with the rest of it bought."""
    _, run = _phase_run(monkeypatch, fields={"charger_amps_steps": steps})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000) == first_dip


def test_the_start_is_still_waited_out_when_the_automation_cannot_set_the_current(monkeypatch: pytest.MonkeyPatch) -> None:
    """Waiting before a start buys nothing."""
    engine, run = _phase_run(monkeypatch, fields={"charger_amps_steps": False})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000) == STOP
    assert [run(minute, 3000) for minute in (10, 15)] == [STOP] * 2
    assert _rule_has(engine, "solar_waiting_to_start")
    assert run(20, 3000) == [13, 0, 0]


def test_only_a_surplus_that_lasts_starts_the_stop_wait_again(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000) == LOWEST
    assert [run(minute, 3000) for minute in (10, 15, 20)] == [[13, 0, 0]] * 3  # lasted the wait
    assert run(25, 1000) == LOWEST  # a new wait
    assert run(30, 1000) == LOWEST
    assert run(35, 1000) == STOP


@pytest.mark.parametrize(
    "surplus",
    [lambda minute: 3000 if minute % 15 == 0 else 0, lambda minute: 3000 if minute % 10 == 0 else 1000],
    ids=["one run of sun in three", "every other run"],
)
def test_a_flickering_surplus_never_keeps_the_car_on_grid_power(monkeypatch: pytest.MonkeyPatch, surplus) -> None:
    """A single run of sun must not buy another wait: otherwise the car would never stop and buy for ever."""
    _, run = _phase_run(monkeypatch)
    amps = [run(minute, surplus(minute)) for minute in range(0, 125, 5)]
    assert amps.count(LOWEST) <= 2
    assert amps[-1] == STOP


@pytest.mark.parametrize("before_off", [False, True], ids=["off from the start", "switched off on the way"])
def test_the_hold_works_with_the_phase_damping_off(monkeypatch: pytest.MonkeyPatch, before_off: bool) -> None:
    _, run = _phase_run(monkeypatch)
    off = {"solar_phase_damping": False}
    assert run(0, 3000, **({} if before_off else off)) == [13, 0, 0]
    assert run(60, 3000, **off) == [13, 0, 0]
    assert run(65, 1000, **off) == LOWEST
    assert run(125, 1000, **off) == STOP  # a long pause is not held, with this switch off too


def test_a_car_the_load_balancing_gave_nothing_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """It did not charge on the surplus before: the hold would start it on grid power when the site has room."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 3000, site={"live": [0, 0, 0], "circuit_phases": None}) == STOP
    assert run(5, 1000, site=ALL_FREE) == STOP


@pytest.mark.parametrize(
    ("first", "watt", "second"),
    [
        (ALL_FREE, 3000, {"live": [4, 16, 16], "circuit_phases": None}),
        ({"live": [16, 16, 16], "circuit_phases": 3}, 4800, {"live": [16, 16, 16], "circuit_phases": 3}),
    ],
    ids=["no room on the phase", "a shared circuit on 3 phases"],
)
def test_there_is_no_hold_the_load_balancing_would_turn_into_nothing(
    monkeypatch: pytest.MonkeyPatch, first: dict, watt: int, second: dict
) -> None:
    engine, run = _phase_run(monkeypatch)
    assert sum(run(0, watt, site=first)) > 0
    assert run(5, 1000, site=second) == STOP
    assert not _rule_has(engine, "solar_holding")


@pytest.mark.parametrize("listed", [None, []], ids=["no list", "an empty list"])
def test_without_knowing_the_expensive_hours_no_power_is_bought_to_wait(monkeypatch: pytest.MonkeyPatch, listed: list | None) -> None:
    """The list is empty when no price of the day is known."""
    engine, run = _phase_run(monkeypatch)
    assert run(0, 3000) == [13, 0, 0]
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", lambda *_: engine.charge_hours.update(expensive_hours=listed))
    assert run(5, 1000) == STOP


def test_the_start_after_a_stop_waits_for_a_surplus_that_lasts(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    for minute, watt in ((0, 3000), (5, 1000), (10, 1000), (15, 1000)):
        run(minute, watt)
    assert run(20, 3000) == STOP
    assert (engine.charger_action, _rule_has(engine, "solar_waiting_to_start")) == ("stop", True)
    assert run(25, 3000) == STOP
    assert run(30, 3000) == [13, 0, 0]


def test_an_interrupted_surplus_starts_the_start_wait_again_and_is_never_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a stop a blip must not buy another 10 minutes."""
    _, run = _phase_run(monkeypatch)
    for minute, watt in ((0, 3000), (5, 1000), (10, 1000), (15, 1000)):
        run(minute, watt)
    assert [run(minute, watt) for minute, watt in ((20, 3000), (25, 1000), (30, 3000), (35, 3000), (40, 3000))] == [
        STOP, STOP, STOP, STOP, [13, 0, 0],
    ]


def test_the_first_solar_start_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 0) == STOP
    assert run(5, 0) == STOP
    assert run(10, 3000) == [13, 0, 0]


def test_yesterdays_stop_does_not_delay_the_start_of_a_new_day(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    for minute, watt in ((0, 3000), (5, 1000), (10, 1000), (15, 1000)):
        run(minute, watt)
    tomorrow = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(11, 0))
    assert run(tomorrow, 3000) == [13, 0, 0]


@pytest.mark.parametrize(
    "other", [{"solar_charging": False}, {"allow_manual_charging_now": True}], ids=["every rule off", "another rule charges"]
)
def test_another_decision_ends_the_wait_and_is_never_held(monkeypatch: pytest.MonkeyPatch, other: dict) -> None:
    """Only too little surplus is waited out: anything else stops or starts at once, and solar starts at once after it."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000, **other) == ([16, 16, 16] if "allow_manual_charging_now" in other else STOP)
    assert run(10, 1000) == STOP  # nothing was charging on the surplus just before
    assert run(15, 3000) == [13, 0, 0]


def test_turning_every_rule_off_during_a_hold_stops_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    run(0, 3000)
    assert run(5, 1000) == LOWEST
    assert run(6, 1000, solar_charging=False) == STOP


def test_a_battery_at_the_max_level_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    run(0, 3000)
    monkeypatch.setattr(engine, "get_max_recommended_charge_limit_battery_level", lambda: 30.0)
    assert run(5, 1000) == STOP


def test_an_unplugged_car_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    run(0, 3000)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 5)), settings={"solar_charging": True}, **UNPLUGGED)
    snap.states["sensor.solar"] = "5000"
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda: (1000.0, 1000.0))
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert (engine.charger_action, engine.current_charging_amps) == ("stop", STOP)


def test_no_power_is_bought_to_wait_in_an_expensive_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    at = datetime.datetime.combine(DAY, datetime.time(16, 55))
    assert run(at, 3000) == [13, 0, 0]
    assert run(at.replace(hour=17, minute=0), 1000) == STOP


def test_a_long_pause_between_plans_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    run(0, 3000)
    assert run(60, 1000) == STOP


def test_the_wait_follows_a_longer_planning_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {"cron_interval": 15})
    run(0, 3000)
    assert [run(minute, 1000) for minute in (15, 30)] == [LOWEST] * 2
    assert _rule_has(engine, "solar_holding", 30)
    assert run(45, 1000) == STOP


def test_the_hold_uses_the_lowest_step_also_from_three_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 4800) == [7, 7, 7]
    assert run(5, 0) == LOWEST


def test_a_charger_that_only_uses_three_phases_is_held_on_its_lowest_step(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch, {"charging_single_phase_max_amp": 0.0})
    assert run(0, 4800) == [7, 7, 7]
    assert run(5, 0) == [5, 5, 5]


def test_manual_solar_only_never_buys_to_wait_but_waits_before_it_starts_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its name promises solar only, so it stops at once."""
    engine, run = _phase_run(monkeypatch)
    manual = {"allow_manual_charging_solar": True}
    assert run(0, 3000, **manual) == [13, 0, 0]
    assert run(5, 1000, **manual) == STOP
    assert run(10, 3000, **manual) == STOP
    assert _rule_has(engine, "solar_waiting_to_start")
    assert run(15, 3000, **manual) == STOP
    assert run(20, 3000, **manual) == [13, 0, 0]


def test_with_the_start_stop_damping_off_it_stops_and_starts_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert [run(minute, watt, **START_STOP_OFF) for minute, watt in ((0, 3000), (5, 1000), (10, 3000), (15, 0), (20, 3000))] == [
        [13, 0, 0], STOP, [13, 0, 0], STOP, [13, 0, 0],
    ]


def test_turning_the_start_stop_damping_off_ends_a_hold_and_a_start_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    run(0, 3000)
    assert run(5, 1000) == LOWEST
    assert run(6, 1000, **START_STOP_OFF) == STOP
    assert run(10, 3000) == [13, 0, 0]  # on again: the stop made while off is not waited out


def test_a_charger_test_ends_a_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    run(0, 3000)
    assert run(5, 1000) == LOWEST
    result = engine.run_job(_site_snapshot(ALL_FREE, 6), engine.charger_test_hold, "charge", 6, 1, 120)
    assert result.error is None and result.value["status"] == "ok", result.error
    assert (engine.solar_hold_since, engine.solar_stopped_at, engine.solar_phases) == (None, None, 0)


def test_grid_power_in_a_hold_is_priced_as_grid_power(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cost is split by what was measured: what a hold buys is never booked as free or as solar."""
    engine, run = _phase_run(monkeypatch)
    run(0, 3000)
    run(5, 400)
    monkeypatch.setattr(engine, "power_values", lambda **_: {"ev_used_consumption": 1380.0})
    monkeypatch.setattr(engine, "local_energy_available", lambda **_: (400.0, 400.0, 400.0, 0.0))
    monkeypatch.setattr(engine, "current_buy_price", lambda: 3.0)
    monkeypatch.setattr(engine, "get_solar_sell_price", lambda **_: 0.5)
    engine.solar_charging_trigger_on = 1380.0
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 6)), **PLUGGED_IN)
    result = engine.run_job(snap, engine.calc_kwh_price, 5)
    assert result.error is None, result.error
    grid_share = round((1380 - 400) / 1380, 2)
    solar_share = round(400 / 1380, 2)
    assert result.value == pytest.approx(grid_share * (3.0 - engine.price_provider.refund) + solar_share * 0.5, abs=0.002)


def test_the_charging_steps_explain_the_start_and_stop_wait() -> None:
    wait = TEXTS["ui.charging_amps.start_stop_wait"].format(minutes=10)
    assert wait in CJPEngine(const.build_config(SOLAR_OPTIONS), "cjp_test", TEXTS).charging_amps_table()
