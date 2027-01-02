"""The health check of the automations made from the blueprints: one that was on and is now off, disabled or gone."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
from pathlib import Path

import pytest
from homeassistant.components.automation import EVENT_AUTOMATION_RELOADED
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.management.automation_inputs import blueprint_automations
from custom_components.cable_juice_planner.management.health_checks import ISSUE_BLUEPRINT

from .health_helpers import (  # noqa: F401 - with the fixtures
    ACTION,
    AUTOMATION_ID,
    SETTLE_ONE_HOUR,
    advance,
    automations,
    blueprint_item,
    config_dir,
    entry,
    issue,
    make,
    register_automation,
    seed,
    settle,
    start,
    storage,
    watcher_clock,
    watchers,
    write_automations,
)

OTHER_ACTION = "sensor.cjp_other_charger_action"
OTHER_ID = "1700000000002"


# ---------------------------------------------------------------------- #
# The blueprint automation
# ---------------------------------------------------------------------- #


def _ids(path: str, *action_sensors: str) -> list[str] | None:
    found = blueprint_automations(path, *action_sensors)
    return None if found is None else [item[0] for item in found]


def test_the_blueprint_automations_of_the_action_sensor_are_listed(tmp_path: Path) -> None:
    path = tmp_path / "automations.yaml"
    path.write_text(
        blueprint_item(AUTOMATION_ID)
        + blueprint_item(OTHER_ID, sensor=OTHER_ACTION)
        + "- alias: no id\n  use_blueprint:\n    path: cable_juice_planner/charger_control.yaml\n    input:\n      action_sensor: " + ACTION + "\n"
        + blueprint_item("1700000000004", blueprint="other/blueprint.yaml")
        + "- id: '1700000000005'\n  alias: no blueprint\n  trigger: []\n",
        encoding="utf-8",
    )
    assert _ids(str(path), ACTION) == [AUTOMATION_ID]
    assert _ids(str(path), OTHER_ACTION) == [OTHER_ID]


def test_a_missing_automations_file_lists_nothing(tmp_path: Path) -> None:
    assert _ids(str(tmp_path / "automations.yaml"), ACTION) == []


@pytest.mark.parametrize("content", ["- id: [unclosed\n", "id: 1\n", "", "just text\n"])
def test_an_automations_file_that_cannot_be_read_is_not_known(tmp_path: Path, content: str) -> None:
    path = tmp_path / "automations.yaml"
    path.write_text(content, encoding="utf-8")
    assert _ids(str(path), ACTION) is None


def test_an_empty_list_is_no_automation(tmp_path: Path) -> None:
    path = tmp_path / "automations.yaml"
    path.write_text("[]\n", encoding="utf-8")
    assert _ids(str(path), ACTION) == []


async def test_a_blueprint_automation_that_was_never_on_is_no_repair(hass, entry, automations, watchers) -> None:
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    register_automation(hass, state="off")
    await start(hass, make(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None


async def test_an_automation_of_the_user_or_of_another_sensor_is_never_a_repair(hass, entry, automations, watchers) -> None:
    write_automations(automations, blueprint_item(OTHER_ID, sensor=OTHER_ACTION))
    register_automation(hass, OTHER_ID, state="on")
    await start(hass, make(hass, entry, automations, watchers))
    hass.states.async_set("automation.laden", "off", {"friendly_name": "Laden"})
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None


async def test_a_blueprint_automation_switched_off_is_a_repair_until_it_is_on_again(hass, entry, automations, watchers) -> None:
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    entity_id = register_automation(hass, state="on")
    await start(hass, make(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None  # seen on

    hass.states.async_set(entity_id, "off", {"friendly_name": "Laden"})  # a change of a listed automation checks at once
    await settle(hass)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None and found.translation_placeholders["automations"] == "- Laden"
    assert found.translation_placeholders["prefix"] == "bm"

    hass.states.async_set(entity_id, "on", {"friendly_name": "Laden"})
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None


async def test_a_blueprint_automation_disabled_in_the_registry_is_a_repair(hass, entry, automations, watchers) -> None:
    """A disabled entity has no state at all: it is off, not unclear, and named by its registry name."""
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    entity_id = register_automation(hass, state="on")
    watcher = await start(hass, make(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None  # seen on

    er.async_get(hass).async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER, name="Ladestyring")
    hass.states.async_remove(entity_id)
    await watcher.async_check()
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None and found.translation_placeholders["automations"] == "- Ladestyring"


async def test_a_blueprint_automation_deleted_from_the_file_is_a_repair(hass, entry, automations, watchers) -> None:
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    register_automation(hass, state="on")
    watcher = await start(hass, make(hass, entry, automations, watchers))

    write_automations(automations)  # the file holds no such automation any more
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)  # the reload checks at once
    await settle(hass)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None and found.translation_placeholders["automations"] == f"- {ACTION} –"

    write_automations(automations, blueprint_item(AUTOMATION_ID))
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None
    watcher.stop()


async def test_a_blueprint_automation_that_cannot_be_judged_leaves_the_repair_as_it_is(hass, entry, automations, watchers) -> None:
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    entity_id = register_automation(hass, state="on")
    watcher = await start(hass, make(hass, entry, automations, watchers))
    hass.states.async_set(entity_id, "off", {"friendly_name": "Laden"})
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT)

    # a second listed automation the entity registry doesn't know (yet): not judged, so nothing changes
    write_automations(automations, blueprint_item(AUTOMATION_ID), blueprint_item(OTHER_ID))
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT)

    # the automation is unavailable: not judged either
    hass.states.async_set(entity_id, "unavailable", {"friendly_name": "Laden"})
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT)

    # an automations.yaml that can't be read
    automations.write_text("- id: [unclosed\n", encoding="utf-8")
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT)

    # back on: the repair goes
    hass.states.async_set(entity_id, "on", {"friendly_name": "Laden"})
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None
    watcher.stop()


async def test_seen_on_is_kept_over_a_restart(hass, entry, automations, watchers) -> None:
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    entity_id = register_automation(hass, state="on")
    first = await start(hass, make(hass, entry, automations, watchers))
    first.stop()
    hass.states.async_set(entity_id, "off", {"friendly_name": "Laden"})

    second = await start(hass, make(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_BLUEPRINT), "the flag was stored, so the repair is raised after the restart too"
    second.stop()


CHARGER_ACTION = "sensor.cjp_charger_1_charger_action"
CAR_BLUEPRINT = "cable_juice_planner/control_car.yaml"
CHARGER_BLUEPRINT = "cable_juice_planner/control_charger.yaml"
CHARGER_ID = "1700000000003"


def _split(hass, automations, watchers, entry, car="on", charger="on", legacy=None):
    """A car automation and a charger automation of the new blueprints (and a legacy one when it has a state)."""
    items = [
        blueprint_item(AUTOMATION_ID, ACTION, CAR_BLUEPRINT),
        blueprint_item(CHARGER_ID, CHARGER_ACTION, CHARGER_BLUEPRINT),
    ]
    entities = {
        "car": register_automation(hass, AUTOMATION_ID, car, "Car"),
        "charger": register_automation(hass, CHARGER_ID, charger, "Charger"),
    }
    if legacy is not None:
        items.append(blueprint_item(OTHER_ID))
        entities["legacy"] = register_automation(hass, OTHER_ID, legacy, "Legacy")
    write_automations(automations, *items)
    return make(hass, entry, automations, watchers, charger_action_sensors=lambda: [CHARGER_ACTION]), entities


async def test_a_disabled_charger_automation_is_a_repair_while_the_car_automation_is_on(hass, entry, automations, watchers) -> None:
    watcher, entities = _split(hass, automations, watchers, entry)
    await start(hass, watcher)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None

    hass.states.async_set(entities["charger"], "off", {"friendly_name": "Charger"})
    await settle(hass)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None and found.translation_placeholders["automations"] == "- Charger"

    hass.states.async_set(entities["charger"], "on", {"friendly_name": "Charger"})
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None


async def test_a_disabled_car_automation_is_a_repair_while_the_charger_automation_is_on(hass, entry, automations, watchers) -> None:
    watcher, entities = _split(hass, automations, watchers, entry)
    await start(hass, watcher)
    hass.states.async_set(entities["car"], "off", {"friendly_name": "Car"})
    await settle(hass)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None and found.translation_placeholders["automations"] == "- Car"


async def test_a_deleted_charger_automation_is_listed_next_to_a_disabled_car_automation(hass, entry, automations, watchers) -> None:
    watcher, entities = _split(hass, automations, watchers, entry)
    await start(hass, watcher)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None

    write_automations(automations, blueprint_item(AUTOMATION_ID, ACTION, CAR_BLUEPRINT))  # the charger's is gone from the file
    hass.states.async_set(entities["car"], "off", {"friendly_name": "Car"})
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)
    await settle(hass)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None
    assert found.translation_placeholders["automations"] == f"- Car\n- {CHARGER_ACTION} –"


async def test_the_earlier_blueprint_is_not_named_besides_the_new_automations_that_are_off(hass, entry, automations, watchers) -> None:
    """The earlier automation was on once and is gone; the user moved to the new ones and turns them off: only those are named."""
    watcher, entities = _split(hass, automations, watchers, entry, legacy="on")
    await start(hass, watcher)
    write_automations(automations, blueprint_item(AUTOMATION_ID, ACTION, CAR_BLUEPRINT), blueprint_item(CHARGER_ID, CHARGER_ACTION, CHARGER_BLUEPRINT))
    hass.states.async_set(entities["car"], "off", {"friendly_name": "Car"})
    hass.states.async_set(entities["charger"], "off", {"friendly_name": "Charger"})
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)
    await settle(hass)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None
    assert found.translation_placeholders["automations"] == "- Car" + chr(10) + "- Charger"


async def test_the_earlier_automation_off_is_no_repair_when_the_new_ones_are_on(hass, entry, automations, watchers) -> None:
    """The user tries the new automations first, or has moved on and turned the earlier one off."""
    watcher, entities = _split(hass, automations, watchers, entry, legacy="on")
    await start(hass, watcher)
    hass.states.async_set(entities["legacy"], "off", {"friendly_name": "Legacy"})
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None


async def test_an_earlier_automation_that_is_gone_is_no_repair_when_a_new_charger_automation_is_on(hass, entry, automations, watchers) -> None:
    """A charger-only recipe: the car's earlier automation was deleted and there is no car automation of the new blueprint."""
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    register_automation(hass, AUTOMATION_ID, "on", "Legacy")
    watcher = await start(hass, make(hass, entry, automations, watchers, charger_action_sensors=lambda: [CHARGER_ACTION]))
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None  # seen on

    write_automations(automations, blueprint_item(CHARGER_ID, CHARGER_ACTION, CHARGER_BLUEPRINT))
    register_automation(hass, CHARGER_ID, "on", "Charger")
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None
    watcher.stop()


