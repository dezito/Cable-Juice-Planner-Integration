"""The setup of the earlier blueprint, split in the charger blueprint and the car blueprint (management/blueprint_recipe.py)."""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from homeassistant.components.automation import DOMAIN as AUTOMATION
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.management.automation_inputs import (
    CAR_BLUEPRINT_PATH,
    CHARGER_BLUEPRINT_PATH,
    LEGACY_BLUEPRINT_PATH,
)
from custom_components.cable_juice_planner.management.blueprint_install import SOURCE
from custom_components.cable_juice_planner.management.blueprint_recipe import (
    blueprint_inputs,
    build_recipe,
    legacy_automations,
    recipe_name,
    write_recipe,
)

CAR = "sensor.cjp_one_charger_action"
OTHER_CAR = "sensor.cjp_two_charger_action"
CHARGER = "sensor.cjp_charger_1_charger_action"
OTHER_CHARGER = "sensor.cjp_charger_2_charger_action"
STEP = [{"action": "switch.turn_on", "target": {"entity_id": "switch.x"}}]
OTHER_STEP = [{"action": "switch.turn_off", "target": {"entity_id": "switch.y"}}]


def _old(sensor: str, **inputs: Any) -> dict:
    return {"id": "1", "alias": "old", "use_blueprint": {"path": LEGACY_BLUEPRINT_PATH, "input": {"action_sensor": sensor, **inputs}}}


def _recipe(*old: dict, car_title: str = "Car one", charger_title: str = "Charger 1", **more: Any):
    return build_recipe(
        list(old), car_sensor=CAR, car_title=car_title, charger_sensor=CHARGER, charger_title=charger_title,
        charger_sensors=(CHARGER,), **more,
    )


def _automations(text: str) -> list[dict]:
    return [automation for automation in yaml.safe_load_all(text) if automation]


def test_the_inputs_of_the_new_blueprints_are_what_the_split_is_made_from() -> None:
    charger, car = blueprint_inputs("control_charger.yaml"), blueprint_inputs("control_car.yaml")
    assert {"start_actions", "circuit_actions", "enable_actions"} <= charger - car
    assert {"car_start_actions", "preheat_climate", "wake_actions", "wait_for_charger"} <= car - charger
    assert {"charging_states", "restart_actions", "fail_safe_minutes", "notify_actions"} <= charger & car
    # everything the earlier blueprint has is in one of the new ones, except the charger's input that the car reads itself now
    assert blueprint_inputs("charger_control.yaml") - charger - car == set()


def test_the_automations_of_the_earlier_blueprint_are_found(tmp_path: Path) -> None:
    path = tmp_path / "automations.yaml"
    path.write_text(
        yaml.safe_dump([
            _old(CAR, start_actions=STEP),
            {"id": "2", "use_blueprint": {"path": CAR_BLUEPRINT_PATH, "input": {"action_sensor": CAR}}},
            {"id": "3", "alias": "own", "triggers": []},
            _old(CAR),
        ]),
        encoding="utf-8",
    )
    assert [automation["use_blueprint"]["input"].get("start_actions") for automation in legacy_automations(str(path))] == [STEP, None]


def test_a_file_that_cannot_be_read_is_not_known_to_have_none(tmp_path: Path) -> None:
    assert legacy_automations(str(tmp_path / "missing.yaml")) == []
    broken = tmp_path / "broken.yaml"
    broken.write_text("- id: [unclosed\n", encoding="utf-8")
    assert legacy_automations(str(broken)) is None
    not_a_list = tmp_path / "dict.yaml"
    not_a_list.write_text("a: 1\n", encoding="utf-8")
    assert legacy_automations(str(not_a_list)) is None
    secret = tmp_path / "secret.yaml"
    secret.write_text("- id: '1'\n  alias: !secret name\n", encoding="utf-8")
    assert legacy_automations(str(secret)) is None  # a secret is never read out into a file of the recipe


