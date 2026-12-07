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
    paths = [automation["use_blueprint"]["path"] for automation in yaml.safe_load(recipe)]
    assert paths == ["cable_juice_planner/control_charger.yaml", "cable_juice_planner/control_car.yaml"]
    assert (tmp_path / "automations.yaml").read_text(encoding="utf-8") == original  # only read, never written

    await async_unload_and_join(hass, car)


async def test_the_repair_goes_when_the_automation_is_gone_after_a_reload(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(tmp_path, _old("sensor.cjp_one_charger_action", start_actions=STEP))
    car = await _car(hass)
    assert _issue(hass, car) is not None

    _write(tmp_path)
    await car.runtime_data._async_load_status_aliases()
    assert _issue(hass, car) is None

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
    recipe = yaml.safe_load((tmp_path / issue.translation_placeholders["file"]).read_text(encoding="utf-8"))
    assert [automation["use_blueprint"]["path"] for automation in recipe] == ["cable_juice_planner/control_charger.yaml"]

    await async_unload_and_join(hass, car)


async def test_removing_the_car_removes_the_repair(hass: HomeAssistant, tmp_path: Path) -> None:
    _write(tmp_path, _old("sensor.cjp_one_charger_action", start_actions=STEP))
    car = await _car(hass)
    assert _issue(hass, car) is not None

    await hass.config_entries.async_remove(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).issues.get((DOMAIN, old_blueprint_issue_id(car.entry_id))) is None
