"""The earlier blueprint (charger_control.yaml) made one automation per car that commands both the charger and the car. The charger
blueprint and the car blueprint split it. This module reads the automations of the earlier blueprint (never writes them: Home
Assistant owns automations.yaml) and builds the automations of the two new blueprints from their inputs, as YAML for the user to
paste into a new automation (Edit in YAML).

What belongs to the charger or to the car is what the two bundled blueprints have as inputs: the inputs only the charger blueprint
has go to the charger's automation, the ones only the car blueprint has to the car's, and the ones both have (the charging state,
restart, fail-safe and notification) to both.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import yaml as yaml_util

from ..const import DOMAIN
from .automation_inputs import ACTION_INPUT, CAR_BLUEPRINT_PATH, CHARGER_BLUEPRINT_PATH, LEGACY_BLUEPRINT_PATH
from .blueprint_install import SOURCE

_LOGGER = logging.getLogger(__name__)



def legacy_automations(path: str) -> list[dict] | None:
    """The automations in the file at path that use the earlier blueprint, as they are in the file (never with a secret read
    out: a file that has one counts as unreadable). Blocking file I/O, read only.

    [] when the file is missing or holds none. None when it exists but cannot be read or is no list of automations: then it is not
    known whether there is one, and the caller leaves what it has raised as it is."""
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as handle:
            automations = yaml_util.parse_yaml(handle.read())
    except (HomeAssistantError, OSError, ValueError) as err:
        _LOGGER.debug("Could not read %s to find the automations of the earlier blueprint: %s", path, err)
        return None
    if not isinstance(automations, list):
        return None
    return [
        automation
        for automation in automations
        if isinstance(automation, dict)
        and isinstance(automation.get("use_blueprint"), dict)
        and automation["use_blueprint"].get("path") == LEGACY_BLUEPRINT_PATH
        and isinstance(automation["use_blueprint"].get("input"), dict)
    ]


def blueprint_inputs(name: str) -> set[str]:
    """The names of the inputs of a bundled blueprint (the file name in blueprints/). Blocking file I/O."""
    sections = yaml_util.parse_yaml((SOURCE / name).read_text(encoding="utf-8"))["blueprint"]["input"]
    return {key for section in sections.values() for key in section["input"]}


def _filled(value: Any) -> bool:
    """A step or entity list with something in it (the editor writes every input, also the empty and the default ones)."""
    return isinstance(value, list) and bool(value)


@dataclass
class Recipe:
    """The automations of the two blueprints that do what the earlier ones did."""

    text: str = ""
    chargers: int = 0
    cars: int = 0
    # inputs of the earlier blueprint that nothing in the new ones uses
    dropped: list[str] = field(default_factory=list)


def build_recipe(
    automations: list[dict],
    *,
    car_sensor: str,
    car_title: str,
    charger_sensor: str,
    charger_title: str,
    charger_sensors: tuple[str, ...] = (),
) -> Recipe:
    """The new automations for the earlier ones on car_sensor (the car's own) or on a charger's sensor.

    automations: legacy_automations(). charger_sensor is the charger the car is on now: what an automation of the car's sensor did
    to the charger it did to that one, so the charger's automation is made for it. charger_sensors are the action sensors of every
    charger the car can use: an automation of one of them is an automation of that charger.

    Several earlier automations for one charger (cars that share it) become one automation of the charger when their charger
    inputs agree, or differ only in what is empty in one of them. Where they disagree, each is given, with a note to choose.
    """
    charger_keys = blueprint_inputs("control_charger.yaml") - {ACTION_INPUT}
    car_keys = blueprint_inputs("control_car.yaml") - {ACTION_INPUT}
    charger_only, car_only = charger_keys - car_keys, car_keys - charger_keys
    recipe = Recipe()
    per_charger: dict[str, list[dict[str, Any]]] = {}
    car_automations: list[dict[str, Any]] = []
    dropped: set[str] = set()
    for automation in automations:
        inputs = automation["use_blueprint"]["input"]
        sensor = inputs.get(ACTION_INPUT)
        on_car = sensor == car_sensor
        if not on_car and sensor not in charger_sensors:
            continue
        target = charger_sensor if on_car else sensor
        charger_part = {key: value for key, value in inputs.items() if key in charger_keys}
        car_part = {key: value for key, value in inputs.items() if key in car_keys}
        has_charger = any(_filled(inputs.get(key)) for key in charger_only)
        has_car = on_car and any(_filled(inputs.get(key)) for key in car_only)
        # the charger's automation of a charger that has one keeps the inputs of every part that is left out
        dropped |= {key for key in inputs if key != ACTION_INPUT and key not in charger_keys | car_keys}
        dropped |= {key for key in car_only if not on_car and _filled(inputs.get(key))}
        if has_charger and target:
            per_charger.setdefault(target, []).append(charger_part)
        if has_car:
            car_automations.append(car_part)
    notes: list[str] = []
    out: list[dict[str, Any]] = []
    for sensor, parts in per_charger.items():
        title = charger_title if sensor == charger_sensor else sensor
        merged = _merge(parts)
        if merged is not None:
            variants = [merged]
        else:
            variants = parts
            notes.append(f"# {title}: the earlier automations of its cars do not agree. Use ONE of the {len(parts)} automations below for it.")
        for index, inputs in enumerate(variants, start=1):
            suffix = f" ({index})" if len(variants) > 1 else ""
            out.append(_automation(f"Cable Juice Planner - {title}{suffix}", CHARGER_BLUEPRINT_PATH, sensor, inputs))
        recipe.chargers += 1
    for inputs in car_automations:
        out.append(_automation(f"Cable Juice Planner - {car_title}", CAR_BLUEPRINT_PATH, car_sensor, inputs))
        recipe.cars += 1
    recipe.dropped = sorted(dropped)
    header = [
        "# The setup of the earlier blueprint split in the charger blueprint and the car blueprint.",
        "# Home Assistant: Settings > Automations > Create automation > Create new automation > the three dots > Edit in YAML,",
        "# paste ONE automation from the list below (without the leading dash and indentation), save, and do the same for the others.",
        "# Then delete the earlier automation, or turn it off first to try the new ones.",
        *notes,
    ]
    if recipe.dropped:
        header.append(f"# Not used by the new blueprints: {', '.join(recipe.dropped)}")
    recipe.text = "\n".join(header) + "\n" + yaml_util.dump(out) if out else ""
    return recipe


def _merge(parts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The charger inputs of several earlier automations as one, None when two of them have different values filled in."""
    merged: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            if key not in merged or not _present(merged[key]):
                merged[key] = value
            elif _present(value) and value != merged[key]:
                return None
    return merged


def _present(value: Any) -> bool:
    """What a user put in: a list with something in it. A number, a switch or a text is a setting that has a default, so a
    different value in two automations is a disagreement too."""
    return bool(value) if isinstance(value, list) else value is not None


def _automation(alias: str, path: str, sensor: str, inputs: dict[str, Any]) -> dict[str, Any]:
    return {
        "alias": alias,
        "description": "",
        "use_blueprint": {"path": path, "input": {ACTION_INPUT: sensor, **inputs}},
    }


def recipe_name(prefix: str) -> str:
    """The file of a car's recipe, in the folder of Home Assistant's configuration (like the car's log file)."""
    return f"{DOMAIN}_{prefix}_blueprint_setup.yaml"


def write_recipe(path: str, text: str) -> None:
    """Write the recipe, only when it is not there as it is (blocking). Only this file is written, never automations.yaml."""
    try:
        with open(path, encoding="utf-8") as handle:
            if handle.read() == text:
                return
    except OSError:
        pass
    with open(f"{path}.tmp", "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(f"{path}.tmp", path)