def test_the_charger_steps_go_to_the_chargers_automation_and_the_cars_to_the_cars() -> None:
    recipe = _recipe(_old(
        CAR, start_actions=STEP, circuit_actions=[], car_start_actions=OTHER_STEP, wake_actions=[], preheat_climate=["climate.car"],
        charging_states=["charging"], fail_safe_minutes=30, command_delay=3, car_command_delay=2,
    ))
    assert (recipe.chargers, recipe.cars) == (1, 1)
    charger, car = _automations(recipe.text)
    assert charger["use_blueprint"]["path"] == CHARGER_BLUEPRINT_PATH and car["use_blueprint"]["path"] == CAR_BLUEPRINT_PATH
    assert charger["use_blueprint"]["input"] == {
        "action_sensor": CHARGER, "start_actions": STEP, "circuit_actions": [], "charging_states": ["charging"], "fail_safe_minutes": 30, "command_delay": 3,
    }
    assert car["use_blueprint"]["input"] == {
        "action_sensor": CAR, "car_start_actions": OTHER_STEP, "wake_actions": [], "preheat_climate": ["climate.car"],
        "charging_states": ["charging"], "fail_safe_minutes": 30, "car_command_delay": 2,
    }
    assert charger["alias"] == "Cable Juice Planner - Charger 1" and car["alias"] == "Cable Juice Planner - Car one"


@pytest.mark.parametrize(
    ("title", "alias"),
    [
        ("Cable Juice Planner – Bil: Lader", "Cable Juice Planner - Bil: Lader"),  # the title of a charger entry
        ("Cable Juice Planner (Tesla)", "Cable Juice Planner - Tesla"),  # the title of a car entry
        ("Cable Juice Planner", "Cable Juice Planner"),
        ("Garage", "Cable Juice Planner - Garage"),
    ],
)
def test_the_alias_does_not_say_the_name_twice(title: str, alias: str) -> None:
    recipe = _recipe(_old(CAR, start_actions=STEP, car_start_actions=OTHER_STEP), car_title=title, charger_title=title)
    charger, car = _automations(recipe.text)
    assert charger["alias"] == alias and car["alias"] == alias


def test_a_car_without_charger_steps_gets_no_automation_for_the_charger() -> None:
    recipe = _recipe(_old(CAR, car_start_actions=STEP, start_actions=[], amps_actions=[]))
    assert (recipe.chargers, recipe.cars) == (0, 1)
    assert [automation["use_blueprint"]["path"] for automation in _automations(recipe.text)] == [CAR_BLUEPRINT_PATH]


def test_a_charger_without_car_steps_gets_no_automation_for_the_car() -> None:
    recipe = _recipe(_old(CAR, start_actions=STEP, car_start_actions=[], car_limit_actions=[]))
    assert (recipe.chargers, recipe.cars) == (1, 0)
    assert [automation["use_blueprint"]["path"] for automation in _automations(recipe.text)] == [CHARGER_BLUEPRINT_PATH]


def test_an_automation_of_the_chargers_own_sensor_stays_the_chargers() -> None:
    """It never commanded a car: car steps it holds are not carried over, and it is said so."""
    recipe = build_recipe(
        [_old(OTHER_CHARGER, start_actions=STEP, car_start_actions=OTHER_STEP)],
        car_sensor=CAR, car_title="Car one", charger_sensor=CHARGER, charger_title="Charger 1", charger_sensors=(CHARGER, OTHER_CHARGER),
    )
    assert (recipe.chargers, recipe.cars) == (1, 0)
    [charger] = _automations(recipe.text)
    assert charger["use_blueprint"]["input"]["action_sensor"] == OTHER_CHARGER and charger["use_blueprint"]["input"]["start_actions"] == STEP
    assert "car_start_actions" not in charger["use_blueprint"]["input"]
    assert recipe.dropped == ["car_start_actions"]


