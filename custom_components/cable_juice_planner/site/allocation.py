"""Who gets what: the order of the cars, the circuits and shared chargers, the capacity of each car and the home battery's share."""
from __future__ import annotations

import datetime
import logging
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from ..const import (
    CIRCUIT_ENTITY_KEYS,
    DEFAULT_HOME_BATTERY_PRIORITY,
    HOME_BATTERY_PRIORITIES,
    PHASE_ORDERS,
    SIGNAL_SITE_UPDATE,
    SITE_HOURS_AHEAD,
)
from .common import RAMP_UP

if TYPE_CHECKING:
    from ..coordinator import CJPCoordinator

_LOGGER = logging.getLogger(__name__)

RECALCULATE_DELAY = 15  # s, the cars behind a changed plan are recalculated after this
SHARE_DEADBAND = 0.5  # A: current kept free for a car below this is a charger's tolerance, not a reservation (home_battery_share)


def charger_devices(hass: HomeAssistant, entity_ids) -> set[str]:
    """The HA devices of a car's charger entities."""
    ent_reg = er.async_get(hass)
    devices = set()
    for entity_id in entity_ids:
        if entity_id and (entry := ent_reg.async_get(entity_id)) is not None and entry.device_id:
            devices.add(entry.device_id)
    return devices


def circuit_of(circuits, own: set[str]) -> list[str]:
    """The circuit (device ids) with one of the car's own charger devices, else []."""
    for group in circuits or []:
        if own & set(group):
            return list(group)
    return []


def update_circuits(circuits, own: set[str], selected) -> list[list[str]]:
    """The circuits after a car chose ``selected`` as the chargers of its circuit.

    The car's previous circuit is replaced, so a change made from one car applies to all
    cars of the circuit. A device is in one circuit only; a circuit needs two devices.
    """
    selected = list(dict.fromkeys(device for device in selected or [] if device))
    result = []
    for group in circuits or []:
        if own & set(group):
            continue
        group = [device for device in group if device not in selected]
        if len(group) > 1:
            result.append(group)
    if len(selected) > 1:
        result.append(selected)
    return result


def _charger_entities(coordinator: CJPCoordinator) -> list[str]:
    config = getattr(coordinator, "config", None)
    if not config:
        return []
    entity_ids = config["charger"]["entity_ids"]
    return [entity_ids.get(key) or "" for key in CIRCUIT_ENTITY_KEYS]


