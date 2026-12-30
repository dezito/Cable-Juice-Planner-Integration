"""Which actions of the blueprint automations have steps: read from automations.yaml, never written.

CJP can not see what an automation does, but an automation made from the blueprint has its inputs in the file the
automation editor writes. The entity of an automation does not help: for a blueprint automation its raw_config is the
substituted configuration, without use_blueprint and its inputs. Automations kept in other files (packages, YAML mode)
are not found, and the test then does not know: it never reads that as "no steps".
"""
from __future__ import annotations

import logging
import os
import re

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import yaml as yaml_util

from ..const import (
    CHARGER_CHARGING_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_READY_STATUS,
    normalize_state,
)

_LOGGER = logging.getLogger(__name__)

# the blueprints that carry out the actions: one for a charger and one for a car (the inputs have the same names in all
# three), and the earlier one for both, which still works
CHARGER_BLUEPRINT_PATH = "cable_juice_planner/control_charger.yaml"
CAR_BLUEPRINT_PATH = "cable_juice_planner/control_car.yaml"
LEGACY_BLUEPRINT_PATH = "cable_juice_planner/charger_control.yaml"
BLUEPRINT_PATHS = frozenset({CHARGER_BLUEPRINT_PATH, CAR_BLUEPRINT_PATH, LEGACY_BLUEPRINT_PATH})
ACTION_INPUT = "action_sensor"
STATUS_INPUT = "charger_status"
# The states of the charger integrations that are only known by the integration of the status entity (the entity registry's platform),
# because the same word means another thing elsewhere (idle is no car on go-e, but "idle" of another integration is not). Only the
# states that surely mean one of CJP's built-in states are here; a label not listed stays a state CJP does not know.
# go-e APIv2 labels are English or German (Home Assistant's language); MQTT is the state names of the go-e MQTT integration.
PLATFORM_STATUS_ALIASES = {
    "goecharger_api2": {
        "idle": "disconnected", "inaktiv/frei": "disconnected",  # no car connected (the German label is one text)
        "wait for car": "wait_for_car", "warte auf fahrzeug": "wait_for_car",
        "laden": "charging",
        "abgeschlossen": "complete",
        "fehler": "error",
    },
    "goecharger_mqtt": {"idle": "disconnected"},
}
# the blueprint's lists of states and the built in state each one is read as (the canonical state, const/base.py)
STATE_INPUTS = {"charging_states": CHARGER_CHARGING_STATUS[0], "completed_states": CHARGER_COMPLETED_STATUS[0]}


def automations_using_blueprint(path: str, *action_sensors: str) -> list[dict]:
    """The inputs of the automations in the file at path that use a CJP blueprint for one of action_sensors (a car's own
    sensor, and its charger's: charger_unit.py). The charger's steps are in the automation of the charger's sensor, the car's in
    that of the car's.

    Blocking file I/O. [] when the file is missing or unreadable or holds no such automation."""
    return [inputs for _, inputs in blueprint_inputs_of(path, *action_sensors)]


def blueprint_inputs_of(path: str, *action_sensors: str) -> list[tuple[str, dict]]:
    """The same as automations_using_blueprint, each with the path of its blueprint (CAR_BLUEPRINT_PATH ...). The inputs are
    the ones of the file, nothing is added to them."""
    if not os.path.isfile(path):
        return []
    try:
        automations = yaml_util.load_yaml(path)
    except (HomeAssistantError, OSError, ValueError) as err:
        _LOGGER.debug("Could not read %s to see which actions the automation has steps for: %s", path, err)
        return []
    found: list[tuple[str, dict]] = []
    for automation in automations if isinstance(automations, list) else []:
        blueprint = automation.get("use_blueprint") if isinstance(automation, dict) else None
        if not isinstance(blueprint, dict) or blueprint.get("path") not in BLUEPRINT_PATHS or not isinstance(blueprint.get("input"), dict):
            continue
        if blueprint["input"].get(ACTION_INPUT) in action_sensors:
            found.append((blueprint["path"], blueprint["input"]))
    return found


def blueprint_automations(path: str, *action_sensors: str) -> list[tuple[str, str, str]] | None:
    """The automations in the file at path that use a CJP blueprint for one of action_sensors, as (id, action sensor, blueprint
    path) (health checks).

    Blocking file I/O, read only. [] when the file is missing or holds no such automation. None when the file exists but can't
    be read or isn't a list of automations (an empty file included): then it is not known whether the automation is still
    there. An automation without an id can't be found in the entity registry, so it is left out."""
    if not os.path.isfile(path):
        return []
    try:
        automations = yaml_util.load_yaml(path)
    except (HomeAssistantError, OSError, ValueError) as err:
        _LOGGER.debug("Could not read %s to check the charger automation: %s", path, err)
        return None
    if not isinstance(automations, list):
        return None
    ids: list[tuple[str, str, str]] = []
    for automation in automations:
        blueprint = automation.get("use_blueprint") if isinstance(automation, dict) else None
        if not isinstance(blueprint, dict) or blueprint.get("path") not in BLUEPRINT_PATHS or not isinstance(blueprint.get("input"), dict):
            continue
        if blueprint["input"].get(ACTION_INPUT) in action_sensors and automation.get("id") is not None:
            ids.append((str(automation["id"]), blueprint["input"][ACTION_INPUT], blueprint["path"]))
    return ids


