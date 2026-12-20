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
import threading
from dataclasses import dataclass, field
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import yaml as yaml_util

from ..const import DOMAIN, TITLE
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


# the inputs the charger's automation has when there is one: the entities of the charging state are the charger's there, and the
# car's automation reads the charger's from the car's action sensor. Restart and notification are in one automation only
STATE_ENTITIES = ("charger_status", "power_sensor")
ONCE = ("restart_actions", "notify_actions")


def _alias(title: str) -> str:
    """The alias of a new automation: Cable Juice Planner - <what it is for>. The title of an entry already starts with the name
    (Cable Juice Planner (car), Cable Juice Planner – charger): that part is not said twice. Another title is used as it is."""
    rest = title.strip()
    if not rest.startswith(TITLE):
        return f"{TITLE} - {rest}"
    rest = rest[len(TITLE):].strip()
    if rest[:1] in ("–", "-", "—"):
        rest = rest[1:].strip()
    elif rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1].strip()
    return f"{TITLE} - {rest}" if rest else TITLE


def build_recipe(
    automations: list[dict],
    *,
    car_sensor: str,
    car_title: str,
    charger_sensor: str,
    charger_title: str,
    charger_sensors: tuple[str, ...] = (),
    other_car_sensors: tuple[str, ...] = (),
    owned: frozenset[str] | None = None,
    owners: dict[str, str] | None = None,
) -> Recipe:
    """The new automations for the earlier ones on car_sensor (the car's own) or on a charger's sensor.

    automations: legacy_automations(). charger_sensor is the car's default charger: what an automation of the car's sensor did to
    the charger it did to that one, so the charger's automation is made for it. charger_sensors are the action sensors of every
    charger the car can use: an automation of one of them is an automation of that charger.

    A charger several cars use gets ONE automation, in the file of one of the cars (owned: the charger sensors whose automation is in this file, None for all; for the others the notes say
    in whose file it is, owners):
    other_car_sensors are the sensors of the other cars on the charger, whose earlier automations count for the charger only.
    The earlier automations of one charger become one automation when their charger inputs agree, or differ only in what is empty
    in one of them. Where they disagree, each is given, with a note to choose.
    """
    charger_keys = blueprint_inputs("control_charger.yaml") - {ACTION_INPUT}
    car_keys = blueprint_inputs("control_car.yaml") - {ACTION_INPUT}
    charger_only, car_only = charger_keys - car_keys, car_keys - charger_keys
    recipe = Recipe()
    # per charger the charger inputs of each earlier automation, and whether it was the automation of a car (not of the charger's sensor)
    per_charger: dict[str, list[tuple[dict[str, Any], bool]]] = {}
    car_parts: list[tuple[dict[str, Any], str]] = []  # the inputs, and the charger whose steps the automation had ('' none)
    dropped: set[str] = set()
    notes: list[str] = []
    for automation in automations:
        inputs = {key: _entities(key, value) for key, value in automation["use_blueprint"]["input"].items()}
        sensor = inputs.get(ACTION_INPUT)
        on_car = sensor == car_sensor
        if not on_car and sensor not in charger_sensors and sensor not in other_car_sensors:
            continue
        own = on_car or sensor in charger_sensors
        target = sensor if sensor in charger_sensors else charger_sensor
        has_charger = any(_filled(inputs.get(key)) for key in charger_only)
        if own:
            dropped |= {key for key in inputs if key != ACTION_INPUT and key not in charger_keys | car_keys}
            dropped |= {key for key in car_only if not on_car and _filled(inputs.get(key))}
        if has_charger and not target:
            notes.append(f"# {automation.get('alias') or automation.get('id') or '?'}: its charger steps are not carried over, the car has no charger.")
        elif has_charger:
            per_charger.setdefault(target, []).append(({key: value for key, value in inputs.items() if key in charger_keys}, sensor not in charger_sensors))
        if on_car:
            car_parts.append(({key: value for key, value in inputs.items() if key in car_keys}, target if has_charger and target else ""))
    # the same decision in the file of every car (before it is known whose file has the charger's automation)
    out: list[dict[str, Any]] = []
    in_charger: dict[str, dict[str, Any]] = {}  # per charger the restart/notification inputs (and values) its automation has
    for sensor, parts in per_charger.items():
        title = charger_title if sensor == charger_sensor else sensor
        modes = _once_modes(parts)
        merged = _merge([inputs for inputs, _ in parts], modes)
        in_charger[sensor] = {key: next(part[key] for part, _ in parts if _present(part.get(key))) for key, mode in modes.items() if mode == "charger"}
        variants: list[dict[str, Any]] = []
        if merged is not None and "mixed" not in modes.values():
            variants = [merged]
        else:
            variants = [_variant(inputs, from_car, modes) for inputs, from_car in parts]
        if "cars" in modes.values():
            notes.append(f"# {title}: its cars do not all have the same restart actions or notifications, so each stays in the car's own automation.")
        if owned is not None and sensor not in owned:
            notes.append(f"# {title} is used by more cars: its automation is in the file of {(owners or {}).get(sensor) or 'another car'}, make it once.")
            continue
        if len(variants) > 1:
            notes.append(f"# {title}: the earlier automations of its cars do not agree. Use ONE of the {len(variants)} automations below for it.")
        for index, inputs in enumerate(variants, start=1):
            suffix = f" ({index})" if len(variants) > 1 else ""
            out.append(_automation(f"{_alias(title)}{suffix}", CHARGER_BLUEPRINT_PATH, sensor, inputs))
        recipe.chargers += 1
    stripped = False
    for inputs, charger in car_parts:
        # what the charger's automation has is left out of the car's: the charging state's entities, and restart and notification
        # when the charger's cars have the same
        # (a car automation without charger steps too: its restart is in the charger's automation when it is the same one)
        agreed = in_charger.get(charger or charger_sensor, {})
        kept = {
            key: value for key, value in inputs.items()
            if not (charger and key in STATE_ENTITIES) and not (key in agreed and agreed[key] == value)
        }
        if kept != inputs:
            stripped = True
        inputs = kept
        if not any(_filled(inputs.get(key)) for key in (*car_only, *ONCE)):
            continue  # nothing left that is the car's alone
        out.append(_automation(_alias(car_title), CAR_BLUEPRINT_PATH, car_sensor, inputs))
        recipe.cars += 1
    if stripped:
        notes.append("# The status and power entities, and the restart actions and notification of the charger's cars when they are the same, are in the charger's automation only: add the car's own to the car's.")
    recipe.dropped = sorted(dropped)
    if not out and not notes:
        return recipe
    header = [
        "# The setup of the earlier blueprint split in the charger blueprint and the car blueprint.",
        "# Each automation below is one block between lines of three dashes. Home Assistant: Settings > Automations > Create automation >",
        "# Create new automation > the three dots > Edit in YAML, paste ONE block (without the dashes), save, and do the same for the others.",
        "# Then delete the earlier automation, or turn it off first to try the new ones.",
        *notes,
    ]
    if recipe.dropped:
        header.append(f"# Not carried over, the new blueprints have no such input: {', '.join(recipe.dropped)}")
    recipe.text = "\n".join(header) + "\n" + "".join("---\n" + yaml_util.dump(automation) for automation in out) + "---\n"
    return recipe


