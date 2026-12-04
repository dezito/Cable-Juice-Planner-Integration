"""A shadow run of the charging plan: the plan the settings would give, without publishing or changing anything.

The plan is made by the same code as the live plan (``prepare_charging_plan`` and ``build_charging_plan``), with other
settings laid over the job's (for example another charging method). That code changes the engine on the way: it publishes
states and attributes, and the checks it calls act (``ready_to_charge`` can wake the car, start the charger, set the
charging rule, reset a virtual battery level). So a shadow plan is never run on the engine itself, but on a clone of it:

- the clone is a shallow copy of the engine, so everything it assigns (``self.x = ...``) stays on the clone;
- every container of the engine (dict, list, set) is replaced on the clone by a copy, so a key it sets, a notification it
  adds or a database it marks as changed stays on the clone too; the few that are changed deeper down get a deeper copy
  (the solar prediction, the sensor attributes), and the job cache starts empty, as in a new job;
- the clone has its own job result (thrown away) and a copy of the snapshot with the overrides in its settings.

The engine, its job result, the snapshot and what the job publishes are exactly as they were, also when the plan raises, and
there is nothing to put back. What the clone shares with the engine is the price provider, the history of the job, the
snapshot's states, attributes and site, and the objects inside the containers. The plan only reads the snapshot and the
objects inside the containers. It does write to the price provider (its merged prices, last update) and to the history's
and the price intervals' caches, but only values that are the same for the same snapshot, so the live plan can not tell. A
new change of a shared object inside the plan is a leak: tests/test_shadow_plan.py compares the engine before and after
(its attributes as text, and the state of the price provider and the history), and the result of a job with and without a
shadow plan.

What a shadow plan is not:
- It is the plan of ``prepare_charging_plan`` and ``build_charging_plan`` only. The steps of the cron before them
  (``charge_if_needed``: the reset of a trip, the capacity of the period) are not repeated: the comparison is made after
  them, in the same job, and sees what they changed. A shadow plan made elsewhere plans the settings as they stand.
- It reads the load balancing's capacity of the snapshot (``site``) and never publishes it, so it can not take current from
  another car.
- It shares code with the control (the checks of the car and the charger). That code logs what it does ("EV request:
  wake_up", "Charger was off, turning it on", "Reseting battery level") and does nothing on the clone; the clone
  (``is_shadow``) leaves those log lines out, so they are not repeated on every plan.
- Its totals are the planned purchases from the grid (the buy price less the refund): solar and the home battery are not in
  them, and plans that charge different amounts or to different levels are not comparable by their total alone.

Only call it inside a worker job, on the job's thread (it reads the job's snapshot and copies the engine's attributes). It
raises what the plan raises: wrap it where a failure of the shadow plan must not stop the live one.
"""
from __future__ import annotations

import copy
import logging
import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from ...const import CHARGING_METHODS
from ..state import JobResult

_LOGGER = logging.getLogger(__name__)

_CONTAINERS = (dict, list, set, deque)


def _private_copy(name: str, value: Any) -> Any:
    """What the clone gets of an attribute of the engine: a copy of a container, as deep as the plan changes it."""
    if name == "sensor_attrs":  # the attributes of every sensor: set one by one
        return {key: copy.copy(attrs) for key, attrs in value.items()}
    if name == "local_energy_prediction_db":  # plain data, changed three levels down (solar_prediction[day][hour])
        return copy.deepcopy(value)
    if name == "_job_cache":
        # what the job has worked out so far (the learned work plan, the charging loss at a power, the trip that counts as
        # away ...) was worked out with the job's settings, and some of it depends on the ones that are overridden. The clone
        # starts as a new job does, and works it out again with its own.
        return {}
    if isinstance(value, _CONTAINERS):
        return copy.copy(value)
    return value


def _same_kind(current: Any, value: Any) -> bool:
    """Whether `value` can stand for the setting that is `current`: a switch is a bool ("off" is a text, and truthy), a number is
    a number (not a bool), a select or a text a text. A time, a date and time and a setting that is not set take what they hold."""
    if isinstance(current, bool):
        return isinstance(value, bool)
    if isinstance(current, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(current, str):
        return isinstance(value, str)
    if current is None:
        return True
    return type(value) is type(current)


@dataclass(frozen=True)
class ShadowPlan:
    """What a shadow run planned: the clone's own objects, nothing the live plan holds. The totals are the grid purchases the
    plan books (see the module text: solar and the home battery are not in them)."""

    charge_hours: dict[Any, Any]  # chargeHours: price period -> hour, plus total_kwh, total_cost and the other totals
    charging_plan: dict[Any, Any]  # the days of the plan
    # no_planned_rules: no rule that books hours is on with these settings. charges_outside_plan: a rule is on that charges
    # without booking. With either, an empty plan says nothing about what would be charged
    no_planned_rules: bool = False
    charges_outside_plan: bool = False

    @property
    def total_kwh(self) -> float:
        return float(self.charge_hours["total_kwh"])

    @property
    def total_cost(self) -> float:
        return float(self.charge_hours["total_cost"])


class PlannerShadow:
    """The shadow run of the charging plan."""

    # True on the clone of a shadow plan, never on the engine: a shadow plan makes no comparison of its own, and the
    # log lines of the checks it shares with the control are left out (they would repeat the live plan's on every run)
    is_shadow = False

    def shadow_clone(self, settings: Mapping[str, Any]):
        """A clone of the engine for a plan with `settings` laid over the job's. A key that is not a setting is an error:
        a misspelled one would silently give the live plan."""
        if self._snap is None or self._out is None or threading.current_thread().name != self._out.worker_thread:
            raise RuntimeError("A shadow plan needs the thread of a worker job")
        unknown = set(settings) - set(self._snap.settings)
        if unknown:
            raise KeyError(f"Not settings of this entry: {sorted(unknown)}")
        if "charging_method" in settings and settings["charging_method"] not in CHARGING_METHODS:
            raise ValueError(f"Not a charging method: {settings['charging_method']!r}")
        for key, value in settings.items():
            if not _same_kind(self._snap.settings[key], value):
                raise TypeError(f"Setting {key} is a {type(self._snap.settings[key]).__name__}, not a {type(value).__name__}: {value!r}")
        clone = copy.copy(self)
        for name, value in vars(self).items():
            setattr(clone, name, _private_copy(name, value))
        clone.is_shadow = True
        clone._out = JobResult(worker_thread=self._out.worker_thread)
        clone._snap = replace(self._snap, settings={**self._snap.settings, **settings})
        return clone

    def shadow_plan(self, settings: Mapping[str, Any]) -> ShadowPlan | None:
        """The plan with `settings` laid over the job's settings, from the same prices, battery level and forecasts, or None
        when there is no plan to make (no prices, a cancelled calculation). Everything the plan is built from is read again
        with the settings: the solar forecast depends on the work plan and the trip, for one."""
        clone = self.shadow_clone(settings)
        energy_prediction = clone.prepare_charging_plan()
        if energy_prediction is None:
            return None
        charge_hours = clone.build_charging_plan(energy_prediction)
        if charge_hours is None:
            return None
        return ShadowPlan(
            charge_hours=charge_hours,
            charging_plan=clone.charging_plan,
            no_planned_rules=clone.no_planned_charging_rules(),
            charges_outside_plan=clone.charges_outside_the_plan(),
        )