async def test_the_sensors_seen_on_are_kept_over_a_restart(hass, entry, automations, watchers) -> None:
    watcher, entities = _split(hass, automations, watchers, entry)
    first = await start(hass, watcher)
    first.stop()
    hass.states.async_set(entities["charger"], "off", {"friendly_name": "Charger"})

    second = await start(hass, make(hass, entry, automations, watchers, charger_action_sensors=lambda: [CHARGER_ACTION]))
    assert issue(hass, entry, ISSUE_BLUEPRINT), "the charger's automation was seen on, so its being off is a repair after the restart too"
    second.stop()


async def test_going_back_to_the_earlier_automation_is_no_repair(hass, entry, automations, watchers) -> None:
    """The new automations were on, the user turned them off and the earlier one on again: it does both jobs."""
    watcher, entities = _split(hass, automations, watchers, entry, legacy="off")
    await start(hass, watcher)
    for key in ("car", "charger"):
        assert hass.states.get(entities[key]).state == "on"
    hass.states.async_set(entities["legacy"], "on", {"friendly_name": "Legacy"})
    await settle(hass)
    for key in ("car", "charger"):
        hass.states.async_set(entities[key], "off", {"friendly_name": key})
        await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None

    write_automations(automations, blueprint_item(OTHER_ID))  # the new ones deleted
    hass.bus.async_fire(EVENT_AUTOMATION_RELOADED)
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None


