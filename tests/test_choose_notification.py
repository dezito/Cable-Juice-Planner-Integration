"""The question "which car is plugged in?" on the phone: buttons for the cars, a guest's car and the select, answered once."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner.charger_unit import active_car_id
from custom_components.cable_juice_planner.const import CONF_ACTIVE_CAR_METHOD, CONF_GUEST, METHOD_MANUAL

from .test_car_detection import HOME, SELECT, STATUS, _later, _set, _setup, _unload


def _sent(charger) -> AsyncMock:
    """What the question sends to the phone (the first car's coordinator)."""
    coordinator = charger.runtime_data._coordinator()
    return patch.object(coordinator, "_async_notify", new=AsyncMock())


async def _ask(hass: HomeAssistant, freezer, charger) -> dict:
    with _sent(charger) as sent:
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 16)
    assert sent.await_count == 1
    return sent.await_args.args[0]


def _fire(hass: HomeAssistant, action: str) -> None:
    hass.bus.async_fire("mobile_app_notification_action", {"action": action})


async def test_the_question_has_a_button_for_each_car(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    notification = await _ask(hass, freezer, charger)
    actions = notification["data"]["actions"]
    assert [a["action"].rsplit("_", 1)[-1] for a in actions] == [cars[0].entry_id, cars[1].entry_id]
    assert actions[0]["action"].startswith("CJP1_") and notification["data"]["tag"] == "cjp_charger_1_choose_car"
    await _unload(hass, cars)


async def test_what_does_not_fit_in_three_buttons_is_left_to_the_select(hass: HomeAssistant) -> None:
    from types import SimpleNamespace

    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    fake = [SimpleNamespace(entry_id=name, data={}, title=name) for name in "abcde"]
    with patch.object(unit, "_ranked_cars", return_value=fake):
        actions = unit._question_actions(unit._coordinator(), "1234")
    assert [a["action"].rsplit("_", 1)[-1] if a["action"] != "URI" else "URI" for a in actions] == ["a", "b", "URI"]
    await _unload(hass, cars)


async def test_the_first_answer_chooses_the_car_and_later_ones_change_nothing(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    notification = await _ask(hass, freezer, charger)
    first, second = notification["data"]["actions"][0]["action"], notification["data"]["actions"][1]["action"]
    with _sent(charger) as sent:
        _fire(hass, first)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert active_car_id(hass, charger.entry_id) == cars[0].entry_id
        assert charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_MANUAL
        # the question on the phone is replaced silently by what was chosen
        [answer] = [call.args[0] for call in sent.await_args_list]
        assert answer["data"]["tag"] == notification["data"]["tag"] and answer["data"]["alert_once"] is True
        assert answer["data"]["actions"] == [] and "Cable Juice Planner (one)" in answer["message"]
        _fire(hass, second)  # from another phone, later
        await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) == cars[0].entry_id
    await _unload(hass, cars)


async def test_a_button_of_an_old_question_or_another_charger_does_nothing(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    notification = await _ask(hass, freezer, charger)
    _fire(hass, notification["data"]["actions"][0]["action"].replace("CJP1_", "CJP2_"))
    _fire(hass, "CJP1_00000000_" + cars[0].entry_id)
    _fire(hass, "SOMETHING_ELSE")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) is None
    # a question that was answered in the app is closed
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": "Cable Juice Planner (two)"}, blocking=True)
    _fire(hass, notification["data"]["actions"][0]["action"])
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


async def test_the_cars_that_are_home_come_first_and_a_guest_after_the_two_likeliest(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    # car one was chosen last, but it is away now: car two is first
    await _set(hass, STATUS, "awaiting_start")
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": "Cable Juice Planner (one)"}, blocking=True)
    await _set(hass, STATUS, "disconnected")
    await _later(hass, freezer, 3)
    await _set(hass, HOME["one"], "not_home")  # a moment ago: it is away
    notification = await _ask(hass, freezer, charger)
    ids = [a["action"].rsplit("_", 1)[-1] for a in notification["data"]["actions"]]
    assert ids == [cars[1].entry_id, cars[0].entry_id, "guest"]
    # the guest button charges as the car chosen last
    _fire(hass, notification["data"]["actions"][2]["action"])
    await hass.async_block_till_done(wait_background_tasks=True)
    assert charger.data[CONF_GUEST] is True and active_car_id(hass, charger.entry_id) == cars[0].entry_id
    await _unload(hass, cars)


async def test_a_car_that_has_said_away_for_a_long_time_is_first_but_never_chosen_from_it(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, HOME["two"], "not_home")
    await _later(hass, freezer, 90)  # no report since: the car may be asleep
    notification = await _ask(hass, freezer, charger)
    ids = [a["action"].rsplit("_", 1)[-1] for a in notification["data"]["actions"]]
    assert ids == [cars[1].entry_id, cars[0].entry_id]
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_a_suspected_guest_is_the_first_button(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    unit._guest_suspected = True
    with patch("custom_components.cable_juice_planner.charger_unit.guest_car_id", return_value=cars[0].entry_id):
        actions = unit._question_actions(unit._coordinator(), "1234")
    assert actions[0]["action"].endswith("_guest") and len(actions) == 3
    await _unload(hass, cars)