def _entities(key: str, value: Any) -> Any:
    """The entity inputs as lists: the earlier blueprint also took one entity there, and the new ones show it as empty."""
    return [value] if key in STATE_ENTITIES and isinstance(value, str) and value else value


def _once_modes(parts: list[tuple[dict[str, Any], bool]]) -> dict[str, str]:
    """Where the restart actions and the notification of a charger's earlier automations go, per input that any has:
    "charger": the same in all that have it, so once in the charger's automation (a restart not when only some of several cars have
    it: it would then run for the cars that never had it); "cars": different (a restart: or not in all), and all from cars, so
    each stays in its car's automation (a restart there runs only while that car is on the charger); "mixed": different and one is from the charger's own sensor (no car's automation to keep it in), so
    each charger automation keeps its own and the user chooses."""
    modes: dict[str, str] = {}
    for key in ONCE:
        present = [(part[key], from_car) for part, from_car in parts if _present(part.get(key))]
        if not present:
            continue
        if all(value == present[0][0] for value, _ in present):
            lacking = len(present) < len(parts)
            # only the restart is run for the car that is on the charger; a notification is not, so it stays once in the charger's
            modes[key] = "cars" if key == "restart_actions" and lacking and all(from_car for _, from_car in present) else "charger"
        elif all(from_car for _, from_car in present):
            modes[key] = "cars"
        else:
            modes[key] = "mixed"
    return modes


def _variant(inputs: dict[str, Any], from_car: bool, modes: dict[str, str]) -> dict[str, Any]:
    """One earlier automation's charger inputs, without the restart/notification that stays in a car's automation."""
    return {
        key: value for key, value in inputs.items()
        if not (key in ONCE and (modes.get(key) == "cars" or (modes.get(key) == "mixed" and from_car)))
    }


def _merge(parts: list[dict[str, Any]], modes: dict[str, str] | None = None) -> dict[str, Any] | None:
    """The charger inputs of several earlier automations as one, None when two of them have different values filled in.

    Restart and notification (ONCE) are not part of that: modes (_once_modes) says what happens to them; the same value in all
    that have it is in the merge."""
    merged: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            if key in ONCE:
                continue
            if key not in merged or not _present(merged[key]):
                merged[key] = value
            elif _present(value) and value != merged[key]:
                return None
    for key, mode in (modes or {}).items():
        if mode == "charger":
            merged[key] = next(part[key] for part in parts if _present(part.get(key)))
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
    temporary = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)


def remove_recipe(path: str) -> None:
    """Remove the recipe when there is one (blocking)."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as err:
        _LOGGER.warning("Could not remove %s: %s", path, err)
