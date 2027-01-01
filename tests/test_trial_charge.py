"""The trial charge: the last resort before the user is asked which car is plugged in."""
from __future__ import annotations

import datetime
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner.charger_unit import active_car_id
from custom_components.cable_juice_planner.const import (
    CONF_ACTIVE_CAR_METHOD,
    CONF_FIND_CAR_AUTO,
    CONF_NO_CAR,
    CONF_SITE,
    DOMAIN,
    METHOD_TRIAL_CHARGE,
)

from .test_car_detection import CABLE, STATUS, _later, _set, _setup, _unload

ACTION = "sensor.cjp_charger_1_charger_action"


def _sent(charger) -> AsyncMock:
    return patch.object(charger.runtime_data._coordinator(), "_async_notify", new=AsyncMock())


async def _plugged_in_and_waited(hass: HomeAssistant, freezer, charger, cars, fast: bool = True, steps: bool = True) -> None:
    """Something is plugged in, nothing was reported, and the time the cars may take is over: the trial charge begins."""
    for car in cars:
        car.runtime_data.charger_amps_steps = steps
        if fast:
            charger.runtime_data._detector.intervals[car.entry_id] = 30.0
    await _set(hass, STATUS, "awaiting_start")
    await _later(hass, freezer, 4 if fast else 16)


async def test_the_charger_charges_at_the_lowest_current_while_the_cars_may_wake(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger, cars)
    unit = charger.runtime_data
    assert unit.trial_amps() == {1: 6, 2: 6, 3: 6}
    state = hass.states.get(ACTION)
    assert state.state == "charge" and state.attributes["phase_1_amps"] == 6 and state.attributes["car_active"] is False
    one = hass.states.get("sensor.cjp_one_charger_action")
    assert one.state == "charge" and one.attributes["car_active"] is False  # a car's own automation sees the same
    assert hass.states.get("sensor.cjp_one_charger_phase_1_amps").state == "6"  # and not 0 amps next to a "charge"
    await _unload(hass, cars)


async def test_the_car_that_reports_during_the_trial_is_chosen_and_the_trial_ends(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger, cars)
    unit = charger.runtime_data
    assert unit.trial_amps() is not None
    await _set(hass, CABLE["two"], "on")  # woken: it reports its cable
    assert unit.trial_amps() is None
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    assert charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_TRIAL_CHARGE
    await _unload(hass, cars)


async def test_no_report_and_no_power_is_asked_as_usual_and_the_charger_is_stopped(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger, cars)
    unit = charger.runtime_data
    before = unit.stop_requests
    with _sent(charger) as sent:
        await _later(hass, freezer, 5)
    assert active_car_id(hass, charger.entry_id) is None and unit.trial_amps() is None
    assert unit._guest_suspected is False and sent.await_count == 1 and unit.stop_requests > before
    assert hass.states.get(ACTION).state == "stop"
    await _unload(hass, cars)


async def test_a_charger_that_draws_power_while_no_car_reports_is_a_guest_suspicion(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger, cars)
    unit = charger.runtime_data
    await _set(hass, STATUS, "charging")  # what the trial asked for
    with _sent(charger) as sent:
        await _later(hass, freezer, 5)
    assert active_car_id(hass, charger.entry_id) is None and unit._guest_suspected is True
    assert sent.await_count == 1 and "gæstebil" in sent.await_args.args[0]["message"]  # the text for a guest suspicion
    await _unload(hass, cars)


async def test_a_trial_shorter_than_the_cars_may_take_is_no_guest_suspicion(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger, cars, fast=False)  # no known interval: the cars may take 15 minutes
    unit = charger.runtime_data
    await _set(hass, STATUS, "charging")
    await _later(hass, freezer, 5)
    assert unit.trial_amps() is None and unit._guest_suspected is False
    await _unload(hass, cars)


