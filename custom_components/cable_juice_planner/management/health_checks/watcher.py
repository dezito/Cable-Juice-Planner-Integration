"""The watcher of one car: what it listens to, when it checks, the repairs it keeps and the store with its state."""
from __future__ import annotations

import asyncio
import copy
import datetime
import logging
from collections.abc import Callable, Mapping
from typing import Any

from homeassistant.components.automation import EVENT_AUTOMATION_RELOADED
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ...const import (
    CHARGER_CHARGING_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_PLUGGED_UNKNOWN_STATUS,
    CHARGER_READY_STATUS,
    DOMAIN,
    ENTITY_UNAVAILABLE_STATES,
    StateSet,
)
from .common import (
    ISSUE_BATTERY_FRACTION,
    ISSUE_MISSING,
    ISSUE_NOT_FOLLOWING,
    ISSUE_POWER_UNIT,
    ISSUE_PRICE_MISSING,
    ISSUE_STATUS,
    _lines,
    _local,
    _parse,
    _utcnow,
)
from .units import _battery_unit_ok, _energy_unit_ok, _power_unit_ok, UnitChecks
from .consumption import ConsumptionChecks, _stored_consumption
from .automation import AutomationChecks

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1

# Home Assistant reloads an integration about 30 seconds after one of its entities was enabled or disabled
RECHECK_DELAY = 60
RECHECK_INTERVAL = datetime.timedelta(hours=1)
# the current hour without a price from any provider for this long raises the repair (the checks run hourly, so it is judged between this and this plus an hour)
PRICE_MISSING_HOURS = 3
PRICE_MISSING_GRACE = datetime.timedelta(hours=PRICE_MISSING_HOURS)
# a charger status must be held this long before it counts as unknown: a status can change within seconds while a car is plugged in
STATUS_UNKNOWN_MINUTES = 10
# seconds after a change of the status: the first moment at which a value that changed can have been held that long
STATUS_RECHECK_DELAY = STATUS_UNKNOWN_MINUTES * 60 + 30
# a value that was seen unknown stays in its repair this many days after it was last seen
STATUS_UNKNOWN_DAYS = 7
# this many charger events in NOT_FOLLOWING_DAYS days raise the repair (each event already has its own notification)
NOT_FOLLOWING_EVENTS = 3
NOT_FOLLOWING_DAYS = 7
# the latest events the repair lists
NOT_FOLLOWING_LISTED = 5
CHARGER_EVENTS = ("gave_up", "no_rule")

# the statuses CJP knows (const/base.py), "error" (a restart has its own rules), and the unavailable ones (not a value to judge)
KNOWN_STATUS = StateSet(
    *CHARGER_READY_STATUS, *CHARGER_NOT_READY_STATUS, *CHARGER_COMPLETED_STATUS, *CHARGER_CHARGING_STATUS, *CHARGER_PLUGGED_UNKNOWN_STATUS,
    "error", *ENTITY_UNAVAILABLE_STATES
)


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.health"


SAVES_KEY = f"{DOMAIN}_health_saves"


def _pending_saves(hass: HomeAssistant, entry_id: str) -> set[asyncio.Task[None]]:
    """The saves of an entry still being written. Kept in hass.data, so that a removal or a reload can wait for them."""
    return hass.data.setdefault(SAVES_KEY, {}).setdefault(entry_id, set())


async def _async_wait_saves(hass: HomeAssistant, entry_id: str) -> None:
    """Wait for the saves in progress. asyncio.wait does not cancel them when the waiting itself is cancelled (gather would)."""
    pending = list(_pending_saves(hass, entry_id))
    if pending:
        await asyncio.wait(pending)