async def test_an_automation_that_cannot_be_judged_in_another_group_does_not_hold_back_a_lost_one(hass, entry, automations, watchers) -> None:
    watcher, entities = _split(hass, automations, watchers, entry)
    await start(hass, watcher)
    register_automation(hass, "1700000000009", "unavailable", "Other charger")
    write_automations(
        automations,
        blueprint_item(AUTOMATION_ID, ACTION, CAR_BLUEPRINT),
        blueprint_item(CHARGER_ID, CHARGER_ACTION, CHARGER_BLUEPRINT),
        blueprint_item("1700000000009", "sensor.cjp_charger_9_charger_action", CHARGER_BLUEPRINT),
    )
    watcher._charger_action_sensors = lambda: [CHARGER_ACTION, "sensor.cjp_charger_9_charger_action"]
    hass.states.async_set(entities["charger"], "off", {"friendly_name": "Charger"})
    await settle(hass)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None and found.translation_placeholders["automations"] == "- Charger"


async def test_a_group_that_cannot_be_judged_holds_back_only_itself(hass, entry, automations, watchers) -> None:
    watcher, entities = _split(hass, automations, watchers, entry)
    await start(hass, watcher)
    hass.states.async_set(entities["charger"], "unavailable", {"friendly_name": "Charger"})
    hass.states.async_set(entities["car"], "off", {"friendly_name": "Car"})
    await settle(hass)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None and found.translation_placeholders["automations"] == "- Car"  # the charger's is not judged

    hass.states.async_set(entities["charger"], "off", {"friendly_name": "Charger"})
    await settle(hass)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None and found.translation_placeholders["automations"] == "- Car\n- Charger"


