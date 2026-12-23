"""The charger a car is plugged in on: the select of a car (available with several chargers; the status card of the overview shows
it and lets the user choose)."""

from __future__ import annotations

import datetime

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.cable_juice_planner.charger_unit import (
    CHOSEN_LAPSES_AFTER,
    async_set_car_chargers,
    active_car_id,
)
from custom_components.cable_juice_planner.const import (
    CAR_NONE,
    CONF_ACTIVE_CAR,
    CONF_CHOSEN_AT,
    CONF_GUEST,
    CONF_NO_CAR,
    SIGNAL_CHARGER_LINKS,
)

from .conftest import (
    CHARGER_STATUS,
    async_setup,
    async_unload_and_join,
    make_entry,
)
from .test_several_chargers import _give, _other_states, _settle, _two_chargers

SELECT = "select.cjp_one_charger"


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path) -> None:
    """What a car writes (the dashboard, the backups) goes to a folder of its own, not to the one the other tests read."""
    hass.config.config_dir = str(tmp_path)


async def _choose(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": SELECT, "option": option},
        blocking=True,
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_select_is_always_there_and_available_only_with_several_chargers_and_keeps_what_the_user_gave_it(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    registry = er.async_get(hass)
    assert (
        registry.async_get(SELECT) is not None
        and hass.states.get(SELECT).state == "unavailable"
    )  # one charger: nothing to choose between
    registry.async_update_entity(SELECT, name="Where is the car", area_id=None)
    async_set_car_chargers(hass, car, mine, [other], mine)
    await hass.async_block_till_done(wait_background_tasks=True)
    titles = [
        hass.config_entries.async_get_entry(entry_id).title
        for entry_id in (mine, other)
    ]
    state = hass.states.get(SELECT)
    # a car alone on its default charger is always on it: "none" is not offered while it is not the state
    assert state.attributes["options"] == titles and state.state == titles[0]
    async_set_car_chargers(
        hass, car, mine, [], mine
    )  # the second charger is no longer chosen
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SELECT).state == "unavailable"
    async_set_car_chargers(hass, car, mine, [other], mine)  # and chosen again
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SELECT).state == titles[0]
    # the same entity all the time: its own name stays
    assert registry.async_get(SELECT).name == "Where is the car" and hass.states.get(
        SELECT
    ).attributes["friendly_name"].endswith("Where is the car")
    await async_unload_and_join(hass, car)


