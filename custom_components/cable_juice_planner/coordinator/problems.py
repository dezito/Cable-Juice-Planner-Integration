"""The problem sensor (binary_sensor.<prefix>_problem): asks the checks Cable Juice Planner already has and keeps their answers in one
list (management/problems.py). It only reads: no plan, repair, notification or current depends on it.

The sources:
- the repairs of this car in the issue registry (health_checks.py, dependency_checks.py, status_states.py, site.py), and the ones of the
  shared grid connection the car is on. One the user ignores is no problem: it is the user's own choice. Left out are the ones that
  are only a hint, news or about a choice of the user (NOT_PROBLEMS).
- what the engine says in every calculation (JobResult.conditions, CONDITIONS), unless the user ignores the repair about the same thing.
- the last calculation: it failed, or none has come through for so long that the charger automation's fail-safe takes over.
- the charger's own status, and the sensors that have given nothing for a while.
- the load balancing, and the databases that can't be saved.

Each source is asked by itself: one that fails says nothing about its own problems, and the others go on.

A car that is away or not plugged in is no problem, and neither is anything the user chose."""
from __future__ import annotations

import datetime
import logging
import time
from collections.abc import Callable
from typing import Any

from homeassistant.core import Event, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import (
    CHARGER_CHARGING_STATUS, DOMAIN, ENTITY_UNAVAILABLE_STATES, ISSUE_SITE_SHARE_UNKNOWN, PROBLEM_KEY, is_powerwall_configured, normalize_state,
)
from ..management import dependency_checks as dependencies
from ..management import health_checks as health
from ..management.problems import ProblemList, Silence, any_of, listed

_LOGGER = logging.getLogger(__name__)

CHECK_EVERY = datetime.timedelta(minutes=1)

# problem -> the repairs of the car that say it (their translation keys)
ISSUES: dict[str, tuple[str, ...]] = {
    "load_balancing_failed": (ISSUE_SITE_SHARE_UNKNOWN,),
    "charger_status_unknown": (health.ISSUE_STATUS,),
    "sensors_missing": (health.ISSUE_MISSING,),
    "consumption_frozen": (health.ISSUE_CONSUMPTION_FROZEN,),
    "sensor_units": (health.ISSUE_UNITS, health.ISSUE_POWER_UNIT, health.ISSUE_BATTERY_FRACTION, health.ISSUE_PRICE_SCALE),
    "prices_missing": (health.ISSUE_PRICE_MISSING,),
    "price_sensors": (dependencies.ISSUE_STROMLIGNING, dependencies.ISSUE_FORECAST_ONLY),
    "solar_sensors": (dependencies.ISSUE_SOLCAST,),
    "plan_not_followed": (health.ISSUE_NOT_FOLLOWING,),
    "automation_off": (health.ISSUE_BLUEPRINT,),
    "automation_conflict": ("car_automation_commands_charger", "car_automation_duplicates_charger"),
    "meter_settings": (health.ISSUE_CHARGER_OUTSIDE_METER, "phase_meter_charger_missing", "phase_meter_charger_extra"),
}
# problem -> the repairs of the shared grid connection that say it, for every car on it
SITE_ISSUES: dict[str, tuple[str, ...]] = {
    "fuse_no_measurement": ("site_phase_units",),
    "fuse_exceeded": ("site_fuse_exceeded",),
    "meter_settings": ("site_phases_below_grid_power",),
}
# repairs that are no problem: news after an update, a hint about the setup, a reminder of the user's own choice, something the user can do
NOT_PROBLEMS = (
    "old_blueprint_in_use", "shared_charger", "charger_upgrade", "fill_up_removed", "fill_up_removed_used", "blueprint_single_entity_inputs",
    "blueprint_update", "voltage_old_default", "site_uses_battmind", health.ISSUE_CIRCUIT_ZERO, "dashboard_custom_old_cards",
    "downgraded_from_charger_units", "history_counted_in_wh",
)
# what the engine says in every calculation (engine/control/schedule.py report_conditions)
CONDITIONS = ("prices_missing", "sell_prices_missing", "battery_level_lost")
# a sensor that has given nothing for this long is a problem
UNAVAILABLE_AFTER = datetime.timedelta(minutes=30)
# the house sensor of a system with solar panels and no home battery: many inverters are off all night, and the sensor with them
UNAVAILABLE_AFTER_SOLAR = datetime.timedelta(hours=24)
# no calculation for three intervals, and at least this long (the blueprints' own default), is a plan that does not get through
PLAN_AGE_MINUTES = 20
NOTHING = tuple(ENTITY_UNAVAILABLE_STATES)


