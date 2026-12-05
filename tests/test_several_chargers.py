"""A car that can use several chargers: its default one, and the one whose sensors it has now."""
from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.cable_juice_planner.charger_unit import charger_entries, current_charger_id, sharing_cars
from custom_components.cable_juice_planner.const import CONF_CHARGERS, CONF_CURRENT_CHARGER, CONF_DEFAULT_CHARGER

from .conftest import MOCK_OPTIONS, async_setup, async_unload_and_join, form_defaults, make_entry, set_source_states
from .test_charger_unit import _car_charger_menu, _finish, _publish

OTHER_POWER = "sensor.other_charger_power"


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)


async def _two_chargers(hass: HomeAssistant):
    """A car on charger 1, and charger 2 without a car on it (the car that made it is removed)."""
    set_source_states(hass)
    car = make_entry("one")
    maker = make_entry("two", {**MOCK_OPTIONS, "charger_power_entity_id": OTHER_POWER})
    await async_setup(hass, car)
    await async_setup(hass, maker)
    mine, other = car.data[CONF_DEFAULT_CHARGER], maker.data[CONF_DEFAULT_CHARGER]
    await hass.config_entries.async_remove(maker.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return car, mine, other


async def _give(hass: HomeAssistant, car, chargers: list[str], current: str | None = None, **options) -> None:
    """Link the chargers to the car, and set it up again as a changed entry is."""
    data = {**car.data, CONF_CHARGERS: chargers}
    if current:
        data[CONF_CURRENT_CHARGER] = current
    hass.config_entries.async_update_entry(car, data=data, options={**car.options, **options})
    await hass.config_entries.async_reload(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_car_moved_to_its_other_charger_keeps_both_links_when_it_is_set_up_again(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other], current=other, charger_power_entity_id=OTHER_POWER)
    await hass.config_entries.async_reload(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert car.data[CONF_CHARGERS] == [mine, other]
    assert car.data[CONF_DEFAULT_CHARGER] == mine and current_charger_id(car) == other
    assert car.options["charger_power_entity_id"] == OTHER_POWER and len(charger_entries(hass)) == 2
    assert [entry.entry_id for entry in sharing_cars(hass, other)] == [car.entry_id] and sharing_cars(hass, mine) == []
    assert car.runtime_data.charger_action_sensor == "sensor.cjp_charger_2_charger_action"
    assert car.runtime_data.charger_action_sensors == ["sensor.cjp_charger_1_charger_action", "sensor.cjp_charger_2_charger_action"]

    await async_unload_and_join(hass, car)


async def test_a_charger_without_a_car_on_it_says_stop(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    _publish(hass, car, "charge", 16, 80)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.cjp_charger_1_charger_action").state == "charge"
    state = hass.states.get("sensor.cjp_charger_2_charger_action")
    # never unknown (the blueprint's fail-safe would charge), and no circuit of 0 A on a circuit other chargers are on
    assert state.state == "stop" and state.attributes["phase_1_amps"] == 0 and state.attributes["circuit_phase_1_amps"] == 16
    assert state.attributes["car_active"] is False and "updated" not in state.attributes

    await async_unload_and_join(hass, car)


async def _choose(hass: HomeAssistant, car, default: str, others: list[str] | None = None) -> None:
    result = await _car_charger_menu(hass, car.entry_id)
    answer = {"chosen_charger": default} if others is None else {"chosen_charger": default, "other_chargers": others}
    result = await hass.config_entries.options.async_configure(result["flow_id"], answer)
    assert (await _finish(hass, result))["type"] is FlowResultType.CREATE_ENTRY


async def test_further_chargers_are_chosen_on_the_cars_charger_page(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    options = dict(car.options)

    await _choose(hass, car, mine, [mine, other])  # the default one ticked too changes nothing
    assert car.data[CONF_CHARGERS] == [mine, other] and car.data[CONF_DEFAULT_CHARGER] == mine and current_charger_id(car) == mine
    assert car.options["charger_power_entity_id"] == options["charger_power_entity_id"]

    # the page shows the choice again; submitting it as it is keeps it
    result = await _car_charger_menu(hass, car.entry_id)
    assert form_defaults(result) == {"chosen_charger": mine, "other_chargers": [other]}
    await _finish(hass, result)
    assert car.data[CONF_CHARGERS] == [mine, other]

    # another default one, the former still usable: the car gets the new default's sensors
    await _choose(hass, car, other, [mine])
    assert car.data[CONF_CHARGERS] == [other, mine] and car.data[CONF_DEFAULT_CHARGER] == other
    assert CONF_CURRENT_CHARGER not in car.data and car.options["charger_power_entity_id"] == OTHER_POWER

    await _choose(hass, car, other, [])  # an emptied list stays empty
    assert car.data[CONF_CHARGERS] == [other]

    await async_unload_and_join(hass, car)


async def test_a_car_away_on_another_charger_is_only_moved_when_that_charger_is_taken_from_it(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other], current=other, charger_power_entity_id=OTHER_POWER)

    await _choose(hass, car, mine, [other])
    assert current_charger_id(car) == other and car.options["charger_power_entity_id"] == OTHER_POWER

    await _choose(hass, car, mine, [])
    assert car.data[CONF_CHARGERS] == [mine] and CONF_CURRENT_CHARGER not in car.data
    assert car.options["charger_power_entity_id"] == MOCK_OPTIONS["charger_power_entity_id"]

    await async_unload_and_join(hass, car)


async def test_a_car_with_only_one_charger_to_choose_gets_the_page_as_before(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    result = await _car_charger_menu(hass, car.entry_id)
    assert [str(key) for key in result["data_schema"].schema] == ["chosen_charger"]

    await async_unload_and_join(hass, car)


async def test_removing_the_charger_a_car_is_on_brings_it_back_to_its_default_one(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other], current=other, charger_power_entity_id=OTHER_POWER)

    await hass.config_entries.async_remove(other)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert car.data[CONF_CHARGERS] == [mine] and car.data[CONF_DEFAULT_CHARGER] == mine and CONF_CURRENT_CHARGER not in car.data
    assert car.options["charger_power_entity_id"] == MOCK_OPTIONS["charger_power_entity_id"]

    await async_unload_and_join(hass, car)
