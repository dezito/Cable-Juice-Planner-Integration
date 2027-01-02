"""The overload protection: a phase above its limit limits the last charging car at once."""
from __future__ import annotations

import datetime
import logging
import time

from homeassistant.core import Event, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval

from ..const import SIGNAL_SITE_UPDATE
from .common import STALE_CHECK_SECONDS

_LOGGER = logging.getLogger(__name__)

OVERLOAD_THROTTLE = 20  # s between two overload reactions for the same car


class SiteOverload:
    """Follows the phase, charger and grid sensors and limits a car at once when a phase is above its limit."""

    # ------------------------------------------------------------------ #
    # Overload protection
    # ------------------------------------------------------------------ #

    @callback
    def _phase_changed(self, _event: Event) -> None:
        metered = self._metered()
        if metered and not self._was_metered:
            # the meter measures again (or for the first time since the start): the cars were limited by the house's
            # estimate, or got nothing without any house data, until their next calculation
            self._house()
            self.recalculate_all()
        self._was_metered = metered
        self._check_overload()
        # after the overload check: the repair is only information and must never hold the protection up
        self._check_phase_units()
        async_dispatcher_send(self.hass, SIGNAL_SITE_UPDATE)  # the sensors show the new reading (the status, the load)

    @callback
    def _tick(self, _now: datetime.datetime) -> None:
        async_dispatcher_send(self.hass, SIGNAL_SITE_UPDATE)
        self._check_grid_power()

    @callback
    def _grid_changed(self, _event: Event) -> None:
        """The grid-available sensor changed: only an explicit on or off counts (_read_grid). Going into or out of island
        operation changes the cars' limit at once (the last charging car above the island limit is limited now, the cars are
        recalculated)."""
        before = self.islanded()
        self._read_grid()
        if self.islanded() == before:
            return
        _LOGGER.warning("Site: the grid is %s, the cars' limit is %s A per phase", "gone" if self.islanded() else "back", self.raw_fuses())
        if self.islanded():
            # every charging car, not only the last one (the overload check limits one car at a time): each one's job reads the
            # island limit less what the cars ahead of it draw
            for entry_id in self.order():
                if sum(self.requests.get(entry_id) or [0]) > 0:
                    self._last_overload[entry_id] = time.monotonic()
                    self.members[entry_id].async_site_limit()
        self.recalculate_all()
        async_dispatcher_send(self.hass, SIGNAL_SITE_UPDATE)

    @callback
    def _car_power_changed(self, _event: Event) -> None:
        """A charger's power or status changed: without (working) phase sensors these are the measurement (a car that
        starts to draw, or whose status now says it charges)."""
        if not self._metered() or self._outside_members():
            self._check_overload()
        self._apart("the cars' draw", self._note_draws)

    @callback
    def _check_overload(self) -> None:
        if self._metered():
            measured = self._measured()
            outside = self._outside_members()
            if outside and measured is not None:
                # the phase sensors do not measure these chargers: what they draw (counted carefully, like without phase
                # sensors) comes on top of what the sensors show, so the protection is never lower than with them inside
                measured = [m + o for m, o in zip(measured, self._cars_draw(outside))]
            self._limit_on_overload(measured)
        else:
            # the house too, when phase sensors are configured but measure nothing now (_house)
            readings = self._phase_readings()
            partly = readings != [None, None, None]
            if partly:
                self._keep_partly(readings)
            load = [car + house for car, house in zip(self._cars_draw(), self._house_estimate() if partly else self._house())]
            if partly:
                # one phase sensor gives nothing: the others still show what their phase carries, if that is more than the estimate
                outside = self._outside_members()
                extra = self._cars_draw(outside) if outside else [0.0, 0.0, 0.0]
                load = [guess if value is None else max(guess, value + more) for value, guess, more in zip(readings, load, extra)]
            self._limit_on_overload(load)

    def _schedule_overload_recheck(self) -> None:
        """Check again once the throttle has passed: a sensor that doesn't change again sends no new event."""
        if self._overload_recheck is not None:
            return

        @callback
        def _run(_now) -> None:
            self._overload_recheck = None
            self._check_overload()

        self._overload_recheck = async_call_later(self.hass, OVERLOAD_THROTTLE + 1, _run)

    def _track_car_power(self) -> None:
        """Follow the members' charger power and status sensors (the measurement when the phase sensors measure nothing)."""
        self._track_meter()
        if self._power_unsub is not None:
            self._power_unsub()
            self._power_unsub = None
        entities = sorted({
            c.config["charger"]["entity_ids"].get(key) or "" for c in self.members.values() for key in ("charger_power_entity_id", "status_entity_id")
        } - {""})
        if entities:
            unsubs = [
                async_track_state_change_event(self.hass, entities, self._car_power_changed),
                # a sensor that goes silent sends no event: its car counts with its request again once it is stale
                # (_settled), so the check also runs on a timer
                async_track_time_interval(self.hass, self._car_power_changed, datetime.timedelta(seconds=STALE_CHECK_SECONDS)),
            ]

            def _unsub() -> None:
                for unsub in unsubs:
                    unsub()

            self._power_unsub = _unsub

    def _limit_on_overload(self, measured: list[float] | None) -> None:
        """A phase above the fuse less the margin limits the last charging car on it at once.

        The margin is not a buffer the cars may use for a while: the plan, the live budget (fuse() in snapshot_for) and this
        check all use the fuse less the margin, so what the cars and the home battery draw together is limited to it as fast
        as the phase sensors report (a phase between that and the raw fuse used to wait for the next calculation)."""
        if measured is None:
            return
        fuses = self.fuse()
        if not any(m > f for m, f in zip(measured, fuses)):
            return
        # still above the limit after the reaction (or throttled): check again, while there is a car to limit (the house
        # alone above it is nothing CJP can change)
        if any(sum(self.requests.get(entry_id) or [0]) > 0 for entry_id in self.members):
            self._schedule_overload_recheck()
        # the last car with current on a phase that is above the limit (another car can't help it), else the last car with current: a
        # car may draw on another phase than it was given (a wrong phase order, a charger that has not changed to 1 phase yet)
        over = [phase for phase, (m, f) in enumerate(zip(measured, fuses)) if m > f]
        charging = [entry_id for entry_id in reversed(self.order()) if sum(self.requests.get(entry_id) or [0]) > 0]
        on_phase = [entry_id for entry_id in charging if any(self.requests[entry_id][phase] > 0 for phase in over)]
        for entry_id in (on_phase or charging)[:1]:
            if time.monotonic() - self._last_overload.get(entry_id, 0.0) < OVERLOAD_THROTTLE:
                return
            self._last_overload[entry_id] = time.monotonic()
            coordinator = self.members[entry_id]
            _LOGGER.warning("Site: phase current %s A above the fuse less the margin %s A, limiting %s", [round(m, 1) for m in measured], fuses, coordinator.prefix)
            coordinator.async_site_limit()