def _listed(value) -> list[str]:
    """The entity ids or states of a blueprint input: a list (the multiple selectors) or one text (older automations)."""
    items = value if isinstance(value, list) else [value]
    return [normalize_state(item) for item in items if isinstance(item, str) and item.strip()]


def status_aliases(inputs: list[dict], status_entity_id: str, car_inputs: list[dict] | None = None) -> dict[str, str]:
    """The states the user gave the charger blueprint for CJP's status entity, as {state: built in state}.

    "States that mean charging" and "States that mean done" of an automation that has this entity among its status
    entities are read as charging and completed. The car blueprint reads the charger's status from the car's action sensor, so
    the lists of its automations (car_inputs, also in inputs) count without the entity among their status entities. The built in states always apply and always win: a state that is built in
    (ready, plugged in ...) is never moved, and a state the automations name as both charging and done is left out (it is
    not known which they mean). "States that mean the charger is not ready" is not used: it also holds states CJP reads as
    plugged in (awaiting_start). An input that is not set is the blueprint's default, which the built in states cover.
    The states are lower case, like every comparison (normalize_state)."""
    entity = normalize_state(status_entity_id) if status_entity_id else ""
    found: dict[str, set[str]] = {}
    for automation in inputs:
        if not entity or (entity not in _listed(automation.get(STATUS_INPUT)) and not any(automation is car for car in car_inputs or ())):
            continue
        for key, built_in in STATE_INPUTS.items():
            for state in _listed(automation.get(key)):
                found.setdefault(state, set()).add(built_in)
    # also what means no data or a fault (unknown, unavailable, error): that is never charging or done, whatever the user lists
    known = (*CHARGER_READY_STATUS, *CHARGER_NOT_READY_STATUS, *CHARGER_COMPLETED_STATUS, *CHARGER_CHARGING_STATUS, "error", "unknown", "unavailable", "none")
    return {state: next(iter(kinds)) for state, kinds in found.items() if len(kinds) == 1 and state not in known}


def has_steps(inputs: list[dict], *keys: str) -> bool | None:
    """Whether any automation of inputs has steps in any of the input keys; None when no automation was found (not known).

    One function of the charger can be done by several inputs of the blueprint, so the caller names all of them (e.g.
    the current is set on the charger, in the car or as the circuit limit)."""
    if not inputs:
        return None
    return any(automation.get(key) for automation in inputs for key in keys)


# the inputs of the blueprint that can do each part of the test
AMPS_INPUTS = ("amps_actions", "car_amps_actions", "circuit_actions")
# a charger that pauses at 0 A is started and stopped by its charging current (the blueprint sets 0 on stop); the car's
# current is never set to 0, so it does neither
START_INPUTS = ("start_actions", "car_start_actions", "amps_actions")
STOP_INPUTS = ("stop_actions", "car_stop_actions", "amps_actions")
# the car's charge limit (the test, and the departure notice at plug-in)
LIMIT_INPUTS = ("car_limit_actions",)
# every input that commands the charger itself (restart_actions only reloads an integration)
CHARGER_INPUTS = ("start_actions", "stop_actions", "amps_actions", "circuit_actions", "enable_actions", "disable_actions")


def automations_using_entity(path: str, *identifiers: str) -> list[str]:
    """The names of the automations in the file at path that mention one of the identifiers anywhere in their configuration (a
    trigger, a condition, an action, a template, a blueprint input). The identifiers are the entity id and, for the device-based
    steps of the automation editor, the entity's registry id.

    Blocking file I/O, read only. [] when the file is missing. A file that cannot be loaded as YAML (e.g. with !secret) is
    searched as text, and its file name is then given for the automations. Automations kept in other files (packages, YAML mode)
    and scripts, scenes and dashboards are not searched."""
    if not os.path.isfile(path):
        return []
    pattern = re.compile("|".join(rf"(?:(?<![\w.])|(?<=states\.)){re.escape(identifier)}(?!\w)" for identifier in identifiers))
    try:
        automations = yaml_util.load_yaml(path)
    except (HomeAssistantError, OSError, ValueError) as err:
        _LOGGER.debug("Could not load %s to find the automations that use %s, searching it as text: %s", path, identifiers, err)
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                return [os.path.basename(path)] if pattern.search(handle.read()) else []
        except OSError as read_error:
            _LOGGER.debug("Could not read %s: %s", path, read_error)
            return []

    def mentions(node) -> bool:
        if isinstance(node, str):
            return bool(pattern.search(node))
        if isinstance(node, dict):
            return any(mentions(key) or mentions(value) for key, value in node.items())
        if isinstance(node, (list, tuple)):
            return any(mentions(item) for item in node)
        return False

    return [
        str(automation.get("alias") or automation.get("id") or "?")
        for automation in (automations if isinstance(automations, list) else [])
        if isinstance(automation, dict) and mentions(automation)
    ]
