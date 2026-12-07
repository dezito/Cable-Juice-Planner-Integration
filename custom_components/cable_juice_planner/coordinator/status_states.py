"""The charger's status as CJP reads it: the states the user gave the charger blueprint count as charging or done too.

Every status value that enters CJP (the snapshot, the history buffers, the state change of the status entity, the recorder's
history, the repairs and the load balancing) goes through canonical_status(), so the engine and the rest only know the built in
states (const/base.py). The built in states always apply; the blueprint can only add states (management/automation_inputs.py
status_aliases). The file with the automations is only read, in the executor.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.automation import EVENT_AUTOMATION_RELOADED
from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.core import Event, callback
from homeassistant.helpers import issue_registry as ir

from ..charger_unit import car_automation_issue_id, current_charger_id, duplicated_charger_sensor, old_blueprint_issue_id
from ..const import CONF_CHARGERS, DOMAIN, normalize_state
from ..management.automation_inputs import ACTION_INPUT, AMPS_INPUTS, CHARGER_INPUTS, LIMIT_INPUTS, automations_using_blueprint, has_steps, status_aliases
from ..management.blueprint_recipe import build_recipe, legacy_automations, recipe_name, write_recipe

_LOGGER = logging.getLogger(__name__)


class CoordinatorStatusStates:
    """The extra charging and done states of the charger blueprint for the status entity."""

    def _init_status_states(self) -> None:
        self.status_aliases: dict[str, str] = {}
        # whether the charger automation has steps that set the car's charge limit (None: no automation found, not known);
        # read with the states, passed to the engine in the snapshot (the departure notice at plug-in)
        self.car_limit_steps: bool | None = None
        # the same for steps that set the charging current: without them there is no wait before a solar stop
        self.charger_amps_steps: bool | None = None

    def canonical_status(self, value: Any) -> Any:
        """The status as CJP reads it: a state the blueprint gave as charging or done is the built in one, anything else is
        returned as it is (also a value that is no text)."""
        if not self.status_aliases or not isinstance(value, str):
            return value
        return self.status_aliases.get(normalize_state(value), value)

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
        and a file that cannot be read leaves the repair as it is."""
        issue_id = old_blueprint_issue_id(self.entry.entry_id)
        found = await self.hass.async_add_executor_job(legacy_automations, self.hass.config.path(AUTOMATION_CONFIG_PATH))
        if found is None:
            return
        car_sensor, charger_sensors = f"sensor.{self.object_prefix}_charger_action", tuple(self.charger_action_sensors)
        mine = [automation for automation in found if automation["use_blueprint"]["input"].get(ACTION_INPUT) in (car_sensor, *charger_sensors)]
        charger = self.hass.config_entries.async_get_entry(current_charger_id(self.entry) or "")
        recipe = build_recipe(
            mine, car_sensor=car_sensor, car_title=self.entry.title, charger_sensor=self.charger_action_sensor,
            charger_title=charger.title if charger is not None else "", charger_sensors=charger_sensors,
        )
        if not recipe.text:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        name = recipe_name(self.prefix)
        try:
            await self.hass.async_add_executor_job(write_recipe, self.hass.config.path(name), recipe.text)
        except OSError as err:
            _LOGGER.warning("Could not write %s with the setup for the new blueprints: %s", name, err)
            return
        names = "\n".join(f"- {automation.get('alias') or automation.get('id') or '?'}" for automation in mine)
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key="old_blueprint_in_use",
            translation_placeholders={"car": self.entry.title, "automations": names, "file": name},
        )

    async def _async_load_status_aliases(self) -> bool:
        """Read the automations and keep the states of the blueprint. True when they changed."""
        await self._async_check_charger_commands()
        await self._async_check_old_blueprint()
        status_entity = self.config["charger"]["entity_ids"]["status_entity_id"]
        found = await self.hass.async_add_executor_job(
            automations_using_blueprint, self.hass.config.path(AUTOMATION_CONFIG_PATH), f"sensor.{self.object_prefix}_charger_action",
            self.charger_action_sensor,
        )
        # before the comparison below: a reload that only changes these steps is kept too
        self.car_limit_steps = has_steps(found, *LIMIT_INPUTS)
        self.charger_amps_steps = has_steps(found, *AMPS_INPUTS)
        aliases: dict[str, str] = status_aliases(found, status_entity) if status_entity else {}
        if aliases == self.status_aliases:
            return False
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
