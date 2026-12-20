"""The charger blueprint and the car blueprint are read like the earlier one (management/automation_inputs.py): what the charger does
is in the automation of the charger's action sensor and what the car does in that of the car's, and both count."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner.management.automation_inputs import (
    AMPS_INPUTS,
    BLUEPRINT_PATHS,
    CAR_BLUEPRINT_PATH,
    CHARGER_BLUEPRINT_PATH,
    LEGACY_BLUEPRINT_PATH,
    LIMIT_INPUTS,
    START_INPUTS,
    STOP_INPUTS,
    automations_using_blueprint,
    blueprint_automations,
    has_steps,
)

from .conftest import async_unload_and_join
from .test_several_chargers import OTHER, OTHER_STATUS, _give, _other_states, _settle, _two_chargers

CAR_SENSOR = "sensor.cjp_one_charger_action"
CHARGER_SENSOR = "sensor.cjp_charger_2_charger_action"
STEP = [{"action": "switch.turn_on"}]


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)


def _file(tmp_path: Path, *automations: tuple[str, str, dict]) -> str:
    content = [{"id": automation_id, "alias": automation_id, "use_blueprint": {"path": path, "input": inputs}} for automation_id, path, inputs in automations]
    path = tmp_path / "automations.yaml"
    path.write_text(yaml.safe_dump(content), encoding="utf-8")
    return str(path)


def _ids(path: str, *action_sensors: str) -> list[str] | None:
    found = blueprint_automations(path, *action_sensors)
    return None if found is None else [item[0] for item in found]


def test_the_blueprints_are_the_two_new_ones_and_the_earlier_one() -> None:
    assert BLUEPRINT_PATHS == {CHARGER_BLUEPRINT_PATH, CAR_BLUEPRINT_PATH, LEGACY_BLUEPRINT_PATH}
    assert LEGACY_BLUEPRINT_PATH == "cable_juice_planner/charger_control.yaml"


@pytest.mark.parametrize("blueprint", sorted(BLUEPRINT_PATHS))
def test_an_automation_of_any_of_the_blueprints_is_found(tmp_path: Path, blueprint: str) -> None:
    path = _file(tmp_path, ("a", blueprint, {"action_sensor": CAR_SENSOR, "car_start_actions": STEP}), ("b", blueprint, {"action_sensor": "sensor.other"}))
    assert automations_using_blueprint(path, CAR_SENSOR) == [{"action_sensor": CAR_SENSOR, "car_start_actions": STEP}]
    assert _ids(path, CAR_SENSOR) == ["a"]


def test_an_automation_of_another_blueprint_is_not_found(tmp_path: Path) -> None:
    path = _file(tmp_path, ("a", "other_domain/control_car.yaml", {"action_sensor": CAR_SENSOR}))
    assert automations_using_blueprint(path, CAR_SENSOR) == []
    assert _ids(path, CAR_SENSOR) == []


def test_the_steps_of_the_charger_and_of_the_car_are_added_together(tmp_path: Path) -> None:
    path = _file(
        tmp_path,
        ("car", CAR_BLUEPRINT_PATH, {"action_sensor": CAR_SENSOR, "car_limit_actions": STEP, "car_start_actions": STEP}),
        ("charger", CHARGER_BLUEPRINT_PATH, {"action_sensor": CHARGER_SENSOR, "start_actions": STEP, "amps_actions": STEP}),
    )
    found = automations_using_blueprint(path, CAR_SENSOR, CHARGER_SENSOR)
    assert len(found) == 2
    assert has_steps(found, *LIMIT_INPUTS) and has_steps(found, *AMPS_INPUTS) and has_steps(found, *START_INPUTS)
    assert has_steps(found, *STOP_INPUTS) is True  # the charger pauses at 0 A: its current stops it
    # without the charger's automation the car's alone says nothing about the current
    assert has_steps(automations_using_blueprint(path, CAR_SENSOR), *AMPS_INPUTS) is False


async def test_a_car_on_another_charger_uses_the_automations_of_that_charger(hass: HomeAssistant, tmp_path: Path) -> None:
    car, mine, other = await _two_chargers(hass)
    _file(
        tmp_path,
        ("car", CAR_BLUEPRINT_PATH, {"action_sensor": CAR_SENSOR, "car_limit_actions": STEP}),
        ("first", CHARGER_BLUEPRINT_PATH, {"action_sensor": "sensor.cjp_charger_1_charger_action", "charger_status": ["sensor.first"], "completed_states": ["Done_First"]}),
        (
            "second",
            CHARGER_BLUEPRINT_PATH,
            {"action_sensor": CHARGER_SENSOR, "charger_status": [OTHER_STATUS], "charging_states": ["Vehicle_Charging"], "amps_actions": STEP},
        ),
    )
    _other_states(hass, "connected")
    await _give(hass, car, [mine, other], current=other, **OTHER)
    await _settle(hass)
    coordinator = car.runtime_data

    assert coordinator.charger_action_sensor == CHARGER_SENSOR
    assert coordinator.car_limit_steps is True
    assert coordinator.charger_amps_steps is True
    assert coordinator.status_aliases == {"vehicle_charging": "charging"}  # the other charger's automation, not the first one's

    # back on the first charger: its automation counts, the other charger's does not
    _other_states(hass, "disconnected")
    await _give(hass, car, [mine, other])
    await _settle(hass)
    coordinator = car.runtime_data
    assert coordinator.charger_action_sensor == "sensor.cjp_charger_1_charger_action"
    assert coordinator.charger_amps_steps is False

    await async_unload_and_join(hass, car)