class SiteAllocation:
    """The order of the cars, their circuits and shared chargers, and what each car and the home battery may take."""

    # ------------------------------------------------------------------ #
    # Order and phase mapping
    # ------------------------------------------------------------------ #

    def order(self) -> list[str]:
        return sorted(
            self.members,
            key=lambda entry_id: (not self.urgent.get(entry_id, False), self.members[entry_id].site_priority, self.members[entry_id].prefix),
        )

    def ahead(self, entry_id: str) -> list[str]:
        order = self.order()
        return order[: order.index(entry_id)] if entry_id in order else order

    def behind(self, entry_id: str) -> list[str]:
        order = self.order()
        return order[order.index(entry_id) + 1:] if entry_id in order else []

    @staticmethod
    def _order(coordinator: CJPCoordinator) -> tuple[int, int, int]:
        return PHASE_ORDERS.get(coordinator.site_phase_order, PHASE_ORDERS["L1-L2-L3"])

    def to_grid(self, coordinator: CJPCoordinator, charger: list) -> list[float]:
        grid = [0.0, 0.0, 0.0]
        for i, grid_phase in enumerate(self._order(coordinator)):
            grid[grid_phase] += float(charger[i]) if i < len(charger) else 0.0
        return grid

    def to_charger(self, coordinator: CJPCoordinator, grid: list) -> list[float]:
        return [round(float(grid[grid_phase]), 1) for grid_phase in self._order(coordinator)]

    # ------------------------------------------------------------------ #
    # Circuits (chargers sharing one circuit limit)
    # ------------------------------------------------------------------ #

    def circuit_members(self, entry_id: str) -> list[str]:
        """The cars on the circuit of this car (incl. itself), [] without a shared circuit."""
        group = set(circuit_of(self.circuits, self.devices.get(entry_id) or set()))
        if not group:
            return []
        members = [other for other in self.order() if self.devices.get(other, set()) & group]
        return members if len(members) > 1 else []

    def circuit_amps(self, members: list[str]) -> list[int]:
        """Circuit limit per grid phase: the sum of what the circuit's cars charge with, at most the fuse.

        The sum can be above the fuse when a car behind got the current a car ahead doesn't draw: the circuit then
        keeps both within the fuse if the car ahead starts after all.
        """
        total = [0.0, 0.0, 0.0]
        for entry_id in members:
            total = [a + b for a, b in zip(total, self.requests.get(entry_id) or [0.0, 0.0, 0.0])]
        return [min(int(round(value)), int(math.floor(fuse))) for value, fuse in zip(total, self.fuse())]

    def circuit_phases(self, entry_id: str) -> int | None:
        """Phases the circuit allows this car: those of the first charging car ahead on it.

        The circuit limit decides 1 or 3 phases for every charger on it, so a car behind
        cannot charge on other phases than the car ahead. Cars that only charge on one phase
        anyway do not decide it.
        """
        members = self.circuit_members(entry_id)
        for other in self.ahead(entry_id):
            if other not in members or int(self.members[other].config["charger"]["charging_phases"]) <= 1:
                continue
            if phases := sum(1 for value in self.requests.get(other) or [] if value > 0):
                return phases
        return None

    def circuit_patch(self, coordinator: CJPCoordinator) -> bool:
        """Put the circuit's sum on the car's charger action; True when it changed."""
        members = self.circuit_members(coordinator.entry.entry_id)
        if not members:
            return False
        values: dict[str, Any] = {f"circuit_phase_{i}_amps": amps for i, amps in enumerate(self.circuit_amps(members), start=1)}
        values["circuit_chargers"] = [self.members[entry_id].prefix for entry_id in members]
        attributes = coordinator.attributes.setdefault("charger_action", {})
        changed = any(attributes.get(key) != value for key, value in values.items())
        attributes.update(values)
        return changed

    @staticmethod
    def _in_meter(coordinator: CJPCoordinator) -> bool:
        """The site's phase sensors measure this car's charger (its option charger_in_phase_meter, default True)."""
        return getattr(coordinator, "site_in_phase_meter", True) is not False

    def _outside_members(self) -> list[CJPCoordinator]:
        """The cars whose chargers are on their own meter: the phase sensors do not include them."""
        return [coordinator for coordinator in self._counted_members() if not self._in_meter(coordinator)]

    # a charger several cars use is one charger: only one of them stands for what it draws (charger_unit/)

    def _charger_group(self, coordinator: CJPCoordinator) -> str:
        """The shared charger of a car, else the car itself."""
        from ..charger_unit import charger_is_shared, current_charger_id  # noqa: PLC0415 - charger_unit imports this module

        entry = coordinator.entry
        if getattr(entry, "data", None) and charger_is_shared(self.hass, entry):
            return current_charger_id(entry)
        return entry.entry_id

    def _group_members(self, coordinator: CJPCoordinator) -> list[CJPCoordinator]:
        group = self._charger_group(coordinator)
        return [other for other in self.members.values() if self._charger_group(other) == group] or [coordinator]

    def _mixed_phases(self, coordinator: CJPCoordinator) -> bool:
        """The cars of this car's shared charger charge on other phases than each other."""
        return len({(int(car.config["charger"]["charging_phases"]), self._order(car)) for car in self._group_members(coordinator)}) > 1

    def _unknown_phases(self, coordinator: CJPCoordinator) -> bool:
        """Mixed cars and none chosen: which phases the charger would draw on is not known."""
        from ..charger_unit import charger_source  # noqa: PLC0415 - charger_unit imports this module

        return self._mixed_phases(coordinator) and charger_source(self.hass, coordinator.entry)[1]

    def _candidates_mixed(self, coordinator: CJPCoordinator) -> bool:
        """Cars that can be on this car's charger charge on different numbers of phases, also a car on another charger now
        (it may be the one plugged in here). Its options are read (as the trial charge does): one that can't be read is not
        sure either."""
        from ..charger_unit import candidate_cars, current_charger_id  # noqa: PLC0415 - charger_unit imports this module
        from ..const import default_options  # noqa: PLC0415

        entry = coordinator.entry
        charger_id = current_charger_id(entry) if getattr(entry, "data", None) is not None else None
        if not charger_id:
            return False
        default = default_options().get("charging_phases")
        try:
            phases = {int(float(car.options.get("charging_phases", default))) for car in candidate_cars(self.hass, charger_id)}
        except (TypeError, ValueError):
            return True
        return len(phases) > 1

    def _counted_members(self) -> list[CJPCoordinator]:
        """One car per charger: on a shared one the active car, else the car the others publish the stop of."""
        from ..charger_unit import charger_source  # noqa: PLC0415 - charger_unit imports this module

        groups: dict[str, list[CJPCoordinator]] = {}
        for coordinator in self.members.values():
            groups.setdefault(self._charger_group(coordinator), []).append(coordinator)
        counted = []
        for cars in groups.values():
            if len(cars) == 1:
                counted.append(cars[0])
                continue
            source = charger_source(self.hass, cars[0].entry)[0]
            counted.append(next((car for car in cars if car.entry.entry_id == source), cars[0]))
        return counted

    # ------------------------------------------------------------------ #
    # The home battery (BattMind's main fuse protection)
    # ------------------------------------------------------------------ #

    def _fresh_draw(self, coordinator: CJPCoordinator, counted: set[str] | None = None) -> list[float]:
        """What the car draws now per grid phase by a fresh reading of its own charger power sensor, else nothing: a car whose
        draw is not known (no fresh reading, or a sensor it shares with another car, which shows both) gives the home battery
        no current, and frees none of a car ahead's wish. The cars of one shared charger share its sensor, and it shows the
        car on it: that car counts with it (the car that stands for the charger), the others with nothing. Only where the
        phases are sure: not while a guest's car charges as this car, nor on a charger whose cars charge on different phases
        (the car chosen may not be the one plugged in; also a car that can use it and is on another charger now) or do not
        agree whether the phase sensors measure it.

        counted: the ids of _counted_members() (the caller's, so they are found once)."""
        from ..charger_unit import charger_guest  # noqa: PLC0415 - charger_unit imports this module

        entity_id = self._power_entity(coordinator)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or self._watt(entity_id) is None or not self._fresh(state):
            return [0.0, 0.0, 0.0]
        entry = coordinator.entry
        if getattr(entry, "data", None) is not None and charger_guest(self.hass, entry):
            return [0.0, 0.0, 0.0]  # a guest's car: its phases are not known
        group = self._charger_group(coordinator)
        if any(
            other is not coordinator and self._power_entity(other) == entity_id and self._charger_group(other) != group
            for other in self.members.values()
        ):
            return [0.0, 0.0, 0.0]  # a sensor shared with a car of another charger shows both
        if group != entry.entry_id:
            if counted is None:
                counted = {car.entry.entry_id for car in self._counted_members()}
            if (
                entry.entry_id not in counted
                or self._mixed_phases(coordinator)
                or self._candidates_mixed(coordinator)
                or len({self._in_meter(car) for car in self._group_members(coordinator)}) > 1
            ):
                return [0.0, 0.0, 0.0]  # not the car on the shared charger, or its phases are not sure
        return self._car_draw(coordinator)

    def home_battery_share(self, priority: str = DEFAULT_HOME_BATTERY_PRIORITY) -> list[float] | None:
        """Amps per grid phase BattMind may add to what the phase sensors leave for the home battery's grid charging.

        priority: BattMind's main fuse's home battery priority (HOME_BATTERY_PRIORITIES; another value: the default). A car
        behind the battery adds what it draws now, at most what it was given per phase: the
        battery may take that, and the overload check then limits the car (it can't limit a draw above what the car was
        given, e.g. charging without a rule). While the car was just given (more) current (RAMP_UP), the part of it that it
        does not draw yet is kept free as well, so the battery does not start on current the car is about to draw. A car
        ahead takes off what its plan asks for and doesn't draw yet, so the battery leaves room for it to start. A car outside the phase meter is not in what the sensors show, so BattMind's
        room already holds its current: a car ahead takes off all it wants or draws, a car behind what it draws above what
        it was given. Per phase: minus what is kept free when any is, else what the cars give: a reservation is never offset
        by what another car draws (BattMind's start only sees a phase below 0). None while the phase sensors don't
        measure: BattMind then has no measurement either. Called from the event loop, no I/O."""
        if not self._metered():
            return None
        if priority not in HOME_BATTERY_PRIORITIES:
            priority = DEFAULT_HOME_BATTERY_PRIORITY
        counted = {coordinator.entry.entry_id for coordinator in self._counted_members()}
        keep = [0.0, 0.0, 0.0]  # current kept free per phase (positive): a reservation is never offset by another car's draw
        give = [0.0, 0.0, 0.0]  # what the cars behind the battery draw, up to what they were given
        for entry_id, coordinator in list(self.members.items()):
            request = self.requests.get(entry_id) or [0.0, 0.0, 0.0]
            # a car not calculated since a reload counts with what it was given
            wish = self.wishes[entry_id] if entry_id in self.wishes else request
            ahead = priority == "cars_first" or (priority == "urgent_cars_first" and self.urgent.get(entry_id, False))
            if not self._in_meter(coordinator):
                if entry_id not in counted:
                    continue  # another car of its shared charger stands for what the charger draws (_cars_draw): once
                draw = self._cars_draw([coordinator])  # counted carefully: what it was given without a reading
                if ahead:
                    keep = [k + max(w, d) for k, w, d in zip(keep, wish, draw)]
                else:
                    keep = [k + max(d - r, 0.0) for k, d, r in zip(keep, draw, request)]
                continue
            draw = self._fresh_draw(coordinator, counted)
            if ahead:
                keep = [k + max(w - d, 0.0) for k, w, d in zip(keep, wish, draw)]
                continue
            give = [g + min(d, r) for g, d, r in zip(give, draw, request)]
            if time.monotonic() - self._raised_at.get(entry_id, float("-inf")) < RAMP_UP:
                # a car behind the battery that was just given (more) current has not ramped up yet: the battery takes what it
                # draws now (up to what it was given) but not the rest of what it was given, or the battery starts on current
                # the car then draws and the phase goes above the fuse less the margin. Only for the ramp-up: a car that
                # draws less than it was given for good (a charger that tapers, a full battery) holds nothing back
                keep = [k + max(r - d, 0.0) for k, d, r in zip(keep, draw, request)]
        # BattMind's start only sees a phase below 0, its raise and cut use the whole number: where more than the dead band
        # is kept free that is all the battery gets (what the cars draw would cancel it, and a start would take the room), else
        # what the cars give less what is kept (a charger draws a little under its setpoint: that must not hide the draw)
        return [-k if k > SHARE_DEADBAND else g - k for k, g in zip(keep, give)]

    # ------------------------------------------------------------------ #
    # Capacity for one car (called by the coordinator before each job)
    # ------------------------------------------------------------------ #

    def snapshot_for(self, coordinator: CJPCoordinator, now: datetime.datetime) -> dict:
        entry_id = coordinator.entry.entry_id
        fuse = self.fuse()
        plan_fuse = self.plan_fuse()
        ahead = [self.members[e] for e in self.ahead(entry_id) if e in self.members]
        self._note_draws()
        house = self._house()
        metered = self._metered()
        self.house_now = list(self._last_house) if metered else house
        live = list(fuse)
        just_given, given_until = [0.0, 0.0, 0.0], None  # by the cars ahead: what they don't draw yet of it
        own_group = self._charger_group(coordinator)
        counted = {other.entry.entry_id for other in self._counted_members()}
        for other in ahead:
            if other.entry.entry_id not in counted or self._charger_group(other) == own_group:
                continue  # the same charger as this car, or one already counted through another of its cars
            # with phase sensors the real draw counts (they measure it), else the charger power sensor (_ahead_draw)
            # a car outside the phase meter is not in what the sensors show, so it counts as without phase sensors: with
            # what it was given until it is settled (a fresh 0 W right after a raise frees nothing), like the overload check
            if metered and self._in_meter(other):
                unknown = self._unknown_phases(other)  # not taken off the house (_house), so already counted there
                draw = [0.0, 0.0, 0.0] if unknown else self._car_draw(other, self.requests.get(other.entry.entry_id) or [0.0, 0.0, 0.0])
                undrawn, until = self._just_given(other, draw)
                just_given = [a + b for a, b in zip(just_given, undrawn)]
                given_until = min((at for at in (given_until, until) if at is not None), default=None)
            else:
                draw = self._ahead_draw(other)
            live = [a - b for a, b in zip(live, draw)]
        budget = live
        live = [max(a - h, 0.0) for a, h in zip(budget, house)]
        self._kept_back.pop(entry_id, None)
        # what the car has already (a car not calculated since the start has what it draws)
        has = self.requests.get(entry_id) or (self._draws[entry_id][-1][1] if entry_id in self._draws else [0.0, 0.0, 0.0])
        if metered and (measured := self._measured()) is not None:
            # a start or a raise gets no more than there is room for whichever sensor is ahead of the other: what a car began to draw
            # and the phase sensors may not show yet is not taken off them. Nor what a car ahead was just given and doesn't draw
            # yet. What the car has already is not cut by either, only by what the phase sensors show and the cars ahead draw
            most = [a - h for a, h in zip(budget, self._meter_less_cars(measured, careful=True))]
            shown = [min(a, max(b, given, 0.0)) for a, b, given in zip(live, most, has)]
            careful = [min(a, max(b - held, given, 0.0)) for a, b, held, given in zip(live, most, just_given, has)]
            unshown = any(math.floor(a) > math.floor(b) for a, b in zip(live, shown))
            if not any(math.floor(a) > math.floor(b) for a, b in zip(shown, careful)):
                given_until = None
            if unshown or given_until is not None:
                self._kept_back[entry_id] = (unshown, given_until)
            live = careful
        elif (readings := self._phase_readings()) != [None, None, None]:
            # one phase sensor gives nothing: on the others a raise still waits until they show what the cars began to draw (the cars
            # ahead count with at least what they were given here, _ahead_draw)
            house_most = self._meter_less_cars([value or 0.0 for value in readings], careful=True)
            live = [
                room if value is None else min(room, max(total - house_now, given, 0.0))
                for value, room, total, house_now, given in zip(readings, live, budget, house_most, has)
            ]
        self.available_now[entry_id] = live
        hour_capacity = {}
        start = now.replace(minute=0, second=0, microsecond=0)
        for offset in range(SITE_HOURS_AHEAD):
            hour = start + datetime.timedelta(hours=offset)
            capacity = [a - h for a, h in zip(plan_fuse, self._planned_house(hour.hour))]
            # the cars of one charger never charge at the same time: the most one of them has reserved, none for this car's own
            by_charger: dict[str, list[float]] = {}
            for other in ahead:
                group = self._charger_group(other)
                reserved = self.reservations.get(other.entry.entry_id, {}).get(hour)
                if reserved and group != own_group:
                    by_charger[group] = [max(a, b) for a, b in zip(by_charger.get(group, [0.0, 0.0, 0.0]), reserved)]
            for reserved in by_charger.values():
                capacity = [a - b for a, b in zip(capacity, reserved)]
            hour_capacity[hour] = self.to_charger(coordinator, [max(a, 0.0) for a in capacity])
        async_dispatcher_send(self.hass, SIGNAL_SITE_UPDATE)
        return {
            "live": self.to_charger(coordinator, live),
            "hour_capacity": hour_capacity,
            # no measurement (that all the sensors agree on) and no forecast: the plan has no room (_planned_house), which is missing data, not a real shortfall
            "house_unknown": self.has_phase_sensors and not self.house_forecast and not self._house_sure,
            "urgent_hours": float(self.config.get("urgent_trip_hours") or 12),
            "circuit_phases": self.circuit_phases(entry_id),
            # the live limit is the island limit (the plan's hours are not)
            "islanded": self.island_binds(),
        }

    @callback
    def update_from_result(self, coordinator: CJPCoordinator, site_result: dict) -> bool:
        """A car published its plan/request; recalculate the cars behind if it changed. True when the circuit values of the car's
        own charger action changed (the car then publishes the action)."""
        entry_id = coordinator.entry.entry_id
        # everything that can fail on the values themselves first, then all of them are stored: a caller that gets an error knows
        # that none of it counts here (coordinator.py _tell_site)
        reservation = {hour: self.to_grid(coordinator, amps) for hour, amps in (site_result.get("reservation") or {}).items()}
        request = self.to_grid(coordinator, site_result.get("request") or [0, 0, 0])
        wish = self.to_grid(coordinator, site_result.get("wish") or site_result.get("request") or [0, 0, 0])
        urgent = bool(site_result.get("urgent"))
        changed_order = self.urgent.get(entry_id) != urgent
        # the live request counts too: a car ahead that draws more (or less) changes what is left
        changed_plan = self.reservations.get(entry_id) != reservation or self.requests.get(entry_id) != request
        raised = any(new > old for new, old in zip(request, self.requests.get(entry_id) or [0.0, 0.0, 0.0]))
        self._note_given(entry_id, request)
        if raised:
            self._raised_at[entry_id] = time.monotonic()
        # a car not calculated since the start had what it drew
        had = self.requests.get(entry_id) or (self._draws[entry_id][-1][1] if entry_id in self._draws else [0.0, 0.0, 0.0])
        if any(new < old for new, old in zip(request, had)):
            self._lowered_at[entry_id] = time.monotonic()
        self.reservations[entry_id] = reservation
        self.requests[entry_id] = request
        self.wishes[entry_id] = wish
        self.urgent[entry_id] = urgent
        # the car's request counts from here on, so the car must publish it: what follows fails by itself, never the call

        def check_overload() -> None:
            if not self._metered() or not self._in_meter(coordinator):
                self._check_overload()

        def patch_other(other: str) -> None:
            if self.circuit_patch(self.members[other]):
                async_dispatcher_send(self.hass, self.members[other].signal, "charger_action")

        def patch_others() -> None:
            for other in self.circuit_members(entry_id):
                if other != entry_id:
                    self._apart(f"the circuit limit of {self.members[other].prefix}", lambda other=other: patch_other(other))

        def recalculate() -> None:
            if changed_order or self._recalculate_owed:
                # every car incl. this one: its result was calculated with its old place in the order
                self.recalculate_all()
            elif changed_plan:
                for other in self.behind(entry_id):
                    self._schedule_recalculate(other)

        patched: list[bool] = []
        if raised:
            # a car ahead that gets back the current a car behind took over: the car behind is limited at once, not first
            # when the car ahead's power shows it. Also for a car outside the phase meter: the sensors do not show it
            self._apart("the overload check", check_overload)
        self._apart("the cars' draw", self._note_draws)
        self._held.pop(entry_id, None)
        if entry_id in self._kept_back and sum(request) < sum(wish):
            self._held[entry_id] = self._kept_back[entry_id]
            self._schedule_held_check()
        # this car first: a car on the same charger reads these values when it is told below
        self._apart(f"the circuit limit of {coordinator.prefix}", lambda: patched.append(self.circuit_patch(coordinator)))
        # the other cars of the circuit publish the new sum at once (the master may be one of them)
        self._apart("the circuit limit of the other cars", patch_others)
        if changed_order:
            _LOGGER.info("Site: %s is %s", coordinator.prefix, "urgent, charging first" if urgent else "no longer urgent")
        # one that fails is owed: the next car that is told of recalculates them all
        self._recalculate_owed = not self._apart("the calculation of the other cars", recalculate)
        async_dispatcher_send(self.hass, SIGNAL_SITE_UPDATE)
        return any(patched)

    _recalculate_owed = False

    def _apart(self, name: str, step: Callable[[], None]) -> bool:
        """Run a step that must not take what comes after it down; a failure is logged once, until it works again."""
        try:
            step()
        except Exception:  # noqa: BLE001 - whatever it is
            if name not in self._apart_failed:
                _LOGGER.exception("Site: failed: %s (the rest goes on; not logged again until it has worked)", name)
            self._apart_failed.add(name)
            return False
        self._apart_failed.discard(name)
        return True

    def recalculate_all(self) -> None:
        for entry_id in self.members:
            self._schedule_recalculate(entry_id)

    def _schedule_recalculate(self, entry_id: str) -> None:
        if entry_id in self._pending:
            return

        @callback
        def _run(_now) -> None:
            self._pending.pop(entry_id, None)
            if (coordinator := self.members.get(entry_id)) is not None:
                coordinator.async_site_recalculate()

        self._pending[entry_id] = async_call_later(self.hass, RECALCULATE_DELAY, _run)
