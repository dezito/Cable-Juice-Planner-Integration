"""The charger's status as CJP reads it: the states the user gave the charger blueprint count as charging or done too.

Every status value that enters CJP (the snapshot, the history buffers, the state change of the status entity, the recorder's
history, the repairs and the load balancing) goes through canonical_status(), so the engine and the rest only know the built in
states (const/base.py). The built in states always apply; the blueprint can only add states (management/automation_inputs.py
status_aliases). The file with the automations is only read, in the executor.
"""
from __future__ import annotations

import logging
from functools import partial
from typing import Any

from homeassistant.components.automation import EVENT_AUTOMATION_RELOADED
from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from ..charger_unit import CAR_CANNOT_START, candidate_cars, car_automation_issue_id, duplicated_charger_sensor, old_blueprint_issue_id
from ..const import AI_UPGRADE_URL, CONF_CHARGER_NUMBER, CONF_CHARGERS, CONF_DEFAULT_CHARGER, CONF_ENTITY_PREFIX, DOMAIN, normalize_prefix, normalize_state, object_prefix
from ..management.automation_inputs import (
    ACTION_INPUT, AMPS_INPUTS, CAR_BLUEPRINT_PATH, CHARGER_INPUTS, LIMIT_INPUTS, PLATFORM_STATUS_ALIASES, automations_using_blueprint,
    blueprint_inputs_of, has_steps, status_aliases,
)
from ..management.blueprint_recipe import build_recipe, legacy_automations, recipe_name, remove_recipe, write_recipe

_LOGGER = logging.getLogger(__name__)


