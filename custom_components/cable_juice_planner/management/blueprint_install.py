"""Install the bundled automation blueprints into config/blueprints/automation/<domain>/.

Like Home Assistant's own blueprints they are copied at startup when they are missing,
so they show up in the blueprint list without importing a URL. An existing file is never
overwritten on its own: when it differs from the bundled version (a HACS update or the
user's own changes) a repair issue lets the user replace it. The files are compared the
way Home Assistant writes a blueprint (validated and dumped again), so re-importing it
from source_url is not a change.

Inputs that changed from one entity to several still accept a single entity id (the blueprint
turns it into a list), but the automation editor shows a single entity id in a multiple entity
selector as empty, so saving the automation there would drop it. The user's automation
configuration is never written by the integration: automations.yaml is only read, and a
repair lists the automations so the user can select the entity again in the editor.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from homeassistant.components.automation import EVENT_AUTOMATION_RELOADED
from homeassistant.components.blueprint import BLUEPRINT_SCHEMA, Blueprint
from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import TrackStates, async_track_state_change_filtered
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import yaml as yaml_util

from ..const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SOURCE = Path(__file__).parent.parent / "blueprints"
ISSUE_PREFIX = "blueprint_update_"
SINGLE_ENTITY_ISSUE = "blueprint_single_entity_inputs"
# inputs that took one entity in earlier versions and take several now
LIST_INPUTS = {"charger_control.yaml": ("charger_status", "power_sensor")}
# blueprints that are no longer used (new automations are made from other ones): another version of the file only raises its
# repair while an enabled automation uses it, so one that is switched off (or none) does not nag at every start
QUIET_UNUSED = ("charger_control.yaml",)
OUTDATED_KEY = "outdated_blueprints"  # hass.data[DOMAIN]: file name -> blueprint name, of the files that differ from the bundled ones
WATCH_KEY = "blueprint_watch"  # hass.data[DOMAIN]: the checks after the start and after a change of the automations are set up


def _normalized(text: str) -> str:
    """The blueprint as Home Assistant saves it when it is re-imported."""
    try:
        data = yaml_util.parse_yaml(text)
        return Blueprint(data, expected_domain="automation", schema=BLUEPRINT_SCHEMA).yaml()
    except HomeAssistantError:
        return text


def _target(hass: HomeAssistant) -> Path:
    return Path(hass.config.path("blueprints", "automation", DOMAIN))


def _issue_id(name: str) -> str:
    return f"{ISSUE_PREFIX}{Path(name).stem}"


def _outdated(hass: HomeAssistant) -> dict[str, str]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(OUTDATED_KEY, {})


def _automation_ids(path: str, blueprint_path: str) -> list[str | None]:
    """The ids of the automations in automations.yaml that use the blueprint (None for one without an id). Only reads the file."""
    if not os.path.isfile(path):
        return []
    try:
        automations = yaml_util.load_yaml(path)
    except HomeAssistantError as err:
        _LOGGER.debug("Could not read %s to see which automations use %s: %s", path, blueprint_path, err)
        return []
    found: list[str | None] = []
    for automation in automations if isinstance(automations, list) else []:
        blueprint = automation.get("use_blueprint") if isinstance(automation, dict) else None
        if isinstance(blueprint, dict) and blueprint.get("path") == blueprint_path:
            found.append(str(automation["id"]) if automation.get("id") is not None else None)
    return found


async def _async_in_use(hass: HomeAssistant, name: str) -> bool:
    """An automation that is not switched off uses the blueprint. Whatever is not known to be off counts as in use: an
    automation without an id, one that Home Assistant has not set up (yet), one that is unavailable."""
    ids = await hass.async_add_executor_job(_automation_ids, hass.config.path(AUTOMATION_CONFIG_PATH), f"{DOMAIN}/{name}")
    registry = er.async_get(hass)
    for automation_id in ids:
        entity_id = registry.async_get_entity_id("automation", "automation", automation_id) if automation_id is not None else None
        state = hass.states.get(entity_id) if entity_id else None
        if state is None or state.state != "off":
            return True
    return False


def _raise_update_issue(hass: HomeAssistant, name: str, title: str) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(name),
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="blueprint_update",
        translation_placeholders={"name": title, "path": f"blueprints/automation/{DOMAIN}/{name}"},
        data={"file": name},
    )


async def _async_check_quiet_updates(hass: HomeAssistant) -> None:
    """The repair of a blueprint that is no longer used: there while an enabled automation uses the other version of the file."""
    for name, title in list(_outdated(hass).items()):
        if name not in QUIET_UNUSED:
            continue
        if await _async_in_use(hass, name):
            _raise_update_issue(hass, name, title)
        else:
            ir.async_delete_issue(hass, DOMAIN, _issue_id(name))


def _single_entity_automations(path: str, inputs_by_path: dict[str, tuple[str, ...]]) -> list[str]:
    """Automations with a single entity id in a LIST_INPUTS input. Only reads the file.

    automations.yaml is the file the automation editor edits, so it holds the automations
    with the problem. The automation entities do not help: for a blueprint automation their
    raw_config is the substituted configuration, without use_blueprint and its inputs.
    """
    if not os.path.isfile(path):
        return []
    try:
        automations = yaml_util.load_yaml(path)
    except HomeAssistantError as err:
        _LOGGER.debug("Could not read %s to check the blueprint inputs: %s", path, err)
        return []
    found: list[str] = []
    for automation in automations if isinstance(automations, list) else []:
        blueprint = automation.get("use_blueprint") if isinstance(automation, dict) else None
        if not isinstance(blueprint, dict) or not isinstance(blueprint.get("input"), dict):
            continue
        inputs = blueprint["input"]
        if any(isinstance(inputs.get(key), str) and inputs[key] for key in inputs_by_path.get(blueprint.get("path"), ())):
            found.append(str(automation.get("alias") or automation.get("id") or blueprint["path"]))
    return found


async def _async_check_single_entity_inputs(hass: HomeAssistant) -> None:
    """Raise a repair for automations with a single entity id in a LIST_INPUTS input (read only)."""
    # while the old blueprint is installed (it differs from the bundled one) the input takes one entity
    outdated = _outdated(hass)
    inputs_by_path = {f"{DOMAIN}/{name}": keys for name, keys in LIST_INPUTS.items() if name not in outdated}
    found = (
        await hass.async_add_executor_job(_single_entity_automations, hass.config.path(AUTOMATION_CONFIG_PATH), inputs_by_path)
        if inputs_by_path
        else []
    )
    if not found:
        ir.async_delete_issue(hass, DOMAIN, SINGLE_ENTITY_ISSUE)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        SINGLE_ENTITY_ISSUE,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=SINGLE_ENTITY_ISSUE,
        translation_placeholders={"automations": "\n".join(f"- {name}" for name in sorted(found))},
    )


@callback
def _async_track_single_entity_inputs(hass: HomeAssistant) -> None:
    """Check once Home Assistant has started and after each automation reload (the editor saved)."""

    async def _check() -> None:
        await _async_check_quiet_updates(hass)
        await _async_check_single_entity_inputs(hass)

    async def _started(_hass: HomeAssistant) -> None:
        await _check()

    async def _reloaded(_event: Event) -> None:
        await _check()

    @callback
    def _switched(event: Event) -> None:
        """An automation was switched on or off, set up or removed (not a run: its attributes change then)."""
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if any(name in QUIET_UNUSED for name in _outdated(hass)) and (old is None or new is None or old.state != new.state):
            hass.async_create_task(_async_check_quiet_updates(hass), name="cjp_blueprint_quiet_updates")

    async_at_started(hass, _started)
    watch = hass.data.setdefault(DOMAIN, {})
    if not watch.get(WATCH_KEY):  # once: an entry that is set up again does not add the listeners again
        watch[WATCH_KEY] = True
        hass.bus.async_listen(EVENT_AUTOMATION_RELOADED, _reloaded)
        async_track_state_change_filtered(hass, TrackStates(False, set(), {"automation"}), _switched)


async def _async_reload(hass: HomeAssistant) -> None:
    # the blueprint integration caches the blueprints it has read, and automations that are
    # already set up still use the old version - reload them like Home Assistant does after
    # a re-import
    domain_blueprints = hass.data.get("blueprint", {}).get("automation")
    if domain_blueprints is not None:
        await domain_blueprints.async_reset_cache()
        if hass.services.has_service("automation", "reload"):
            await hass.services.async_call("automation", "reload", blocking=False)


async def async_install_blueprints(hass: HomeAssistant) -> None:
    target = _target(hass)

    def _install() -> tuple[list[str], list[str], dict[str, str]]:
        sources = sorted(SOURCE.glob("*.yaml"))
        installed: list[str] = []
        outdated: dict[str, str] = {}
        for source in sources:
            content = source.read_text(encoding="utf-8")
            destination = target / source.name
            if not destination.exists():
                target.mkdir(parents=True, exist_ok=True)
                destination.write_text(content, encoding="utf-8")
                installed.append(source.name)
                _LOGGER.info("Installed blueprint %s", destination)
            elif _normalized(destination.read_text(encoding="utf-8")) != _normalized(content):
                outdated[source.name] = yaml_util.parse_yaml(content)["blueprint"]["name"]
        return [source.name for source in sources], installed, outdated

    # earlier versions kept the digests of the installed files here
    await Store(hass, 1, f"{DOMAIN}.blueprints").async_remove()
    try:
        # the folder is listed in the executor too: scandir blocks the event loop
        names, installed, outdated = await hass.async_add_executor_job(_install)
    except (OSError, HomeAssistantError) as err:
        _LOGGER.error("Could not install the Cable Juice Planner blueprints: %s", err)
        return
    for name in names:
        if name not in outdated:
            ir.async_delete_issue(hass, DOMAIN, _issue_id(name))
    stored = _outdated(hass)
    stored.clear()
    stored.update(outdated)
    for name, title in outdated.items():
        if name not in QUIET_UNUSED:  # those wait for the start: the automations are not set up yet
            _raise_update_issue(hass, name, title)
    _async_track_single_entity_inputs(hass)
    if installed:
        await _async_reload(hass)


async def async_update_blueprint(hass: HomeAssistant, name: str) -> None:
    """Replace the installed blueprint with the bundled version (repair fix flow)."""
    source = SOURCE / name
    destination = _target(hass) / name

    def _update() -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")

    await hass.async_add_executor_job(_update)
    _LOGGER.info("Updated blueprint %s", destination)
    # before the reload: the check after it no longer takes the file for an old version
    _outdated(hass).pop(name, None)
    ir.async_delete_issue(hass, DOMAIN, _issue_id(name))
    await _async_reload(hass)
