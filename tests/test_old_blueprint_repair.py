"""A repair while an automation of the earlier blueprint is in use, with the setup of the two new blueprints in a file."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.cable_juice_planner.charger_unit import old_blueprint_issue_id
from custom_components.cable_juice_planner.const import DOMAIN

from .conftest import async_setup, async_unload_and_join, make_entry, set_source_states

OLD = "cable_juice_planner/charger_control.yaml"
STEP = [{"action": "switch.turn_on", "target": {"entity_id": "switch.charger"}}]


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)


def _write(tmp_path: Path, *automations: dict) -> str:
    text = yaml.safe_dump(list(automations))
    (tmp_path / "automations.yaml").write_text(text, encoding="utf-8")
    return text


def _old(sensor: str, alias: str = "Citroën", **inputs) -> dict:
    return {"id": alias, "alias": alias, "use_blueprint": {"path": OLD, "input": {"action_sensor": sensor, **inputs}}}


async def _car(hass: HomeAssistant):
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    return car


def _issue(hass: HomeAssistant, car):
    return ir.async_get(hass).issues.get((DOMAIN, old_blueprint_issue_id(car.entry_id)))


async def test_an_automation_of_the_earlier_blueprint_raises_a_repair_with_the_new_setup(hass: HomeAssistant, tmp_path: Path) -> None:
    original = _write(tmp_path, _old("sensor.cjp_one_charger_action", start_actions=STEP, car_start_actions=STEP, charging_states=["charging"]))
    car = await _car(hass)

    issue = _issue(hass, car)
    assert issue is not None and issue.translation_key == "old_blueprint_in_use" and not issue.is_fixable
    assert issue.translation_placeholders["automations"] == "- Citroën"
    name = issue.translation_placeholders["file"]
    assert name == "cable_juice_planner_one_blueprint_setup.yaml"
    recipe = (tmp_path / name).read_text(encoding="utf-8")
    paths = [automation["use_blueprint"]["path"] for automation in yaml.safe_load_all(recipe) if automation]
    assert paths == ["cable_juice_planner/control_charger.yaml", "cable_juice_planner/control_car.yaml"]
    assert (tmp_path / "automations.yaml").read_text(encoding="utf-8") == original  # only read, never written

    await async_unload_and_join(hass, car)


async def test_the_repair_goes_when_the_automation_is_gone_after_a_reload(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(tmp_path, _old("sensor.cjp_one_charger_action", start_actions=STEP))
    car = await _car(hass)
    assert _issue(hass, car) is not None

    assert (tmp_path / "cable_juice_planner_one_blueprint_setup.yaml").exists()
    _write(tmp_path)
    await car.runtime_data._async_load_status_aliases()
    assert _issue(hass, car) is None
    assert not (tmp_path / "cable_juice_planner_one_blueprint_setup.yaml").exists()  # the old recipe is not left behind

    await async_unload_and_join(hass, car)


async def test_an_automation_without_steps_is_no_reason_to_move(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(tmp_path, _old("sensor.cjp_one_charger_action", start_actions=[], car_start_actions=[]))
    car = await _car(hass)
    assert _issue(hass, car) is None
    assert not (tmp_path / "cable_juice_planner_one_blueprint_setup.yaml").exists()

    await async_unload_and_join(hass, car)


async def test_an_automation_of_another_car_is_not_this_cars(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(tmp_path, _old("sensor.cjp_other_charger_action", start_actions=STEP))
    car = await _car(hass)
    assert _issue(hass, car) is None

    await async_unload_and_join(hass, car)


async def test_a_file_that_cannot_be_read_leaves_the_repair_as_it_is(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(tmp_path, _old("sensor.cjp_one_charger_action", start_actions=STEP))
    car = await _car(hass)
    assert _issue(hass, car) is not None

    (tmp_path / "automations.yaml").write_text("- id: [unclosed\n", encoding="utf-8")
    await car.runtime_data._async_load_status_aliases()
    assert _issue(hass, car) is not None

    await async_unload_and_join(hass, car)


async def test_the_automation_of_the_chargers_own_sensor_is_part_of_the_setup(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(tmp_path, _old("sensor.cjp_charger_1_charger_action", alias="Easee", start_actions=STEP, car_start_actions=STEP))
    car = await _car(hass)
    issue = _issue(hass, car)
    assert issue is not None
    recipe = list(yaml.safe_load_all((tmp_path / issue.translation_placeholders["file"]).read_text(encoding="utf-8")))
    assert [automation["use_blueprint"]["path"] for automation in recipe if automation] == ["cable_juice_planner/control_charger.yaml"]

    await async_unload_and_join(hass, car)


async def test_removing_the_car_removes_the_repair(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(tmp_path, _old("sensor.cjp_one_charger_action", start_actions=STEP))
    car = await _car(hass)
    assert _issue(hass, car) is not None

    assert (tmp_path / "cable_juice_planner_one_blueprint_setup.yaml").exists()
    await hass.config_entries.async_remove(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not (tmp_path / "cable_juice_planner_one_blueprint_setup.yaml").exists()
    assert ir.async_get(hass).issues.get((DOMAIN, old_blueprint_issue_id(car.entry_id))) is None


async def test_a_charger_two_cars_use_has_its_automation_in_one_file_only(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(
        tmp_path,
        _old("sensor.cjp_one_charger_action", alias="One", start_actions=STEP, car_start_actions=STEP),
        _old("sensor.cjp_two_charger_action", alias="Two", start_actions=STEP, car_start_actions=STEP),
    )
    set_source_states(hass)
    one, two = make_entry("one"), make_entry("two")
    await async_setup(hass, one)
    await async_setup(hass, two)

    assert one.data["default_charger"] == two.data["default_charger"]
    paths = {}
    for car in (one, two):
        name = _issue(hass, car).translation_placeholders["file"]
        text = (tmp_path / name).read_text(encoding="utf-8")
        paths[car.title] = [a["use_blueprint"]["path"] for a in yaml.safe_load_all(text) if a]
    # one file has the charger's automation, both have their car's
    assert sorted(len(p) for p in paths.values()) == [1, 2]
    assert all("cable_juice_planner/control_car.yaml" in p for p in paths.values())

    await async_unload_and_join(hass, one)
    await async_unload_and_join(hass, two)


async def test_a_car_that_is_moved_has_no_repair_for_the_automation_of_another_car(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(tmp_path, _old("sensor.cjp_one_charger_action", alias="One", start_actions=STEP, car_start_actions=STEP))
    set_source_states(hass)
    one, two = make_entry("one"), make_entry("two")
    await async_setup(hass, one)
    await async_setup(hass, two)

    assert _issue(hass, one) is not None
    assert _issue(hass, two) is None  # the automation is the first car's, not the second's
    assert not (tmp_path / "cable_juice_planner_two_blueprint_setup.yaml").exists()
    issue = _issue(hass, one)
    assert issue.translation_placeholders["automations"] == "- One"

    await async_unload_and_join(hass, one)
    await async_unload_and_join(hass, two)
