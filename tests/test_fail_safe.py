"""The fail-safe of a failed plan (charge at max) when steps of the fail-safe fail too (engine/control/fail_safe.py).

What must hold whatever breaks: the car is given its current, never more than the load balancing has for it, and the next
interval tries again.
"""
from __future__ import annotations

import asyncio
import datetime
import itertools
import logging

import pytest

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .conftest import CHARGER_STATUS, async_advance, register_charger
from .engine_helpers import ALL_FREE, DAY, OPTIONS, PLUGGED_IN, TEXTS, _charger_amps, _circuit_amps, snapshot
from .site_helpers import CHARGER_B_STATUS, SETTLED, _amps, _settle, _setup_two_cars, _unload

NOW = datetime.datetime.combine(DAY, datetime.time(11, 0))
MAX = [16, 16, 16]
NOTHING = [0, 0, 0]
OLD = [6, 0, 0]
TEN_FREE = {"live": [10, 12, 14], "circuit_phases": None}
NONE_FREE = {"live": [3, 3, 3], "circuit_phases": None}

# what the fail-safe calls: its own steps, and what they call
STEPS = [
    "kwh_per_charge_reached", "verify_charge_limit", "publish_charging_limit", "ready_to_charge", "start_charging", "_publish_charger_action",
    "charging_history", "set_charging_rule", "set_charger_phase_limits", "is_entity_available", "set_circuit_phase_limits",
    "set_charger_charging_amps", "set_sensor_charging_amps", "charger_hold_amps",
]
SITE_STEPS = ["_apply_site_limit", "site_clamp", "charging_power_dict", "site_text", "notify_site_limit", "publish_site", "site_reservation", "site_urgent"]


def _fail(*args, **kwargs):
    raise RuntimeError("also this")


def _snap(minute: int = 0, site: dict | None = None, settings: dict | None = None):
    return snapshot(NOW + datetime.timedelta(minutes=minute), settings=settings, site=site, **PLUGGED_IN)


def _car(site: dict | None = None, options: dict | None = None) -> CJPEngine:
    """A car that charges at a low current (a solar step), and whose next plan fails."""
    engine = CJPEngine(const.build_config({**OPTIONS, **(options or {})}), "cjp_test", TEXTS)
    assert engine.run_job(_snap(-5, site), engine.startup, {}).error is None

    def low() -> None:
        engine.start_charging()
        engine.set_charger_phase_limits(list(OLD), list(OLD))

    assert engine.run_job(_snap(-1, site), low).error is None
    assert engine.current_charging_amps == OLD
    return engine


def _run(engine: CJPEngine, minute: int = 0, site: dict | None = None, settings: dict | None = None, func: str = "charge_if_needed"):
    result = engine.run_job(_snap(minute, site, settings), getattr(engine, func))
    assert result.error is None, result.error
    return result


def _published(result) -> tuple[str, list[int], list[int]]:
    """What the charger automation reads: the action, the amps (the sensors and the action's own must agree) and the circuit."""
    attributes = result.attributes["charger_action"]
    amps = [int(a) for a in _charger_amps(result)]
    assert [attributes[f"phase_{i}_amps"] for i in (1, 2, 3)] == amps
    return result.states["charger_action"], amps, [int(a) for a in _circuit_amps(result)]


