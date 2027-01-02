"""The question "which car is plugged in?" on the phone: buttons for the cars, a guest's car and the select, answered once."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.cable_juice_planner.charger_unit import active_car_id
from custom_components.cable_juice_planner.const import CONF_ACTIVE_CAR_METHOD, CONF_GUEST, CAR_NONE, METHOD_MANUAL, SIGNAL_CHARGER_LINKS, SIGNAL_CHARGER_QUESTION

from .test_car_detection import CABLE, HOME, SELECT, STATUS, _later, _set, _setup, _unload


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


def _choose_car_on(hass: HomeAssistant) -> dict[str, list]:
    """What the Charger section of each car's dashboard says about a charger that waits for the user's choice."""
    found = {
        state.entity_id: state.attributes["choose_car_on"]
        for state in hass.states.async_all("sensor")
        if state.entity_id.endswith("_chargers") and "choose_car_on" in state.attributes
    }
    assert len(found) == 2  # both cars have the sensor: "all of them say nothing" is never true of none
    return found


async def test_the_dashboards_of_the_cars_say_that_the_charger_waits_for_a_choice(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    assert len(_choose_car_on(hass)) == 2 and all(value == [] for value in _choose_car_on(hass).values())
    notification = await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    expected = [{"charger": charger.title, "select": SELECT}]
    assert list(_choose_car_on(hass).values()) == [expected, expected]  # both cars can be the one: both dashboards say it
    _fire(hass, notification["data"]["actions"][0]["action"])  # answered on the phone: the dashboards are clear again
    await hass.async_block_till_done(wait_background_tasks=True)
    assert all(value == [] for value in _choose_car_on(hass).values())
    await _unload(hass, cars)


async def test_a_car_that_is_on_another_charger_is_not_told_to_choose(hass: HomeAssistant, freezer) -> None:
    """The Tesla is plugged in on charger 1 and the other car on charger 2 cannot be told: only the other car's dashboard asks."""
    charger, cars = await _setup(hass)
    await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    unit, first = charger.runtime_data, cars[0].entry_id
    assert unit.asks_about(first) and unit.asks_about(cars[1].entry_id)
    with patch.object(unit, "_plugged_elsewhere", side_effect=lambda car_id, found=False: car_id == first):
        assert not unit.asks_about(first) and unit.asks_about(cars[1].entry_id)
        async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
        await hass.async_block_till_done()
        # one dashboard says it (the car that is not on a charger), the other does not
        assert sorted(len(value) for value in _choose_car_on(hass).values()) == [0, 1]
    await _unload(hass, cars)


async def test_no_car_chosen_in_the_select_takes_the_question_off_the_dashboards(hass: HomeAssistant, freezer) -> None:
    """"No car" in the select is an answer: the dashboards stop saying "choose" (the buttons of the phone stay valid)."""
    charger, cars = await _setup(hass)
    await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    assert all(value for value in _choose_car_on(hass).values())
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": CAR_NONE}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert charger.runtime_data._question is not None
    assert all(value == [] for value in _choose_car_on(hass).values())
    await _unload(hass, cars)