async def async_remove_health_store(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the store of an entry that was removed (async_remove_entry). A save still in progress is waited for first, so it
    can't write the file again after it was deleted. The entry's saves are forgotten afterwards."""
    await _async_wait_saves(hass, entry_id)
    try:
        await Store(hass, STORE_VERSION, store_key(entry_id), private=True, atomic_writes=True).async_remove()
    finally:
        hass.data.get(SAVES_KEY, {}).pop(entry_id, None)


def _stored_event(event: Any) -> bool:
    return isinstance(event, dict) and event.get("kind") in CHARGER_EVENTS and _parse(event.get("at")) is not None


class HealthWatcher(UnitChecks, ConsumptionChecks, AutomationChecks):
    """Keeps the repairs of one car or battery entry up to date: at start, every hour, after a relevant entity or the charger
    automation changed, and when the engine notes a charger event."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        label: str,
        *,
        entities: list[str],
        watched: frozenset[str],
        charger_power_entities: list[str],
        power_entities: list[str],
        battery_entities: list[str],
        energy_entities: list[str],
        status_entity: str,
        action_sensor: str,
        automations_path: str,
        consumption_entity: str = "",
        charger_in_house_meter: bool = True,
        close_circuit_on_stop: bool = False,
        price_problems: Callable[[], tuple[list[tuple[str, str]], bool] | None] | None = None,
        price_hour_missing: Callable[[], bool | None] | None = None,
        canonical_status: Callable[[Any], Any] | None = None,
        charger_action_sensors: Callable[[], list[str]] | None = None,
        lost_unit: Callable[[str], str | None] | None = None,
    ) -> None:
        """entities: the configured entities (the ones DependencyWatcher judges, in watched, are left out here).
        charger_power/power/battery/energy_entities: the sensors whose unit is read, by kind; a sensor listed twice is judged by
        the first kind (the charger power's rule, which can be stricter). action_sensor: the charger's action sensor the
        blueprint automation uses. automations_path: the automations.yaml the editor writes (read only). consumption_entity:
        the house consumption power sensor (home.entity_ids.power_consumption_entity_id), judged by _check_consumption_frozen.
        charger_in_house_meter: the option of the same name (False: the charger is on its own meter, so there is no
        charger_outside_house_meter repair). close_circuit_on_stop: the option of the same name (only an explicit True: the
        information repair circuit_zero_on_stop is open while it is on). charger_action_sensors: gives the action sensors of
        the car's chargers, which an automation can use instead (the links can change while running). lost_unit: the unit a kWh
        meter without one is still read in ("": none, None: not known yet, engine/charger_meter/)."""
        self.hass = hass
        self.entry = entry
        self.label = label
        self._entities = sorted({entity_id for entity_id in entities if entity_id and entity_id not in watched})
        self._consumption_entity = consumption_entity
        self._charger_in_house_meter = charger_in_house_meter
        self._close_circuit_on_stop = close_circuit_on_stop is True
        self._own_charger_power = any(charger_power_entities)
        # the engine's last verdict whether the house consumption includes the charger (engine/energy/meter_check.py), in
        # memory only: the engine judges it again from its stored hours at every start
        self._meter_verdict: dict[str, Any] | None = None
        # set by _consumption_changed when the house sensor went to another number after the grace (in memory only)
        self._consumption_moved = False
        # the startup grace of the house sensor is over (see _consumption_grace_over): until then the listener counts nothing
        self._consumption_over = False
        # when the watcher started (Home Assistant started): the grace is counted from it
        self._started_at: datetime.datetime | None = None
        scope: dict[str, Callable[[str], bool]] = {}
        for accepted, entity_ids in (
            (self._charger_power_unit_ok, charger_power_entities),
            (_power_unit_ok, power_entities),
            (_battery_unit_ok, battery_entities),
            (_energy_unit_ok, energy_entities),
        ):
            for entity_id in entity_ids:
                if entity_id:
                    scope.setdefault(entity_id, accepted)
        self._unit_scope: list[tuple[str, Callable[[str], bool]]] = list(scope.items())
        self._lost_unit = lost_unit or (lambda entity_id: "")
        self._status_entity = status_entity
        # the states the charger blueprint adds count as known (coordinator/status_states.py); the built in ones always do
        self._canonical_status = canonical_status or (lambda value: value)
        self._action_sensor = action_sensor
        self._charger_action_sensors = charger_action_sensors or (lambda: [])
        self._automations_path = automations_path
        # the sensors judged by their values (value_checks): the power sensors (the charger's too) and the battery levels
        self._power_ids = list(dict.fromkeys(entity_id for entity_id in (*charger_power_entities, *power_entities) if entity_id))
        self._battery_ids = list(dict.fromkeys(entity_id for entity_id in battery_entities if entity_id))
        # the price provider's unit check: (entity id, unit) of each wrong price entity and whether all were judged; None
        # from it while there is no provider yet (not judged)
        self._price_problems = price_problems
        # whether the current hour has no buy price (True), has one (False), or is not judged (None); the grace starts at the first True
        self._price_hour_missing = price_hour_missing
        self._price_missing_since: datetime.datetime | None = None
        # the verdict per sensor (True looks wrong, False fine; absent or unchanged when it can't be judged now), when its
        # history was read, and the highest absolute value of that history. The flagged ones (True) are restored from the
        # store at load (self._data["scale_flagged"]); the rest is judged again after a restart
        self._scale_verdicts: dict[str, bool] = {}
        self._scale_read: dict[str, datetime.datetime] = {}
        self._scale_max: dict[str, float] = {}
        self._recorder_failed = False  # a failed history read is logged once (a warning), then at debug level
        self._unsubs: list[CALLBACK_TYPE] = []
        self._later: CALLBACK_TYPE | None = None
        self._status_later: CALLBACK_TYPE | None = None
        self._automation_unsub: CALLBACK_TYPE | None = None
        self._automation_entities: frozenset[str] = frozenset()
        # entity -> (unit, ok) of the last judgement; a sensor that can't be judged now keeps its last one
        self._unit_verdicts: dict[str, tuple[str, bool]] = {}
        # scale_flagged: per value repair the sensors flagged, with their highest value, once the list is known (a key that is
        # there, even {}). A known list goes when nothing is flagged, whatever the unclear sensors say; an unknown one is not stored
        # consumption_frozen: the frozen house consumption sensor (entity, value, since) or None; kept in the store across restarts
        self._data: dict[str, Any] = {
            "blueprint_seen": False,
            "blueprint_seen_sensors": [],
            "status_unknown": {},
            "charger_events": [],
            "scale_flagged": {},
            "consumption_frozen": None,
        }
        self._ha_started = False
        self._stopped = False
        self.checked = False  # every check has run since the start: a repair that is not there is a good answer (coordinator/problems.py)
        self._lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._store = Store(hass, STORE_VERSION, store_key(entry.entry_id), private=True, atomic_writes=True)

    async def async_load(self) -> None:
        """The state kept across restarts. A file that can't be read starts over (the checks judge again)."""
        await _async_wait_saves(self.hass, self.entry.entry_id)  # a save of the entry before a reload must be read back
        try:
            stored = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a broken file must not stop the entry
            _LOGGER.exception("Could not read the health state of %s", self.label)
            return
        if not isinstance(stored, dict):
            return
        status = stored.get("status_unknown")
        events = stored.get("charger_events")
        seen_sensors = stored.get("blueprint_seen_sensors")
        self._data = {
            "blueprint_seen": stored.get("blueprint_seen") is True,
            "blueprint_seen_sensors": [sensor for sensor in seen_sensors if isinstance(sensor, str)] if isinstance(seen_sensors, list) else [],
            "status_unknown": {
                str(value): moment for value, moment in status.items() if _parse(moment) is not None
            } if isinstance(status, dict) else {},
            "charger_events": [event for event in events if _stored_event(event)] if isinstance(events, list) else [],
            "scale_flagged": self._stored_scale_flagged(stored.get("scale_flagged")),
            "consumption_frozen": _stored_consumption(stored.get("consumption_frozen")),
        }
        # the flagged sensors stay flagged until they are judged fine, also after a restart (an unclear one keeps its repair)
        for issue in (ISSUE_POWER_UNIT, ISSUE_BATTERY_FRACTION):
            for entity_id, highest in self._data["scale_flagged"].get(issue, {}).items():
                self._scale_verdicts[entity_id] = True
                self._scale_max[entity_id] = highest

    @callback
    def start(self) -> None:
        if (unsub := async_at_started(self.hass, self._on_started)) is not None:
            self._unsubs.append(unsub)
        self._unsubs.append(
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed, event_filter=self._registry_filter)
        )
        self._unsubs.append(self.hass.bus.async_listen(EVENT_AUTOMATION_RELOADED, self._automation_reloaded))
        self._unsubs.append(async_track_time_interval(self.hass, self._on_interval, RECHECK_INTERVAL))
        if self._status_entity:
            self._unsubs.append(async_track_state_change_event(self.hass, [self._status_entity], self._status_changed))
        if self._consumption_entity:
            self._unsubs.append(async_track_state_change_event(self.hass, [self._consumption_entity], self._consumption_changed))

    @callback
    def stop(self) -> None:
        """Stop watching. The repairs stay: an unload also happens for every reload, and a repair the user ignored must not
        come back. The first check after the next start decides about them. Removing the entry deletes them."""
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._drop_automation_listener()
        if self._later is not None:
            self._later()
            self._later = None
        if self._status_later is not None:
            self._status_later()
            self._status_later = None

    @callback
    def record_charger_problem(self, kind: str) -> None:
        """A charger event the engine noted (JobResult.charger_problems). Kept for NOT_FOLLOWING_DAYS; the repair follows it."""
        if self._stopped or kind not in CHARGER_EVENTS:
            return
        self._data["charger_events"].append({"at": dt_util.utcnow().isoformat(), "kind": kind})
        self._save()
        if self._ha_started:
            self._check_not_following()

    @callback
    def record_charger_meter(self, verdict: dict[str, Any]) -> None:
        """The engine's verdict whether the house consumption includes the charger (JobResult.charger_meter)."""
        if self._stopped or not isinstance(verdict, dict):
            return
        self._meter_verdict = verdict
        if self._ha_started:
            self._check_charger_meter()

    async def async_check(self) -> None:
        """Judge every repair once. The checks are independent: one that fails leaves the others to run."""
        if self._stopped or not self._ha_started:
            return
        async with self._lock:
            for check in (
                self._check_missing,
                self._check_units,
                self._check_price_scale,
                self._check_price_hour,
                self._check_not_following,
                self._check_status,
                self._check_consumption_frozen,
                self._check_charger_meter,
                self._check_circuit_zero,
            ):
                try:
                    check()
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Health check %s of %s failed", check.__name__, self.label)
            for scale_check in (self._async_check_power_scale, self._async_check_battery_scale):
                try:
                    await scale_check()
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Health check %s of %s failed", scale_check.__name__, self.label)
            try:
                await self._async_check_blueprint()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Health check of the charger automation of %s failed", self.label)
            self.checked = True

    # ------------------------------------------------------------------ #
    # Triggers (callbacks only: they schedule the checks, they never block)
    # ------------------------------------------------------------------ #

    @callback
    def _schedule(self) -> None:
        if self._stopped or not self._ha_started:
            return
        self.entry.async_create_background_task(self.hass, self.async_check(), name=f"{DOMAIN}_{self.label}_health_checks")

    @callback
    def _on_started(self, _hass: HomeAssistant) -> None:
        self._ha_started = True
        self._started_at = _utcnow()
        self._schedule()

    @callback
    def _on_interval(self, _now: datetime.datetime) -> None:
        self._schedule()

    @callback
    def _registry_filter(self, data: Mapping[str, Any]) -> bool:
        relevant = self._relevant()
        return data.get("entity_id") in relevant or data.get("old_entity_id") in relevant

    @callback
    def _registry_changed(self, _event: Event) -> None:
        """Check a minute later: Home Assistant reloads the integration after a sensor was enabled or disabled."""
        if self._later is not None:
            self._later()
        self._later = async_call_later(self.hass, RECHECK_DELAY, self._check_later)

    @callback
    def _check_later(self, _now: datetime.datetime) -> None:
        self._later = None
        self._schedule()

    @callback
    def _status_changed(self, _event: Event) -> None:
        """The status is judged again once it could have been held for STATUS_UNKNOWN_MINUTES."""
        if self._status_later is not None:
            self._status_later()
        self._status_later = async_call_later(self.hass, STATUS_RECHECK_DELAY, self._status_check_later)

    @callback
    def _status_check_later(self, _now: datetime.datetime) -> None:
        self._status_later = None
        if not self._stopped and self._ha_started:
            try:
                self._check_status()
            except Exception:  # noqa: BLE001 - like async_check: one failing check is logged, the watcher goes on
                _LOGGER.exception("Health check of the charger status of %s failed", self.label)

    def _relevant(self) -> set[str]:
        entities = {
            *self._entities,
            *(entity_id for entity_id, _ in self._unit_scope),
            self._status_entity,
            self._consumption_entity,
            *self._automation_entities,
        }
        return {entity_id for entity_id in entities if entity_id}

    # ------------------------------------------------------------------ #
    # Repairs
    # ------------------------------------------------------------------ #

    def _issue_entry(self, issue: str):
        return ir.async_get(self.hass).async_get_issue(DOMAIN, f"{self.entry.entry_id}_{issue}")

    def _issue_raised(self, issue: str) -> bool:
        """A repair that was raised, shown or not: after a restart a non-persistent repair is in the registry as inactive
        (active=False) and still means that it was there (the consumption repair is restored from it)."""
        return self._issue_entry(issue) is not None

    def _set_issue(self, issue: str, found: bool, placeholders: dict[str, str]) -> None:
        issue_id = f"{self.entry.entry_id}_{issue}"
        if not found:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue,
            translation_placeholders={"prefix": self.label, **placeholders},
        )

    def _check_missing(self) -> None:
        """Configured entities that are disabled, or neither in the entity registry nor in the states. An entity that is only
        unavailable is not listed: the planner's notification covers that (Engine.is_entity_available), but only for an entity
        with an entity registry entry, and only once the planner reads it and finds no number for it in the last day."""
        registry = er.async_get(self.hass)
        disabled: list[str] = []
        missing: list[str] = []
        for entity_id in self._entities:
            entry = registry.async_get(entity_id)
            if entry is None:
                if self.hass.states.get(entity_id) is None:
                    missing.append(entity_id)
            elif entry.disabled_by:
                disabled.append(entity_id)
        self._set_issue(ISSUE_MISSING, bool(disabled or missing), {"disabled": _lines(disabled), "missing": _lines(missing)})

    def _check_status(self) -> None:
        """The charger status when it is a value CJP does not know and has been held for STATUS_UNKNOWN_MINUTES. The values seen
        stay listed for STATUS_UNKNOWN_DAYS after they were last seen, so a value that comes and goes doesn't open and close the
        repair; it goes when no such value is left. Without a status entity (none configured any more) nothing is held, so the
        values kept from before and their repair are dropped: that is a positive answer, not an unknown one."""
        if not self._status_entity:
            if self._data["status_unknown"]:
                self._data["status_unknown"] = {}
                self._save()
            self._set_issue(ISSUE_STATUS, False, {})
            return
        state = self.hass.states.get(self._status_entity)
        if state is None or state.state in ENTITY_UNAVAILABLE_STATES:
            return  # not judged now: the repair stays as it is
        now = dt_util.utcnow()
        before = dict(self._data["status_unknown"])
        if self._canonical_status(state.state) not in KNOWN_STATUS and now - state.last_changed >= datetime.timedelta(minutes=STATUS_UNKNOWN_MINUTES):
            self._data["status_unknown"][state.state] = now.isoformat()
        cutoff = now - datetime.timedelta(days=STATUS_UNKNOWN_DAYS)
        self._data["status_unknown"] = {
            value: moment
            for value, moment in self._data["status_unknown"].items()
            if (parsed := _parse(moment)) is not None and parsed >= cutoff
        }
        if self._data["status_unknown"] != before:
            self._save()
        self._set_issue(
            ISSUE_STATUS,
            bool(self._data["status_unknown"]),
            {
                "values": _lines([f"{value} ({_local(_parse(moment))})" for value, moment in self._data["status_unknown"].items()]),
                "minutes": str(STATUS_UNKNOWN_MINUTES),
                "days": str(STATUS_UNKNOWN_DAYS),
            },
        )

    def _check_not_following(self) -> None:
        """The charger did not follow the plan NOT_FOLLOWING_EVENTS times in NOT_FOLLOWING_DAYS days. Events that are older
        are dropped, so the repair goes by itself when they have aged out."""
        cutoff = dt_util.utcnow() - datetime.timedelta(days=NOT_FOLLOWING_DAYS)
        kept = [event for event in self._data["charger_events"] if _parse(event["at"]) >= cutoff]
        if len(kept) != len(self._data["charger_events"]):
            self._data["charger_events"] = kept
            self._save()
        gave_up = sum(event["kind"] == "gave_up" for event in kept)
        latest = sorted(kept, key=lambda event: _parse(event["at"]), reverse=True)[:NOT_FOLLOWING_LISTED]
        self._set_issue(
            ISSUE_NOT_FOLLOWING,
            len(kept) >= NOT_FOLLOWING_EVENTS,
            {
                "count": str(len(kept)),
                "limit": str(NOT_FOLLOWING_EVENTS),
                "days": str(NOT_FOLLOWING_DAYS),
                "gave_up": str(gave_up),
                "no_rule": str(len(kept) - gave_up),
                "latest": _lines([_local(_parse(event["at"])) for event in latest]),
            },
        )

    def _check_price_hour(self) -> None:
        """No buy price (real or forecast) for the current hour from any provider, for PRICE_MISSING_HOURS hours or more. The
        grace is judged on the hourly checks, so a restart or a short provider outage does not raise it. A price that is
        held back on purpose (the tariffs of Energi Data Service are lost: its own case) is not judged. Raised once per
        outage; removed as soon as the current hour has a price again. Only reads the prices."""
        if self._price_hour_missing is None:
            return
        missing = self._price_hour_missing()
        if missing is None:
            return  # not judged: the grace and the repair stay as they are
        if not missing:
            self._price_missing_since = None
            self._set_issue(ISSUE_PRICE_MISSING, False, {})
            return
        now = _utcnow()
        if self._price_missing_since is None:
            self._price_missing_since = now
        entry = self._issue_entry(ISSUE_PRICE_MISSING)
        if entry is not None and entry.active:
            return  # shown already
        if entry is not None:
            # inactive after a restart: it was judged before the restart and the hour is still unpriced, so it shows again at once
            self._set_issue(ISSUE_PRICE_MISSING, True, {"hours": str(PRICE_MISSING_HOURS)})
            return
        if now - self._price_missing_since < PRICE_MISSING_GRACE:
            return
        self._set_issue(ISSUE_PRICE_MISSING, True, {"hours": str(PRICE_MISSING_HOURS)})

    # ------------------------------------------------------------------ #
    # Listeners and storage
    # ------------------------------------------------------------------ #

    @callback
    def _save(self) -> None:
        """A Home Assistant background task, not one of the entry: an unload cancels the entry's tasks, and a change made just
        before an unload must still be written. No save starts after stop(); a removal waits for the saves in progress."""
        if self._stopped:
            return
        task = self.hass.async_create_background_task(self._async_save(), name=f"{DOMAIN}_{self.label}_health_save")
        pending = _pending_saves(self.hass, self.entry.entry_id)
        pending.add(task)
        task.add_done_callback(pending.discard)

    async def _async_save(self) -> None:
        """Written at once, not delayed: a delayed write could come after the entry was removed and its store deleted."""
        async with self._save_lock:
            try:
                await self._store.async_save(copy.deepcopy(self._data))
            except Exception:  # noqa: BLE001 - a failed write is logged; the next change saves the state again
                _LOGGER.exception("Could not save the health state of %s", self.label)