def test_an_automation_of_another_sensor_is_not_carried_over() -> None:
    recipe = _recipe(_old(OTHER_CAR, start_actions=STEP, car_start_actions=STEP), _old("sensor.unknown", start_actions=STEP))
    assert recipe.text == "" and (recipe.chargers, recipe.cars) == (0, 0)


def test_cars_on_one_charger_become_one_automation_of_the_charger_when_they_agree() -> None:
    master = _old(CAR, start_actions=STEP, circuit_actions=OTHER_STEP, car_start_actions=STEP)
    other = _old(CAR, start_actions=STEP, circuit_actions=[], car_start_actions=OTHER_STEP)
    recipe = _recipe(master, other)
    chargers = [a for a in _automations(recipe.text) if a["use_blueprint"]["path"] == CHARGER_BLUEPRINT_PATH]
    assert recipe.chargers == 1 and len(chargers) == 1
    assert chargers[0]["use_blueprint"]["input"]["circuit_actions"] == OTHER_STEP  # what one of them had empty is not a disagreement
    assert "choose" not in recipe.text.lower()


def test_cars_that_share_a_charger_give_it_one_automation_in_the_file_of_one_of_them() -> None:
    first = _old(OTHER_CAR, start_actions=STEP, car_start_actions=STEP)
    second = _old(CAR, start_actions=STEP, circuit_actions=OTHER_STEP, car_start_actions=OTHER_STEP)
    owner = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER}))
    other = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset(), owners={CHARGER: "Car two"})
    owned = _automations(owner.text)
    assert [a["use_blueprint"]["path"] for a in owned] == [CHARGER_BLUEPRINT_PATH, CAR_BLUEPRINT_PATH]
    assert owned[0]["use_blueprint"]["input"]["circuit_actions"] == OTHER_STEP  # merged from both cars' automations
    # the car of the other file gets its own car automation only, and the file says where the charger's is
    left = _automations(other.text)
    assert [a["use_blueprint"]["path"] for a in left] == [CAR_BLUEPRINT_PATH]
    assert "is in the file of Car two" in other.text and (owner.chargers, other.chargers) == (1, 0)


def test_a_car_that_is_not_the_owner_and_has_only_charger_steps_still_gets_the_note() -> None:
    recipe = _recipe(_old(CAR, start_actions=STEP), owned=frozenset(), owners={CHARGER: "Car two"})
    assert recipe.text and not _automations(recipe.text)
    assert "is in the file of Car two" in recipe.text


def test_restart_notification_and_the_entities_of_the_state_are_in_the_chargers_automation_only() -> None:
    recipe = _recipe(_old(
        CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=STEP, notify_actions=OTHER_STEP,
        charger_status="sensor.status", power_sensor=["sensor.power"], charging_states=["charging"],
    ))
    charger, car = _automations(recipe.text)
    charger_inputs, car_inputs = charger["use_blueprint"]["input"], car["use_blueprint"]["input"]
    assert charger_inputs["restart_actions"] == STEP and charger_inputs["notify_actions"] == OTHER_STEP
    assert charger_inputs["charger_status"] == ["sensor.status"]  # one entity of the earlier blueprint is a list now
    assert charger_inputs["power_sensor"] == ["sensor.power"]
    assert not {"restart_actions", "notify_actions", "charger_status", "power_sensor"} & set(car_inputs)
    assert car_inputs["charging_states"] == ["charging"]  # the lists of states apply to both


def test_a_car_without_a_charger_automation_keeps_the_state_and_the_notification() -> None:
    recipe = _recipe(_old(CAR, car_start_actions=STEP, notify_actions=STEP, charger_status=["sensor.car"]))
    [car] = _automations(recipe.text)
    assert car["use_blueprint"]["input"]["notify_actions"] == STEP and car["use_blueprint"]["input"]["charger_status"] == ["sensor.car"]