class CoordinatorStatusStates:
    """The extra charging and done states of the charger blueprint for the status entity."""

    def _init_status_states(self) -> None:
        self.status_aliases: dict[str, str] = {}
        # the states of the charger blueprint alone (the lists the user gave): they win over the integration's own states
        self.blueprint_status_aliases: dict[str, str] = {}
        # whether the charger automation has steps that set the car's charge limit (None: no automation found, not known);
        # read with the states, passed to the engine in the snapshot (the departure notice at plug-in)
        self.car_limit_steps: bool | None = None
        # the same for steps that set the charging current: without them there is no wait before a solar stop
        self.charger_amps_steps: bool | None = None

    def _platform_status_aliases(self, status_entity_id: str) -> dict[str, str]:
        """The states of the status entity's integration that CJP reads as built-in ones (management/automation_inputs.py)."""
        if not status_entity_id:
            return {}
        entry = er.async_get(self.hass).async_get(status_entity_id)
        return dict(PLATFORM_STATUS_ALIASES.get(entry.platform, {})) if entry is not None else {}

    def canonical_status(self, value: Any) -> Any:
        """The status as CJP reads it: a state the blueprint gave as charging or done is the built in one, anything else is
        returned as it is (also a value that is no text)."""
        if not self.status_aliases or not isinstance(value, str):
            return value
        return self.status_aliases.get(normalize_state(value), value)

    def canonical_status_for(self, entity_id: str, value: Any) -> Any:
        """The status of any charger's status entity as CJP reads it: its integration's own states (the entity registry's
        platform), then the blueprint's lists, which win. canonical_status is the same for this coordinator's own entity."""
        if not isinstance(value, str):
            return value
        aliases = {**self._platform_status_aliases(entity_id), **self.blueprint_status_aliases} if entity_id else self.status_aliases
        return aliases.get(normalize_state(value), value)

    def _canonical_state(self, entity_id: str, value: Any) -> Any:
        """The state of an entity as CJP reads it: only the charger's status entity is changed (canonical_status)."""
        if entity_id and entity_id == self.config["charger"]["entity_ids"]["status_entity_id"]:
            return self.canonical_status(value)
        return value

    async def _async_check_charger_commands(self) -> None:
        """A repair while the charger steps in the automation of the car's own sensor are wrong or double.

        Wrong: the car has several chargers, so its sensor follows the charger it is on, and the steps would command one
        charger with the decision for another. Double: a car with several chargers uses this car's charger too, and the
        automation of the charger's own sensor commands it as well.
        """
        issue_id = car_automation_issue_id(self.entry.entry_id)
        sensor = f"sensor.{self.object_prefix}_charger_action"
        path = self.hass.config.path(AUTOMATION_CONFIG_PATH)

        async def _has_charger_steps(action_sensor: str) -> bool:
            found = await self.hass.async_add_executor_job(automations_using_blueprint, path, action_sensor)
            return has_steps(found, *CHARGER_INPUTS)

        several = len(self.entry.data.get(CONF_CHARGERS) or []) > 1
        shared = duplicated_charger_sensor(self.hass, self.entry)
        key = ""
        if (several or shared) and await _has_charger_steps(sensor):
            if several:
                key, sensors = "car_automation_commands_charger", ", ".join(self.charger_action_sensors)
            elif await _has_charger_steps(shared):
                key, sensors = "car_automation_duplicates_charger", shared
        if not key:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.ERROR, translation_key=key,
            translation_placeholders={"car": self.entry.title, "sensor": sensor, "sensors": sensors},
        )

    async def _async_check_old_blueprint(self) -> None:
        """A repair while an automation of the earlier blueprint (charger and car in one automation) commands the car or its charger.

        The setup of those automations split in the charger blueprint and the car blueprint is written to a file in the config
        folder, for the user to paste into new automations. automations.yaml is only read, never written (Home Assistant owns it),
        and a file that cannot be read leaves the repair as it is. A charger several cars use has its automation in the file of one
        of them (the lowest entry id), made from the earlier automations of all of them."""
        issue_id = old_blueprint_issue_id(self.entry.entry_id)
        found = await self.hass.async_add_executor_job(legacy_automations, self.hass.config.path(AUTOMATION_CONFIG_PATH))
        if found is None:
            return
        car_sensor, charger_sensors = f"sensor.{self.object_prefix}_charger_action", tuple(self.charger_action_sensors)
        # the charger the car is made for is its default one: that is the hardware its earlier steps commanded
        default = self.hass.config_entries.async_get_entry(self.entry.data.get(CONF_DEFAULT_CHARGER) or "")
        charger_sensor = f"sensor.cjp_charger_{default.data.get(CONF_CHARGER_NUMBER)}_charger_action" if default is not None else ""
        # the cars with this charger as their default one: what their earlier automations did to a charger they did to this one.
        # From the entries, not from the cars that are loaded: the owner of the charger's file must see every car's automation
        others = [
            car for car in candidate_cars(self.hass, default.entry_id)
            if default is not None and car.entry_id != self.entry.entry_id and car.data.get(CONF_DEFAULT_CHARGER) == default.entry_id
        ] if default is not None else []
        other_sensors = tuple(f"sensor.{object_prefix(normalize_prefix(car.data.get(CONF_ENTITY_PREFIX)))}_charger_action" for car in others)
        owned, owners = self._charger_owners(found, default, others, other_sensors)
        # the repair is for what this car's own sensor and its chargers' sensors still have; the other cars' automations only
        # add to the charger's automation
        mine = [automation for automation in found if automation["use_blueprint"]["input"].get(ACTION_INPUT) in (car_sensor, *charger_sensors)]
        recipe = await self.hass.async_add_executor_job(
            partial(
                build_recipe, found, car_sensor=car_sensor, car_title=self.entry.title, charger_sensor=charger_sensor,
                charger_title=default.title if default is not None else "", charger_sensors=charger_sensors, other_car_sensors=other_sensors,
                owned=owned, owners=owners,
            )
        )
        name = recipe_name(self.prefix)
        file = self.hass.config.path(name)
        if not mine or not recipe.text:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            await self.hass.async_add_executor_job(remove_recipe, file)
            return
        try:
            await self.hass.async_add_executor_job(write_recipe, file, recipe.text)
        except OSError as err:
            _LOGGER.warning("Could not write %s with the setup for the new blueprints: %s", name, err)
            return
        names = "\n".join(f"- {automation.get('alias') or automation.get('id') or '?'}" for automation in mine)
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key="old_blueprint_in_use",
            translation_placeholders={"car": self.entry.title, "automations": names, "file": name, "ai_upgrade_url": AI_UPGRADE_URL},
        )

    def _charger_owners(
        self, found: list[dict], default: ConfigEntry | None, others: list[ConfigEntry], other_sensors: tuple[str, ...]
    ) -> tuple[frozenset[str], dict[str, str]]:
        """Whose file has the automation of each charger: the charger sensors this car owns, and the title of the owner of the others.

        An automation of a charger's own sensor is in the file of every car that can use the charger: the lowest entry id has the
        charger's. For the default charger it is the lowest of the cars that have it as their default and an automation of their own
        (or all of them, when the charger's own sensor has one). The same test for every car, so exactly one file has the charger's."""
        used = {automation["use_blueprint"]["input"].get(ACTION_INPUT) for automation in found}
        ids = dict.fromkeys([*(self.entry.data.get(CONF_CHARGERS) or []), *([default.entry_id] if default is not None else [])])
        owned: set[str] = set()
        owners: dict[str, str] = {}
        for charger_id in ids:
            charger = self.hass.config_entries.async_get_entry(charger_id)
            if charger is None:
                continue
            sensor = f"sensor.cjp_charger_{charger.data.get(CONF_CHARGER_NUMBER)}_charger_action"
            if sensor in used:
                # every car that has the charger in its chargers has the automation of the charger's sensor in its file
                eligible = [car for car in candidate_cars(self.hass, charger_id) if charger_id in (car.data.get(CONF_CHARGERS) or [])]
                # a car that cannot set up writes no file: it does not own the charger's block (while it loads it still does)
                eligible = [car for car in eligible if car.state not in CAR_CANNOT_START]
            elif default is not None and charger_id == default.entry_id:
                own_sensor = f"sensor.{self.object_prefix}_charger_action"
                eligible = [
                    car for car, car_sensor in zip([self.entry, *others], [own_sensor, *other_sensors], strict=True)
                    if car_sensor in used and car.state not in CAR_CANNOT_START
                ]
            else:
                continue
            owner = min(eligible, key=lambda car: car.entry_id, default=None)
            if owner is None:
                continue
            if owner.entry_id == self.entry.entry_id:
                owned.add(sensor)
            else:
                owners[sensor] = owner.title
        return frozenset(owned), owners

    async def _async_load_status_aliases(self) -> bool:
        """Read the automations and keep the states of the blueprint. True when they changed."""
        await self._async_check_charger_commands()
        try:
            await self._async_check_old_blueprint()
        except Exception:  # noqa: BLE001 - a repair that fails must not keep the states of the blueprint from being read
            _LOGGER.debug("Could not check for the earlier blueprint", exc_info=True)
        status_entity = self.config["charger"]["entity_ids"]["status_entity_id"]
        with_paths = await self.hass.async_add_executor_job(
            blueprint_inputs_of, self.hass.config.path(AUTOMATION_CONFIG_PATH), f"sensor.{self.object_prefix}_charger_action",
            self.charger_action_sensor,
        )
        found = [inputs for _, inputs in with_paths]
        # only the car blueprint on the car's own sensor: on the charger's sensor it is a mistake that must not count here
        car_found = [
            inputs for blueprint, inputs in with_paths
            if blueprint == CAR_BLUEPRINT_PATH and inputs.get("action_sensor") == f"sensor.{self.object_prefix}_charger_action"
        ]
        # before the comparison below: a reload that only changes these steps is kept too
        self.car_limit_steps = has_steps(found, *LIMIT_INPUTS)
        self.charger_amps_steps = has_steps(found, *AMPS_INPUTS)
        # the states of the integration of the status entity (the entity registry's platform) come first; the blueprint's own lists
        # win over them, and what the blueprint lists is the user's choice
        platform = self._platform_status_aliases(status_entity)
        blueprint = status_aliases(found, status_entity, car_found) if status_entity else {}
        aliases: dict[str, str] = {**platform, **blueprint} if status_entity else {}
        if aliases == self.status_aliases and blueprint == self.blueprint_status_aliases:
            return False
        self.blueprint_status_aliases = blueprint
        self.status_aliases = aliases
        # the rows already in the history buffer take the added states too (a state taken away is read as before until the
        # rows age out: the original value is not kept)
        rows = self._buffers.get(status_entity)
        if rows:
            self._buffers[status_entity] = [(moment, self.canonical_status(value)) for moment, value in rows]
        if aliases:
            _LOGGER.info("The charger blueprint adds states for %s: %s", status_entity, aliases)
        return True

    def _start_status_aliases(self) -> None:
        """Read them again each time the automations are reloaded (the editor saves them); the first read is made in async_setup."""

        async def _reload() -> None:
            try:
                if await self._async_load_status_aliases() and self.started:
                    await self.async_run_job("recalculate", include_forecast=True)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Could not read the states of the charger blueprint", exc_info=True)

        @callback
        def _on_reloaded(_event: Event) -> None:
            self._background(_reload(), "status_aliases")

        self._unsubs.append(self.hass.bus.async_listen(EVENT_AUTOMATION_RELOADED, _on_reloaded))
