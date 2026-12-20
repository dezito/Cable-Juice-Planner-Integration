"""A charger's own action sensor: what the automation of one physical charger reads."""
from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.cable_juice_planner.charger_unit import candidate_cars, charger_action_state, charger_entries
from custom_components.cable_juice_planner.const import CONF_CHARGER_LIMITS, SIGNAL_CHARGER_LINKS
from custom_components.cable_juice_planner.management.automation_inputs import automations_using_blueprint

from .conftest import async_setup, async_unload_and_join, make_entry, set_source_states
from .test_charger_unit import _choose_car, _publish

SENSOR = "sensor.cjp_charger_1_charger_action"


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)


async def _cars(hass: HomeAssistant, *prefixes: str):
    set_source_states(hass)
    cars = [make_entry(prefix) for prefix in prefixes]
    for car in cars:
        await async_setup(hass, car)
    return cars


async def _unload(hass: HomeAssistant, cars) -> None:
    for car in cars:
        await async_unload_and_join(hass, car)


async def test_it_shows_the_decision_of_the_chargers_only_car_without_commanding_a_car(hass: HomeAssistant) -> None:
    (car,) = cars = await _cars(hass, "one")
    _publish(hass, car, "charge", 16, 80, mode="error")
    await hass.async_block_till_done()

    state = hass.states.get(SENSOR)
    assert state.state == "charge" and state.attributes["mode"] == "error"
    assert [state.attributes[f"phase_{i}_amps"] for i in (1, 2, 3)] == [16, 16, 16]
    assert state.attributes["updated"] == f"{car.title} time"
    # the car's own things are not the charger's: an automation of this sensor has nothing to command a car with
    assert state.attributes["car_active"] is False and "charging_limit" not in state.attributes
    assert state.attributes["decision"] == "charge, enabled, mode error, 16/16/16 A, circuit 16/16/16 A, stop request 2"
    # the car's sensor is as before: no new attribute for a car alone on its charger
    assert "car_active" not in hass.states.get("sensor.cjp_one_charger_action").attributes

    await _unload(hass, cars)


async def test_it_shows_stop_until_a_car_is_known_and_then_that_cars_decision(hass: HomeAssistant) -> None:
    first, second = cars = await _cars(hass, "one", "two")
    _publish(hass, first, "charge", 6, 70)
    _publish(hass, second, "charge", 16, 80)
    await hass.async_block_till_done()
    state = hass.states.get(SENSOR)
    assert state.state == "stop" and state.attributes["phase_1_amps"] == 0 and state.attributes["circuit_phase_1_amps"] == 16
    assert "updated" not in state.attributes

    await _choose_car(hass, "Cable Juice Planner (two)")
    _publish(hass, first, "charge", 6, 70)
    _publish(hass, second, "charge", 16, 80)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "charge" and hass.states.get(SENSOR).attributes["phase_1_amps"] == 16

    # the car is not ready (reloading): its decision stays, with its "updated", so no stop is sent in the middle of a charge
    second.runtime_data.started = False
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()
    state = hass.states.get(SENSOR)
    assert state.state == "charge" and state.attributes["updated"] == "Cable Juice Planner (two) time"

    # no longer the car on it: stop, never unknown, and nothing the fail-safe could read as an old calculation
    await _choose_car(hass, "none")
    await hass.async_block_till_done()
    state = hass.states.get(SENSOR)
    assert state.state == "stop" and state.attributes["phase_1_amps"] == 0 and "updated" not in state.attributes

    second.runtime_data.started = True
    await _unload(hass, cars)


async def test_the_automation_of_the_chargers_sensor_is_found_for_its_car(hass: HomeAssistant, tmp_path) -> None:
    (car,) = cars = await _cars(hass, "one")
    (charger,) = charger_entries(hass)
    assert charger.data and car.runtime_data.charger_action_sensor == SENSOR
    path = tmp_path / "automations.yaml"
    path.write_text(
        f"- id: '1'\n  use_blueprint:\n    path: cable_juice_planner/charger_control.yaml\n    input:\n      action_sensor: {SENSOR}\n",
        encoding="utf-8",
    )
    found = automations_using_blueprint(str(path), "sensor.cjp_one_charger_action", car.runtime_data.charger_action_sensor)
    assert found == [{"action_sensor": SENSOR}]

    await _unload(hass, cars)


