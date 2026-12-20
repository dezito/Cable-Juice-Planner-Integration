"""A repair while an automation of the earlier blueprint is in use, with the setup of the two new blueprints in a file."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.cable_juice_planner.charger_unit import old_blueprint_issue_id
from custom_components.cable_juice_planner.const import CONF_DEFAULT_CHARGER, DOMAIN

from .conftest import MOCK_OPTIONS, async_setup, async_unload_and_join, make_entry, set_source_states
from .test_several_chargers import OTHER, _give, _other_states, _settle, _two_chargers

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
    assert issue.translation_placeholders["ai_upgrade_url"].endswith("/docs/ai-upgrade.md")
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


def _paths(tmp_path: Path, hass: HomeAssistant, car) -> list[str]:
    issue = _issue(hass, car)
    if issue is None:
        return []
    text = (tmp_path / issue.translation_placeholders["file"]).read_text(encoding="utf-8")
    return [a["use_blueprint"]["path"] for a in yaml.safe_load_all(text) if a]


async def test_the_charger_of_a_shared_charger_is_in_a_file_whichever_car_has_the_earlier_automation(hass: HomeAssistant, tmp_path: Path) -> None:
    # only the car with the highest entry id has an automation: it is the one whose file is written, so it has the charger's
    set_source_states(hass)
    one, two = make_entry("one"), make_entry("two")
    await async_setup(hass, one)
    await async_setup(hass, two)
    last = max((one, two), key=lambda car: car.entry_id)
    sensor = "sensor.cjp_one_charger_action" if last is one else "sensor.cjp_two_charger_action"
    _write(tmp_path, _old(sensor, start_actions=STEP, car_start_actions=STEP))
    for car in (one, two):
        await car.runtime_data._async_load_status_aliases()

    assert _paths(tmp_path, hass, last) == ["cable_juice_planner/control_charger.yaml", "cable_juice_planner/control_car.yaml"]
    assert _issue(hass, one if last is two else two) is None

    await async_unload_and_join(hass, one)
    await async_unload_and_join(hass, two)


async def test_a_car_that_cannot_set_up_does_not_own_the_chargers_block(hass: HomeAssistant, tmp_path: Path) -> None:
    # the charger's own sensor has the automation: the car with the lowest entry id has the charger's block in its file, unless it
    # cannot set up (then no file is written for it and the block would be in none)
    _write(tmp_path, _old("sensor.cjp_charger_1_charger_action", alias="Easee", start_actions=STEP, car_start_actions=STEP))
    set_source_states(hass)
    one, two = make_entry("one"), make_entry("two")
    await async_setup(hass, one)
    await async_setup(hass, two)
    first, second = sorted((one, two), key=lambda car: car.entry_id)
    await first.runtime_data._async_load_status_aliases()
    await second.runtime_data._async_load_status_aliases()
    assert "cable_juice_planner/control_charger.yaml" in _paths(tmp_path, hass, first)
    assert "cable_juice_planner/control_charger.yaml" not in _paths(tmp_path, hass, second)

    first.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await second.runtime_data._async_load_status_aliases()
    assert "cable_juice_planner/control_charger.yaml" in _paths(tmp_path, hass, second)
    first.mock_state(hass, ConfigEntryState.LOADED)

    await async_unload_and_join(hass, one)
    await async_unload_and_join(hass, two)


async def test_a_car_with_another_default_charger_does_not_put_its_steps_in_this_chargers_automation(hass: HomeAssistant, tmp_path: Path) -> None:
    set_source_states(hass)
    _other_states(hass, "disconnected")
    one, two = make_entry("one"), make_entry("two", {**MOCK_OPTIONS, **OTHER})
    await async_setup(hass, one)
    await async_setup(hass, two)
    charger_one, charger_two = one.data[CONF_DEFAULT_CHARGER], two.data[CONF_DEFAULT_CHARGER]
    assert charger_one != charger_two
    await _give(hass, two, [charger_two, charger_one], **OTHER)  # car two can use charger 1 as well, its default is charger 2
    await _settle(hass)
    _write(
        tmp_path,
        _old("sensor.cjp_two_charger_action", alias="Two", start_actions=STEP, car_start_actions=STEP),
        _old("sensor.cjp_one_charger_action", alias="One", circuit_actions=STEP),
    )
    for car in (one, two):
        await car.runtime_data._async_load_status_aliases()

    texts = {}
    for car in (one, two):
        issue = _issue(hass, car)
        assert issue is not None
        texts[car.title] = (tmp_path / issue.translation_placeholders["file"]).read_text(encoding="utf-8")
    charger_blocks = [a for text in texts.values() for a in yaml.safe_load_all(text) if a and a["use_blueprint"]["path"].endswith("control_charger.yaml")]
    by_sensor = {a["use_blueprint"]["input"]["action_sensor"] for a in charger_blocks}
    assert len(charger_blocks) == len(by_sensor) == 2 and "sensor.cjp_charger_2_charger_action" in by_sensor  # one automation per charger
    circuit = [a for a in charger_blocks if a["use_blueprint"]["input"].get("circuit_actions")]
    assert [a["use_blueprint"]["input"]["action_sensor"] for a in circuit] == ["sensor.cjp_charger_1_charger_action"]  # not car two's charger
    first = next(a for a in charger_blocks if a["use_blueprint"]["input"]["action_sensor"] == "sensor.cjp_charger_1_charger_action")
    assert not first["use_blueprint"]["input"].get("start_actions")  # car two's steps are for its own charger

    await async_unload_and_join(hass, one)
    await async_unload_and_join(hass, two)


async def test_a_default_charger_has_its_automation_in_one_file_when_only_one_car_has_an_automation_of_a_charger_it_can_use(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    one, shared, other = await _two_chargers(hass)
    three = make_entry("three")
    await async_setup(hass, three)
    assert three.data[CONF_DEFAULT_CHARGER] == shared
    low, high = sorted((one, three), key=lambda car: car.entry_id)
    await _give(hass, low, [shared, other])  # the lower car can use the other charger too
    await _settle(hass)
    prefix = {one: "one", three: "three"}
    _write(
        tmp_path,
        _old("sensor.cjp_charger_2_charger_action", alias="Other charger", circuit_actions=STEP),  # in the file of the lower car only
        _old(f"sensor.cjp_{prefix[high]}_charger_action", alias="High", start_actions=STEP, car_start_actions=STEP),
    )
    for car in (one, three):
        await car.runtime_data._async_load_status_aliases()

    blocks = []
    for car in (one, three):
        issue = _issue(hass, car)
        assert issue is not None
        text = (tmp_path / issue.translation_placeholders["file"]).read_text(encoding="utf-8")
        blocks += [a["use_blueprint"]["input"]["action_sensor"] for a in yaml.safe_load_all(text) if a and a["use_blueprint"]["path"].endswith("control_charger.yaml")]
    assert sorted(blocks) == ["sensor.cjp_charger_1_charger_action", "sensor.cjp_charger_2_charger_action"]  # each charger once

    await async_unload_and_join(hass, one)
    await async_unload_and_join(hass, three)
