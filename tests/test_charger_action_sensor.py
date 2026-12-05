"""A charger's own action sensor: what the automation of one physical charger reads."""
from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.cable_juice_planner.charger_unit import charger_entries
from custom_components.cable_juice_planner.const import SIGNAL_CHARGER_LINKS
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
