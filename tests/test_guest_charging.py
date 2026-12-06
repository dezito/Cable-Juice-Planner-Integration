"""A guest's car on a charger several cars use: the car that was chosen last charges it with its manual switches."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.cable_juice_planner.charger_unit import active_car_id, charger_guest, guest_car_id
from custom_components.cable_juice_planner.const import (
    CAR_GUEST,
    CONF_ACTIVE_CAR,
    CONF_ACTIVE_CAR_METHOD,
    CONF_GUEST,
    CONF_LAST_CAR,
    METHOD_GUEST,
    METHOD_PLUG_SENSOR,
)

from .test_charging_always_off import EVERY_RULE, MAX_WATT_AMPS, _amps
from .test_smart_charging import _plan
from .test_car_detection import CABLE, SELECT, STATUS, _later, _set, _setup, _unload

MANUAL = "switch.cjp_two_allow_manual_charging_now"
ONE, TWO = "Cable Juice Planner (one)", "Cable Juice Planner (two)"


async def _select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": option}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _guest_arrives(hass: HomeAssistant, freezer):
    """Car two was found on the charger and left; then something is plugged in that nothing reports."""
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    assert charger.data[CONF_LAST_CAR] == cars[1].entry_id
    await _set(hass, CABLE["two"], "off")
    await _set(hass, STATUS, "disconnected")
    await _later(hass, freezer, 3)
    await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) is None
    return charger, cars


async def test_guest_is_offered_only_with_a_car_chosen_before_and_something_plugged_in(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    assert CAR_GUEST not in hass.states.get(SELECT).attributes["options"]  # no car was chosen yet
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    await _set(hass, CABLE["two"], "off")
    await _set(hass, STATUS, "disconnected")
    assert CAR_GUEST not in hass.states.get(SELECT).attributes["options"]  # nothing is plugged in
    with pytest.raises(ServiceValidationError):
        await _select(hass, CAR_GUEST)
    await _later(hass, freezer, 3)
    await _set(hass, STATUS, "awaiting_start")
    assert CAR_GUEST in hass.states.get(SELECT).attributes["options"]
    await _unload(hass, cars)


async def test_a_guest_is_charged_by_the_manual_switch_of_the_last_chosen_car_and_nothing_else(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _guest_arrives(hass, freezer)
    two = cars[1]
    await _select(hass, CAR_GUEST)
    assert charger.data[CONF_GUEST] is True and charger.data[CONF_ACTIVE_CAR] == two.entry_id
    assert charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_GUEST and charger.data[CONF_LAST_CAR] == two.entry_id
    assert hass.states.get(SELECT).state == CAR_GUEST and hass.states.get(SELECT).attributes["method"] == METHOD_GUEST
    assert charger_guest(hass, two) and not charger_guest(hass, cars[0])
    await hass.async_block_till_done(wait_background_tasks=True)

    assert two.runtime_data.charger_guest() and not cars[0].runtime_data.charger_guest()
    # the dashboard of the car that was chosen last on the charger says that a guest is plugged in there
    assert hass.states.get("sensor.cjp_two_chargers").attributes["guest_on"] == [charger.title]
    assert hass.states.get("sensor.cjp_one_chargers").attributes["guest_on"] == []
    assert hass.states.get("sensor.cjp_two_charger_action").state == "stop"  # nothing is planned for a guest

    await hass.services.async_call("switch", "turn_on", {"entity_id": MANUAL}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.cjp_two_charger_action").state == "charge"
    assert hass.states.get("sensor.cjp_one_charger_action").state == "charge"  # the other car publishes the same

    # unplugged: the guest is over, the switch is reset, the last car is still the last car
    await _set(hass, STATUS, "disconnected")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert CONF_GUEST not in charger.data and CONF_ACTIVE_CAR not in charger.data
    assert charger.data[CONF_LAST_CAR] == two.entry_id
    assert hass.states.get(MANUAL).state == "off"
    await _unload(hass, cars)


async def test_a_guest_is_not_charged_as_a_car_that_is_plugged_in_on_another_charger(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _guest_arrives(hass, freezer)
    assert guest_car_id(hass, charger) == cars[1].entry_id
    with patch.object(charger.runtime_data, "_plugged_elsewhere", return_value=True):
        assert guest_car_id(hass, charger) is None
        with pytest.raises(ServiceValidationError):
            await _select(hass, CAR_GUEST)
    assert CONF_GUEST not in charger.data
    await _unload(hass, cars)


async def test_a_guest_is_no_sample_for_the_guess_from_the_log(hass: HomeAssistant, freezer) -> None:
    from homeassistant.util import dt as dt_util

    charger, cars = await _guest_arrives(hass, freezer)
    await _select(hass, CAR_GUEST)
    log = charger.runtime_data.log
    assert log.plug_ins[-1]["method"] == METHOD_GUEST
    log.open(dt_util.utcnow())  # the plug-in that follows: the guest's is a finished one now
    samples = log.same_weekday(dt_util.utcnow(), weeks=12, window_minutes=24 * 60)
    assert METHOD_GUEST not in {item["method"] for item in samples} and METHOD_PLUG_SENSOR in {item["method"] for item in samples}
    await _unload(hass, cars)


async def test_the_cars_own_commands_are_not_sent_to_the_real_car_while_a_guest_charges(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _guest_arrives(hass, freezer)
    await _select(hass, CAR_GUEST)
    await hass.services.async_call("switch", "turn_on", {"entity_id": MANUAL}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    attributes = hass.states.get("sensor.cjp_two_charger_action").attributes
    assert attributes["car_active"] is False and "charging_limit" not in attributes  # the blueprint skips the car's steps
    assert hass.states.get("sensor.cjp_charger_1_charger_action").attributes["car_active"] is False
    await _unload(hass, cars)


# --------------------------------------------------------------------------- #
# what the engine of the last chosen car does while it charges a guest
# --------------------------------------------------------------------------- #


def _guest(snap) -> None:
    snap.charger_guest = True


def test_a_guest_is_charged_only_by_the_manual_switch_whatever_rules_are_on() -> None:
    engine, result = _plan(3, level=10.0, settings=EVERY_RULE, edit=_guest, status="awaiting_start", port="on")
    assert engine.charger_action == "stop" and _amps(result) == [0, 0, 0]
    assert not [key for key in engine.charge_hours if hasattr(key, "year")], "nothing is planned for a guest"

    engine, result = _plan(3, level=10.0, settings={**EVERY_RULE, "allow_manual_charging_now": True}, edit=_guest, status="awaiting_start", port="on")
    assert engine.charger_action == "charge" and _amps(result) == MAX_WATT_AMPS


def test_nothing_is_sent_to_or_learned_from_the_car_while_a_guest_charges() -> None:
    settings = {"allow_manual_charging_now": True, "calculate_charging_loss": True}
    guest_engine, guest = _plan(3, level=10.0, settings=settings, edit=_guest, status="awaiting_start", port="on")
    _, own = _plan(3, level=10.0, settings=settings, status="awaiting_start", port="on")
    assert guest.events == [] and "charging_limit" not in guest.states
    assert "charging_limit" in own.states
    sessions = list(guest_engine.charging_history_db.values())
    assert sessions and all(item.get("guest") is True and "manual" in str(item["charging_type"]) for item in sessions)


def test_a_guest_session_keeps_no_percentage_and_is_never_merged_with_the_cars_own() -> None:
    import datetime

    settings = {"allow_manual_charging_now": True}
    engine, _ = _plan(3, level=10.0, settings=settings, edit=_guest, status="awaiting_start", port="on")
    (key, entry), = engine.charging_history_db.items()
    own = {**entry}
    own.pop("guest", None)
    own["percentage"] = 7.0
    engine.charging_history_db[key - datetime.timedelta(minutes=20)] = own
    engine.is_day = lambda when: True  # no sun in this test setup
    engine.charging_history_combine_and_set()
    guests = [item for item in engine.charging_history_db.values() if item.get("guest")]
    cars_own = [item for item in engine.charging_history_db.values() if not item.get("guest")]
    assert len(guests) == 1 and len(cars_own) == 1  # not merged
    assert guests[0].get("percentage", 0) == 0 and cars_own[0]["percentage"] == 7.0