def test_without_a_charger_the_charger_steps_are_said_to_be_left_out() -> None:
    recipe = build_recipe(
        [_old(CAR, start_actions=STEP, car_start_actions=STEP)], car_sensor=CAR, car_title="Car one", charger_sensor="", charger_title="",
    )
    assert recipe.chargers == 0 and "the car has no charger" in recipe.text
    assert [a["use_blueprint"]["path"] for a in _automations(recipe.text)] == [CAR_BLUEPRINT_PATH]


def test_cars_on_one_charger_that_disagree_give_each_variant_and_a_note() -> None:
    recipe = _recipe(_old(CAR, start_actions=STEP), _old(CAR, start_actions=OTHER_STEP))
    chargers = _automations(recipe.text)
    assert recipe.chargers == 1 and len(chargers) == 2
    assert [a["use_blueprint"]["input"]["start_actions"] for a in chargers] == [STEP, OTHER_STEP]
    assert [a["alias"] for a in chargers] == ["Cable Juice Planner - Charger 1 (1)", "Cable Juice Planner - Charger 1 (2)"]
    assert "Use ONE of the 2" in recipe.text


def test_inputs_the_new_blueprints_do_not_have_are_listed_and_left_out() -> None:
    recipe = _recipe(_old(CAR, start_actions=STEP, old_input="x"))
    assert recipe.dropped == ["old_input"]
    assert "old_input" not in _automations(recipe.text)[0]["use_blueprint"]["input"]
    assert "the new blueprints have no such input: old_input" in recipe.text


def test_every_input_of_the_recipe_is_an_input_of_its_blueprint() -> None:
    inputs = {key: STEP for key in blueprint_inputs("charger_control.yaml") if key.endswith("_actions")}
    recipe = _recipe(_old(CAR, **inputs))
    names = {CHARGER_BLUEPRINT_PATH: blueprint_inputs("control_charger.yaml"), CAR_BLUEPRINT_PATH: blueprint_inputs("control_car.yaml")}
    for automation in _automations(recipe.text):
        blueprint = automation["use_blueprint"]
        assert set(blueprint["input"]) <= names[blueprint["path"]]


def test_the_recipe_is_written_once_and_only_when_it_changes(tmp_path: Path) -> None:
    path = tmp_path / recipe_name("one")
    assert path.name == "cable_juice_planner_one_blueprint_setup.yaml"
    write_recipe(str(path), "a\n")
    stamp = path.stat().st_mtime_ns
    write_recipe(str(path), "a\n")
    assert path.stat().st_mtime_ns == stamp
    write_recipe(str(path), "b\n")
    assert path.read_text(encoding="utf-8") == "b\n" and not (tmp_path / f"{path.name}.tmp").exists()


@pytest.fixture
def blueprints(hass: HomeAssistant, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation" / DOMAIN
    target.mkdir(parents=True)
    for name in ("control_charger.yaml", "control_car.yaml"):
        shutil.copy(SOURCE / name, target)


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_the_automations_of_the_recipe_load_in_home_assistant(hass: HomeAssistant, blueprints: None) -> None:
    recipe = _recipe(_old(
        CAR, start_actions=STEP, amps_actions=OTHER_STEP, circuit_actions=STEP, car_start_actions=OTHER_STEP, car_limit_actions=STEP,
        preheat_climate=["climate.car"], charger_status=["sensor.status"], charging_states=["charging"], power_threshold=500, check_charging=True,
        command_delay=0, fail_safe_amps=10, restart_max=3, wait_for_charger=True,
    ))
    automations = _automations(recipe.text)
    assert len(automations) == 2
    assert await async_setup_component(hass, AUTOMATION, {AUTOMATION: [{"id": str(index), **automation} for index, automation in enumerate(automations)]})
    await hass.async_block_till_done()
    assert {state.entity_id for state in hass.states.async_all(AUTOMATION)} == {
        "automation.cable_juice_planner_charger_1", "automation.cable_juice_planner_car_one",
    }


def test_the_restart_of_a_car_without_charger_steps_stays_in_its_own_block() -> None:
    first = _old(OTHER_CAR, start_actions=STEP)
    second = _old(CAR, car_start_actions=STEP, restart_actions=OTHER_STEP)
    recipe = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER}))
    car = [a for a in _automations(recipe.text) if a["use_blueprint"]["path"] == CAR_BLUEPRINT_PATH]
    assert len(car) == 1 and car[0]["use_blueprint"]["input"]["restart_actions"] == OTHER_STEP


