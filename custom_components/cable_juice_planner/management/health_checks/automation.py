"""Health check of the automations made from the charger blueprints, and the listener to them."""
from __future__ import annotations

from homeassistant.core import Event, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from ..automation_inputs import LEGACY_BLUEPRINT_PATH, blueprint_automations
from .common import ISSUE_BLUEPRINT, NOTHING, _lines

# the states of an automation that are judged: on (in use), off (disabled)
AUTOMATION_STATES = ("on", "off")


class AutomationChecks:
    """The automations of the charger blueprints: seen on once, they must stay on."""

    @callback
    def _automation_reloaded(self, _event: Event) -> None:
        self._schedule()

    @callback
    def _automation_changed(self, event: Event) -> None:
        """A listed automation switched on or off. An attribute alone (last_triggered, every run of the charger automation)
        is no reason for a check: that would read automations.yaml on every decision change."""
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if old is not None and new is not None and old.state == new.state:
            return
        self._schedule()

    async def _async_check_blueprint(self) -> None:
        """The automations made from the charger blueprints. Seen on once: then a disabled or deleted one is a repair.

        The earlier blueprint (charger and car in one automation) is judged as one group: it is fine while any automation of the
        car's sensors is on, also one of the new blueprints (the user moved on). The charger blueprint and the car blueprint are
        judged each on its own action sensor: once the automation of a sensor has been seen on, it must stay on, whatever the
        automation of the other sensor does. An automation of the earlier blueprint that is on does both jobs, so it satisfies
        every sensor (a simplification for a car with several chargers: it did its default charger's).

        automations.yaml is read in the executor. An automation that can't be found in the entity registry or has no state yet
        is not judged: it holds back only the group it belongs to (the earlier group is held back by any of them, a sensor's
        also by the earlier group), and a group that can't be judged leaves the repair as it is. So does a file that can't be
        read. A sensor that is not the car's or its chargers' any more is forgotten, and its repair goes with it."""
        sensors = [self._action_sensor, *self._charger_action_sensors()]
        items = await self.hass.async_add_executor_job(blueprint_automations, self._automations_path, *sensors)
        if self._stopped or items is None:
            return
        registry = er.async_get(self.hass)
        found: set[str] = set()
        unclear: set[str | None] = set()
        # per judged group: the legacy one (None) and each action sensor of the new blueprints
        active: set[str | None] = set()
        disabled: dict[str | None, list[str]] = {}
        for automation_id, sensor, blueprint in items:
            group = None if blueprint == LEGACY_BLUEPRINT_PATH else sensor
            entity_id = registry.async_get_entity_id("automation", "automation", automation_id)
            if entity_id is None:
                unclear.add(group)
                continue
            found.add(entity_id)
            entry = registry.async_get(entity_id)
            state = self.hass.states.get(entity_id)
            if entry is not None and entry.disabled_by:
                # disabled in the entity registry: it has no state at all, and it is off
                disabled.setdefault(group, []).append(str(entry.name or entry.original_name or entity_id))
            elif state is None or state.state not in AUTOMATION_STATES:
                unclear.add(group)
            elif state.state == "on":
                active.add(group)
            else:
                disabled.setdefault(group, []).append(str(state.attributes.get("friendly_name") or entity_id))
        self._watch_automations(found)
        changed = False
        if None in active and not self._data["blueprint_seen"]:
            self._data["blueprint_seen"] = True
            changed = True
        # the sensors that are not the car's or its chargers' any more are forgotten
        seen = [sensor for sensor in self._data["blueprint_seen_sensors"] if sensor in sensors]
        dropped = len(seen) != len(self._data["blueprint_seen_sensors"])
        for sensor in sorted(active - {None}):
            if sensor not in seen:
                seen.append(sensor)
        if seen != self._data["blueprint_seen_sensors"]:
            self._data["blueprint_seen_sensors"] = seen
            changed = True
        if changed:
            self._save()
        # the groups that have lost their automation, each with whether it can be judged now
        lost: list[tuple[str | None, bool]] = []
        if self._data["blueprint_seen"] and not active:
            # any automation that can't be judged may be on: it would be the one that is missing
            lost.append((None, not unclear))
        for sensor in seen:
            # the earlier blueprint's automation does both jobs, so it satisfies every sensor
            if sensor not in active and None not in active:
                lost.append((sensor, sensor not in unclear and None not in unclear))
        judged = [group for group, clear in lost if clear]
        if judged:
            # the disabled ones by name; a group with none (deleted from automations.yaml) by its action sensor and a dash, so a
            # deleted automation is not hidden by a disabled one of another group
            # the earlier blueprint's group (None) is only named when it is the only one lost: it is never forgotten, so after a
            # move to the new automations it would be named besides them
            names = [
                name for group in judged
                for name in (disabled.get(group) or ([] if group is None and len(judged) > 1 else [f"{group or self._action_sensor} {NOTHING}"]))
            ]
            self._set_issue(ISSUE_BLUEPRINT, True, {"automations": _lines(names)})
        elif dropped or (active and not lost):
            # a sensor that is not the car's or its chargers' any more is not judged: its repair goes with it (the repair of
            # a group that can't be judged now is raised again when it is)
            self._set_issue(ISSUE_BLUEPRINT, False, {})

    @callback
    def _watch_automations(self, entity_ids: set[str]) -> None:
        """Listen to the automation entities of the file: a change of one of them checks again. Resubscribed when the set changes."""
        found = frozenset(entity_ids)
        if self._stopped or found == self._automation_entities:
            return
        self._drop_automation_listener()
        self._automation_entities = found
        if found:
            self._automation_unsub = async_track_state_change_event(self.hass, sorted(found), self._automation_changed)

    @callback
    def _drop_automation_listener(self) -> None:
        if self._automation_unsub is not None:
            self._automation_unsub()
            self._automation_unsub = None
        self._automation_entities = frozenset()