async def test_a_car_on_a_shared_charger_is_on_none_until_it_is_known_and_the_default_charger_says_nothing(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    second = make_entry(
        "three"
    )  # the same charger sensors as the first car: they share charger 1
    await async_setup(hass, second)
    await _give(hass, car, [mine, other])
    assert car.data["default_charger"] == mine and active_car_id(hass, mine) is None
    assert (
        hass.states.get(SELECT).state == CAR_NONE
        and CAR_NONE in hass.states.get(SELECT).attributes["options"]
    )
    await _choose(
        hass, hass.config_entries.async_get_entry(mine).title
    )  # the user says this car is on it
    assert (
        active_car_id(hass, mine) == car.entry_id
        and hass.states.get(SELECT).state
        == hass.config_entries.async_get_entry(mine).title
    )
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def test_choosing_a_charger_puts_the_car_on_it_and_a_second_choice_moves_it(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    first, second = (
        hass.config_entries.async_get_entry(entry_id).title
        for entry_id in (mine, other)
    )
    await _choose(hass, second)
    assert (
        active_car_id(hass, other) == car.entry_id
        and hass.states.get(SELECT).state == second
    )
    await _choose(hass, first)
    assert (
        active_car_id(hass, mine) == car.entry_id
        and hass.states.get(SELECT).state == first
    )
    assert active_car_id(hass, other) != car.entry_id  # one car is on one charger
    await async_unload_and_join(hass, car)


async def test_none_is_a_state_and_no_choice(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    await _choose(hass, hass.config_entries.async_get_entry(other).title)
    assert (
        CAR_NONE not in hass.states.get(SELECT).attributes["options"]
    )  # offered only while it is the state
    with pytest.raises(ServiceValidationError):
        await _choose(hass, CAR_NONE)
    assert active_car_id(hass, other) == car.entry_id
    assert not hass.config_entries.async_get_entry(other).data.get(
        "no_car"
    )  # no "no car" was written on the charger
    await async_unload_and_join(hass, car)


async def test_the_charger_the_car_was_put_on_is_shown_before_it_has_been_moved_there(
    hass: HomeAssistant,
) -> None:
    """Until the move is done the car is still on its first charger (the only car there): the choice shows at once."""
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    assert (
        hass.states.get(SELECT).state == hass.config_entries.async_get_entry(mine).title
    )
    charger = hass.config_entries.async_get_entry(other)
    hass.config_entries.async_update_entry(
        charger, data={**charger.data, CONF_ACTIVE_CAR: car.entry_id}
    )  # chosen, not moved yet
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()
    assert hass.states.get(SELECT).state == charger.title
    await async_unload_and_join(hass, car)


async def test_a_disabled_charger_is_not_offered_and_a_removed_one_leaves_the_select_unavailable(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    assert hass.states.get(SELECT) is not None
    await hass.config_entries.async_set_disabled_by(other, ConfigEntryDisabler.USER)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (
        hass.states.get(SELECT).state == "unavailable"
    )  # one charger that can be used: nothing to choose between
    await hass.config_entries.async_set_disabled_by(other, None)
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.config_entries.async_remove(other)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SELECT).state == "unavailable"
    await async_unload_and_join(hass, car)


async def test_a_guests_stand_in_is_on_none(hass: HomeAssistant) -> None:
    """A guest's car is plugged in and this car was the one chosen last: it only stands in, it is not on the charger."""
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    charger = hass.config_entries.async_get_entry(mine)
    assert (
        active_car_id(hass, mine) == car.entry_id
        and hass.states.get(SELECT).state == charger.title
    )
    hass.config_entries.async_update_entry(
        charger, data={**charger.data, CONF_GUEST: True, CONF_ACTIVE_CAR: car.entry_id}
    )
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()
    assert hass.states.get(SELECT).state == CAR_NONE
    await async_unload_and_join(hass, car)


async def test_a_choice_while_nothing_is_plugged_in_is_shown_and_lapses(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    second = make_entry("three")  # shares charger 1: nothing is chosen there
    await async_setup(hass, second)
    await _give(hass, car, [mine, other])
    title = hass.config_entries.async_get_entry(mine).title
    assert hass.states.get(SELECT).state == CAR_NONE
    await _choose(
        hass, title
    )  # nothing is plugged in: the answer for the plug-in that follows soon
    charger = hass.config_entries.async_get_entry(mine)
    assert charger.data[CONF_CHOSEN_AT] and hass.states.get(SELECT).state == title
    long_ago = (
        dt_util.utcnow() - CHOSEN_LAPSES_AFTER - datetime.timedelta(minutes=1)
    ).isoformat()
    hass.config_entries.async_update_entry(
        charger, data={**charger.data, CONF_CHOSEN_AT: long_ago}
    )
    charger.runtime_data._lapse_old_choice()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (
        active_car_id(hass, mine) is None and hass.states.get(SELECT).state == CAR_NONE
    )
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def test_a_car_without_a_prefix_has_the_select_without_one_too(
    hass: HomeAssistant,
) -> None:
    from types import SimpleNamespace

    from custom_components.cable_juice_planner.select import CJPCarChargerSelect

    entity = CJPCarChargerSelect(
        SimpleNamespace(entry_id="abc"), SimpleNamespace(object_prefix="cjp")
    )
    assert (
        entity.entity_id == "select.cjp_charger"
        and entity.unique_id == "abc_car_charger"
    )


async def test_an_earlier_version_that_removed_the_select_gets_it_back_unavailable_at_start(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    registry = er.async_get(hass)
    registry.async_remove(
        SELECT
    )  # the old behaviour: no entity for a car with one charger
    assert hass.states.get(SELECT) is None
    await hass.config_entries.async_reload(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (
        registry.async_get(SELECT) is not None
        and hass.states.get(SELECT).state == "unavailable"
    )
    await async_unload_and_join(hass, car)


async def test_a_charger_that_is_disabled_while_the_car_is_on_it_leaves_the_select_with_one_charger(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    await _choose(hass, hass.config_entries.async_get_entry(other).title)
    assert active_car_id(hass, other) == car.entry_id
    await hass.config_entries.async_set_disabled_by(other, ConfigEntryDisabler.USER)
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get(SELECT)
    assert (
        state.state == "unavailable"
    )  # one charger that can be used: nothing to choose between, and no error from the disabled one
    await async_unload_and_join(hass, car)


def _rename(hass: HomeAssistant, titles: dict[str, str]) -> None:
    for entry_id, title in titles.items():
        hass.config_entries.async_update_entry(
            hass.config_entries.async_get_entry(entry_id), title=title
        )
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


def _options(hass: HomeAssistant) -> list[str]:
    return hass.states.get(SELECT).attributes["options"]


def test_the_names_are_sorted_without_case_and_with_numbers_by_value() -> None:
    from custom_components.cable_juice_planner.select import _by_name

    names = ["garage", "Charger 10", "10 A", "Carport", "charger 2", "Charger"]
    assert sorted(names, key=_by_name) == [
        "10 A",
        "Carport",
        "Charger",
        "charger 2",
        "Charger 10",
        "garage",
    ]
    names = ["Ågade", "Østhus", "Ærø", "Zone", "Émile", "Eva", "Dan"]
    assert sorted(names, key=_by_name) == ["Dan", "Émile", "Eva", "Zone", "Ærø", "Østhus", "Ågade"]


async def test_the_chargers_are_offered_by_name_with_the_one_the_car_is_on_first(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    _rename(hass, {mine: "Garage", other: "Carport"})
    await _settle(hass)
    assert hass.states.get(SELECT).state == "Garage"
    assert _options(hass) == ["Garage", "Carport"]
    await _choose(hass, "Carport")
    assert hass.states.get(SELECT).state == "Carport"
    assert _options(hass) == ["Carport", "Garage"]
    await async_unload_and_join(hass, car)


async def test_without_a_known_charger_the_default_one_is_first_unless_another_car_is_there(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    second = make_entry("three")  # shares charger 1: nothing is chosen there
    await async_setup(hass, second)
    await _give(hass, car, [mine, other])
    _rename(hass, {mine: "Garage", other: "Carport"})
    await _settle(hass)
    assert _options(hass) == ["Garage", "Carport", CAR_NONE]
    charger = hass.config_entries.async_get_entry(mine)
    hass.config_entries.async_update_entry(
        charger, data={**charger.data, CONF_ACTIVE_CAR: second.entry_id}
    )  # another car is there: only the names are left
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()
    assert _options(hass) == ["Carport", "Garage", CAR_NONE]
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def test_a_charger_with_something_plugged_in_and_no_known_car_is_first_until_the_unplug(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    second = make_entry("three")  # both cars can use both chargers: nothing is assumed
    await async_setup(hass, second)
    hass.states.async_set(CHARGER_STATUS, "disconnected")
    await _give(hass, second, [mine, other])
    await _give(hass, car, [mine, other])
    _rename(hass, {mine: "Carport", other: "Garage"})
    await _settle(hass)
    assert _options(hass) == ["Carport", "Garage", CAR_NONE]
    _other_states(hass, "connected")
    await _settle(hass)
    assert hass.states.get(SELECT).state == CAR_NONE  # the order chooses nothing
    assert _options(hass) == ["Garage", "Carport", CAR_NONE]
    _other_states(hass, "unavailable")  # says nothing: what was seen last holds
    await _settle(hass)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()
    assert _options(hass)[0] == "Garage"
    charger = hass.config_entries.async_get_entry(other)
    hass.config_entries.async_update_entry(
        charger, data={**charger.data, CONF_NO_CAR: True}
    )  # the user said that it is none of the cars
    assert not charger.runtime_data.waits_for_car()
    hass.config_entries.async_update_entry(
        charger, data={**charger.data, CONF_NO_CAR: False}
    )
    _other_states(hass, "disconnected")
    await _settle(hass)
    assert _options(hass) == ["Carport", "Garage", CAR_NONE]
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def test_a_plug_in_elsewhere_comes_before_the_empty_default_charger(
    hass: HomeAssistant,
) -> None:
    """The car is taken to be on its default charger, as the only car there, but nothing is plugged in on it."""
    car, mine, other = await _two_chargers(hass)
    second = make_entry("three")
    await async_setup(hass, second)
    hass.states.async_set(CHARGER_STATUS, "disconnected")
    async_set_car_chargers(hass, second, other, [], other)  # charger 2 is shared
    await _settle(hass)
    await _give(hass, car, [mine, other])
    _rename(hass, {mine: "Carport", other: "Garage"})
    await _settle(hass)
    assert hass.states.get(SELECT).state == "Carport"
    assert _options(hass) == ["Carport", "Garage"]
    _other_states(hass, "connected")
    await _settle(hass)
    assert hass.states.get(SELECT).state == "Carport"
    assert _options(hass) == ["Garage", "Carport"]
    hass.states.async_set(CHARGER_STATUS, "connected")  # its own charger too
    await _settle(hass)
    assert _options(hass) == ["Carport", "Garage"]
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def _two_cars_on_both(hass: HomeAssistant):
    """Two cars that can both use both chargers, with nothing plugged in: no car is assumed on either."""
    car, mine, other = await _two_chargers(hass)
    second = make_entry("three")
    await async_setup(hass, second)
    hass.states.async_set(CHARGER_STATUS, "disconnected")
    await _give(hass, second, [mine, other])
    await _give(hass, car, [mine, other])
    _rename(hass, {mine: "Garage", other: "Carport"})
    await _settle(hass)
    return car, second, mine, other


async def test_the_step_actions_go_by_name_whatever_is_offered_first(
    hass: HomeAssistant,
) -> None:
    car, second, _mine, _other = await _two_cars_on_both(hass)
    assert _options(hass) == ["Garage", "Carport", CAR_NONE]
    await hass.services.async_call(
        "select", "select_next", {"entity_id": SELECT}, blocking=True
    )
    await _settle(hass)
    assert hass.states.get(SELECT).state == "Carport"  # by name, not the likeliest
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def test_every_charger_is_reached_step_by_step() -> None:
    from custom_components.cable_juice_planner.select import CJPCarChargerSelect

    class Select(CJPCarChargerSelect):
        """Three chargers (by number, not by name), and a choice that holds at once."""

        current_option = CAR_NONE

        def __init__(self) -> None:
            pass

        def _chargers(self) -> dict[str, str]:
            return {"Garage": "1", "Carport": "2", "Drive": "3"}

        async def async_select_option(self, option: str) -> None:
            if option != CAR_NONE:
                self.current_option = option

    select = Select()

    async def walk(step, times: int, cycle: bool) -> list[str]:
        seen = []
        for _ in range(times):
            await step(cycle)
            seen.append(select.current_option)
        return seen

    await select.async_last()
    assert select.current_option == CAR_NONE  # the state, not a choice
    assert await walk(select.async_next, 1, False) == [CAR_NONE]
    assert await walk(select.async_next, 4, True) == ["Carport", "Drive", "Garage", "Carport"]
    assert await walk(select.async_previous, 3, True) == ["Garage", "Drive", "Carport"]
    assert await walk(select.async_previous, 1, False) == ["Carport"]
    assert await walk(select.async_next, 3, False) == ["Drive", "Garage", "Garage"]
    await select.async_first()
    assert select.current_option == "Carport"
    await select.async_last()
    assert select.current_option == "Garage"


async def test_the_default_charger_is_first_when_several_wait_and_a_chosen_empty_one_before_them(
    hass: HomeAssistant,
) -> None:
    car, second, mine, other = await _two_cars_on_both(hass)
    hass.states.async_set(CHARGER_STATUS, "connected")
    _other_states(hass, "connected")
    await _settle(hass)
    assert all(
        hass.config_entries.async_get_entry(charger).runtime_data.waits_for_car()
        for charger in (mine, other)
    )
    assert _options(hass) == ["Garage", "Carport", CAR_NONE]
    _other_states(hass, "disconnected")
    await _settle(hass)
    await _choose(hass, "Carport")  # empty, and the user says the car comes there
    await _settle(hass)
    assert hass.config_entries.async_get_entry(mine).runtime_data.waits_for_car()
    assert _options(hass) == ["Carport", "Garage"]
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def test_a_none_from_before_a_restart_waits_again_and_the_users_answer_does_not(
    hass: HomeAssistant,
) -> None:
    car, second, mine, other = await _two_cars_on_both(hass)
    _other_states(hass, "connected")
    await _settle(hass)
    assert _options(hass)[0] == "Carport"
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.cjp_charger_2_active_car", "option": CAR_NONE},
        blocking=True,
    )
    await _settle(hass)
    charger = hass.config_entries.async_get_entry(other)
    assert charger.data[CONF_NO_CAR] and _options(hass)[0] == "Garage"
    charger.runtime_data._confirm_none = True  # as after a restart: asked once more
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()
    assert _options(hass)[0] == "Carport"
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def test_a_none_or_a_guest_on_the_default_charger_does_not_put_it_first(
    hass: HomeAssistant,
) -> None:
    car, second, mine, _other = await _two_cars_on_both(hass)
    hass.states.async_set(CHARGER_STATUS, "connected")
    await _settle(hass)
    assert _options(hass)[0] == "Garage"
    charger = hass.config_entries.async_get_entry(mine)
    plain = dict(charger.data)
    for said in (
        {CONF_NO_CAR: True},
        {CONF_GUEST: True, CONF_ACTIVE_CAR: car.entry_id},
    ):
        hass.config_entries.async_update_entry(charger, data={**plain, **said})
        async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
        await hass.async_block_till_done()
        assert _options(hass) == ["Carport", "Garage", CAR_NONE], said
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def test_an_empty_default_charger_that_becomes_unavailable_is_still_empty(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    second = make_entry("three")
    await async_setup(hass, second)
    hass.states.async_set(CHARGER_STATUS, "disconnected")
    async_set_car_chargers(hass, second, other, [], other)
    await _settle(hass)
    await _give(hass, car, [mine, other])
    _rename(hass, {mine: "Carport", other: "Garage"})
    _other_states(hass, "connected")
    await _settle(hass)
    assert _options(hass) == ["Garage", "Carport"]
    hass.states.async_set(CHARGER_STATUS, "unavailable")
    await _settle(hass)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()
    assert _options(hass) == ["Garage", "Carport"]
    await async_unload_and_join(hass, second)
    await async_unload_and_join(hass, car)


async def test_equal_names_keep_their_number_when_the_order_changes(
    hass: HomeAssistant,
) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    _rename(hass, {mine: "Garage", other: "Garage"})
    await _settle(hass)
    assert _options(hass) == ["Garage", "Garage (2)"]
    await _choose(hass, "Garage (2)")
    assert active_car_id(hass, other) == car.entry_id
    assert hass.states.get(SELECT).state == "Garage (2)"
    assert _options(hass) == ["Garage (2)", "Garage"]
    await async_unload_and_join(hass, car)
