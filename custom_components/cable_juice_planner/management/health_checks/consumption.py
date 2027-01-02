"""Health checks of the house consumption: a sensor that stands still, a charger it does not include, and a circuit set to 0 A."""
from __future__ import annotations

import datetime
import math
from typing import Any

from homeassistant.core import Event, callback
from homeassistant.helpers import issue_registry as ir

from ...const import DOMAIN, ENTITY_UNAVAILABLE_STATES
from ..value_checks import number_text
from .common import ISSUE_CHARGER_OUTSIDE_METER, ISSUE_CIRCUIT_ZERO, ISSUE_CONSUMPTION_FROZEN, NOTHING, _local, _parse, _utcnow

# the house consumption sensor that has shown the same value this long (its last_changed) is a repair: the plan reads it for the
# house, so a stuck sensor makes the plan wrong. Only that sensor: the solar, battery flow and charger power sensors are 0 for hours
FROZEN_AFTER = datetime.timedelta(hours=6)
# the startup grace of consumption_frozen: for this long after the start nothing is deleted or replaced, and the state listener
# ignores the house sensor (a template can show 0 while Home Assistant starts). It ends at the first check, at or after this time
# from the start, that reads a number (or that finds no sensor configured, or another one)
CONSUMPTION_GRACE = datetime.timedelta(minutes=30)


def _state_number(text: Any) -> float | None:
    """A state as a finite number, or None: unavailable, unknown, text, nan and inf are no value to judge."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _frozen_since(stored: dict[str, Any], last_changed: datetime.datetime) -> datetime.datetime:
    """The start of the frozen value: the stored one, unless the sensor's last_changed is older (then that one)."""
    kept = _parse(stored["since"])
    return last_changed if kept is None else min(last_changed, kept)


def _stored_consumption(stored: Any) -> dict[str, Any] | None:
    """The frozen house consumption sensor kept in the store (entity, value, since as an ISO time), or None when it is missing or
    unreadable. A since that can't be read is kept as None: the check then uses the sensor's last_changed instead."""
    if not isinstance(stored, dict):
        return None
    entity, value = stored.get("entity"), stored.get("value")
    if not isinstance(entity, str) or not entity or not isinstance(value, str) or _state_number(value) is None:
        return None
    since = stored.get("since")
    return {"entity": entity, "value": value, "since": since if _parse(since) is not None else None}