async def test_a_car_chosen_in_the_select_takes_the_question_off_the_dashboards(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    assert all(value for value in _choose_car_on(hass).values())
    option = hass.states.get(SELECT).attributes["options"][0]
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": option}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) is not None and all(value == [] for value in _choose_car_on(hass).values())
    await _unload(hass, cars)


async def test_an_unplug_takes_the_question_off_the_dashboards(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    assert all(value for value in _choose_car_on(hass).values())
    await _set(hass, STATUS, "disconnected")
    await hass.async_block_till_done()
    assert all(value == [] for value in _choose_car_on(hass).values())
    await _unload(hass, cars)


def _finding_car_on(hass: HomeAssistant) -> list[list]:
    """What the dashboard of each car says about the chargers that look for the plugged-in car before they ask."""
    return [
        state.attributes["finding_car_on"]
        for state in hass.states.async_all("sensor")
        if state.entity_id.endswith("_chargers") and "finding_car_on" in state.attributes
    ]


async def test_the_dashboards_say_that_the_car_is_being_found_until_the_question_comes(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    assert _finding_car_on(hass) == [[], []]
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 1)  # the cars have time to report: nothing is asked yet
        assert _finding_car_on(hass) == [[charger.title], [charger.title]]
        assert all(value == [] for value in _choose_car_on(hass).values())
        await _later(hass, freezer, 16)  # nobody reported: the question replaces the line
    assert _finding_car_on(hass) == [[], []]
    assert all(value for value in _choose_car_on(hass).values())
    await _unload(hass, cars)


async def test_the_car_is_not_said_to_be_found_when_the_finding_is_off_or_the_plug_in_ends(hass: HomeAssistant, freezer) -> None:
    from custom_components.cable_juice_planner.charger_unit import async_set_find_car_auto

    charger, cars = await _setup(hass)
    async_set_find_car_auto(hass, charger, False)
    await hass.async_block_till_done(wait_background_tasks=True)
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
    assert _finding_car_on(hass) == [[], []]  # asked at once: nothing is waited for
    await _set(hass, STATUS, "disconnected")
    async_set_find_car_auto(hass, charger, True)
    await hass.async_block_till_done(wait_background_tasks=True)
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        assert _finding_car_on(hass) == [[charger.title], [charger.title]]
        await _set(hass, STATUS, "disconnected")  # unplugged during the wait
    assert _finding_car_on(hass) == [[], []]
    await _unload(hass, cars)


async def test_a_car_chosen_or_a_car_that_is_elsewhere_ends_the_finding_on_its_dashboard(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        first = cars[0].entry_id
        with patch.object(unit, "_plugged_elsewhere", side_effect=lambda car_id, found=False: car_id == first):
            assert not unit.finds_car(first) and unit.finds_car(cars[1].entry_id)
        option = hass.states.get(SELECT).attributes["options"][0]
        await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": option}, blocking=True)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _finding_car_on(hass) == [[], []]  # chosen: nothing more to find
    await _unload(hass, cars)


async def test_a_charger_that_is_unloaded_takes_the_line_and_the_notification_with_it(hass: HomeAssistant, freezer) -> None:
    from homeassistant.components import persistent_notification

    charger, cars = await _setup(hass)
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 16)  # the question is open
        assert "cjp_charger_1_choose_car" in persistent_notification._async_get_or_create_notifications(hass)
        await hass.config_entries.async_unload(charger.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert all(value == [] for value in _choose_car_on(hass).values()) and _finding_car_on(hass) == [[], []]
    assert "cjp_charger_1_choose_car" not in persistent_notification._async_get_or_create_notifications(hass)
    await _unload(hass, cars)


@pytest.mark.parametrize("end", ["found", "chosen in the select", "unplugged", "answered on the phone"])
async def test_a_question_that_is_no_longer_open_is_taken_off_the_phone(hass: HomeAssistant, freezer, end: str) -> None:
    charger, cars = await _setup(hass)
    notification = await _ask(hass, freezer, charger)
    with _sent(charger) as sent, patch.object(charger.runtime_data._coordinator(), "_async_live_update", new=AsyncMock()) as cleared:
        if end == "found":
            await _set(hass, CABLE["one"], "on")
            assert active_car_id(hass, charger.entry_id) == cars[0].entry_id
        elif end == "chosen in the select":
            await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": "Cable Juice Planner (one)"}, blocking=True)
        elif end == "unplugged":
            await _set(hass, STATUS, "disconnected")
        else:
            _fire(hass, notification["data"]["actions"][0]["action"])
        await hass.async_block_till_done(wait_background_tasks=True)
    if end == "answered on the phone":  # replaced by the answer, which has the same tag
        assert cleared.await_count == 0 and sent.await_count == 1
    else:
        cleared.assert_awaited_once_with({"message": "clear_notification", "data": {"tag": notification["data"]["tag"]}})
        assert sent.await_count == 0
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
    with patch("custom_components.cable_juice_planner.charger_unit.questions.guest_car_id", return_value=cars[0].entry_id):
        actions = unit._question_actions(unit._coordinator(), "1234")
    assert actions[0]["action"].endswith("_guest") and len(actions) == 3
    await _unload(hass, cars)


async def test_a_car_that_is_no_candidate_of_the_charger_is_not_told_to_choose(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    assert all(value for value in _choose_car_on(hass).values())
    with patch("custom_components.cable_juice_planner.sensor.candidate_cars", return_value=[]):
        async_dispatcher_send(hass, SIGNAL_CHARGER_QUESTION)
        await hass.async_block_till_done()
        assert all(value == [] for value in _choose_car_on(hass).values())
    await _unload(hass, cars)


async def test_a_charger_without_its_select_is_named_without_a_link(hass: HomeAssistant, freezer) -> None:
    """The entity is gone from the registry: the line still says which charger waits (the template links only a known select)."""
    charger, cars = await _setup(hass)
    await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    er.async_get(hass).async_remove(SELECT)
    async_dispatcher_send(hass, SIGNAL_CHARGER_QUESTION)
    await hass.async_block_till_done()
    assert list(_choose_car_on(hass).values()) == [[{"charger": charger.title, "select": None}]] * 2
    await _unload(hass, cars)


async def test_the_guest_button_takes_the_question_off_the_dashboards(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": "Cable Juice Planner (one)"}, blocking=True)
    await _set(hass, STATUS, "disconnected")
    await _later(hass, freezer, 3)
    notification = await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    assert all(value for value in _choose_car_on(hass).values())
    _fire(hass, notification["data"]["actions"][-1]["action"])  # the last button is the guest's car
    await hass.async_block_till_done(wait_background_tasks=True)
    assert charger.data[CONF_GUEST] is True and all(value == [] for value in _choose_car_on(hass).values())
    await _unload(hass, cars)


async def test_a_charger_that_is_disabled_while_it_asks_takes_the_question_off_the_dashboards(hass: HomeAssistant, freezer) -> None:
    """No signal is sent by hand: unloading the charger entry ends the question itself."""
    from homeassistant.config_entries import ConfigEntryDisabler

    charger, cars = await _setup(hass)
    await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    assert all(value for value in _choose_car_on(hass).values())
    await hass.config_entries.async_set_disabled_by(charger.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert all(value == [] for value in _choose_car_on(hass).values())
    await _unload(hass, cars)
