"""The second round of finding the plugged-in car: the method of the choice and the plug-in log, the switch that turns the
finding off, the time before the user is asked, the check of a found car after a restart, and a choice that lapses."""
from __future__ import annotations

import asyncio
import datetime
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_mock_service

from custom_components.cable_juice_planner.car_detection import (
    ASK_AFTER,
    ASK_AFTER_MAX,
    ASK_AFTER_MIN,
    CarDetector,
    wait_for_interval,
)
from custom_components.cable_juice_planner.charger_unit import _store_active_car, active_car_id, plug_ins_for_debug
from custom_components.cable_juice_planner.const import (
    CONF_ACTIVE_CAR,
    CONF_ACTIVE_CAR_AUTO,
    CONF_ACTIVE_CAR_METHOD,
    CONF_CHOSEN_AT,
    CONF_FIND_CAR_AUTO,
    CONF_NO_CAR,
    METHOD_HISTORY,
    METHOD_MANUAL,
    METHOD_ONLY_CANDIDATE,
    METHOD_PLUG_SENSOR,
    SIGNAL_CHARGER_LINKS,
)
from custom_components.cable_juice_planner.plug_log import KEEP, PlugLog

from .test_car_detection import CABLE, HOME, SELECT, STATUS, _later, _set, _setup, _unload

SWITCH = "switch.cjp_charger_1_find_car"
ONE, TWO = "Cable Juice Planner (one)", "Cable Juice Planner (two)"


async def _find_switch(hass: HomeAssistant, on: bool) -> None:
    await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": SWITCH}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


# --------------------------------------------------------------------------- #
# the method of the choice, and the log
# --------------------------------------------------------------------------- #