class ConsumptionChecks:
    """The house consumption sensor, the charger it includes, and the circuit set to 0 A on a stop."""

    @callback
    def _consumption_changed(self, event: Event) -> None:
        """The house sensor went from one number to another after the startup grace: the next check decides about it, so that a
        value that goes away and comes back between two checks is seen too. Unavailable or text on either side is no answer, so
        it is not counted. During the grace nothing is counted (see _consumption_grace_over)."""
        if not self._consumption_over:
            return
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if old is None or new is None:
            return
        before, after = _state_number(old.state), _state_number(new.state)
        if before is None or after is None or before == after:
            return
        self._consumption_moved = True

    def _raised_entity(self) -> str | None:
        """The house sensor that the open consumption repair names (its placeholder), or None when there is no repair or it names none."""
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, f"{self.entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}")
        entity = (issue.translation_placeholders or {}).get("entity") if issue is not None else None
        return entity if isinstance(entity, str) and entity else None

    def _consumption_grace_over(self) -> bool:
        """Whether the startup grace of the house sensor is over. It is over from the first check that is at or after CONSUMPTION_GRACE
        from the start (a check that reads a number, or that finds no sensor configured, or another one), and it stays over."""
        if not self._consumption_over and self._started_at is not None and _utcnow() - self._started_at >= CONSUMPTION_GRACE:
            self._consumption_over = True
        return self._consumption_over

    def _check_consumption_frozen(self) -> None:
        """The house consumption sensor that has shown the same value for FROZEN_AFTER or longer (its last_changed): the plan reads
        it for the house, so a stuck one makes the plan wrong. The frozen value and the time it started are kept in the store: a
        restart resets last_changed, so the repair stays until the value changes.

        During the startup grace (CONSUMPTION_GRACE from the start) nothing is deleted, the stored value and time are not replaced,
        no baseline is taken from a lost store, and the listener counts nothing. An open repair is shown again from its stored
        value (async_create_issue keeps its Ignore); a new repair is raised by the six hours only when no repair is open.

        After the grace a positive answer deletes the repair: a number other than the stored one, the sensor no longer configured,
        another sensor configured, a repair that names another sensor while the stored value is lost, or the listener saw the sensor
        go to another number since the last check. Unavailable, unknown or text keeps the repair as it is. A lost (or unreadable)
        stored value is taken from the first check after the grace that reads a number, when a repair names this sensor, or else
        once the value has been the same for FROZEN_AFTER."""
        entity = self._consumption_entity
        stored = self._data["consumption_frozen"]
        exists = self._issue_raised(ISSUE_CONSUMPTION_FROZEN)
        raised = self._raised_entity()
        if not entity or (stored is not None and stored["entity"] != entity) or (stored is None and raised not in (None, entity)):
            # a positive answer (no house sensor, another one, or a repair that names another one): only after the grace
            if not self._consumption_grace_over():
                return
            self._clear_consumption()
            if not entity:
                return
            stored, exists, raised = None, False, None
        state = self.hass.states.get(entity)
        if state is None or state.state in ENTITY_UNAVAILABLE_STATES:
            return  # not judged now: the repair stays as it is
        value = _state_number(state.state)
        if value is None:
            return  # a text state is no value to judge: the repair stays as it is
        grace = not self._consumption_grace_over()
        now = _utcnow()
        last_changed = state.last_changed
        moved, self._consumption_moved = self._consumption_moved, False
        if stored is not None:
            since = _frozen_since(stored, last_changed)
            differs = value != _state_number(stored["value"])
            if grace:
                # shown from the stored value and time, which are not replaced; a repair that is not open is raised by the six hours only
                if exists or (not differs and now - since >= FROZEN_AFTER):
                    self._set_issue(ISSUE_CONSUMPTION_FROZEN, True, self._consumption_placeholders(state, since, stored["value"]))
                return
            if moved or differs:
                # the value changed, also when it went away and came back between two checks: the frozen start is gone
                self._clear_consumption()
                return
            # the same value: still frozen. The stored start is kept, unless the sensor's last_changed is older (then that one)
            if stored["since"] != since.isoformat():
                self._store_consumption(entity, state, since)
            self._set_issue(ISSUE_CONSUMPTION_FROZEN, True, self._consumption_placeholders(state, since))
            return
        # no stored value: never stored, or lost or unreadable
        if grace:
            # no baseline during the grace: an open repair is kept as it is, and a new one is raised only by the six hours
            if not exists and now - last_changed >= FROZEN_AFTER:
                self._store_and_raise(entity, state, last_changed)
            return
        if raised != entity and now - last_changed < FROZEN_AFTER:
            # not named after this sensor, or without placeholders (a restart loads a repair without them): not before the six hours
            return
        # a repair that names this sensor while its stored value is lost: the value now is the baseline. A value that has been the
        # same for FROZEN_AFTER is raised and kept the same way
        self._store_and_raise(entity, state, last_changed)

    def _check_circuit_zero(self) -> None:
        """The option close_circuit_on_stop is on: every stop sets the circuit limit to 0 A, which is only right while the charger
        is alone on its circuit. CJP cannot see a charger that was added later and is not linked, so the repair stays while the
        option is on (Ignore keeps it quiet). The option turned off is the positive answer."""
        self._set_issue(ISSUE_CIRCUIT_ZERO, self._close_circuit_on_stop, {})

    def _check_charger_meter(self) -> None:
        """The house consumption that looks not to include this car's charger (engine/energy/meter_check.py). The option set to
        "on its own meter" is a positive answer and removes the repair; so do no house sensor or no charger power sensor (nothing
        is subtracted then) and the engine's verdict that the house includes it. No verdict yet, or one that can't tell, leaves
        the repair as it is. Another house sensor does not remove it: the stored hours are not reset, so the next verdict would
        raise it again at once (and reset an Ignore); a True updates the sensor it names instead."""
        if not self._charger_in_house_meter or not self._consumption_entity or not self._own_charger_power:
            self._set_issue(ISSUE_CHARGER_OUTSIDE_METER, False, {})
            return
        verdict = self._meter_verdict
        if verdict is None or verdict.get("verdict") is None:
            return
        if verdict["verdict"] is True:
            self._set_issue(
                ISSUE_CHARGER_OUTSIDE_METER,
                True,
                {
                    "hours": str(verdict.get("hours", "")),
                    "days": str(verdict.get("days", "")),
                    "share": str(verdict.get("share", "")),
                    "entity": self._consumption_entity or NOTHING,
                },
            )
        else:
            self._set_issue(ISSUE_CHARGER_OUTSIDE_METER, False, {})

    def _store_and_raise(self, entity: str, state: Any, since: datetime.datetime) -> None:
        self._store_consumption(entity, state, since)
        self._set_issue(ISSUE_CONSUMPTION_FROZEN, True, self._consumption_placeholders(state, since))

    def _clear_consumption(self) -> None:
        """A positive answer: the frozen value is no longer kept, and its repair goes."""
        if self._data["consumption_frozen"] is not None:
            self._data["consumption_frozen"] = None
            self._save()
        self._set_issue(ISSUE_CONSUMPTION_FROZEN, False, {})

    def _store_consumption(self, entity: str, state: Any, since: datetime.datetime) -> None:
        self._data["consumption_frozen"] = {"entity": entity, "value": state.state, "since": since.isoformat()}
        self._save()

    def _consumption_placeholders(self, state: Any, since: datetime.datetime, value: str | None = None) -> dict[str, str]:
        """The repair's texts. value: the stored value, shown instead of the sensor's current state (the repair of a stored value)."""
        unit = str(state.attributes.get("unit_of_measurement") or "")
        shown = number_text(float(state.state if value is None else value), self._language())
        return {"entity": str(state.entity_id), "value": f"{shown} {unit}".strip(), "since": _local(since)}
