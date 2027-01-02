"""The runner of the charger test, with a charger that follows the published action."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from charger_test_helpers.py (pytest needs them by name)
import asyncio
from unittest.mock import patch

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .conftest import CHARGER_POWER, CHARGER_STATUS, MOCK_OPTIONS, async_setup, async_unload_and_join, make_entry, set_source_states
from .charger_test_helpers import (  # noqa: F401 - with the fixtures
    FOUND,
    RESULT,
    SWITCH,
    VOLTAGE,
    _finished,
    _start,
    _steps_of,
    _table_rows,
    _test_limit,
    charger_entry,
    fast_runner,
    solar_entry,
    wire_charger,
)


# --- the runner, with a charger that follows the published action -----------------------------------------------


async def test_without_solar_the_maximum_and_the_stop_are_tried(hass, charger_entry, fast_runner) -> None:
    seen = wire_charger(hass)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "done" and list(steps) == ["max", "stop", "limit"]
    assert steps["max"]["status"] == "ok" and steps["max"]["watt"] == 16 * 3 * VOLTAGE
    assert steps["stop"]["status"] == "ok"
    assert ("charge", (16, 16, 16)) in seen
    assert hass.states.get(SWITCH).state == "off"
    assert charger_entry.runtime_data.engine._charger_hold is None


async def test_a_running_test_shows_every_step_and_how_far_it_is(hass, charger_entry, fast_runner) -> None:
    coordinator = charger_entry.runtime_data
    seen: list[dict] = []
    publish = coordinator._publish_charger_test

    def watching(**changes) -> None:
        publish(**changes)
        seen.append({key: coordinator.charger_test_state[key] for key in ("status", "steps", "plan", "current", "markdown")})

    wire_charger(hass)
    with patch.object(coordinator, "_publish_charger_test", watching), patch(FOUND, return_value=[]):
        await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
        # published at once, before the engine has said which steps there are
        assert coordinator.charger_test_state["status"] == "running" and coordinator.charger_test_state["steps"] == []
        await _finished(hass)
    running = [item for item in seen if item["status"] == "running"]
    names = ["max", "stop", "limit"]  # without solar: the maximum, the stop and the charge limit
    with_plan = [item for item in running if item["plan"]]
    assert with_plan and all([step["name"] for step in item["plan"]] == names for item in with_plan)
    # the first publication with the plan has every step waiting; the steps then turn into "testing now" one at a time
    assert [row[0] for row in _table_rows(with_plan[0]["markdown"])] == ["⏳"] * 3
    testing = [item["current"] for item in with_plan if item["current"]]
    assert [name for i, name in enumerate(testing) if i == 0 or name != testing[i - 1]] == names
    middle = next(item for item in with_plan if item["current"] == "stop")
    assert [row[0] for row in _table_rows(middle["markdown"])] == ["✅", "▶️", "⏳"]
    # when it is done there is no plan left and every step has its result
    state = hass.states.get(RESULT)
    assert state.state == "done" and state.attributes["plan"] == [] and state.attributes["current"] is None
    assert list(_steps_of(hass)) == names
    assert "⏳" not in state.attributes["markdown"] and "▶️" not in state.attributes["markdown"]


async def test_a_stopped_test_shows_what_was_not_reached_and_no_waiting_rows(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass, working=False)  # a charger that gives no power: the maximum fails and ends the charging steps
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    assert state.state == "stopped" and state.attributes["plan"] == [] and state.attributes["current"] is None
    assert list(_steps_of(hass)) == ["max", "min", "single_max", "single_min", "stop", "limit"]
    assert "⏳" not in state.attributes["markdown"] and "▶️" not in state.attributes["markdown"]


async def test_steps_that_will_not_be_tried_are_not_reached_at_once_not_waiting_during_the_limit_step(hass, solar_entry, fast_runner) -> None:
    coordinator = solar_entry.runtime_data
    seen: list[dict] = []
    publish = coordinator._publish_charger_test

    def watching(**changes) -> None:
        publish(**changes)
        seen.append(dict(coordinator.charger_test_state))

    wire_charger(hass, working=False)  # no power at the maximum: the other charging steps and the stop are not tried
    with patch.object(coordinator, "_publish_charger_test", watching), patch(FOUND, return_value=[]):
        await _start(hass)
    during_limit = next(item for item in seen if item["status"] == "running" and item["current"] == "limit")
    rows = _table_rows(during_limit["markdown"])
    assert [row[0] for row in rows] == ["❌", "🔧", "🔧", "🔧", "🔧", "▶️"]  # nothing waits for a test that will not come
    assert "5 af 6" in during_limit["markdown"]
    assert hass.states.get(RESULT).attributes["plan"] == [] and hass.states.get(RESULT).attributes["current"] is None


async def test_a_stopped_test_does_not_go_on_showing_the_step_that_was_measured(hass, charger_entry, fast_runner) -> None:
    coordinator = charger_entry.runtime_data
    wire_charger(hass)
    with patch(FOUND, return_value=[]), patch("custom_components.cable_juice_planner.coordinator.charger_test.ATTEMPT_TIMEOUT", 30):
        coordinator.async_run_charger_test()
        for _ in range(500):
            await asyncio.sleep(0.01)
            if coordinator.charger_test_state["current"]:
                break
        assert coordinator.charger_test_state["current"] and "▶️" in coordinator.charger_test_state["markdown"]
        coordinator.async_stop_charger_test()
        await _finished(hass)
    state = hass.states.get(RESULT)
    assert state.state == "stopped" and state.attributes["plan"] == [] and state.attributes["current"] is None
    assert "⏳" not in state.attributes["markdown"] and "▶️" not in state.attributes["markdown"]


async def test_the_search_finds_the_current_that_works_at_both_ends(hass, solar_entry, fast_runner) -> None:
    # the car takes nothing below 8 A (the plan's lowest steps are 6 A) and the charger gives 14 A at most
    wire_charger(hass, max_amp=14, min_amp=8)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    steps = _steps_of(hass)
    assert hass.states.get(RESULT).state == "done"
    assert steps["max"]["status"] == "adjusted" and steps["max"]["amps"] == 14 and steps["max"]["configured_amps"] == 16
    assert [a["amps"] for a in steps["max"]["attempts"]] == [16, 14, 15]  # two down, then one back
    assert steps["max"]["limited"]  # 16 A and 15 A gave no more than 14 A: the charger's limit, not the automation
    assert steps["min"]["status"] == "adjusted" and steps["min"]["amps"] == 8 and steps["min"]["configured_amps"] == 6
    assert not steps["min"]["limited"]  # the car took nothing below 8 A: the power rose with the amps
    assert [a["amps"] for a in steps["min"]["attempts"]] == [6, 8, 7]
    assert steps["single_max"]["status"] == "adjusted" and steps["single_max"]["amps"] == 14
    assert steps["single_min"]["status"] == "adjusted" and steps["single_min"]["amps"] == 8
    assert steps["stop"]["status"] == "ok"
    assert "⚠️" in hass.states.get(RESULT).attributes["markdown"]


async def test_a_charger_that_does_not_charge_at_the_maximum_ends_the_test_there(hass, solar_entry, fast_runner) -> None:
    """The maximum is the test that charging works at all: nothing else is tried on a charger that gives no power."""
    limits: list = []
    wire_charger(hass, working=False, limits=limits)
    test = _test_limit(hass)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "stopped" and state.attributes["reason"] == "no_charging"
    assert steps["max"]["status"] == "fail" and len(steps["max"]["attempts"]) == 1  # no search on a dead charger
    assert all(steps[name]["status"] == "skip" and steps[name]["reason"] == "not_reached" for name in ("min", "single_max", "single_min", "stop"))
    # the charge limit does not depend on the charging: it is still tested, with the charging stopped first
    assert list(steps) == ["max", "min", "single_max", "single_min", "stop", "limit"] and steps["limit"]["status"] == "ok"
    assert {action for action, limit in limits if limit == test} == {"stop"}
    assert solar_entry.runtime_data.engine._charger_hold is None


async def test_a_charger_that_works_but_not_at_the_maximum_is_searched_and_the_steps_go_on(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass, max_amp=10)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    steps = _steps_of(hass)
    assert hass.states.get(RESULT).state == "done"
    assert steps["max"]["status"] == "adjusted" and steps["max"]["amps"] == 10
    assert [a["amps"] for a in steps["max"]["attempts"]] == [16, 14, 12, 10, 11]
    assert steps["max"]["limited"]
    assert steps["min"]["status"] == "ok" and steps["stop"]["status"] == "ok"


async def test_a_lowest_step_that_works_one_amp_nearer_than_the_jump_is_found(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass, min_amp=7)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    steps = _steps_of(hass)
    assert steps["min"]["status"] == "adjusted" and steps["min"]["amps"] == 7
    assert [a["amps"] for a in steps["min"]["attempts"]] == [6, 8, 7]
    assert steps["single_min"]["status"] == "adjusted" and steps["single_min"]["amps"] == 7


async def test_without_steps_for_the_current_only_the_maximum_and_the_stop_are_tried(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass, max_amp=10)  # a charger that ignores the amps would still have to start
    found = [{"start_actions": [{"action": "test.start"}], "stop_actions": [{"action": "test.stop"}]}]
    with patch(FOUND, return_value=found):
        await _start(hass)
    steps = _steps_of(hass)
    assert list(steps) == ["max", "stop", "limit"]
    assert steps["max"]["status"] == "ok" and steps["max"]["expected_w"] == 0  # started: no power to compare with
    assert hass.states.get(RESULT).state == "done"
    assert "Set charging current" in hass.states.get(RESULT).attributes["markdown"]


async def test_a_step_the_automation_has_no_steps_for_is_not_tested(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass)
    found = [{"notify_actions": [{"action": "test.notify"}], "start_actions": [], "stop_actions": []}]
    with patch(FOUND, return_value=found):
        await _start(hass)
    steps = _steps_of(hass)
    assert list(steps) == ["max", "stop", "limit"]
    assert all(step["status"] == "skip" and step["reason"] == "no_steps" for step in steps.values())


async def test_a_charger_that_pauses_at_0_amps_is_tested_with_its_current_alone(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass)
    with patch(FOUND, return_value=[{"amps_actions": [{"action": "test.amps"}], "start_actions": [], "stop_actions": []}]):
        await _start(hass)
    steps = _steps_of(hass)
    assert list(steps) == ["max", "min", "single_max", "single_min", "stop", "limit"]
    assert all(step["status"] in ("ok", "adjusted") for name, step in steps.items() if name != "limit")
    assert steps["limit"]["reason"] == "no_steps"  # no *Set charge limit in the car*


async def test_an_automation_that_does_not_switch_to_one_phase_ends_the_test_at_once(hass, solar_entry, fast_runner) -> None:
    """The load balancing counts on the published amps: a charger taking three phases at "16 A on one phase" is a risk."""
    limits: list = []
    wire_charger(hass, three_phases_always=True, limits=limits)
    test = _test_limit(hass)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "stopped" and state.attributes["reason"] == "overdraw"
    assert steps["single_max"]["status"] == "fail" and steps["single_max"]["reason"] == "overdraw"
    assert len(steps["single_max"]["attempts"]) == 1  # no search, and never more amps
    assert steps["single_min"]["reason"] == "not_reached" and steps["stop"]["reason"] == "not_reached"
    # the charge limit is still tested, but never while the charger that took too much is held at a charge
    assert steps["limit"]["status"] == "ok"
    assert {action for action, limit in limits if limit == test} == {"stop"}
    assert solar_entry.runtime_data.engine._charger_hold is None


async def test_after_an_overdraw_a_stop_that_is_refused_skips_the_charge_limit(hass, solar_entry, fast_runner) -> None:
    """The engine refuses the stop (it takes one over the test's own hold, so this is the defensive path): the overdrawing
    charge is not kept up for the charge limit, the step is skipped."""
    wire_charger(hass, three_phases_always=True)
    engine = solar_entry.runtime_data.engine
    hold = type(engine).charger_test_hold

    def refuse_stop(self, kind, *args):
        if kind == "stop":
            return {"status": "not_ready", "requested": [0, 0, 0], "published": [0, 0, 0]}
        return hold(self, kind, *args)

    with patch(FOUND, return_value=[]), patch.object(type(engine), "charger_test_hold", refuse_stop):
        await _start(hass)
    steps = _steps_of(hass)
    assert hass.states.get(RESULT).attributes["reason"] == "overdraw"
    assert steps["limit"]["status"] == "skip" and steps["limit"]["reason"] == "not_ready"
    assert engine._charger_hold is None


async def test_a_car_that_stops_itself_on_the_stop_passes_it_and_the_charge_limit_is_tested(hass, charger_entry, fast_runner) -> None:
    """The automation stops the charging in the car: the charger then says completed, like for a full car. After CJP's
    own stop that is what a stop looks like, and the power shows it."""
    wire_charger(hass, status_on_stop="completed")
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "done" and state.attributes["reason"] is None, steps
    assert steps["stop"]["status"] == "ok" and steps["limit"]["status"] == "ok"


async def test_a_charger_that_reports_finished_after_each_stop_and_suspends_briefly_at_each_start_still_runs_the_test(hass, solar_entry, fast_runner) -> None:
    """Zaptec shows connected_finished after CJP's own stop, and SuspendedEVSE for a moment when the next charge starts. Neither
    ends the test: the test goes on to the stop and the charge limit."""
    wire_charger(hass, status_on_stop="connected_finished", brief_on_restart="suspendedevse")
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "done" and state.attributes["reason"] is None, steps
    assert steps["stop"]["status"] == "ok" and steps["limit"]["status"] == "ok"


async def test_a_car_that_is_full_during_a_charge_step_has_its_limit_tested_at_a_stop(hass, charger_entry, fast_runner) -> None:
    """The charger reports completed during the charging: the held charge is replaced by a stop before the limit step (the
    engine takes a stop over the test's own hold whatever the status), so the car can't resume on the test's charge."""
    limits: list = []
    wire_charger(hass, status_on_charge="completed", limits=limits)
    test = _test_limit(hass)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "stopped" and state.attributes["reason"] == "completed", steps
    assert steps["max"]["status"] == "skip" and steps["stop"]["reason"] == "not_reached"
    assert steps["limit"]["status"] == "ok"
    assert {action for action, limit in limits if limit == test} == {"stop"}
    assert charger_entry.runtime_data.engine._charger_hold is None


async def test_a_plugged_in_finish_after_the_stop_passes_it_like_a_stop_that_the_car_made(hass, charger_entry, fast_runner) -> None:
    """The same as completed after the stop: connected_finished is what a Zaptec shows after the stop, and the power shows it."""
    wire_charger(hass, status_on_stop="connected_finished")
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "done" and state.attributes["reason"] is None, steps
    assert steps["stop"]["status"] == "ok" and steps["limit"]["status"] == "ok"


async def test_a_car_unplugged_after_the_stop_does_not_prove_the_stop(hass, charger_entry, fast_runner) -> None:
    wire_charger(hass, status_on_stop="disconnected")
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "stopped" and state.attributes["reason"] == "not_connected"
    assert steps["stop"]["status"] == "skip" and steps["stop"]["reason"] == "not_ready"
    assert steps["limit"]["status"] == "ok"  # the car's limit is set in the car, not through the cable


async def test_a_grid_voltage_below_the_setting_is_measured_not_told_as_other_amps(hass, solar_entry, fast_runner) -> None:
    """The power follows every current, at 93 % of amps x the voltage setting: the voltage is wrong, not the automation."""
    wire_charger(hass, power_at=lambda amps, phases: amps * phases * VOLTAGE * 0.93)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "done", steps
    for name in ("max", "min", "single_max", "single_min"):
        assert steps[name]["status"] == "ok" and steps[name]["amps"] == steps[name]["configured_amps"], steps[name]
        assert steps[name]["voltage"] == pytest.approx(VOLTAGE * 0.93, abs=0.5)
    assert steps["stop"]["status"] == "ok"  # the stop is tried at a current that worked
    assert "Ret indstillingen" not in state.attributes["markdown"] and "214 V" in state.attributes["markdown"]


async def test_a_voltage_the_later_steps_do_not_confirm_is_not_kept(hass, solar_entry, fast_runner) -> None:
    """The 1-phase maximum alone gives one voltage, the 1-phase minimum another: the steps are judged from what was
    measured again, so the maximum is not left at a voltage the minimum disproves."""
    def power(amps, phases):
        return amps * phases * VOLTAGE * (0.93 if phases == 1 and amps > 6 else 1.0)

    wire_charger(hass, power_at=power)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    steps = _steps_of(hass)
    assert steps["single_min"]["status"] == "ok" and "voltage" not in steps["single_min"]
    assert steps["single_max"]["status"] == "adjusted" and steps["single_max"]["amps"] < 16 and "voltage" not in steps["single_max"], steps["single_max"]
    assert steps["max"]["status"] == "ok" and "voltage" not in steps["max"]


async def test_a_car_that_already_charges_marks_the_first_step_that_works_at_the_measured_voltage(hass, solar_entry, fast_runner) -> None:
    """The maximum fails at the voltage setting and works at the measured voltage: it is the first step that charged, so it
    is the one that does not prove the start (not the 1-phase step that happened to pass at the setting)."""
    wire_charger(hass, power_at=lambda amps, phases: amps * phases * VOLTAGE * 0.93)
    await hass.async_block_till_done()
    hass.states.async_set(CHARGER_POWER, "7000", {"unit_of_measurement": "W", "device_class": "power"})
    with patch(FOUND, return_value=[]):
        await _start(hass)
    steps = _steps_of(hass)
    assert steps["max"]["status"] == "adjusted" and steps["max"]["already_charging"] and steps["max"]["voltage"], steps["max"]
    assert [name for name, step in steps.items() if step.get("already_charging")] == ["max"]
    assert steps["single_max"]["status"] == "ok"


async def test_a_charger_that_always_gives_an_amp_less_is_not_explained_by_the_voltage(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass, power_at=lambda amps, phases: (amps - 1) * phases * VOLTAGE)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    steps = _steps_of(hass)
    assert steps["max"]["status"] == "fail" and steps["min"]["status"] != "ok"
    assert not any(step.get("voltage") for step in steps.values())


async def test_a_car_that_charges_on_one_phase_is_judged_on_one_phase(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass, car_phases=1)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "done" and state.attributes["car_phases"] == 1 and state.attributes["reason"] is None
    assert steps["max"]["status"] == "ok" and steps["max"]["judged_phases"] == 1 and steps["max"]["expected_w"] == 16 * VOLTAGE
    assert steps["min"]["status"] == "ok" and steps["stop"]["status"] == "ok"
    assert "1 fase" in state.attributes["markdown"]


async def test_a_car_that_limits_the_power_is_not_told_to_change_the_setting(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass, cap_w=8000.0)  # a full battery: the car takes 8 kW whatever the amps
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "done"
    assert steps["max"]["status"] == "adjusted" and steps["max"]["limited"] and steps["max"]["amps"] == 12
    assert "8000 W" in state.attributes["markdown"] and "Ret indstillingen" not in state.attributes["markdown"]
    assert steps["min"]["status"] == "ok" and steps["stop"]["status"] == "ok"


async def test_a_car_that_limits_the_power_where_fewer_phases_would_be_is_not_one_on_fewer_phases(hass, solar_entry, fast_runner) -> None:
    """7360 W is 16 A on two phases, but the power stays there at lower currents too: the car's limit, not two phases."""
    wire_charger(hass, cap_w=16 * 2 * VOLTAGE)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.state == "done" and state.attributes["car_phases"] is None
    assert steps["max"]["status"] == "adjusted" and steps["max"]["limited"] and not steps["max"].get("judged_phases")
    assert steps["min"]["status"] == "ok"  # judged on three phases, as the car charges


@pytest.fixture
async def big_charger_entry(hass: HomeAssistant):
    """A 25 A charger with solar."""
    set_source_states(hass, charger_status="charging")
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar", "charging_max_amp": 25.0})
    await async_setup(hass, entry)
    yield entry
    if entry.state is ConfigEntryState.LOADED:
        await async_unload_and_join(hass, entry)


async def test_an_11_kw_car_on_a_bigger_charger_is_told_the_current_it_takes(hass, big_charger_entry, fast_runner) -> None:
    """11040 W matches 25 A and 23 A on two phases within the tolerance, at the same power: not two phases."""
    wire_charger(hass, max_amp=25, cap_w=16 * 3 * VOLTAGE)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.attributes["car_phases"] is None
    assert steps["max"]["status"] == "adjusted" and steps["max"]["limited"] and steps["max"]["amps"] == 16
    assert steps["min"]["status"] == "ok"
    assert "16 A" in state.attributes["markdown"] and "25 A" in state.attributes["markdown"]


async def test_a_car_on_two_phases_is_found_on_two_currents(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass, car_phases=2)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.attributes["car_phases"] == 2
    assert steps["max"]["status"] == "ok" and steps["max"]["amps"] == 16 and steps["max"]["judged_phases"] == 2
    assert [attempt["amps"] for attempt in steps["max"]["attempts"]] == [16, 14]  # the second current confirms the phases
    assert steps["min"]["status"] == "ok"


@pytest.fixture
async def three_phase_solar_entry(hass: HomeAssistant):
    """Solar without 1-phase steps: only the maximum and the lowest step on three phases."""
    set_source_states(hass, charger_status="charging")
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar", "charging_single_phase_max_amp": 0.0})
    await async_setup(hass, entry)
    yield entry
    if entry.state is ConfigEntryState.LOADED:
        await async_unload_and_join(hass, entry)


async def test_a_charger_stuck_at_one_current_is_not_counted_as_working(hass, three_phase_solar_entry, fast_runner) -> None:
    """An automation that never sets the current: the charger stays at 6 A, which happens to be near the lowest step."""
    wire_charger(hass, power_at=lambda amps, phases: 6 * 3 * VOLTAGE)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert list(steps) == ["max", "min", "stop", "limit"]
    assert steps["limit"]["status"] == "ok"  # not a current: amps_unproven leaves it
    assert all(steps[name]["status"] == "skip" and steps[name]["reason"] == "amps_unproven" for name in ("max", "min"))
    assert steps["stop"]["status"] == "ok"  # the charger does stop: that is proven
    assert "2 af 4" in state.attributes["markdown"] and "4140 W" in state.attributes["markdown"]


async def test_a_charger_that_switches_the_phases_but_not_the_current_is_not_counted_as_working(hass, solar_entry, fast_runner) -> None:
    wire_charger(hass, power_at=lambda amps, phases: 6 * phases * VOLTAGE)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    steps = _steps_of(hass)
    assert all(steps[name]["reason"] == "amps_unproven" for name in ("max", "min", "single_max", "single_min")), steps
    assert steps["stop"]["status"] == "ok"


async def test_a_car_on_fewer_phases_is_confirmed_below_a_maximum_that_is_the_only_step(hass, charger_entry, fast_runner) -> None:
    """Without solar steps the maximum is the only current of its step: one lower current confirms the phases."""
    wire_charger(hass, car_phases=1)
    found = [{"amps_actions": [{"action": "test.amps"}], "start_actions": [{"action": "test.start"}], "stop_actions": [{"action": "test.stop"}]}]
    with patch(FOUND, return_value=found):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert list(steps) == ["max", "stop", "limit"] and state.attributes["car_phases"] == 1
    assert steps["max"]["status"] == "ok" and steps["max"]["amps"] == 16 and steps["max"]["judged_phases"] == 1
    assert [attempt["amps"] for attempt in steps["max"]["attempts"]] == [16, 14]
    assert steps["stop"]["status"] == "ok"


async def test_a_maximum_that_charged_once_is_not_a_charger_that_does_not_charge(hass, solar_entry, fast_runner) -> None:
    """The first current gave power (another than asked for), the next nothing: the test goes on."""
    wire_charger(hass, power_at=lambda amps, phases: 5000.0 if amps == 16 else 0.0)
    with patch(FOUND, return_value=[]):
        await _start(hass)
    state = hass.states.get(RESULT)
    steps = _steps_of(hass)
    assert state.attributes["reason"] != "no_charging"
    assert steps["max"]["status"] == "fail" and len(steps["max"]["attempts"]) > 2
    assert steps["min"]["reason"] != "not_reached"


async def test_a_car_that_already_charges_does_not_prove_the_start(hass, charger_entry, fast_runner) -> None:
    wire_charger(hass)
    await hass.async_block_till_done()  # the charger has seen the stop of wire_charger
    hass.states.async_set(CHARGER_POWER, "7000", {"unit_of_measurement": "W", "device_class": "power"})
    with patch(FOUND, return_value=[]):
        await _start(hass)
    steps = _steps_of(hass)
    assert steps["max"]["status"] == "adjusted" and steps["max"]["already_charging"]
    assert "starten er ikke bevist" in hass.states.get(RESULT).attributes["markdown"]
    assert not steps["stop"].get("already_charging")


async def test_a_limit_of_the_load_balancing_during_a_step_is_not_judged(hass, charger_entry, fast_runner) -> None:
    wire_charger(hass)
    engine = charger_entry.runtime_data.engine
    with patch(FOUND, return_value=[]), patch.object(type(engine), "charger_test_published", lambda self: [6, 6, 6]):
        await _start(hass)
    steps = _steps_of(hass)
    assert steps["max"]["status"] == "skip" and steps["max"]["reason"] == "site_limited"


async def test_a_car_that_is_unplugged_during_the_test_ends_it(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    wire_charger(hass, working=False)  # the step waits for power that does not come
    base = "custom_components.cable_juice_planner.coordinator.charger_test"
    # not fast_runner: the step must still hold the charger at the unplug, so it keeps its real ATTEMPT_TIMEOUT
    with (
        patch(f"{base}.SAMPLE_SECONDS", 0.01), patch(f"{base}.SETTLE_SECONDS", 0), patch(f"{base}.LIMIT_SAMPLE_SECONDS", 0.01),
        patch(f"{base}.LIMIT_PAUSE_SECONDS", 0), patch(FOUND, return_value=[]),
    ):
        coordinator.async_run_charger_test()
        for _ in range(500):
            await asyncio.sleep(0.01)
            if coordinator.engine._charger_hold is not None:
                break
        assert coordinator.engine._charger_hold is not None
        hass.states.async_set(CHARGER_STATUS, "disconnected")
        await _finished(hass)
    state = hass.states.get(RESULT)
    assert state.state == "stopped" and state.attributes["reason"] == "not_connected"
    assert _steps_of(hass)["stop"]["reason"] == "not_reached"
    assert _steps_of(hass)["limit"]["status"] == "ok"  # the car's limit is set in the car, not through the cable
    assert coordinator.engine._charger_hold is None


@pytest.mark.parametrize(("status", "reason"), [("disconnected", "not_connected"), ("completed", "completed"), ("unavailable", "unavailable")])
async def test_a_test_does_not_start_without_a_car_that_can_charge(hass, charger_entry, fast_runner, status, reason) -> None:
    hass.states.async_set(CHARGER_STATUS, status)
    await _start(hass)
    state = hass.states.get(RESULT)
    assert state.state == "failed" and state.attributes["reason"] == reason and state.attributes["steps"] == []
    assert charger_entry.runtime_data.engine._charger_hold is None


async def test_a_test_needs_the_power_sensor(hass, fast_runner) -> None:
    set_source_states(hass, charger_status="charging")
    entry = make_entry(options={**MOCK_OPTIONS, "charger_power_entity_id": ""})
    await async_setup(hass, entry)
    await _start(hass)
    assert hass.states.get(RESULT).attributes["reason"] == "not_configured"
    await async_unload_and_join(hass, entry)


async def test_a_step_the_load_balancing_limits_is_not_pushed_past_it(hass, charger_entry, fast_runner) -> None:
    wire_charger(hass)
    engine = charger_entry.runtime_data.engine
    original = type(engine).charger_test_hold

    def limited(self, kind, amps, phases, seconds):
        out = original(self, kind, amps, phases, seconds)
        if kind == "charge":
            out["published"] = [min(a, 6) for a in out["requested"]]
        return out

    with patch(FOUND, return_value=[]), patch.object(type(engine), "charger_test_hold", limited):
        await _start(hass)
    steps = _steps_of(hass)
    assert steps["max"]["status"] == "skip" and steps["max"]["reason"] == "site_limited"


async def test_the_test_is_stopped_with_the_switch_and_the_plan_comes_back(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    wire_charger(hass, working=False)
    with patch("custom_components.cable_juice_planner.coordinator.charger_test.SAMPLE_SECONDS", 0.01), patch(FOUND, return_value=[]):
        await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
        for _ in range(500):
            await asyncio.sleep(0.01)
            if coordinator.engine._charger_hold is not None:
                break
        assert coordinator.engine._charger_hold is not None and hass.states.get(SWITCH).state == "on"
        await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
        await _finished(hass)
    state = hass.states.get(RESULT)
    assert state.state == "stopped" and state.attributes["reason"] == "stopped"
    assert coordinator.engine._charger_hold is None and hass.states.get(SWITCH).state == "off"
    assert state.attributes["steps"][-1]["reason"] == "not_reached"


async def test_unloading_during_a_test_puts_the_plan_back_first(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    wire_charger(hass, working=False)
    with patch("custom_components.cable_juice_planner.coordinator.charger_test.SAMPLE_SECONDS", 0.01), patch(FOUND, return_value=[]):
        coordinator.async_run_charger_test()
        for _ in range(500):
            await asyncio.sleep(0.01)
            if coordinator.engine._charger_hold is not None:
                break
        engine = coordinator.engine
        assert engine._charger_hold is not None
        await async_unload_and_join(hass, charger_entry)
    assert engine._charger_hold is None


async def test_a_second_start_while_a_test_runs_does_nothing(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    wire_charger(hass, working=False)
    with patch("custom_components.cable_juice_planner.coordinator.charger_test.SAMPLE_SECONDS", 0.01), patch(FOUND, return_value=[]):
        coordinator.async_run_charger_test()
        task = coordinator._charger_test_task
        coordinator.async_run_charger_test()
        assert coordinator._charger_test_task is task
        coordinator.async_stop_charger_test()
        await _finished(hass)
    assert hass.states.get(RESULT).state == "stopped"


async def test_the_last_result_is_restored_but_a_broken_one_is_not(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    step = {"name": "max", "status": "ok", "reason": None, "phases": 3, "configured_amps": 16, "amps": 16, "watt": 11000, "expected_w": 11040, "attempts": []}
    coordinator.async_restore_charger_test({"status": "running", "steps": [step]})
    assert coordinator.charger_test_state["status"] == "idle"
    coordinator.async_restore_charger_test({"status": "done", "steps": ["garbage"]})
    assert coordinator.charger_test_state["status"] == "idle"
    for broken in (
        {"watt": "lots"}, {"attempts": [{"amps": "x", "watt": 1}]}, {"attempts": "x"}, {"name": "other"}, {"status": "skip", "reason": "made_up"},
        {"voltage": "low"}, {"voltage_setting": [240]},
    ):
        coordinator.async_restore_charger_test({"status": "done", "steps": [{**step, **broken}]})
        assert coordinator.charger_test_state["status"] == "idle", broken
    coordinator.async_restore_charger_test({"status": "done", "steps": [step], "reason": "made_up", "automation": "unknown", "car_phases": 1})
    assert coordinator.charger_test_state["reason"] is None and coordinator.charger_test_state["car_phases"] == 1
    assert coordinator.charger_test_state["automation"] == "unknown"
    coordinator._init_charger_test()
    coordinator.async_restore_charger_test({"status": "done", "steps": [step], "reason": None})
    assert coordinator.charger_test_state["status"] == "done" and "✅" in coordinator.charger_test_state["markdown"]
    measured = {**step, "watt": 10967, "voltage": 229.2, "voltage_setting": 240.0}
    coordinator.async_restore_charger_test({"status": "done", "steps": [measured], "reason": None})
    assert coordinator.charger_test_state["steps"] == [measured] and "229 V" in coordinator.charger_test_state["markdown"]


async def test_the_power_of_a_sensor_that_stopped_reporting_is_not_believed(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    hass.states.async_set(CHARGER_POWER, "3000", {"unit_of_measurement": "W"})
    assert coordinator._charger_power(CHARGER_POWER) == 3000.0
    hass.states.async_set(CHARGER_POWER, "3", {"unit_of_measurement": "kW"})
    assert coordinator._charger_power(CHARGER_POWER) == 3000.0
    hass.states.async_set(CHARGER_POWER, "unavailable")
    assert coordinator._charger_power(CHARGER_POWER) is None
    hass.states.async_set(CHARGER_POWER, "nan")
    assert coordinator._charger_power(CHARGER_POWER) is None
    hass.states.async_set(CHARGER_POWER, "3000")
    with patch("custom_components.cable_juice_planner.coordinator.charger_test.STALE_SECONDS", -1):
        assert coordinator._charger_power(CHARGER_POWER) is None