async def test_no_trial_charge_when_it_must_not_be_made(hass: HomeAssistant, freezer) -> None:
    for how in ("off", "none", "charging", "steps", "site", "restart"):
        charger, cars = await _setup(hass)
        if how == "off":
            hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_FIND_CAR_AUTO: False})
        elif how == "none":
            hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_NO_CAR: True})
        elif how == "site":
            MockConfigEntry(domain=DOMAIN, data={CONF_SITE: True}).add_to_hass(hass)  # load balancing would have to count it
        for car in cars:
            car.runtime_data.charger_amps_steps = how != "steps"
            charger.runtime_data._detector.intervals[car.entry_id] = 30.0
        await _set(hass, STATUS, "charging" if how == "charging" else "awaiting_start")
        if how == "restart":
            charger.runtime_data._detector.plugged_at = None  # the plug-in was not seen by this unit
        await _later(hass, freezer, 16)
        assert charger.runtime_data.trial_amps() is None and hass.states.get(ACTION).state == "stop", how
        await _unload(hass, cars)
        await hass.config_entries.async_remove(charger.entry_id)


async def test_no_trial_charge_in_the_quiet_hours_of_a_car_that_may_be_the_one(hass: HomeAssistant, freezer) -> None:
    """The trial takes power from the grid: the user is asked instead."""
    charger, cars = await _setup(hass)
    now = dt_util.now()
    settings = cars[1].runtime_data.settings
    settings.update(quiet_hours=True, quiet_hours_start=now.time(), quiet_hours_end=(now + datetime.timedelta(hours=2)).time())
    await _plugged_in_and_waited(hass, freezer, charger, cars)
    assert charger.runtime_data.trial_amps() is None and hass.states.get(ACTION).state == "stop"
    settings["quiet_hours"] = False
    assert charger.runtime_data._start_trial() is True
    charger.runtime_data._end_trial()
    await _unload(hass, cars)


async def test_the_user_choosing_none_or_turning_finding_off_ends_the_trial(hass: HomeAssistant, freezer) -> None:
    for how in ("none", "off"):
        charger, cars = await _setup(hass)
        await _plugged_in_and_waited(hass, freezer, charger, cars)
        unit = charger.runtime_data
        assert unit.trial_amps() is not None
        if how == "none":
            await hass.services.async_call("select", "select_option", {"entity_id": "select.cjp_charger_1_active_car", "option": "none"}, blocking=True)
        else:
            await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.cjp_charger_1_find_car"}, blocking=True)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert unit.trial_amps() is None and hass.states.get(ACTION).state == "stop", how
        await _unload(hass, cars)
        await hass.config_entries.async_remove(charger.entry_id)


async def test_turning_finding_off_during_the_trial_asks_at_once_and_the_dashboards_stop_saying_it_is_being_found(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger, cars)
    unit = charger.runtime_data
    assert unit.trial_amps() is not None and unit.finds_car(cars[0].entry_id) and unit._question is None
    with _sent(charger) as sent:
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.cjp_charger_1_find_car"}, blocking=True)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert unit.trial_amps() is None and unit._question is not None and sent.await_count == 1  # asked, not left without an answer
    assert not unit.finds_car(cars[0].entry_id)
    await _unload(hass, cars)


async def test_an_unplug_ends_the_trial_and_it_is_made_once_per_plug_in(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger, cars)
    unit = charger.runtime_data
    assert unit.trial_amps() is not None
    await _set(hass, STATUS, "disconnected")
    assert unit.trial_amps() is None and hass.states.get(ACTION).state == "stop"
    await _later(hass, freezer, 3)
    await _plugged_in_and_waited(hass, freezer, charger, cars)
    assert unit.trial_amps() is not None  # another plug-in: another trial
    await _later(hass, freezer, 5)
    assert unit.trial_amps() is None
    await _later(hass, freezer, 40)  # asked, not made again for the same plug-in
    assert unit.trial_amps() is None
    await _unload(hass, cars)


async def test_a_trial_that_is_running_does_not_survive_the_unit(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger, cars)
    unit = charger.runtime_data
    assert unit.trial_amps() is not None
    unit._cancel_timers()
    assert unit.trial_amps() is None
    await _unload(hass, cars)