def _blocks(recipe) -> tuple[dict, dict]:
    automations = _automations(recipe.text)
    charger = [a for a in automations if a["use_blueprint"]["path"] == CHARGER_BLUEPRINT_PATH]
    car = [a for a in automations if a["use_blueprint"]["path"] == CAR_BLUEPRINT_PATH]
    assert len(charger) == 1 and len(car) == 1
    return charger[0]["use_blueprint"]["input"], car[0]["use_blueprint"]["input"]


def test_cars_with_different_restart_and_notification_keep_their_own_in_their_car_automation() -> None:
    first = _old(OTHER_CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=STEP, notify_actions=STEP)
    second = _old(CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=OTHER_STEP, notify_actions=OTHER_STEP)
    recipe = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER}))
    charger, car = _blocks(recipe)
    assert "choose" not in recipe.text.lower() and recipe.chargers == 1  # one charger automation, not one per car
    assert not charger.get("restart_actions") and not charger.get("notify_actions")
    assert car["restart_actions"] == OTHER_STEP and car["notify_actions"] == OTHER_STEP
    assert "do not all have the same restart actions or notifications" in recipe.text


def test_cars_with_the_same_restart_and_notification_have_them_once_in_the_charger_automation() -> None:
    first = _old(OTHER_CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=STEP, notify_actions=STEP)
    second = _old(CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=STEP, notify_actions=STEP)
    charger, car = _blocks(_recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER})))
    assert charger["restart_actions"] == STEP and charger["notify_actions"] == STEP
    assert "restart_actions" not in car and "notify_actions" not in car


def test_a_restart_that_only_one_of_several_cars_has_stays_in_that_cars_automation() -> None:
    """The charger's automation would run it for the other car too; the car's own runs it only while that car is on the charger."""
    first = _old(OTHER_CAR, start_actions=STEP)
    second = _old(CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=OTHER_STEP)
    recipe = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER}))
    charger, car = _blocks(recipe)
    assert "restart_actions" not in charger and car["restart_actions"] == OTHER_STEP
    assert "do not all have the same" in recipe.text


def test_a_notification_that_only_one_of_several_cars_has_is_once_in_the_charger_automation() -> None:
    """The car blueprint sends it whether or not the car is on the charger: in a car's automation it would be sent per car."""
    first = _old(OTHER_CAR, start_actions=STEP)
    second = _old(CAR, start_actions=STEP, car_start_actions=STEP, notify_actions=OTHER_STEP)
    charger, car = _blocks(_recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER})))
    assert charger["notify_actions"] == OTHER_STEP and "notify_actions" not in car


def test_a_restart_of_the_only_car_is_in_the_charger_automation() -> None:
    charger, car = _blocks(_recipe(_old(CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=OTHER_STEP)))
    assert charger["restart_actions"] == OTHER_STEP and "restart_actions" not in car


def test_a_restart_of_the_chargers_own_automation_is_in_the_charger_automation_whatever_the_cars_have() -> None:
    charger_sensor_automation = _old(CHARGER, start_actions=STEP, restart_actions=STEP)
    car = _old(CAR, start_actions=STEP, car_start_actions=STEP)
    charger, car_block = _blocks(_recipe(charger_sensor_automation, car, owned=frozenset({CHARGER})))
    assert charger["restart_actions"] == STEP and "restart_actions" not in car_block


