"""The phase meter check: do the phase sensors show what each charger draws? Its repairs are information only."""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import Event, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..engine.energy.phase_meter_watch import EVAL_AFTER_S, NOT_SEEN, SEEN
from ..utils.helpers import float_or_none
from .common import _reported

if TYPE_CHECKING:
    from ..coordinator import CJPCoordinator

# the car's repairs from the phase meter check (engine/energy/phase_meter_watch.py), one per car's charger. Information only:
# the option is never changed. MISSING: the option says the phase sensors include the charger, but they do not show its steps
# (the house is counted too low). EXTRA: the option says they do not, but they show its steps (the house is counted too high)
ISSUE_PHASE_METER_MISSING = "phase_meter_charger_missing"
ISSUE_PHASE_METER_EXTRA = "phase_meter_charger_extra"


def phase_meter_issue_id(entry_id: str, issue: str) -> str:
    return f"{entry_id}_{issue}"


class SitePhaseMeter:
    """Samples the chargers and the phase sensors, judges the charger steps and sets or clears the car's repair."""

    # ------------------------------------------------------------------ #
    # The phase meter check (engine/energy/phase_meter_watch.py): samples only in the callbacks, the judgement a few
    # seconds after a charger step, never in the load balancing. Information only: the option and the limits stay.
    # ------------------------------------------------------------------ #

    def _member_power_entities(self) -> set[str]:
        return {self._power_entity(coordinator) for coordinator in self.members.values()} - {""}

    def _meter_maskers(self) -> list[str]:
        """Solar and home battery power sensors of the members: their changes can hide a charger step."""
        entities: set[str] = set()
        for coordinator in self.members.values():
            solar = (coordinator.config.get("solar") or {}).get("entity_ids") or {}
            home = (coordinator.config.get("home") or {}).get("entity_ids") or {}
            entities.update(entity for entity in (solar.get("production_entity_id"), home.get("powerwall_watt_flow_entity_id")) if entity)
        return sorted(entities)

    def _track_meter(self) -> None:
        if self._meter_unsub is not None:
            self._meter_unsub()
            self._meter_unsub = None
        if not self.has_phase_sensors or not self._member_power_entities():
            return
        entities = {*self._member_power_entities(), *self._meter_maskers(), *self.phase_entities}
        self._meter_unsub = async_track_state_change_event(self.hass, sorted(entities - {""}), self._meter_sample)

    def _phase_amps(self, voltage: float) -> tuple[float, float, float] | None:
        """The three phase currents (A) with their sign: a sensor that reports an export as a negative value keeps it, so a
        current that turns from export into import is a change of its full size. A sensor that never shows a negative value
        reads |current| (the watch then treats it as unsigned)."""
        values: list[float] = []
        for entity_id in self.phase_entities:
            magnitude = self._amps(entity_id, voltage)
            if magnitude is None:
                return None
            state = self.hass.states.get(entity_id)
            raw = float_or_none(state.state) if state is not None else None
            values.append(-magnitude if raw is not None and raw < 0 else magnitude)
        return (values[0], values[1], values[2])

    @callback
    def _meter_sample(self, event: Event) -> None:
        entity_id = event.data.get("entity_id") or ""
        now = dt_util.utcnow()
        if entity_id in self.phase_entities:
            if (amps := self._phase_amps(self._voltage())) is not None:
                self._meter_watch.sample_phases(now, amps)
            else:
                self._meter_watch.forget_phases()  # an unreadable value: the readings before it are no basis for a step
            return
        role = "charger" if entity_id in self._member_power_entities() else "masker"
        # a home battery or solar keeps its sign (charging and discharging are different changes of the house's current); a charger is a load
        watt = self._watt(entity_id) if role == "charger" else self._signed_watt(entity_id)
        if watt is None:
            return
        if self._meter_watch.sample_power(entity_id, now, watt, role):
            self._schedule_meter_evaluation()

    @callback
    def _schedule_meter_evaluation(self, delay: float | None = None) -> None:
        """One timer; it runs when the next step is due (a full period after the first step, or the given delay)."""
        if self._meter_timer is not None:
            return

        @callback
        def _run(_now) -> None:
            self._meter_timer = None
            self._meter_evaluate()

        self._meter_timer = async_call_later(self.hass, EVAL_AFTER_S + 1 if delay is None else delay, _run)

    @callback
    def _meter_evaluate(self) -> None:
        """Judges the charger steps that are due (each one once) and sets or clears the car's repair."""
        now = dt_util.utcnow()
        voltage = self._voltage()
        phases_now = None if self.islanded() else self._phase_amps(voltage)
        phases_reported = tuple(_reported(self.hass.states.get(entity_id)) for entity_id in self.phase_entities)
        maskers = self._meter_maskers()
        masker_watts = [self._signed_watt(entity_id) for entity_id in maskers]
        maskers_readable = all(watt is not None for watt in masker_watts)
        maskers_reported = tuple(_reported(self.hass.states.get(entity_id)) for entity_id in maskers)
        for step in self._meter_watch.due(now):
            self._meter_watch.judge(
                step, now, voltage, phases_now, phases_reported, self._watt(step.entity),
                _reported(self.hass.states.get(step.entity)), maskers_readable=maskers_readable,
                maskers_configured=bool(maskers), maskers_reported=maskers_reported,
                maskers_now=tuple(watt for watt in masker_watts if watt is not None),
            )
            if (coordinator := self._member_by_power(step.entity)) is not None:
                self._set_phase_meter_issue(coordinator, self._meter_watch.verdict(step.entity))
        if self._meter_watch.pending:
            self._schedule_meter_evaluation(self._meter_watch.next_delay(now))

    def _member_by_power(self, entity_id: str) -> CJPCoordinator | None:
        """The car whose charger this sensor is. A sensor that several cars share names none: the step is not theirs alone."""
        found = [coordinator for coordinator in self.members.values() if self._power_entity(coordinator) == entity_id]
        if len(found) == 1:
            return found[0]
        # cars on one charger share its meter: the car that is counted for that charger has the repair (None for other chargers)
        if len(found) > 1 and len({self._charger_group(coordinator) for coordinator in found}) == 1:
            counted = [coordinator for coordinator in self._counted_members() if coordinator in found]
            return counted[0] if len(counted) == 1 else None
        return None

    @callback
    def _clear_other_phase_meter_issue(self, coordinator: CJPCoordinator) -> None:
        """The repair of the option the car no longer has goes (the option was changed, the car reloaded)."""
        entry_id = coordinator.entry.entry_id
        other = ISSUE_PHASE_METER_EXTRA if self._in_meter(coordinator) else ISSUE_PHASE_METER_MISSING
        ir.async_delete_issue(self.hass, DOMAIN, phase_meter_issue_id(entry_id, other))
        self._meter_issues.pop(entry_id, None)  # the cached verdict of the old option is no longer what the repairs show

    @callback
    def _set_phase_meter_issue(self, coordinator: CJPCoordinator, verdict: str | None) -> None:
        """A verdict that agrees with the option clears both repairs; one that does not raises its repair. No conclusion (None)
        leaves the repair as it is. Only a change touches the registry."""
        if verdict is None:
            return
        option_on = self._in_meter(coordinator)
        if verdict == NOT_SEEN and option_on:
            want: str | None = ISSUE_PHASE_METER_MISSING
        elif verdict == SEEN and not option_on:
            want = ISSUE_PHASE_METER_EXTRA
        else:
            want = None
        entry_id = coordinator.entry.entry_id
        if self._meter_issues.get(entry_id, "unknown") == want:
            return
        self._meter_issues[entry_id] = want
        for issue in (ISSUE_PHASE_METER_MISSING, ISSUE_PHASE_METER_EXTRA):
            if issue != want:
                ir.async_delete_issue(self.hass, DOMAIN, phase_meter_issue_id(entry_id, issue))
        if want is None:
            return
        # a repair that shows already (raised before, or ignored by the user) is not raised again. After a restart a non-persistent
        # repair is in the registry as inactive (active=False): it is created again, which keeps an ignore
        existing = ir.async_get(self.hass).async_get_issue(DOMAIN, phase_meter_issue_id(entry_id, want))
        if existing is not None and existing.active:
            return
        evidence = [item for item in self._meter_watch.evidence(self._power_entity(coordinator)) if item.verdict == verdict]
        ratios = [item.ratio for item in evidence] or [0.0]
        watts = [item.watt for item in evidence] or [0.0]
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            phase_meter_issue_id(entry_id, want),
            config_entry_id=entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=want,
            translation_placeholders={
                "prefix": coordinator.prefix,
                "entities": ", ".join(self.phase_entities),
                "steps": str(len(evidence)),
                "watt": str(round(sum(watts) / len(watts))),
                "percent": str(round(100 * sum(ratios) / len(ratios))),
            },
        )