class CoordinatorProblems:
    """Keeps the list of problems up to date and tells the sensor when it changed."""

    def _init_problems(self) -> None:
        self.problems = ProblemList()
        self._silence = Silence()
        self._problem_conditions: dict[str, bool | None] = {}
        self._problem_sources_failed: set[str] = set()  # logged once, until they work again
        self._start_failed_at: datetime.datetime | None = None
        self._plan_fails = False  # what this check found
        self._problems_published: tuple | None = None

    def _start_problems(self) -> None:
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._problems_tick, CHECK_EVERY))
        self.entry.async_on_unload(self.hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, self._problem_issue_changed))
        if watched := self._silent_states():
            self.entry.async_on_unload(async_track_state_change_event(self.hass, list(watched), self._problem_sensor_changed))

    @property
    def problem_attributes(self) -> dict[str, Any]:
        found = listed(self.problems.shown, self.t, dt_util.get_default_time_zone())
        return {"count": len(found), "keys": [problem["key"] for problem in found], "problems": found}

    @callback
    def problem_conditions(self, conditions: dict[str, bool | None]) -> None:
        """What a calculation said, and what the last one came to. One that can't judge a condition keeps the answer before it."""
        self._problem_conditions.update({key: active for key, active in conditions.items() if active is not None})
        self.check_problems()

    @callback
    def problem_start(self, failed: bool) -> None:
        """The start failed, or it worked. One that failed can still have come so far that Cable Juice Planner goes on (self.started):
        then the plans after it decide (_judge_failed_start)."""
        self._start_failed_at = dt_util.utcnow() if failed else None
        self.problems.report("start_failed", failed, time.time())
        if failed and not self.started:  # nothing runs: a plan that failed in this start or before it is the same problem
            self.problems.forget("plan_failed")
        self.check_problems()

    @callback
    def _problem_issue_changed(self, event: Event) -> None:
        if event.data.get("domain") == DOMAIN:
            self.check_problems()

    @callback
    def _problem_sensor_changed(self, event: Event) -> None:
        """A sensor that gives something, if only for a moment between two checks, has not been silent since before it."""
        state = event.data["new_state"]
        if state is not None and state.state not in self._silent_states().get(state.entity_id, ()):
            self._silence.heard(state.entity_id)

    @callback
    def problems_kept(self) -> dict[str, Any]:
        """What is kept over a restart."""
        return {**self.problems.as_dict(time.time()), "silent": self._silence.as_dict()}

    @callback
    def restore_problems(self, data: dict[str, Any]) -> None:
        now = time.time()
        self.problems.restore(data, now)
        self._silence.restore(data.get("silent"), data.get("saved"), now)

    @callback
    def _problems_tick(self, _now: datetime.datetime) -> None:
        self.check_problems()

    @callback
    def check_problems(self) -> None:
        """Ask every source and publish the list when it changed. Never raises: it is only shown."""
        self._ask_problem_source("list", self._check_problems)

    def _check_problems(self) -> None:
        now = time.time()
        self._plan_fails = False
        asked = self._ask_problem_sources(now)
        self.problems.evaluate(now, asked)
        # (a plan_failed that is only remembered from before the restart says nothing about this start)
        if self._start_failed_at is not None and self._plan_fails and {"start_failed", "plan_failed"} <= {key for key, _ in self.problems.shown}:
            self._start_failed_at = None  # it runs, but no plan gets through: that is what is wrong now
            self.problems.report("start_failed", False, now)
            self.problems.evaluate(now, asked)
        published = (self.problems.state, *self.problems.shown)
        if published != self._problems_published:
            self._problems_published = published
            async_dispatcher_send(self.hass, self.signal, PROBLEM_KEY)

    def _ask_problem_source(self, name: str, ask: Callable[[], Any]) -> Any:
        """What a source says; None when it fails, which is logged once until it works again."""
        try:
            said = ask()
        except Exception:  # noqa: BLE001 - it is only shown: it must take neither a calculation nor the other problems with it
            if name not in self._problem_sources_failed:
                _LOGGER.exception("The problems of %s could not be checked (%s). Not logged again until it works", self.object_prefix, name)
            self._problem_sources_failed.add(name)
            return None
        self._problem_sources_failed.discard(name)
        return said

    def _ask_problem_sources(self, now: float) -> bool:
        """Report what every source says now. True when all of them have been asked since the start."""
        action = self.attributes.get("charger_action") or {}
        ask = self._ask_problem_source
        checked = ask("checks", lambda: self.health_watcher is not None and self.health_watcher.checked) is True
        answers: dict[str, list[bool | None]] = {}
        for key, names in ISSUES.items():
            answers[key] = [ask(f"repair {name}", lambda name=name: self._issue_answer(name, checked)) for name in names]
        for key, names in SITE_ISSUES.items():
            answers.setdefault(key, []).extend(
                ask(f"repair {name}", lambda name=name: self.site is not None and self._site_issue_open(name)) for name in names
            )
        for key in CONDITIONS:
            answers.setdefault(key, []).append(ask(f"condition {key}", lambda key=key: self._condition_answer(key)))
        answers["load_balancing_failed"].append(self._site_untold or self._circuit_failed)
        answers["fuse_no_measurement"].append(ask("phase sensors", self._fuse_unmeasured))
        offline = ask("charger", self._charger_offline)
        answers["charger_offline"] = [offline]
        answers["charger_fault"] = [None if offline is not False else ask("charger error", self._charger_fault)]
        answers["sensors_unavailable"] = [ask("sensors", lambda: self._sensors_unavailable(offline))]
        # the databases a job could not encode, or whose file could not be written: tried again after every calculation
        answers["history_failed"] = [ask("history", lambda: bool(self._save_failed) or (self.engine is not None and self.engine.has_unsaved))]
        answers["plan_failed"] = [ask("plan", lambda: self._plan_answer(action))]
        for key, said in answers.items():
            self.problems.report(key, any_of(said), now)
        self._plan_fails = answers["plan_failed"][0] is True
        ask("start", lambda: self._judge_failed_start(answers["plan_failed"][0], action, now))
        return checked and "plan_failed" in action and not self._problem_sources_failed - {"list"}

    def _issue_answer(self, name: str, checked: bool) -> bool | None:
        """Whether a repair of the car is a problem. Before the first check one that is not there says nothing."""
        if not self._issue_open(name):
            return False if checked else None
        # (the check that removes it comes once an hour: the prices themselves say at once that they are back)
        return not (name == health.ISSUE_PRICE_MISSING and self._price_hour_missing() is False)

    def _condition_answer(self, key: str) -> bool | None:
        """What the engine said last. A repair about the same thing that the user ignores counts for it too."""
        if any(self._ignored(self._issue(name)) for name in ISSUES.get(key, ())):
            return False
        return self._problem_conditions.get(key)

    def _plan_answer(self, action: dict[str, Any]) -> bool | None:
        """None after a start that failed so early that nothing runs: that is start_failed, not two problems."""
        return None if self._start_failed_at is not None and not self.started else self._plan_failed(action)

    def _judge_failed_start(self, plan_failed: bool | None, action: dict[str, Any], now: float) -> None:
        """A start that failed but goes on is over with the first plan since then that gets through."""
        if self._start_failed_at is not None and plan_failed is False and self._planned_since(action, self._start_failed_at):
            self._start_failed_at = None
            self.problems.report("start_failed", False, now)

    @staticmethod
    def _planned_since(action: dict[str, Any], moment: datetime.datetime) -> bool:
        updated = dt_util.parse_datetime(str(action.get("updated") or ""))
        return updated is not None and updated.tzinfo is not None and updated >= moment

    def _problem_issue_id(self, name: str) -> str:
        """The issue id of a repair of this car by its translation key."""
        if name in ISSUES["automation_conflict"]:
            from ..charger_unit import car_automation_issue_id  # noqa: PLC0415 - one repair with two texts

            return car_automation_issue_id(self.entry.entry_id)
        return f"{self.entry.entry_id}_{name}"

    def _issue(self, name: str) -> ir.IssueEntry | None:
        return ir.async_get(self.hass).async_get_issue(DOMAIN, self._problem_issue_id(name))

    def _site_issue(self, name: str) -> ir.IssueEntry | None:
        return ir.async_get(self.hass).async_get_issue(DOMAIN, f"{self.site.entry.entry_id}_{name}")

    def _issue_open(self, name: str) -> bool:
        return self._counts(self._issue(name))

    def _site_issue_open(self, name: str) -> bool:
        return self._counts(self._site_issue(name))

    @staticmethod
    def _ignored(issue: ir.IssueEntry | None) -> bool:
        """The user ignores it (also one from before the restart that is not raised again yet)."""
        return issue is not None and issue.dismissed_version is not None

    @staticmethod
    def _counts(issue: ir.IssueEntry | None) -> bool:
        """An open repair the user has not chosen to ignore (an inactive one is from before the restart: not raised again yet)."""
        return issue is not None and issue.active and issue.dismissed_version is None

    def _fuse_unmeasured(self) -> bool | None:
        """The load balancing has phase sensors and they measure nothing. None while the grid is gone: they see nothing then. Not when
        the user ignores the repair about their units, as long as the other phase sensors give something."""
        if self.site is None or self.entry.entry_id not in self.site.members:
            return False
        status = self.site.status()
        if status == "islanded":
            return None
        if status != "no_measurement":
            return False
        if not any(self._ignored(self._site_issue(name)) for name in SITE_ISSUES["fuse_no_measurement"]):
            return True
        others = set(self.site.phase_entities) - {entity_id for entity_id, _unit in self.site.phase_units_wrong}
        return any((state := self.hass.states.get(entity_id)) is None or state.state in NOTHING for entity_id in others)

    def _gives_nothing(self, entity_id: str, after: datetime.timedelta, states: tuple[str, ...]) -> bool | None:
        """Whether a sensor has given nothing for so long (also counted over a restart). None: it gives nothing now, but not for long
        enough. One that is not there at all is sensors_missing."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return False
        if state.state not in states:
            self._silence.heard(entity_id)
            return False
        return True if self._silence.silent(entity_id, state.last_changed.timestamp(), dt_util.utcnow().timestamp()) >= after.total_seconds() else None

    def _silent_states(self) -> dict[str, tuple[str, ...]]:
        """The sensors that are asked, and the states in which each of them gives nothing. The charger's kWh meter not while it is only
        unknown: some count a charge, and have none."""
        home, charger = self.config["home"]["entity_ids"], self.config["charger"]["entity_ids"]
        watched = {
            charger["kwh_meter_entity_id"]: ("unavailable",), charger["charger_power_entity_id"]: NOTHING, charger["status_entity_id"]: NOTHING,
            home["power_consumption_entity_id"]: NOTHING, home["powerwall_watt_flow_entity_id"]: NOTHING,
        }
        return {entity_id: states for entity_id, states in watched.items() if entity_id}

    def _charger_offline(self) -> bool | None:
        """The charger's status gives nothing. False without a status sensor."""
        entity_id = self.config["charger"]["entity_ids"]["status_entity_id"]
        return self._gives_nothing(entity_id, UNAVAILABLE_AFTER, NOTHING) if entity_id else False

    def _charger_status(self) -> str | None:
        entity_id = self.config["charger"]["entity_ids"]["status_entity_id"]
        state = self.hass.states.get(entity_id) if entity_id else None
        return None if state is None else self.canonical_status(state.state)

    def _charger_fault(self) -> bool:
        status = self._charger_status()
        return status is not None and normalize_state(status) == "error"

    def _sensors_unavailable(self, charger_offline: bool | None) -> bool | None:
        """The house consumption, the home battery's power, or the charger's kWh meter or power gives nothing. The car's own sensors
        are not here (a car sleeps, and its level has battery_level_lost), nor a solar sensor (off at night) or the prices (their own
        checks). The charger's only while the charger itself answers (one problem, not two), and its power that is only unknown only
        while it charges: some have no number before the first charge."""
        home, charger = self.config["home"]["entity_ids"], self.config["charger"]["entity_ids"]
        watched = self._silent_states()
        self._silence.only(set(watched))
        slow = self.solar_configured and not is_powerwall_configured(self.config)
        said = {
            entity_id: self._gives_nothing(entity_id, UNAVAILABLE_AFTER_SOLAR if slow and entity_id == home["power_consumption_entity_id"] else UNAVAILABLE_AFTER, states)
            for entity_id, states in watched.items() if entity_id != charger["status_entity_id"]
        }
        if charger_offline is not False:
            said.pop(charger["kwh_meter_entity_id"], None)
            said.pop(charger["charger_power_entity_id"], None)
        elif (power := self.hass.states.get(charger["charger_power_entity_id"] or "")) is not None and power.state != "unavailable":
            if self._charger_status() not in CHARGER_CHARGING_STATUS:
                said.pop(charger["charger_power_entity_id"], None)
        return any_of(list(said.values()))

    def _plan_failed(self, action: dict[str, Any]) -> bool | None:
        """The last calculation failed, or none has come through for so long that it no longer counts; None before the first one."""
        if "plan_failed" not in action:
            return None
        updated = dt_util.parse_datetime(str(action.get("updated") or ""))
        minutes = max(PLAN_AGE_MINUTES, 3 * min(int(self.config["cron_interval"]), 15))
        old = updated is not None and updated.tzinfo is not None and dt_util.utcnow() - updated >= datetime.timedelta(minutes=minutes)
        return action["plan_failed"] is True or old