async def test_a_charger_taken_off_the_car_takes_its_repair_also_while_the_car_automation_cannot_be_judged(hass, entry, automations, watchers) -> None:
    watcher, entities = _split(hass, automations, watchers, entry)
    await start(hass, watcher)
    hass.states.async_set(entities["charger"], "off", {"friendly_name": "Charger"})
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is not None

    hass.states.async_set(entities["car"], "unavailable", {"friendly_name": "Car"})
    watcher._charger_action_sensors = lambda: []
    await watcher.async_check()
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None  # the car's is raised when it can be judged, if it is lost


async def test_a_charger_that_is_no_longer_the_cars_takes_its_repair_with_it(hass, entry, automations, watchers) -> None:
    watcher, entities = _split(hass, automations, watchers, entry)
    await start(hass, watcher)
    hass.states.async_set(entities["charger"], "off", {"friendly_name": "Charger"})
    await settle(hass)
    assert issue(hass, entry, ISSUE_BLUEPRINT) is not None

    watcher._charger_action_sensors = lambda: []  # the charger was taken off the car
    await watcher.async_check()
    assert issue(hass, entry, ISSUE_BLUEPRINT) is None


@pytest.mark.parametrize("stored", [None, "sensor.x", [1, "sensor.cjp_charger_1_charger_action", None]])
async def test_the_sensors_seen_on_are_read_from_the_store_as_a_list_of_texts_only(hass, entry, automations, watchers, storage, stored) -> None:
    seed(storage, entry, {"blueprint_seen": False, "blueprint_seen_sensors": stored, "status_unknown": {}, "charger_events": []})
    watcher = make(hass, entry, automations, watchers, charger_action_sensors=lambda: [CHARGER_ACTION])
    await watcher.async_load()
    assert watcher._data["blueprint_seen_sensors"] == ([CHARGER_ACTION] if isinstance(stored, list) else [])


async def test_a_blueprint_repair_stays_ignored(hass, entry, automations, watchers) -> None:
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    entity_id = register_automation(hass, state="on")
    watcher = await start(hass, make(hass, entry, automations, watchers))
    hass.states.async_set(entity_id, "off", {"friendly_name": "Laden"})
    await settle(hass)
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{ISSUE_BLUEPRINT}", True)

    await advance(hass, **SETTLE_ONE_HOUR)
    found = issue(hass, entry, ISSUE_BLUEPRINT)
    assert found is not None and found.dismissed_version is not None
    watcher.stop()