# --- one step after the other -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("failing", STEPS)
def test_a_step_that_fails_leaves_the_car_at_max(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    engine = _car()
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    monkeypatch.setattr(engine, failing, _fail)
    result = _run(engine)
    assert _published(result) == ("charge", MAX, MAX)
    attributes = result.attributes["charger_action"]
    assert attributes["mode"] == "error" and attributes["charger_enabled"] is True
    assert attributes["updated"].startswith("2026-10-22T11:00")


@pytest.mark.parametrize("failing", [*STEPS, *SITE_STEPS])
def test_a_step_that_fails_leaves_the_car_at_what_the_load_balancing_has_for_it(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    """The phase with the least room decides (10 A), and the load balancing is told what the car now asks for."""
    engine = _car(TEN_FREE)
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    monkeypatch.setattr(engine, failing, _fail)
    result = _run(engine, site=TEN_FREE)
    assert _published(result) == ("charge", [10, 10, 10], [10, 10, 10])
    assert result.attributes["charger_action"]["mode"] == "error"
    if failing not in ("publish_site", "site_urgent"):
        assert result.site["request"] == [10, 10, 10] and result.site["wish"] == MAX


@pytest.mark.parametrize("failing", [*STEPS, *SITE_STEPS])
def test_a_step_that_fails_never_gives_current_the_load_balancing_does_not_have(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    engine = _car(TEN_FREE)
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    monkeypatch.setattr(engine, failing, _fail)
    result = _run(engine, site=NONE_FREE)
    assert _published(result) == ("stop", NOTHING, NOTHING)
    if failing != "publish_site":
        assert result.site["request"] == NOTHING


def test_everything_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    for site, expected in ((None, ("charge", MAX, MAX)), (TEN_FREE, ("charge", [10, 10, 10], [10, 10, 10])), (NONE_FREE, ("stop", NOTHING, NOTHING))):
        with monkeypatch.context() as patch:
            engine = _car(site and TEN_FREE)
            for name in ["cheap_grid_charge_hours", "is_battery_fully_charged", "curtailment_finish", *STEPS, *(SITE_STEPS if site else [])]:
                patch.setattr(engine, name, _fail)
            result = _run(engine, site=site)
            assert _published(result) == expected
            assert result.attributes["charger_action"]["updated"].startswith("2026-10-22T11:00")


@pytest.mark.parametrize("other", ["publish_charging_limit", "charging_history", "set_charging_rule"])
def test_the_other_steps_still_run(monkeypatch: pytest.MonkeyPatch, other: str) -> None:
    engine = _car()
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    monkeypatch.setattr(engine, other, _fail)
    result = _run(engine)
    if other == "charging_history":  # (the limit asks whether the car is ready, which sets a rule: it fails with the rule)
        assert result.states["charging_limit"] == engine.get_max_recommended_charge_limit_battery_level()
    if other != "charging_history":
        assert engine.current_charging_session["start"] is not None
    if other != "set_charging_rule":
        assert TEXTS["ui.charge_if_needed.error_charging_max"] in result.states["current_charging_rule"]


# --- the load balancing's share -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("live", [None, "unknown", [], [16, 16], [16, None, 16], [16, float("nan"), 16], [16, "x", 16]])
def test_a_share_that_is_not_known_gives_no_current(live) -> None:
    """The rule of the load balancing for a house it knows nothing of: none until it does. Then the car is charged again."""
    engine = _car(TEN_FREE)
    engine.cheap_grid_charge_hours = _fail
    result = _run(engine, site={"live": live, "circuit_phases": None})
    assert _published(result) == ("stop", NOTHING, NOTHING)
    assert result.site["request"] == NOTHING and result.site["wish"] == MAX
    assert TEXTS["ui.site.waiting"] in result.states["current_charging_rule"]
    assert any("share of the grid connection" in message for message, _title, _id in result.notifications)
    result = _run(engine, 5, site=TEN_FREE)
    assert _published(result) == ("charge", [10, 10, 10], [10, 10, 10])
    assert TEXTS["ui.site.waiting"] not in result.states["current_charging_rule"]


def test_a_fail_safe_without_room_is_not_published_as_the_error_mode() -> None:
    """The charger automation starts the charger on the mode "error", whatever the action says: not when there is no current for it."""
    engine = _car(TEN_FREE)
    engine.cheap_grid_charge_hours = _fail
    result = _run(engine, site=NONE_FREE)
    assert _published(result) == ("stop", NOTHING, NOTHING)
    assert result.attributes["charger_action"]["mode"] == "normal"
    assert engine.plan_failed and engine.charger_mode == "error", "the engine still knows"
    assert _run(engine, 5, site=ALL_FREE).attributes["charger_action"]["mode"] == "error"


def _mode(result) -> str:
    return result.attributes["charger_action"]["mode"]


def test_the_load_balancings_own_stop_ends_the_error_mode_too() -> None:
    """Between two plans: an action "stop" with the mode "error" would start the charger when its automation sees the mode anew."""
    engine = _car(ALL_FREE)
    engine.cheap_grid_charge_hours = _fail
    assert _mode(_run(engine, site=ALL_FREE)) == "error"
    result = _run(engine, 1, site=NONE_FREE, func="site_limit")
    assert _published(result) == ("stop", NOTHING, NOTHING) and _mode(result) == "normal"
    assert result.attributes["charger_action"]["plan_failed"] is True
    assert _published(_run(engine, 2, site=ALL_FREE, func="recalculate")) == ("charge", MAX, MAX)


def test_a_share_that_swings_shows_the_error_mode_once() -> None:
    """The blueprints notify and start the charger every time the mode becomes "error": once for a planner that keeps failing, not
    at every swing around the car's 6 A. The charge itself comes from the action, and plan_failed says it all the time."""
    engine = _car(ALL_FREE)
    engine.cheap_grid_charge_hours = _fail
    seen = []
    for number in range(12):
        result = _run(engine, 5 * number, site=NONE_FREE if number % 2 else ALL_FREE)
        assert _published(result)[0] == ("stop" if number % 2 else "charge")
        assert result.attributes["charger_action"]["plan_failed"] is True
        seen.append(_mode(result))
    assert seen == ["error"] + ["normal"] * 11
    # a planner that worked in between: a new failure
    del engine.cheap_grid_charge_hours
    result = _run(engine, 61, site=ALL_FREE)
    assert _mode(result) == "normal" and result.attributes["charger_action"]["plan_failed"] is False
    engine.cheap_grid_charge_hours = _fail
    assert _mode(_run(engine, 65, site=ALL_FREE)) == "error"


def test_a_failure_without_room_shows_the_error_mode_when_there_is_room() -> None:
    engine = _car(ALL_FREE)
    engine.cheap_grid_charge_hours = _fail
    assert [_mode(_run(engine, 5 * n, site=site)) for n, site in enumerate((NONE_FREE, NONE_FREE, ALL_FREE, ALL_FREE))] == ["normal", "normal", "error", "error"]


@pytest.mark.parametrize(
    ("site", "rule", "notice"),
    [
        (None, "error_charging_max", "setting charger and car to max"),
        (ALL_FREE, "error_charging_max", "setting charger and car to max"),
        (TEN_FREE, "error_charging_limited", "10 A on 3 phase(s)"),
        (NONE_FREE, "error_no_current", "the charger is stopped"),
    ],
)
def test_the_texts_say_what_the_fail_safe_did(site: dict | None, rule: str, notice: str) -> None:
    engine = _car(site and ALL_FREE)
    engine.cheap_grid_charge_hours = _fail
    result = _run(engine, site=site)
    assert TEXTS[f"ui.charge_if_needed.{rule}"] in result.states["current_charging_rule"]
    notices = [message for message, _title, notification_id in result.notifications if notification_id == "cjp_test_charge_if_needed_restart_count_error"]
    assert len(notices) == 1 and notice in notices[0]
    assert "to max" in notices[0] or "error_charging_max" != rule


def test_the_rule_follows_the_load_balancing_between_two_plans() -> None:
    engine = _car(ALL_FREE)
    engine.cheap_grid_charge_hours = _fail
    _run(engine, site=ALL_FREE)
    for minute, (site, rule) in enumerate(((TEN_FREE, "error_charging_limited"), (ALL_FREE, "error_charging_max"), (NONE_FREE, "error_no_current")), start=1):
        result = _run(engine, minute, site=site, func="site_limit")
        assert TEXTS[f"ui.charge_if_needed.{rule}"] in result.states["current_charging_rule"]
        assert result.notifications == [], "only the failed plan notifies"


def test_the_load_balancing_has_nothing_while_the_share_is_unknown_also_for_a_plan_that_works() -> None:
    engine = _car(TEN_FREE)
    assert engine.run_job(_snap(0, {"live": None}), engine.site_clamp, MAX).value == NOTHING
    assert engine.run_job(_snap(0), engine.site_clamp, MAX).value == MAX, "no load balancing: no limit"
    result = _run(engine, 1, site={"live": None}, func="site_limit")
    assert _published(result) == ("stop", NOTHING, NOTHING) and result.site["request"] == NOTHING


@pytest.mark.parametrize("func", ["publish_site", "charge_if_needed", "site_limit"])
def test_the_load_balancing_is_told_the_new_current_when_the_usual_way_fails(monkeypatch: pytest.MonkeyPatch, func: str) -> None:
    engine = _car(ALL_FREE)
    hour = NOW.replace(hour=13)
    engine.charge_hours = {hour: {"kWh": 5.0}}
    _run(engine, site=ALL_FREE, func="publish_site")
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    if func == "publish_site":
        monkeypatch.setattr(engine, "site_urgent", _fail)
        result = engine.run_job(_snap(1, ALL_FREE), engine.publish_site)
        assert result.site["request"] == OLD
        return
    monkeypatch.setattr(engine, "publish_site", _fail)
    result = _run(engine, 1, site=ALL_FREE, func=func)
    expected = MAX if func == "charge_if_needed" else OLD
    assert _published(result)[1] == expected
    assert result.site == {"reservation": {hour: MAX}, "request": expected, "wish": expected, "urgent": False}


def test_a_current_the_load_balancing_cannot_be_told_is_not_published(monkeypatch: pytest.MonkeyPatch) -> None:
    """It counts with what it was told last (6 A on one phase): the car gets no more than that."""
    engine = _car(ALL_FREE)
    _run(engine, -1, site=ALL_FREE, func="publish_site")
    for name in ("cheap_grid_charge_hours", "publish_site", "publish_site_simply"):
        monkeypatch.setattr(engine, name, _fail)
    result = _run(engine, site=ALL_FREE)
    assert result.site is None and _published(result) == ("charge", OLD, OLD)
    monkeypatch.undo()
    engine.cheap_grid_charge_hours = _fail
    assert _published(_run(engine, 5, site=ALL_FREE)) == ("charge", MAX, MAX)


def test_island_operation_still_decides_the_current(monkeypatch: pytest.MonkeyPatch) -> None:
    island = {"live": [8, 8, 8], "circuit_phases": None, "islanded": True}
    engine = _car(TEN_FREE)
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    for minute, failing in enumerate((None, "_apply_site_limit", "charging_power_dict")):
        if failing:
            monkeypatch.setattr(engine, failing, _fail)
        assert _published(_run(engine, minute, site=island)) == ("charge", [8, 8, 8], [8, 8, 8])


@pytest.mark.parametrize(
    "options",
    [
        {}, {"charging_phases": 1.0}, {"charging_phases": 1.0, "charging_max_amp": 32.0}, {"charging_max_amp": 32.0},
        {"charging_phases": 2.0}, {"charging_single_phase_max_amp": 0.0}, {"charging_three_phase_min_amp": 8.0},
        {"charging_single_phase_min_amp": 10.0, "charging_single_phase_max_amp": 32.0, "charging_max_amp": 32.0},
    ],
)
def test_the_simple_share_is_never_above_the_load_balancings_own(monkeypatch: pytest.MonkeyPatch, options: dict) -> None:
    """Never more on a phase than it has, never more power than the usual calculation gives, and the same circuit phases."""
    engine = CJPEngine(const.build_config({**OPTIONS, **options}), "cjp_test", TEXTS)
    most = (engine._max_amps() + [0, 0, 0])[:3]
    given = 0
    for live in itertools.product((0, 5, 5.9, 6, 7, 10.5, 16, 40), repeat=3):
        for circuit in (None, 1, 3):
            for wanted in (most, [6, 0, 0], [min(most[0], 9) if a else 0 for a in most]):
                site = {"live": list(live), "circuit_phases": circuit}

                def both() -> tuple[list, list]:
                    usual = engine.site_clamp(wanted)
                    with monkeypatch.context() as patch:
                        patch.setattr(engine, "site_clamp", _fail)
                        return usual, engine.site_amps_simply(wanted)

                usual, simple = engine.run_job(_snap(0, site), both).value
                case = (options, live, circuit, wanted, usual, simple)
                assert all(a <= room and a <= max(wanted) for a, room in zip(simple, live)), case
                assert sum(simple) <= sum(usual), case
                given += any(simple)
    assert given, "it gives current where there is room"


def test_an_overload_is_limited_also_when_the_step_that_does_it_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The load balancing's own job between two plans (a phase above the fuse): the car may not stay at its old current."""
    engine = _car(ALL_FREE)
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    assert _published(_run(engine, site=ALL_FREE))[1] == MAX
    monkeypatch.setattr(engine, "is_entity_available", _fail)
    result = _run(engine, 1, site=TEN_FREE, func="site_limit")
    assert _published(result) == ("charge", [10, 10, 10], [10, 10, 10]) and result.site["request"] == [10, 10, 10]
    monkeypatch.setattr(engine, "charging_power_dict", _fail)
    result = _run(engine, 2, site=NONE_FREE, func="site_limit")
    assert _published(result) == ("stop", NOTHING, NOTHING) and result.site["request"] == NOTHING
    # and it never asks for more than the plan did
    monkeypatch.undo()
    engine = _car(ALL_FREE)
    monkeypatch.setattr(engine, "set_charger_phase_limits", _fail)
    assert _published(_run(engine, 1, site=ALL_FREE, func="site_limit")) == ("charge", OLD, OLD)


def test_a_reservation_that_fails_keeps_what_the_other_cars_were_told(monkeypatch: pytest.MonkeyPatch) -> None:
    """No reservation would read as room for the cars behind in the hours this car has planned."""
    engine = _car(ALL_FREE)
    hour = NOW.replace(hour=13)
    engine.charge_hours = {hour: {"kWh": 5.0}}
    assert _run(engine, site=ALL_FREE, func="publish_site").site["reservation"] == {hour: MAX}
    monkeypatch.setattr(engine, "site_reservation", _fail)
    result = _run(engine, 5, site=ALL_FREE, func="publish_site")
    assert result.site["reservation"] == {hour: MAX} and result.site["request"] == OLD


# --- what stops the charging keeps its rule -----------------------------------------------------------------------------

@pytest.mark.parametrize("failing", [None, "set_charger_phase_limits", "start_charging"])
def test_a_charging_method_that_does_not_charge_is_still_charged_when_the_calculation_fails(monkeypatch: pytest.MonkeyPatch, failing: str | None) -> None:
    """User decision (AGENTS.md): the error mode charges at max, also with Do not charge."""
    engine = _car()
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    if failing:
        monkeypatch.setattr(engine, failing, _fail)
    result = _run(engine, settings={"charging_method": const.CHARGING_METHOD_OFF})
    assert _published(result) == ("charge", MAX, MAX)


@pytest.mark.parametrize("site", [None, TEN_FREE])
@pytest.mark.parametrize("failing", [[], ["stop_charging"], ["set_charger_phase_limits"], ["set_charging_rule"], STEPS[1:]])
def test_the_kwh_per_charge_limit_stays_a_stop(monkeypatch: pytest.MonkeyPatch, failing: list[str], site: dict | None) -> None:
    """Known to be reached: stopped at 0 A and not the error mode, whatever fails."""
    engine = _car(site)
    monkeypatch.setattr(engine, "kwh_per_charge_reached", lambda: True)
    for name in ["cheap_grid_charge_hours", *failing]:
        monkeypatch.setattr(engine, name, _fail)
    result = _run(engine, site=site)
    assert _published(result)[:2] == ("stop", NOTHING)
    assert result.attributes["charger_action"]["mode"] == "normal" and engine.plan_failed
    if site:
        assert result.site["request"] == result.site["wish"] == NOTHING


def test_a_notification_that_fails_keeps_neither_the_current_nor_the_reload_back(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _car()
    for name in ("cheap_grid_charge_hours", "persistent_notification"):
        monkeypatch.setattr(engine, name, _fail)
    reloads = []
    for number in range(4):
        result = _run(engine, 5 * number)
        assert _published(result) == ("charge", MAX, MAX)
        reloads.append(result.request_reload)
    assert reloads == [False, False, False, True]


def test_the_charger_test_keeps_its_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _car()
    assert engine.run_job(_snap(), engine.charger_test_hold, "charge", 10, 1, 600).value["status"] == "ok"
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    assert _published(_run(engine, 1))[1] == [10, 0, 0]
    # the load balancing still limits what the test holds, also when the step that does it fails
    monkeypatch.setattr(engine, "set_charger_phase_limits", _fail)
    engine.requested_charger_amps = engine.requested_circuit_amps = [10, 0, 0]
    result = _run(engine, 2, site=NONE_FREE, func="site_limit")
    assert _published(result)[:2] == ("stop", NOTHING)
    assert engine._charger_hold is not None and engine.charger_action == "charge", "the test goes on with its own action"


@pytest.mark.parametrize("func", ["site_limit", "cron", "charge_if_needed"])
@pytest.mark.parametrize("failing", [["_charger_test_restore"], ["_charger_test_restore", "set_charger_phase_limits"], ["set_charging_rule"], ["_charger_restart_reset"]])
def test_a_charger_test_that_ran_out_never_leaves_its_current_over_the_share(monkeypatch: pytest.MonkeyPatch, failing: list[str], func: str) -> None:
    """The hold ends by itself in the next job, and what puts the plan's values back fails."""
    engine = _car(ALL_FREE)
    assert engine.run_job(_snap(0, ALL_FREE), engine.charger_test_hold, "charge", 16, 3, 60).value["status"] == "ok"
    assert engine.current_charging_amps == MAX
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    for name in failing:
        monkeypatch.setattr(engine, name, _fail)
    result = _run(engine, 5, site=TEN_FREE, func=func)
    action, amps, circuit = _published(result)
    assert engine._charger_hold is None and action == "charge"
    # between two plans what was published before the test (one phase, 6 A), else the fail-safe's
    assert (amps, circuit) == ((OLD, OLD) if func == "site_limit" else ([10, 10, 10], [10, 10, 10]))
    assert result.site["request"] == amps


@pytest.mark.parametrize("func", ["cron", "charge_if_needed"])
@pytest.mark.parametrize("failing", ["set_charger_phase_limits", "_publish_charger_action", "publish_site"])
def test_a_charger_test_that_runs_stays_within_the_share_when_a_step_fails(monkeypatch: pytest.MonkeyPatch, failing: str, func: str) -> None:
    engine = _car(ALL_FREE)
    assert engine.run_job(_snap(0, ALL_FREE), engine.charger_test_hold, "charge", 16, 3, 600).value["status"] == "ok"
    monkeypatch.setattr(engine, failing, _fail)
    result = _run(engine, 5, site=TEN_FREE, func=func)
    assert _published(result) == ("charge", [10, 10, 10], [10, 10, 10]) and result.site["request"] == [10, 10, 10]
    attributes = result.attributes["charger_action"]
    assert attributes["mode"] == "normal" and attributes["updated"].startswith("2026-10-22T11:05")


# --- again, and over ----------------------------------------------------------------------------------------------------

def test_the_next_interval_tries_again_and_the_plan_takes_over(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _car(TEN_FREE)
    with monkeypatch.context() as patch:
        patch.setattr(engine, "cheap_grid_charge_hours", _fail)
        with monkeypatch.context() as inner:
            inner.setattr(engine, "set_charger_phase_limits", _fail)
            assert _published(_run(engine, site=TEN_FREE))[1] == [10, 10, 10]
        # the step works again: the usual way, with what the load balancing has now
        assert _published(_run(engine, 5, site=ALL_FREE)) == ("charge", MAX, MAX)
        assert engine.requested_charger_amps == MAX
    result = _run(engine, 10, site=ALL_FREE, settings={"typical_daily_distance": 0.0})
    assert engine.error_count == 0 and engine.charger_mode == "normal"
    assert _published(result)[:2] == ("stop", NOTHING)
    assert result.attributes["charger_action"]["mode"] == "normal"


def test_a_failure_is_told_once_in_the_log_and_in_the_notification(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    engine = _car()

    def told() -> int:
        count = sum(record.levelno >= logging.WARNING and "the current" in record.getMessage() for record in caplog.records)
        caplog.clear()
        return count

    with monkeypatch.context() as patch:
        patch.setattr(engine, "cheap_grid_charge_hours", _fail)
        patch.setattr(engine, "set_charger_phase_limits", _fail)
        counts = []
        for number in range(6):
            result = _run(engine, 5 * number)
            counts.append(told())
            # one notification: the last text of an id is the one that is shown
            shown = {notification_id: message for message, _title, notification_id in result.notifications}
            assert "the current" in shown["cjp_test_charge_if_needed_restart_count_error"]
        assert counts == [1, 0, 0, 0, 0, 0]
    _run(engine, 30)
    with monkeypatch.context() as patch:
        patch.setattr(engine, "cheap_grid_charge_hours", _fail)
        result = _run(engine, 35)
        assert told() == 0 and not any("the current" in message for message, _title, _id in result.notifications)
        patch.setattr(engine, "set_charger_phase_limits", _fail)
        _run(engine, 40)
        assert told() == 1, "a new failure after a good plan is told again"


def test_an_inner_step_that_fails_again_weeks_later_is_told_again(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    engine = _car(TEN_FREE)
    for week in range(2):
        caplog.clear()
        with monkeypatch.context() as patch:
            for name in ("cheap_grid_charge_hours", "_apply_site_limit", "charging_power_dict"):
                patch.setattr(engine, name, _fail)
            for number in range(3):
                assert _published(_run(engine, 100 * week + 5 * number, site=TEN_FREE))[1] == [10, 10, 10]
        told = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR and "the share of the load balancing" in record.getMessage()]
        assert len(told) == 1, week
        _run(engine, 100 * week + 50, site=TEN_FREE)  # a plan that works


# --- what comes before the plan -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("before", ["retry_unbooked_sessions", "record_virtual_charge_power", "is_battery_fully_charged", "is_charging", "calc_kwh_price", "wake_up_ev"])
def test_what_fails_before_the_plan_does_not_keep_the_plan_from_running(monkeypatch: pytest.MonkeyPatch, before: str) -> None:
    """The old current would stay, and with a new heartbeat not even the blueprint's own fail-safe would start."""
    engine = _car()
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    monkeypatch.setattr(engine, "is_charging", lambda: True)
    monkeypatch.setattr(engine, before, _fail)
    # (what comes after the plan may fail for the same reason: what is published stands)
    result = engine.run_job(_snap(), engine.cron)
    assert _published(result) == ("charge", MAX, MAX)


@pytest.mark.parametrize(
    "failing",
    ["solar_charged_percentage", "is_battery_fully_charged", "set_estimated_range", "publish_simulated_battery_level", "calc_kwh_price", "charging_amps_table",
     "distance_per_percentage", "charging_amps_report", "preheat_ev"],
)
def test_the_start_makes_a_plan_whatever_is_shown_before_it(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    plans = []
    plan = engine.charge_if_needed
    monkeypatch.setattr(engine, "charge_if_needed", lambda: plans.append(plan()))
    monkeypatch.setattr(engine, failing, _fail)
    result = engine.run_job(_snap(), engine.startup, {})
    assert result.error is None and plans and result.attributes["charger_action"]["updated"].startswith("2026-10-22T11:00")
    assert set(result.db_saves) == set(const.DB_NAMES)


@pytest.mark.parametrize("failing", ["is_battery_fully_charged", "notify_departure_readiness", "notify_notices", "notify_live_status", "set_estimated_range"])
def test_what_fails_after_the_plan_keeps_neither_the_rest_nor_the_answer_back(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    engine = _car()
    last = []
    monkeypatch.setattr(engine, "publish_simulated_battery_level", lambda: last.append(True))
    monkeypatch.setattr(engine, failing, _fail)
    result = _run(engine, func="charge_trigger")
    assert result.value is True and last == [True]


def test_a_database_that_cannot_be_saved_does_not_take_the_decision_with_it(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _car()
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)
    monkeypatch.setattr(engine, "_runtime_state", _fail)
    assert _published(_run(engine)) == ("charge", MAX, MAX)


def test_a_database_that_cannot_be_saved_is_saved_by_the_next_job_and_blocks_no_other(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _car()

    def two() -> None:
        engine.mark_dirty("runtime")
        engine.mark_dirty("economy")

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_runtime_state", _fail)
        assert set(engine.run_job(_snap(), two).db_saves) == {"economy"}
        assert set(engine.run_job(_snap(1), lambda: None).db_saves) == set(), "it still fails, and is still remembered"
    assert set(engine.run_job(_snap(2), lambda: None).db_saves) == {"runtime"}
    assert set(engine.run_job(_snap(3), lambda: None).db_saves) == set()


async def test_a_database_file_that_cannot_be_written_is_written_by_the_next_job(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    coordinator = car_a.runtime_data
    written = []

    async def save(name, encoded) -> None:
        if broken:
            raise OSError("disk")
        written.append(name)

    monkeypatch.setattr(coordinator.storage, "async_save", save)
    broken = True
    caplog.clear()
    monkeypatch.setattr(coordinator.engine, "nothing", lambda: None, raising=False)
    monkeypatch.setattr(coordinator.engine, "one", lambda: coordinator.engine.mark_dirty("economy"), raising=False)
    for job in ("one", "nothing", "nothing"):
        await coordinator.async_run_job(job)
    assert sum("Could not save database economy" in record.getMessage() for record in caplog.records) == 1
    broken = False
    await coordinator.async_run_job("nothing")
    assert written == ["economy"]
    await coordinator.async_run_job("nothing")
    assert written == ["economy"]
    await _unload(hass, car_a, car_b, site)


@pytest.mark.parametrize("error", [asyncio.CancelledError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("where", ["start_charging", "set_charger_phase_limits", "charging_history", "curtailment_finish"])
def test_a_cancellation_is_not_swallowed(monkeypatch: pytest.MonkeyPatch, where: str, error: type[BaseException]) -> None:
    engine = _car()
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _fail)

    def stopped(*args, **kwargs):
        raise error

    monkeypatch.setattr(engine, where, stopped)
    with pytest.raises(error):
        engine.run_job(_snap(), engine.charge_if_needed)


# --- two cars on one grid connection, in Home Assistant -------------------------------------------------------------------

@pytest.mark.usefixtures("charges_at_max")
async def test_a_share_that_cannot_be_made_stops_the_car_and_not_its_jobs(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The load balancing fails for car b: no share is no current for it (car a does not know), told once, until it works again."""
    site, car_a, car_b = await _setup_two_cars(hass)
    manager = hass.data[const.DOMAIN]["site"]
    usual = manager.snapshot_for
    with monkeypatch.context() as patch:
        patch.setattr(manager, "snapshot_for", lambda car, now: _fail() if car is car_b.runtime_data else usual(car, now))
        caplog.clear()
        for cron in (1, 2):
            await async_advance(hass, cron * 5 * 60 + SETTLED)
            await _settle(hass)
            assert (_amps(hass, "a"), _amps(hass, "b")) == (MAX, NOTHING)
        assert hass.states.get("sensor.cjp_b_charger_action").state == "stop"
        assert sum("share of the load balancing" in record.getMessage() and record.levelno >= logging.ERROR for record in caplog.records) == 1
    await async_advance(hass, 15 * 60 + SETTLED)
    await _settle(hass)
    assert (_amps(hass, "a"), _amps(hass, "b")) == (MAX, [8, 8, 8])
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
@pytest.mark.parametrize("failing", ["a", "b"])
async def test_two_cars_stay_within_the_fuse_when_one_of_them_fails(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    """24 A per phase: car a gets 16, car b the rest, whichever of them is in the fail-safe with a step that fails too."""
    site, car_a, car_b = await _setup_two_cars(hass)
    engine = {"a": car_a, "b": car_b}[failing].runtime_data.engine
    with monkeypatch.context() as patch:
        for name in ("cheap_grid_charge_hours", "set_charger_phase_limits", "publish_charging_limit"):
            patch.setattr(engine, name, _fail)
        for cron in (1, 2):
            await async_advance(hass, cron * 5 * 60 + SETTLED)
            await _settle(hass)
            assert (_amps(hass, "a"), _amps(hass, "b")) == (MAX, [8, 8, 8])
            state = hass.states.get(f"sensor.cjp_{failing}_charger_action")
            assert state.state == "charge" and state.attributes["mode"] == "error"
    await _unload(hass, car_a, car_b, site)


# --- what the load balancing counts and what is published (coordinator.py _async_publish, site/ update_from_result) ----------

def _give(monkeypatch: pytest.MonkeyPatch, coordinator, amps: int) -> None:
    """A job "give" of the car that publishes amps per phase, a notification and a database."""
    engine = coordinator.engine

    def give() -> None:
        engine.start_charging()
        engine.set_charger_phase_limits([amps] * 3, [amps] * 3)
        engine.set_attr("charger_action", "updated", f"given {amps}")
        engine.persistent_notification("told", notification_id="cjp_give")
        engine.mark_dirty("economy")
        engine.publish_site()

    monkeypatch.setattr(engine, "give", give, raising=False)


def _saved(monkeypatch: pytest.MonkeyPatch, coordinator) -> list[str]:
    written: list[str] = []

    async def save(name, encoded) -> None:
        written.append(name)

    monkeypatch.setattr(coordinator.storage, "async_save", save)
    return written


def _a(hass: HomeAssistant) -> tuple[str, list[int], dict]:
    state = hass.states.get("sensor.cjp_a_charger_action")
    amps = _amps(hass, "a")
    assert [state.attributes[f"phase_{i}_amps"] for i in (1, 2, 3)] == amps
    return state.state, amps, state.attributes


def _publish_all_again(hass: HomeAssistant, coordinator) -> None:
    """A later signal of another job: every entity writes what the coordinator has now."""
    for key in ("charger_action", "charger_phase_1_amps", "charger_phase_2_amps", "charger_phase_3_amps", "charging_watts"):
        async_dispatcher_send(hass, coordinator.signal, key)


@pytest.mark.usefixtures("charges_at_max")
async def test_a_raise_the_load_balancing_did_not_hear_of_is_not_published(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """24 A per phase: car a at 8, car b at 16. Car a wants 16, and telling the load balancing fails: 16 + 16 would be 32 A."""
    site, car_a, car_b = await _setup_two_cars(hass)
    coordinator = car_a.runtime_data
    manager = hass.data[const.DOMAIN]["site"]
    _give(monkeypatch, coordinator, 8)
    await coordinator.async_run_job("give")
    await _settle(hass)
    assert (_amps(hass, "a"), _amps(hass, "b")) == ([8, 8, 8], MAX)
    written = _saved(monkeypatch, coordinator)
    with monkeypatch.context() as patch:
        patch.setattr(manager, "update_from_result", _fail)
        _give(patch, coordinator, 16)
        await coordinator.async_run_job("give")
        # (a job of its own that only repeats the action, without a word to the load balancing)
        patch.setattr(coordinator.engine, "again", lambda: coordinator.engine._publish_charger_action(), raising=False)
        for job in (None, "again"):
            if job:
                await coordinator.async_run_job(job)
            _publish_all_again(hass, coordinator)
            await hass.async_block_till_done()
            action, amps, attributes = _a(hass)
            assert (action, amps) == ("charge", [8, 8, 8]) and attributes["updated"] == "given 16"
            assert [attributes[f"circuit_phase_{i}_amps"] for i in (1, 2, 3)] == [8, 8, 8]
            assert int(float(hass.states.get("sensor.cjp_a_charging_watts").state)) == 8 * 3 * 230
            assert _amps(hass, "b") == MAX
        assert "economy" in written and "cjp_give" in persistent_notification._async_get_or_create_notifications(hass)
        # less, and a stop, are published
        _give(patch, coordinator, 6)
        await coordinator.async_run_job("give")
        assert _a(hass)[:2] == ("charge", [6, 6, 6])
        patch.setattr(coordinator.engine, "give", lambda: (coordinator.engine.stop_charging(), coordinator.engine.set_charger_phase_limits(NOTHING, NOTHING)), raising=False)
        await coordinator.async_run_job("give")
        assert _a(hass)[:2] == ("stop", NOTHING)
        # from a stop nothing starts, and never with the error mode (the blueprints start the charger on it)
        _give(patch, coordinator, 16)
        await coordinator.async_run_job("give")
        assert _a(hass)[:2] == ("stop", NOTHING) and _a(hass)[2]["mode"] == "normal"
    _give(monkeypatch, coordinator, 16)
    await coordinator.async_run_job("give")
    await _settle(hass)
    assert (_a(hass)[:2], _amps(hass, "b")) == (("charge", MAX), [8, 8, 8])
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
@pytest.mark.parametrize("failing", ["circuit_patch", "circuit_amps", "_check_overload", "behind", "_schedule_recalculate"])
async def test_what_the_load_balancing_has_counted_is_published_when_the_rest_fails(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    """Car a goes from 16 to 10 A: the load balancing counts 10 and gives car b 14. Car a may not stay at 16 (30 A of 24)."""
    site, car_a, car_b = await _setup_two_cars(hass)
    coordinator = car_a.runtime_data
    manager = hass.data[const.DOMAIN]["site"]
    assert (_amps(hass, "a"), _amps(hass, "b")) == (MAX, [8, 8, 8])
    if failing == "_check_overload":  # (only checked for a raise)
        _give(monkeypatch, coordinator, 6)
        await coordinator.async_run_job("give")
        await _settle(hass)
        assert (_amps(hass, "a"), _amps(hass, "b")) == ([6, 6, 6], MAX)
    written = _saved(monkeypatch, coordinator)
    with monkeypatch.context() as patch:
        patch.setattr(manager, failing, _fail)
        _give(patch, coordinator, 10)
        await coordinator.async_run_job("give")
        assert manager.requests[car_a.entry_id] == [10, 10, 10]
        assert _a(hass)[:2] == ("charge", [10, 10, 10]) and "economy" in written
        assert "cjp_give" in persistent_notification._async_get_or_create_notifications(hass)
    await _settle(hass)
    assert all(a + b <= 24 for a, b in zip(_amps(hass, "a"), _amps(hass, "b")))
    # the cars behind are told by the next job when it failed now (then of all cars: car a's own plan is 16 A)
    _give(monkeypatch, coordinator, 10)
    await coordinator.async_run_job("give")
    await _settle(hass)
    assert (_amps(hass, "a"), _amps(hass, "b")) in (([10, 10, 10], [14, 14, 14]), (MAX, [8, 8, 8]))
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
async def test_the_limit_of_a_shared_circuit_is_not_raised_when_it_cannot_be_made(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    site, car_a, car_b = await _setup_two_cars(hass, circuits=[[register_charger(hass, CHARGER_STATUS, "Easee A"), register_charger(hass, CHARGER_B_STATUS, "Easee B")]])
    coordinator = car_a.runtime_data
    manager = hass.data[const.DOMAIN]["site"]

    def circuit(car: str) -> list[int]:
        attributes = hass.states.get(f"sensor.cjp_{car}_charger_action").attributes
        return [attributes[f"circuit_phase_{i}_amps"] for i in (1, 2, 3)]

    _give(monkeypatch, coordinator, 8)
    await coordinator.async_run_job("give")
    await _settle(hass)
    assert (_amps(hass, "a"), _amps(hass, "b"), circuit("a"), circuit("b")) == ([8, 8, 8], MAX, [24, 24, 24], [24, 24, 24])
    with monkeypatch.context() as patch:  # not told: neither the current nor the circuit's sum changes
        patch.setattr(manager, "update_from_result", _fail)
        _give(patch, coordinator, 16)
        await coordinator.async_run_job("give")
        assert (_amps(hass, "a"), circuit("a"), circuit("b")) == ([8, 8, 8], [24, 24, 24], [24, 24, 24])
    caplog.clear()
    with monkeypatch.context() as patch:  # told, without the sum: the car's own limit, which is less
        patch.setattr(manager, "circuit_amps", _fail)
        _give(patch, coordinator, 6)
        for _ in range(3):
            await coordinator.async_run_job("give")
        assert (_amps(hass, "a"), circuit("a"), circuit("b")) == ([6, 6, 6], [6, 6, 6], [24, 24, 24])
        failed = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
        assert len(failed) == len(set(failed)) == 3, failed
    _give(monkeypatch, coordinator, 6)
    await coordinator.async_run_job("give")
    await _settle(hass)
    assert (_amps(hass, "a"), _amps(hass, "b"), circuit("a"), circuit("b")) == ([6, 6, 6], MAX, [22, 22, 22], [22, 22, 22])
    await _unload(hass, car_a, car_b, site)


async def test_a_result_the_load_balancing_cannot_read_changes_nothing_in_it(hass: HomeAssistant) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    manager = hass.data[const.DOMAIN]["site"]

    def counted() -> tuple:
        return tuple(dict(values) for values in (manager.reservations, manager.requests, manager.wishes, manager.urgent, manager._raised_at))

    before = counted()
    for part in ({"wish": ["x", 0, 0]}, {"request": ["x", 0, 0]}, {"reservation": {NOW: ["x", 0, 0]}}):
        with pytest.raises(ValueError):
            manager.update_from_result(car_a.runtime_data, {"request": [9, 9, 9], "wish": [9, 9, 9], "urgent": True, "reservation": {NOW: [9, 9, 9]}, **part})
        assert counted() == before
    await _unload(hass, car_a, car_b, site)


# --- the databases of a job whose publishing fails, and of an unload ---------------------------------------------------------

async def test_the_databases_are_saved_when_the_publishing_fails(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    coordinator = car_a.runtime_data
    written = _saved(monkeypatch, coordinator)
    _give(monkeypatch, coordinator, 6)
    with monkeypatch.context() as patch:
        patch.setattr("custom_components.cable_juice_planner.coordinator.coordinator.persistent_notification.async_create", _fail)
        with pytest.raises(RuntimeError, match="also this"):
            await coordinator.async_run_job("give")
    assert "economy" in written
    await _unload(hass, car_a, car_b, site)


async def test_a_save_that_is_cut_short_is_made_by_the_next_job(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    coordinator = car_a.runtime_data

    async def cancelled(name, encoded) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(coordinator.engine, "one", lambda: [coordinator.engine.mark_dirty(name) for name in ("economy", "analysis")], raising=False)
    with monkeypatch.context() as patch:
        patch.setattr(coordinator.storage, "async_save", cancelled)
        with pytest.raises(asyncio.CancelledError):
            await coordinator.async_run_job("one")
    written = _saved(monkeypatch, coordinator)
    monkeypatch.setattr(coordinator.engine, "nothing", lambda: None, raising=False)
    await coordinator.async_run_job("nothing")
    assert sorted(written) == ["analysis", "economy"]
    await _unload(hass, car_a, car_b, site)


@pytest.mark.parametrize("broken", [False, True])
async def test_the_unload_saves_what_could_not_be_saved(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, broken: bool) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    coordinator = car_a.runtime_data
    written = _saved(monkeypatch, coordinator)
    coordinator.engine.save_again("economy")
    coordinator.engine.save_again("runtime")
    if broken:
        monkeypatch.setattr(coordinator.engine, "_runtime_state", _fail)
    await _unload(hass, car_a)
    assert sorted(written) == (["economy"] if broken else ["economy", "runtime"])
    await _unload(hass, car_b, site)


async def test_a_job_the_unload_cancels_saves_what_it_had_and_no_new_job_gets_in(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    coordinator = car_a.runtime_data
    written = _saved(monkeypatch, coordinator)
    reached, never = asyncio.Event(), asyncio.Event()

    async def hangs(notification) -> None:
        reached.set()
        await never.wait()

    def one() -> None:
        coordinator.engine.mark_dirty("economy")
        coordinator.engine._out.mobile_notifications.append({"message": "x", "title": "y"})

    ran: list[bool] = []
    monkeypatch.setattr(coordinator, "_async_notify", hangs)
    monkeypatch.setattr(coordinator.engine, "one", one, raising=False)
    monkeypatch.setattr(coordinator.engine, "late", lambda: ran.append(True), raising=False)
    coordinator._background(coordinator.async_run_job("one"), "one")
    await reached.wait()
    late = asyncio.ensure_future(coordinator.async_run_job("late"))  # (a service call: the unload does not cancel it)
    await asyncio.sleep(0)
    await _unload(hass, car_a)
    with pytest.raises(RuntimeError):
        await late
    assert "economy" in written and ran == []
    await _unload(hass, car_b, site)


# --- the repair that names why a car gets no current -------------------------------------------------------------------------

async def test_a_share_that_stays_unknown_raises_a_repair_until_it_is_known(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    coordinator = car_b.runtime_data
    manager = hass.data[const.DOMAIN]["site"]

    def repair():
        return ir.async_get(hass).async_get_issue(const.DOMAIN, f"{car_b.entry_id}_site_share_unknown")

    def broken(car, now):
        raise KeyError("a phase")

    with monkeypatch.context() as patch:
        patch.setattr(manager, "snapshot_for", broken)
        await coordinator.async_run_job("site_limit")
        assert repair() is None, "one failure is no repair"
    await coordinator.async_run_job("site_limit")
    with monkeypatch.context() as patch:
        patch.setattr(manager, "snapshot_for", broken)
        await coordinator.async_run_job("site_limit")
        assert repair() is None, "not in a row"
        await coordinator.async_run_job("site_limit")
        issue = repair()
        assert issue is not None and issue.severity is ir.IssueSeverity.ERROR
        assert issue.translation_placeholders["prefix"] == "b" and "KeyError" in issue.translation_placeholders["error"]
    await coordinator.async_run_job("site_limit")
    assert repair() is None
    # the repair of a car that was removed goes too
    with monkeypatch.context() as patch:
        patch.setattr(manager, "snapshot_for", broken)
        for _ in range(2):
            await coordinator.async_run_job("site_limit")
        assert repair() is not None
    hass.config.config_dir = str(tmp_path)  # removing a car exports a backup: keep it out of the shared test config
    await hass.config_entries.async_remove(car_b.entry_id)
    await hass.async_block_till_done()
    assert repair() is None
    await _unload(hass, car_a, site)
