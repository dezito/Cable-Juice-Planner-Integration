"""The trial charge: the last resort before the user is asked which car is plugged in."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner.charger_unit import active_car_id
from custom_components.cable_juice_planner.const import (
    CONF_ACTIVE_CAR_AUTO,
    CONF_ACTIVE_CAR_METHOD,
    CONF_FIND_CAR_AUTO,
    CONF_NO_CAR,
    METHOD_TRIAL_CHARGE,
)

from .test_car_detection import CABLE, STATUS, _later, _set, _setup, _unload

ACTION = "sensor.cjp_charger_1_charger_action"


def _sent(charger) -> AsyncMock:
    return patch.object(charger.runtime_data._coordinator(), "_async_notify", new=AsyncMock())


async def _plugged_in_and_waited(hass: HomeAssistant, freezer, charger) -> None:
    """Something is plugged in, nothing was reported, and the time the cars may take is over: the trial charge begins."""
    await _set(hass, STATUS, "awaiting_start")
    await _later(hass, freezer, 16)


async def test_the_charger_charges_at_the_lowest_current_while_the_cars_may_wake(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, cable_two="on")  # car two says plugged in, from before: stale
    await _plugged_in_and_waited(hass, freezer, charger)
    unit = charger.runtime_data
    assert unit.trial_amps() == {1: 6, 2: 6, 3: 6}
    state = hass.states.get(ACTION)
    assert state.state == "charge" and state.attributes["phase_1_amps"] == 6 and state.attributes["car_active"] is False
    assert hass.states.get("sensor.cjp_one_charger_action").state == "charge"  # a car's own automation sees the same
    await _unload(hass, cars)


async def test_the_car_that_reports_during_the_trial_is_chosen_and_the_charger_is_stopped(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, cable_two="on")
    await _plugged_in_and_waited(hass, freezer, charger)
    unit = charger.runtime_data
    before = unit.stop_requests
    await _later(hass, freezer, 1)
    hass.states.async_set(CABLE["two"], "on")  # the car wakes and reports again, as plugged in
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) is None  # nothing is chosen from it before the trial is over
    await _later(hass, freezer, 11)
    assert unit.trial_amps() is None and unit.stop_requests > before
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    assert charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_TRIAL_CHARGE and charger.data[CONF_ACTIVE_CAR_AUTO] is True
    await _unload(hass, cars)


async def test_a_report_from_before_the_trial_is_no_evidence_and_nothing_charging_is_no_guest(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, cable_two="on")
    await _plugged_in_and_waited(hass, freezer, charger)
    unit = charger.runtime_data
    with _sent(charger) as sent:
        await _later(hass, freezer, 11)
    assert active_car_id(hass, charger.entry_id) is None and unit.trial_amps() is None
    assert unit._guest_suspected is False and sent.await_count == 1  # the user is asked, as before
    assert hass.states.get(ACTION).state == "stop"
    await _unload(hass, cars)


async def test_a_charger_that_draws_power_while_no_car_reports_is_a_guest_suspicion(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger)
    unit = charger.runtime_data
    await _set(hass, STATUS, "charging")  # what the trial asked for
    with _sent(charger) as sent:
        await _later(hass, freezer, 11)
    assert active_car_id(hass, charger.entry_id) is None and unit._guest_suspected is True
    assert sent.await_count == 1 and "gæstebil" in sent.await_args.args[0]["message"]  # the text for a guest suspicion
    await _unload(hass, cars)


async def test_two_cars_reporting_choose_none(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, cable_two="on")
    await _set(hass, CABLE["one"], "on")
    await _later(hass, freezer, 60)  # long before the plug-in: not what the plug-in says
    await _plugged_in_and_waited(hass, freezer, charger)
    await _later(hass, freezer, 1)
    hass.states.async_set(CABLE["one"], "on")
    hass.states.async_set(CABLE["two"], "on")
    await hass.async_block_till_done(wait_background_tasks=True)
    await _later(hass, freezer, 11)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_no_trial_charge_when_finding_is_off_none_was_chosen_or_it_is_charging_already(hass: HomeAssistant, freezer) -> None:
    for how in ("off", "none", "charging"):
        charger, cars = await _setup(hass)
        if how == "off":
            hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_FIND_CAR_AUTO: False})
        elif how == "none":
            hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_NO_CAR: True})
        await _set(hass, STATUS, "charging" if how == "charging" else "awaiting_start")
        await _later(hass, freezer, 16)
        assert charger.runtime_data.trial_amps() is None and hass.states.get(ACTION).state == "stop"
        await _unload(hass, cars)
        await hass.config_entries.async_remove(charger.entry_id)


async def test_an_unplug_ends_the_trial_and_it_is_made_once_per_plug_in(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger)
    unit = charger.runtime_data
    assert unit.trial_amps() is not None
    await _set(hass, STATUS, "disconnected")
    assert unit.trial_amps() is None and hass.states.get(ACTION).state == "stop"
    await _later(hass, freezer, 3)
    await _plugged_in_and_waited(hass, freezer, charger)
    assert unit.trial_amps() is not None  # another plug-in: another trial
    await _later(hass, freezer, 11)
    assert unit.trial_amps() is None
    await _later(hass, freezer, 40)  # asked, not made again for the same plug-in
    assert unit.trial_amps() is None
    await _unload(hass, cars)


async def test_a_trial_that_is_running_does_not_survive_the_unit(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _plugged_in_and_waited(hass, freezer, charger)
    unit = charger.runtime_data
    assert unit.trial_amps() is not None
    unit._cancel_timers()
    assert unit.trial_amps() is None
    await _unload(hass, cars)