async def test_a_car_found_from_its_cable_has_the_method_plug_sensor_and_is_in_the_log(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    assert charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_PLUG_SENSOR
    assert hass.states.get(SELECT).attributes["method"] == METHOD_PLUG_SENSOR
    [plug_in] = unit.log.plug_ins
    assert plug_in["car"] == cars[1].entry_id and plug_in["method"] == METHOD_PLUG_SENSOR

    # the user's own choice replaces it: the method says so, the plug-in is the same one
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": ONE}, blocking=True)
    assert charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_MANUAL and CONF_ACTIVE_CAR_AUTO not in charger.data
    assert hass.states.get(SELECT).attributes["method"] == METHOD_MANUAL
    assert len(unit.log.plug_ins) == 1 and unit.log.plug_ins[0]["car"] == cars[0].entry_id

    # unplugged: nothing is chosen, the log keeps the car the plug-in had
    await _set(hass, STATUS, "disconnected")
    assert CONF_ACTIVE_CAR_METHOD not in charger.data and hass.states.get(SELECT).attributes["method"] is None
    assert unit.log.plug_ins[0]["car"] == cars[0].entry_id
    await _unload(hass, cars)


async def test_the_debug_export_shows_the_plug_ins_without_any_car_id(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    shown = plug_ins_for_debug(hass, cars[1])
    assert [item["car"] for item in shown] == ["this_car"] and shown[0]["method"] == METHOD_PLUG_SENSOR
    assert [item["car"] for item in plug_ins_for_debug(hass, cars[0])] == ["car_1"]
    assert cars[0].entry_id not in str(shown) and cars[1].entry_id not in str(shown)
    await _unload(hass, cars)


def test_the_log_file_is_named_like_the_other_databases_of_an_entry(hass: HomeAssistant) -> None:
    """Domain, entry id, what it holds: `cable_juice_planner.<entry id>.plug_log` in .storage, next to `.<entry id>.health` etc."""
    assert PlugLog(hass, "01ABC")._store.key == "cable_juice_planner.01ABC.plug_log"


def test_the_log_keeps_the_last_plug_ins_and_the_car_of_a_plug_in_whose_choice_was_dropped(hass: HomeAssistant) -> None:
    log = PlugLog(hass, "charger")
    at = dt_util.utcnow()
    for index in range(KEEP + 20):
        log.open(at + datetime.timedelta(minutes=index))
    assert len(log.plug_ins) == KEEP
    log.decide("car", METHOD_MANUAL)
    log.decide(None, None)  # dropped at the unplug: the plug-in still has its car
    assert log.plug_ins[-1]["car"] == "car" and log.plug_ins[-1]["method"] == METHOD_MANUAL
    assert [item["car"] for item in log.plug_ins[-1]["decisions"]] == ["car", None]


def test_the_same_weekday_samples_leave_out_the_guesses_the_other_days_and_the_plug_in_now(hass: HomeAssistant) -> None:
    log = PlugLog(hass, "charger")
    now = dt_util.utcnow().replace(hour=12, minute=0, second=0, microsecond=0)
    week = datetime.timedelta(weeks=1)
    for weeks_ago, car, method, minutes in (
        (1, "a", METHOD_PLUG_SENSOR, 0),     # counts
        (2, "a", METHOD_MANUAL, 90),         # counts: within the window
        (3, "b", METHOD_HISTORY, 0),         # a guess: not a sample
        (4, None, None, 0),                  # never decided
        (20, "a", METHOD_MANUAL, 0),         # too old
        (5, "a", METHOD_ONLY_CANDIDATE, 400),  # another time of day
    ):
        log.open(now - week * weeks_ago + datetime.timedelta(minutes=minutes))
        log.decide(car, method)
    log.open(now - datetime.timedelta(days=1))  # another weekday
    log.decide("a", METHOD_MANUAL)
    log.open(now)  # what is happening now
    log.decide("a", METHOD_MANUAL)
    samples = log.same_weekday(now, weeks=12, window_minutes=180)
    assert [(item["car"], item["method"]) for item in samples] == [("a", METHOD_PLUG_SENSOR), ("a", METHOD_MANUAL)]


# --------------------------------------------------------------------------- #
# the switch "Find the car automatically"
# --------------------------------------------------------------------------- #


async def test_with_the_switch_off_no_car_is_found_and_the_user_is_asked_at_once(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    assert hass.states.get(SWITCH).state == "on"
    await _find_switch(hass, False)
    assert charger.data[CONF_FIND_CAR_AUTO] is False and hass.states.get(SWITCH).state == "off"
    with patch.object(charger.runtime_data, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        assert notify.call_count == 1  # at once, not after the time the cars may take
        await _set(hass, CABLE["two"], "on")
    assert active_car_id(hass, charger.entry_id) is None  # a car that reports is not chosen

    await _find_switch(hass, True)
    assert hass.states.get(SWITCH).state == "on"
    await _unload(hass, cars)


async def test_turning_the_switch_off_while_the_user_is_not_asked_yet_asks_now(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    with patch.object(charger.runtime_data, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        assert notify.call_count == 0
        await _find_switch(hass, False)
        assert notify.call_count == 1
    await _unload(hass, cars)


# --------------------------------------------------------------------------- #
# the time before the user is asked
# --------------------------------------------------------------------------- #


def test_the_wait_follows_how_often_a_car_reports_and_is_15_minutes_when_that_is_not_known() -> None:
    assert wait_for_interval(None) == ASK_AFTER == datetime.timedelta(minutes=15)
    assert wait_for_interval(60) == ASK_AFTER_MIN  # a car that reports every minute: the least
    assert wait_for_interval(600) == datetime.timedelta(seconds=930)
    assert wait_for_interval(6 * 3600) == ASK_AFTER_MAX


def test_the_interval_is_the_median_gap_between_the_reports_of_the_cable_sensor(hass: HomeAssistant) -> None:
    learned = []
    detector = CarDetector(hass, lambda: None, lambda car: None)
    detector.on_interval = lambda car, seconds: learned.append((car, seconds))
    detector._cars = {"car": ("binary_sensor.cable", "device_tracker.car")}
    clock = iter([0.0, 300.0, 600.0, 905.0, 1200.0, 1500.0, 1510.0, 1800.0])  # one gap of 10 s is the same report
    detector._clock = lambda: next(clock)
    for _ in range(8):
        detector._reported("binary_sensor.cable")
    detector._reported("sensor.other")  # not a cable sensor of a car: not even the clock is read
    assert detector.intervals == {"car": 300.0} and learned[-1] == ("car", 300.0)
    assert detector.wait_for() == wait_for_interval(300)


async def test_the_user_is_asked_when_the_cars_have_had_time_to_report_by_their_own_pace(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    unit._detector.intervals.update({cars[0].entry_id: 60.0, cars[1].entry_id: 120.0})  # the slowest decides: 3.5 minutes
    with patch.object(unit, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 3)
        assert notify.call_count == 0
        await _later(hass, freezer, 1)
        assert notify.call_count == 1
    await _unload(hass, cars)


async def test_a_car_that_is_away_does_not_keep_the_user_waiting(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    unit._detector.intervals.update({cars[0].entry_id: 60.0})  # the other car's pace is not known: 15 minutes, if it were home
    await _set(hass, "device_tracker.car_two", "not_home")
    with patch.object(unit, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 4)
        assert notify.call_count == 1
    await _unload(hass, cars)


async def test_the_pace_of_the_cars_is_kept_in_the_log(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    unit._detector.on_interval(cars[0].entry_id, 240.0)
    assert unit.log.intervals == {cars[0].entry_id: 240.0}
    await _unload(hass, cars)


# --------------------------------------------------------------------------- #
# after a restart, and a choice that lapses
# --------------------------------------------------------------------------- #


async def test_a_found_car_whose_cable_is_already_out_after_a_restart_is_dropped_after_two_minutes(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, status="awaiting_start")
    # as after a restart: the choice is stored, the cable of the car says out, and nothing changes any more
    _store_active_car(hass, charger, cars[1].entry_id, auto=True, method=METHOD_PLUG_SENSOR)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _later(hass, freezer, 1)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _later(hass, freezer, 2)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_a_choice_of_the_user_is_not_checked_against_the_cable(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, status="awaiting_start")
    _store_active_car(hass, charger, cars[1].entry_id, method=METHOD_MANUAL)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _later(hass, freezer, 5)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


@pytest.mark.parametrize("minutes, kept", [(5, True), (11, False)], ids=["soon after", "much later"])
async def test_a_car_chosen_with_nothing_plugged_in_counts_only_for_the_plug_in_that_follows_soon(hass: HomeAssistant, freezer, minutes: int, kept: bool) -> None:
    charger, cars = await _setup(hass)
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": TWO}, blocking=True)
    assert charger.data[CONF_ACTIVE_CAR] == cars[1].entry_id and CONF_CHOSEN_AT in charger.data
    await _later(hass, freezer, minutes)
    with patch.object(charger.runtime_data, "_notify"):
        await _set(hass, STATUS, "awaiting_start")
    assert (active_car_id(hass, charger.entry_id) == cars[1].entry_id) is kept
    assert (CONF_CHOSEN_AT in charger.data) is kept
    await _unload(hass, cars)


async def test_a_car_chosen_while_it_is_plugged_in_has_no_time_limit(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, status="awaiting_start")
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": TWO}, blocking=True)
    assert CONF_CHOSEN_AT not in charger.data
    await _later(hass, freezer, 60 * 5)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


# --------------------------------------------------------------------------- #
# the option "Read the car again when plugged in"
# --------------------------------------------------------------------------- #

READ_AGAIN = {"two": {"reread_at_plugin": True}}


async def test_a_car_that_wants_it_is_read_again_at_the_plug_in_and_before_the_user_is_asked(hass: HomeAssistant, freezer) -> None:
    calls = async_mock_service(hass, "homeassistant", "update_entity")
    charger, cars = await _setup(hass, extra=READ_AGAIN)
    unit = charger.runtime_data
    with patch.object(unit, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        assert [call.data["entity_id"] for call in calls] == [sorted([CABLE["two"], HOME["two"]])]  # not the other car
        await _later(hass, freezer, 16)  # asked: read again first, as the minute has passed
        assert len(calls) == 2 and notify.call_count == 1
    await _unload(hass, cars)


async def test_a_car_is_not_read_again_within_a_minute_and_not_without_the_option(hass: HomeAssistant, freezer) -> None:
    calls = async_mock_service(hass, "homeassistant", "update_entity")
    charger, cars = await _setup(hass, extra=READ_AGAIN)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, STATUS, "disconnected")
    await _set(hass, STATUS, "awaiting_start")
    assert len(calls) == 1
    await _later(hass, freezer, 1.5)
    await _set(hass, STATUS, "disconnected")
    await _set(hass, STATUS, "awaiting_start")
    assert len(calls) == 2
    await _unload(hass, cars)

    calls.clear()
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    assert calls == []
    await _unload(hass, cars)


async def test_a_car_that_shows_its_plug_in_when_read_again_is_found(hass: HomeAssistant) -> None:
    async def update(call) -> None:
        hass.states.async_set(CABLE["two"], "on")  # the car integration read the car

    hass.services.async_register("homeassistant", "update_entity", update)
    charger, cars = await _setup(hass, extra=READ_AGAIN)
    with patch.object(charger.runtime_data, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id and notify.call_count == 0
    await _unload(hass, cars)


async def test_a_car_integration_that_does_not_answer_is_waited_for_only_a_little_while(hass: HomeAssistant) -> None:
    async def update(call) -> None:
        await asyncio.sleep(60)

    hass.services.async_register("homeassistant", "update_entity", update)
    charger, cars = await _setup(hass, extra=READ_AGAIN)
    detector = charger.runtime_data._detector
    assert detector.wants_reread()
    with patch("custom_components.cable_juice_planner.car_detection.REREAD_WAIT", 0.05):
        assert await detector.async_reread() is True
    await _unload(hass, cars)


# --------------------------------------------------------------------------- #
# an unplug of less than two minutes is the same plug-in
# --------------------------------------------------------------------------- #


async def _seconds(hass: HomeAssistant, freezer, seconds: float) -> None:
    await _later(hass, freezer, seconds / 60)


async def _found_and_unplugged(hass: HomeAssistant, freezer, seconds: float):
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _set(hass, STATUS, "disconnected")
    assert active_car_id(hass, charger.entry_id) is None
    await _seconds(hass, freezer, seconds)
    return charger, cars


async def test_a_replug_within_two_minutes_keeps_the_car_that_was_found(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _found_and_unplugged(hass, freezer, 100)
    unit = charger.runtime_data
    with patch.object(unit, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
        assert charger.data[CONF_ACTIVE_CAR_AUTO] is True and charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_PLUG_SENSOR
        await _later(hass, freezer, 20)
        assert notify.call_count == 0
    assert len(unit.log.plug_ins) == 1  # the same plug-in
    await _unload(hass, cars)


async def test_a_replug_after_two_minutes_is_a_new_plug_in(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _found_and_unplugged(hass, freezer, 125)
    await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) is None
    assert len(charger.runtime_data.log.plug_ins) == 2
    await _unload(hass, cars)


async def test_a_manual_choice_is_kept_over_a_short_unplug_and_stays_the_users(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": ONE}, blocking=True)
    await _set(hass, STATUS, "disconnected")
    await _seconds(hass, freezer, 30)
    await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) == cars[0].entry_id
    assert charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_MANUAL and CONF_ACTIVE_CAR_AUTO not in charger.data
    assert charger.runtime_data._provisional
    with patch.object(charger.runtime_data, "_notify") as notify:
        await _set(hass, CABLE["two"], "on")  # a car that reports after the replug: the kept choice was not certain
        assert active_car_id(hass, charger.entry_id) is None
        assert notify.call_count == 1
    await _unload(hass, cars)


@pytest.mark.parametrize("case", ["its cable is out", "it is away", "another car's cable went on"])
async def test_the_choice_is_not_kept_when_the_chosen_car_left_or_another_car_arrived(hass: HomeAssistant, freezer, case: str) -> None:
    charger, cars = await _found_and_unplugged(hass, freezer, 10)
    if case == "its cable is out":
        await _set(hass, CABLE["two"], "off")
    elif case == "it is away":
        await _set(hass, HOME["two"], "not_home")
    else:
        await _set(hass, CABLE["one"], "on")
    await _set(hass, STATUS, "awaiting_start")
    # nothing is kept: another car that reports a plug-in alone is found as for any new plug-in
    assert active_car_id(hass, charger.entry_id) == (cars[0].entry_id if case.startswith("another") else None)
    assert charger.data.get(CONF_ACTIVE_CAR_METHOD) in (None, METHOD_PLUG_SENSOR)
    await _unload(hass, cars)


async def test_a_choice_that_was_dropped_while_plugged_in_does_not_come_back(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    await _set(hass, CABLE["one"], "on")  # a second car reports: what was found is dropped
    assert active_car_id(hass, charger.entry_id) is None
    await _set(hass, STATUS, "disconnected")
    await _seconds(hass, freezer, 20)
    await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_none_comes_back_over_a_short_unplug_but_not_when_a_car_reports_in_between(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": "none"}, blocking=True)
    assert charger.data[CONF_NO_CAR] is True
    await _set(hass, STATUS, "disconnected")
    await _seconds(hass, freezer, 30)
    await _set(hass, STATUS, "awaiting_start")
    assert charger.data.get(CONF_NO_CAR) is True and active_car_id(hass, charger.entry_id) is None

    await _set(hass, STATUS, "disconnected")
    await _seconds(hass, freezer, 30)
    await _set(hass, CABLE["two"], "on")  # the guest left, and a car of the house arrived
    await _set(hass, STATUS, "awaiting_start")
    assert CONF_NO_CAR not in charger.data and active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


async def test_a_restored_choice_is_one_plug_in_for_the_car(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _found_and_unplugged(hass, freezer, 30)
    coordinator = cars[1].runtime_data
    with patch.object(coordinator, "async_run_job", wraps=coordinator.async_run_job) as run:
        await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    assert [call.args[0] for call in run.call_args_list].count("charger_status_changed") == 1
    await _unload(hass, cars)


async def test_a_kept_none_is_given_up_when_a_car_reports_after_the_replug(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": "none"}, blocking=True)
    await _set(hass, STATUS, "disconnected")
    await _seconds(hass, freezer, 30)
    await _set(hass, STATUS, "awaiting_start")
    assert charger.data.get(CONF_NO_CAR) is True
    await _set(hass, CABLE["two"], "on")  # the car of the house, slow to report
    assert CONF_NO_CAR not in charger.data and active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


async def test_a_found_car_whose_cable_shows_out_when_the_charger_is_plugged_in_again_is_not_kept(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _found_and_unplugged(hass, freezer, 10)
    # the cable sensor of the car went out a moment before the charger said so: nothing after the unplug was seen
    unit = charger.runtime_data
    unit._detector._cable[cars[1].entry_id] = False
    await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_a_car_integration_that_fails_does_not_keep_the_user_from_being_asked(hass: HomeAssistant, freezer) -> None:
    async def update(call) -> None:
        raise RuntimeError("the car integration is broken")

    hass.services.async_register("homeassistant", "update_entity", update)
    charger, cars = await _setup(hass, extra=READ_AGAIN)
    with patch.object(charger.runtime_data, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 16)
        assert notify.call_count == 1
    await _unload(hass, cars)


async def test_the_option_to_read_the_car_again_follows_the_car_without_a_reload(hass: HomeAssistant) -> None:
    from types import SimpleNamespace

    charger, cars = await _setup(hass, extra=READ_AGAIN)
    detector = charger.runtime_data._detector
    assert detector.wants_reread()
    off = [SimpleNamespace(entry_id=car.entry_id, options={**car.options, "reread_at_plugin": False}) for car in cars]
    detector.async_watch(off)
    assert not detector.wants_reread()
    detector.async_watch([SimpleNamespace(entry_id=car.entry_id, options={**car.options, "reread_at_plugin": True}) for car in cars])
    assert detector.wants_reread()
    await _unload(hass, cars)