async def test_each_sensor_says_which_charger_or_car_it_is_connected_to(hass: HomeAssistant) -> None:
    """Attributes outside the decision, so the automations do not run again for them."""
    from custom_components.cable_juice_planner.charger_unit import car_label

    first, second = cars = await _cars(hass, "one", "two")
    (charger,) = charger_entries(hass)
    await _choose_car(hass, "Cable Juice Planner (two)")
    await hass.async_block_till_done()
    state = hass.states.get(SENSOR)
    assert state.attributes["car"] == car_label(second)
    for car in cars:  # a car's own sensor: the charger it is on, and that charger's entities (not part of the decision)
        attributes = hass.states.get(f"sensor.cjp_{car.runtime_data.object_prefix.split('cjp_')[-1]}_charger_action").attributes
        entities = charger.data["entities"]
        assert attributes["charger"] == charger.title and attributes["charger_number"] == 1
        assert attributes["charger_status_entity"] == entities["status_entity_id"]
        assert attributes["charger_power_entity"] == entities["charger_power_entity_id"]
        assert "Charger 1" not in attributes.get("decision", "")  # the decision is the same as before
    await _choose_car(hass, "none")
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).attributes["car"] is None
    await _unload(hass, cars)


async def test_a_charger_no_car_can_use_shows_a_stop_without_updated_not_unknown(hass: HomeAssistant) -> None:
    """Unknown would make the blueprint's fail-safe start the charger after its minutes; a stop without "updated" does not."""
    (car,) = await _cars(hass, "one")
    (charger,) = charger_entries(hass)
    _publish(hass, car, "charge", 16, 80)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "charge"

    await hass.config_entries.async_set_disabled_by(car.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert candidate_cars(hass, charger.entry_id) == []
    state, attributes = charger_action_state(hass, charger.entry_id, None)
    assert state == "stop" and "updated" not in attributes and attributes["phase_1_amps"] == 0
    shown = hass.states.get(SENSOR)
    assert shown.state == "stop" and "updated" not in shown.attributes  # the car is unloaded with its disabling
    # a charger of its own is left open at the maximum it has set, not closed to 0 A by there being no car
    assert "circuit_phase_1_amps" not in attributes
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_LIMITS: {"charging_max_amp": 10}})
    assert charger_action_state(hass, charger.entry_id, None)[1]["circuit_phase_1_amps"] == 10


async def test_a_charger_whose_cars_have_not_started_shows_nothing_yet(hass: HomeAssistant) -> None:
    """At a restart a stop would be sent to a charger that is charging: only a charger no car can use gets one."""
    (car,) = cars = await _cars(hass, "one")
    (charger,) = charger_entries(hass)
    car.runtime_data.started = False
    assert charger_action_state(hass, charger.entry_id, None) == (None, {})
    car.runtime_data.started = True
    await _unload(hass, cars)


async def test_a_car_chosen_before_it_has_started_shows_a_stop_while_another_car_has_published(hass: HomeAssistant) -> None:
    """Not unknown: the blueprint's fail-safe would charge. (With no car started at all nothing is shown, as at a restart.)"""
    first, second = cars = await _cars(hass, "one", "two")
    _publish(hass, first, "charge", 16, 80)
    second.runtime_data.started = False
    await _choose_car(hass, "Cable Juice Planner (two)")
    await hass.async_block_till_done()
    state = hass.states.get(SENSOR)
    assert state.state == "stop" and "updated" not in state.attributes and state.attributes["phase_1_amps"] == 0

    second.runtime_data.started = True
    await _unload(hass, cars)