def test_the_file_of_a_car_that_does_not_own_the_charger_decides_restart_and_notification_as_the_owner_does() -> None:
    first = _old(OTHER_CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=STEP, notify_actions=STEP)
    second = _old(CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=STEP, notify_actions=STEP)
    owner = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER}))
    other = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset(), owners={CHARGER: "Car two"})
    # once in the owner's charger automation, in no car automation
    assert _blocks(owner)[0]["restart_actions"] == STEP
    assert all("restart_actions" not in block["use_blueprint"]["input"] for block in _automations(other.text))


def test_a_charger_automation_of_the_charger_sensor_with_another_restart_gives_variants_and_the_cars_keep_theirs() -> None:
    charger_sensor_automation = _old(CHARGER, start_actions=STEP, restart_actions=STEP)
    car = _old(CAR, start_actions=STEP, car_start_actions=STEP, restart_actions=OTHER_STEP)
    recipe = _recipe(charger_sensor_automation, car, owned=frozenset({CHARGER}))
    automations = _automations(recipe.text)
    chargers = [a["use_blueprint"]["input"] for a in automations if a["use_blueprint"]["path"] == CHARGER_BLUEPRINT_PATH]
    cars = [a["use_blueprint"]["input"] for a in automations if a["use_blueprint"]["path"] == CAR_BLUEPRINT_PATH]
    assert len(chargers) == 2 and "Use ONE" in recipe.text
    # the restart of the charger's own sensor is in its variant, the car's own is in the car's automation only
    assert [c.get("restart_actions") for c in chargers].count(STEP) == 1 and [c.get("restart_actions") for c in chargers].count(OTHER_STEP) == 0
    assert len(cars) == 1 and cars[0]["restart_actions"] == OTHER_STEP


def test_a_car_with_only_charger_steps_and_its_own_restart_keeps_it_in_a_car_automation() -> None:
    first = _old(OTHER_CAR, start_actions=STEP, restart_actions=STEP)
    second = _old(CAR, start_actions=STEP, restart_actions=OTHER_STEP)  # no car steps at all
    recipe = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER}))
    charger, car = _blocks(recipe)
    assert not charger.get("restart_actions")
    assert car["restart_actions"] == OTHER_STEP  # not lost: a car automation of its own for it


def test_a_car_without_charger_steps_has_not_the_restart_the_charger_automation_has() -> None:
    first = _old(OTHER_CAR, start_actions=STEP, restart_actions=STEP)
    second = _old(CAR, car_start_actions=STEP, restart_actions=STEP)  # only car steps, the same restart
    charger, car = _blocks(_recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER})))
    assert charger["restart_actions"] == STEP
    assert "restart_actions" not in car and car["car_start_actions"] == STEP  # it would run twice otherwise


def test_a_car_without_charger_steps_keeps_a_restart_that_is_not_the_charger_automations() -> None:
    first = _old(OTHER_CAR, start_actions=STEP, restart_actions=STEP)
    second = _old(CAR, car_start_actions=STEP, restart_actions=OTHER_STEP)
    charger, car = _blocks(_recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER})))
    assert charger["restart_actions"] == STEP and car["restart_actions"] == OTHER_STEP


def test_the_file_of_a_car_that_does_not_own_the_charger_has_no_choose_one_note_without_automations() -> None:
    first = _old(OTHER_CAR, start_actions=STEP, car_start_actions=STEP)
    second = _old(CAR, start_actions=OTHER_STEP, car_start_actions=STEP)  # the charger steps disagree
    owner = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset({CHARGER}))
    other = _recipe(first, second, other_car_sensors=(OTHER_CAR,), owned=frozenset(), owners={CHARGER: "Car two"})
    assert "Use ONE" in owner.text
    assert "Use ONE" not in other.text and "in the file of Car two" in other.text
