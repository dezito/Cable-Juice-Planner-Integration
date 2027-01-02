"""What the phase sensors and the chargers' power sensors show: the house's current and what each car draws."""
from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ..const import CHARGER_COMPLETED_STATUS, CHARGER_NOT_READY_STATUS, CHARGER_PLUGGED_UNKNOWN_STATUS, StateSet
from ..utils.helpers import float_or_none
from ..utils.power import POWER_UNITS, apparent_va_factor, power_factor_to_w
from .common import OVERDRAW_SHARE, RAMP_UP, SHOWN_DEADBAND, _reported, _unreadable_phase_unit

if TYPE_CHECKING:
    from ..coordinator import CJPCoordinator

# the chargers' power sensors and the phase sensors report at different times. A phase reading taken this long after a car's draw
# changed surely shows it; until then the change does not count as part of what the phase sensors show (_unshown)
SHOWN_SECONDS = 20
HELD_CHECK_SECONDS = 10  # how often it is looked at whether a raise that was held back can be given
# a car ahead that is given new values again and again and takes no more: a raise to a current it was first given this long ago no longer
# counts as used by it for the cars behind (_just_given)
JUST_GIVEN_MOST = 300
# a charger status or power sensor that has not reported for this long frees no current (a lost cloud push keeps the
# last value: a car that starts would not be seen)
STALE_SECONDS = 300
# the charger's measured power below this counts as not drawing for a plugged-in status that does not say why (the charger's own
# HELD_DRAW_WATT, charger_unit/)
UNKNOWN_IDLE_W = 500.0
# charger statuses that surely mean "not charging": only then does a car's measured power free current (no phase sensors)
SETTLED_STATUS = StateSet(*CHARGER_COMPLETED_STATUS, *CHARGER_NOT_READY_STATUS, "ready_to_charge", "awaiting_start", "awaiting_authorization")
# the statuses of a charger without a car: it surely does not start on the current it was just given. Not "completed" (it starts again when
# the car's charge limit is raised) and not "off" (a charger that the car's automation turns on)
NO_CAR_STATUS = StateSet(*(status for status in CHARGER_NOT_READY_STATUS if status != "off"))


class SiteMeasurements:
    """Reads the phase sensors and the chargers' power sensors: the house's current and the cars' draw."""

    # ------------------------------------------------------------------ #
    # Measurements
    # ------------------------------------------------------------------ #

    def _amps(self, entity_id: str, voltage: float) -> float | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or (value := float_or_none(state.state)) is None or not math.isfinite(value):
            # nan/inf is no reading either (it would make every capacity nan)
            return None
        unit = state.attributes.get("unit_of_measurement")
        if _unreadable_phase_unit(unit):
            # an energy (Wh, kWh ...) is no current, a reactive power (var, kvar ...) only part of it: no measurement, so the
            # house counts with its last measurement or the forecast, or as the whole budget (the repair ISSUE_PHASE_UNITS
            # says why)
            return None
        if unit == "mA":
            return abs(value) / 1000
        # a power (mW, W, kW, MW, GW) is W on the phase's voltage, an apparent power (mVA, VA, kVA) VA on it: the current
        # itself, whatever the power factor (kVA read as amps was about 4 times too low, so it freed current there is not). Any other
        # unit and no unit are amps as before: a phase sensor protects the fuse and is never read lower than before (an energy
        # or a reactive power is no measurement, above)
        if unit in POWER_UNITS:
            return abs(value) * power_factor_to_w(unit) / voltage
        if (va_factor := apparent_va_factor(unit)) is not None:
            return abs(value) * va_factor / voltage
        return abs(value)

    def _phase_readings(self) -> list[float | None]:
        """Each phase sensor by itself: a sensor that gives nothing takes only its own phase with it (_measured needs all of them).

        None for all without the three of them set (the fuse is the cars' budget then) and while islanded (_measured)."""
        if not self.has_phase_sensors or self.islanded():
            return [None, None, None]
        voltage = float(self.config.get("voltage") or 230.0)
        values: list[float | None] = []
        for entity_id in self.phase_entities:
            state = self.hass.states.get(entity_id) if entity_id else None
            values.append(self._amps(entity_id, voltage) if state is not None and self._fresh(state) else None)
        return values

    def _measured(self) -> list[float] | None:
        """The phase sensors now; None when one has no number or has not reported within STALE_SECONDS (a meter that hangs
        at a low value would free current, and hide an overload).

        None while islanded: the phase sensors are on the grid side, they show nothing of what the house and the cars draw from
        the system without the grid (a valid 0 A would hide the cars' draw). The chargers' power sensors are then the measurement,
        as without phase sensors (the house counts 0 A: the island limit is what the cars may draw, see _house)."""
        readings = self._phase_readings()
        return None if any(value is None for value in readings) else readings

    def _car_draw(self, coordinator: CJPCoordinator, fallback: list[float] | None = None) -> list[float]:
        """What the car draws now per grid phase (from its charger power sensor, with phase sensors).

        Without a fresh reading in a power unit (no number, no or another unit, not reported within STALE_SECONDS) fallback counts
        when given: the car's request for a car ahead (a power sensor that hangs at 0 W must not free its current).
        Without fallback (the house) a stale reading counts at most what the car was given per phase: a reading that
        hangs high on a car the plan stopped must not make the house smaller, and a car that charges steadily (a
        sensor that only reports a change) must not count its own charging as the house."""
        charger = coordinator.config["charger"]
        voltage = float(charger["power_voltage"]) or 230.0
        entity_id = self._power_entity(coordinator)
        state = self.hass.states.get(entity_id) if entity_id else None
        watt = self._watt(entity_id)
        fresh = watt is not None and self._fresh(state)
        if not fresh and fallback is not None:
            return list(fallback)
        if watt is None or (not fresh and self._status_says_not_charging(coordinator)):
            # a stale reading of a charger whose fresh status says it doesn't charge (full, paused) is no draw
            return [0.0, 0.0, 0.0]
        request = self.requests.get(coordinator.entry.entry_id) or [0.0, 0.0, 0.0]
        phases = sum(1 for value in request if value > 0) or int(charger["charging_phases"])
        per_phase = watt / voltage / phases
        max_amp = float_or_none(charger.get("charging_max_amp"))
        if fallback is None and max_amp:
            # taken from the house: never more than the charger can draw (its max current and the voltage share). A reading
            # far above it must not make the house smaller and free the fuse's current; for a car ahead a higher reading only
            # counts more (conservative), so it is not capped there
            per_phase = min(per_phase, max_amp * (1 + OVERDRAW_SHARE))
        grid = [0.0, 0.0, 0.0]
        for i, grid_phase in enumerate(self._order(coordinator)):
            if i < phases:
                grid[grid_phase] += per_phase
        return grid if fresh else [min(draw, given) for draw, given in zip(grid, request)]

    def _planned_house(self, hour_of_day: int) -> list[float]:
        """House current per grid phase the plan counts on in an hour of the day, by the rule of _house(): the hour's forecast,
        else the highest hour of the forecast, else what the meter last showed, else the whole budget. Never an empty house
        for lack of data (without phase sensors the fuse is the cars' budget)."""
        forecast = self.house_forecast.get(hour_of_day)
        if forecast is None and self.house_forecast:
            forecast = [max(hour[i] for hour in self.house_forecast.values()) for i in range(3)]
        if forecast is not None:
            return forecast
        if not self.has_phase_sensors:
            return [0.0, 0.0, 0.0]
        return list(self._last_house) if self._house_measured else list(self.plan_fuse())

    def _house_estimate(self) -> list[float]:
        """House current per grid phase while a phase sensor gives nothing (the rule is in _house)."""
        forecast = self.house_forecast.get(dt_util.now().hour)
        if forecast is None and self.house_forecast:
            forecast = [max(hour[i] for hour in self.house_forecast.values()) for i in range(3)]
        if forecast is None and not self._house_measured:
            return list(self.fuse())
        partly = [seen if value is None else 0.0 for value, seen in zip(self._phase_readings(), self._last_partly)]
        return [max(values) for values in zip(self._last_house, partly, forecast or [0.0, 0.0, 0.0])]

    def _keep_partly(self, readings: list[float | None]) -> None:
        """Keep the house on the phases that are measured while another phase's sensor gives nothing (_house_estimate)."""
        most = self._meter_less_cars([value or 0.0 for value in readings], careful=True)
        self._last_partly = [last if value is None else high for value, last, high in zip(readings, self._last_partly, most)]

    def _house(self) -> list[float]:
        """House current per grid phase now, without the cars.

        Without phase sensors, or while islanded, 0 A (the fuse, or the island limit, is the cars' budget: the island limit is
        what the cars may draw, the house already taken off it; the phase sensors are on the grid side and show nothing of the
        house then, and the last measurement and the forecast are net grid import, which a home battery or solar hides).
        With phase sensors that measure nothing now (no number,
        not reported within STALE_SECONDS) the house is not 0 A but the higher of its last measured value and the hour's
        forecast (the highest hour of the forecast when this hour has none), per phase: a missing measurement must not
        free the house's current. Without any of them (after a start, before the meter reported) the house counts as the
        whole budget: no current for the cars until the meter reports (user choice). While only some of the
        sensors give nothing, a phase that is measured counts with the higher of what it shows and that estimate."""
        if not self.has_phase_sensors or self.islanded():
            return [0.0, 0.0, 0.0]
        measured = self._phase_readings()
        if any(value is None for value in measured):
            estimate = self._house_estimate()
            self._keep_partly(measured)
            seen = self._meter_less_cars([value or 0.0 for value in measured])
            return [guess if value is None else max(guess, now) for value, guess, now in zip(measured, estimate, seen)]
        house, most = self._meter_less_cars(measured), self._meter_less_cars(measured, careful=True)
        # a car's draw that the phase sensors may not show yet makes the house look smaller than it is: what is kept for a meter that
        # stops (and shown) stays what it was, as far as both allow
        self._last_house = [min(max(last, low), high) for last, low, high in zip(self._last_house, house, most)] if self._house_measured else most
        self._house_sure = self._house_sure or house == most
        self._house_measured = True
        self._last_partly = [0.0, 0.0, 0.0]
        return house

    def _meter_less_cars(self, measured: list[float], careful: bool = False) -> list[float]:
        """The phase sensors less what the cars behind the meter draw, per grid phase (a pure calculation).

        careful: less only what of it the phase sensors surely show (_unshown): the most the house can be."""
        cars = [0.0, 0.0, 0.0]
        outside_sensors = {self._power_entity(coordinator) for coordinator in self._outside_members()} - {""}
        for coordinator in self._counted_members():
            if not self._in_meter(coordinator):
                continue  # on its own meter: the phase sensors never measured it, so there is nothing to take off them
            if self._unknown_phases(coordinator):
                continue  # nothing is taken off a phase it may not draw on: the house counts higher, never lower
            if self._power_entity(coordinator) in outside_sensors:
                continue  # one power sensor for a car inside and one outside: its reading holds the outside car too, so
                # nothing is taken off the meter for it (the house counts higher, never lower)
            draw = self._car_draw(coordinator)
            if careful:
                draw = [d - u for d, u in zip(draw, self._unshown(coordinator, draw))]
            cars = [a + b for a, b in zip(cars, draw)]
        return [max(m - c, 0.0) for m, c in zip(measured, cars)]

    # The chargers' power sensors and the phase sensors report at different times

    def _notes(self) -> dict[str, dict[str, Any]]:
        """What is remembered of the cars' draw and current, by entry id: handed over to the site after a reload."""
        return {"draws": self._draws, "lowered": self._lowered_at, "given": self._given, "offered": self._offered}

    def _reading_age(self, entity_id: str) -> float:
        """Seconds since the sensor reported (also an unchanged value); infinite without a state."""
        reported = _reported(self.hass.states.get(entity_id)) if entity_id else None
        return max((dt_util.utcnow() - reported).total_seconds(), 0.0) if reported is not None else math.inf

    def _reading_before_cut(self, coordinator: CJPCoordinator) -> bool:
        """The charger's power reading may be from before the car's current was lowered, or before its status said that it stopped."""
        cut = self._lowered_at.get(coordinator.entry.entry_id, -math.inf)
        return time.monotonic() - cut - self._reading_age(self._power_entity(coordinator)) < SHOWN_SECONDS

    def _note_draws(self) -> None:
        """Remember what each car draws, when it changes. A power reading that may be from before the car's current was lowered
        counts at most what the car was given, and one from before its status said that it does not charge counts nothing (the phase
        sensors may show the cut or the stop first), until the power sensor reports SHOWN_SECONDS after it. Until then the noted draw
        only falls: a car that is given current again has not started because of an old reading. Not once the reading is stale: a sensor
        that only reports changes would hold the others for ever (_car_draw counts at most what the car was given then)."""
        if not self.has_phase_sensors:
            return
        now = time.monotonic()
        for entry_id, coordinator in self.members.items():
            draw, noted = self._car_draw(coordinator), self._draws.setdefault(entry_id, [])
            age = self._reading_age(self._power_entity(coordinator))
            most = self.requests.get(entry_id) or [0.0, 0.0, 0.0]
            if self._status_says_not_charging(coordinator):
                status = self.hass.states.get(coordinator.config["charger"]["entity_ids"]["status_entity_id"])
                stopped = now - (dt_util.utcnow() - status.last_changed).total_seconds()
                # what it drew when it stopped (not known so far back: the first that is known), not what it draws since: a car just
                # plugged in may draw before its status says so
                had = next((drawn for at, drawn in reversed(noted) if at <= stopped), noted[0][1] if noted else [])
                if any(d > SHOWN_DEADBAND for d in had):
                    self._lowered_at[entry_id] = max(self._lowered_at.get(entry_id, -math.inf), stopped)
                if now - stopped - age < SHOWN_SECONDS:
                    most = [0.0, 0.0, 0.0]
            if self._reading_before_cut(coordinator):
                if noted and age <= STALE_SECONDS:
                    most = [min(a, b) for a, b in zip(most, noted[-1][1])]
                draw = [min(d, m) for d, m in zip(draw, most)]
            if not noted or noted[-1][1] != draw:
                if noted and any(new > old + SHOWN_DEADBAND for new, old in zip(draw, noted[-1][1])):
                    self._offered.pop(entry_id, None)  # it takes what it is given
                noted.append((now, draw))
            while len(noted) > 1 and noted[1][0] < now - STALE_SECONDS - SHOWN_SECONDS:
                noted.pop(0)

    def _drawn_since_reading(self, coordinator: CJPCoordinator) -> list[list[float]]:
        """Per grid phase what the car drew SHOWN_SECONDS before the phase's reading was taken and at every change after it. A car
        that is not known so far back (after a start) counts as not drawing then."""
        noted = self._draws.get(coordinator.entry.entry_id) or []
        result = []
        for phase, entity_id in enumerate(self.phase_entities):
            since = time.monotonic() - min(self._reading_age(entity_id), STALE_SECONDS) - SHOWN_SECONDS
            first = max((index for index, (at, _draw) in enumerate(noted) if at <= since), default=None)
            result.append(([0.0] if first is None else []) + [draw[phase] for _at, draw in noted[first or 0:]])
        return result

    def _unshown(self, coordinator: CJPCoordinator, draw: list[float]) -> list[float]:
        """What of the car's draw the phase sensors may not show, per grid phase: what is above the least it drew since the reading
        was taken. Each car by itself, so another one that stops hides nothing."""
        above = [now - min(drawn) for now, drawn in zip(draw, self._drawn_since_reading(coordinator))]
        return [value if value > SHOWN_DEADBAND else 0.0 for value in above]

    def _all_shown(self) -> bool:
        """The phase sensors show what all the cars draw, and it is steady."""
        return self._metered() and all(
            max(drawn) - min(drawn) <= SHOWN_DEADBAND
            for coordinator in self._counted_members() if self._in_meter(coordinator) for drawn in self._drawn_since_reading(coordinator)
        ) and not any(
            any(self._unshown(coordinator, self._car_draw(coordinator))) for coordinator in self._counted_members() if self._in_meter(coordinator)
        )

    @callback
    def _schedule_held_check(self, first: bool = True) -> None:
        """The cars held back are calculated again once what held them is over, not first at their next run: when the phase sensors show
        what all the cars draw (a draw that keeps swinging gives no such moment: they wait for their next run then, as they did), or
        when the time of the current that a car ahead was just given is over."""
        now = time.monotonic()
        delays = [SHOWN_SECONDS + 1 if first else HELD_CHECK_SECONDS for unshown, _until in self._held.values() if unshown]
        delays += [max(until - now, 0.0) + 0.1 for _unshown, until in self._held.values() if until is not None]
        if not delays or (self._held_timer is not None and self._held_due <= now + min(delays)):
            return
        if self._held_timer is not None:
            self._held_timer()

        @callback
        def _run(_now) -> None:
            self._held_timer = None
            self._note_draws()
            shown = self._all_shown()
            for entry_id, (unshown, until) in list(self._held.items()):
                if (unshown and shown) or (until is not None and time.monotonic() >= until):
                    del self._held[entry_id]
                    if entry_id in self.members:
                        self.members[entry_id].async_site_recalculate()
            self._schedule_held_check(first=False)

        self._held_due = now + min(delays)
        self._held_timer = async_call_later(self.hass, min(delays), _run)

    def _note_given(self, entry_id: str, request: list[float]) -> None:
        """Remember what the car is given, when it changes (called before _raised_at knows of it), and what of it is no new raise: what it
        was first given JUST_GIVEN_MOST ago, has not taken any of since, and is given again."""
        now, noted = time.monotonic(), self._given.setdefault(entry_id, [])
        none = [0.0, 0.0, 0.0]
        old = noted[-1][1] if noted else none
        drawn = self._draws[entry_id][-1][1] if entry_id in self._draws else none
        if any(new > given for new, given in zip(request, old)) and (
            now - self._raised_at.get(entry_id, -math.inf) >= 2 * RAMP_UP  # the first raise in a while
            or (any(old) and all(d >= given - SHOWN_DEADBAND for d, given in zip(drawn, old)))  # it took all it had
        ):
            self._offered.pop(entry_id, None)
        offered = self._offered.setdefault(entry_id, [])
        if request != old:
            noted.append((now, request, next((most for at, most in reversed(offered) if at <= now - JUST_GIVEN_MOST), none)))
        most = offered[-1][1] if offered else none
        if any(new > top for new, top in zip(request, most)):
            offered.append((now, [max(new, top) for new, top in zip(request, most)]))
        while len(noted) > 1 and noted[1][0] <= now - RAMP_UP:
            noted.pop(0)

    def _just_given(self, coordinator: CJPCoordinator, draw: list[float]) -> tuple[list[float], float | None]:
        """What the car was given less than RAMP_UP ago and doesn't draw yet, per grid phase, and when some of that is over (monotonic).

        It counts as used for the cars behind (user choice): a car takes a moment to start. Only the part it was raised by: what it had all
        that time and doesn't draw goes to the cars behind. A charger without a car (a fresh status) holds nothing. Neither does a raise
        to what the car was first given JUST_GIVEN_MOST ago without taking any more (solar that comes and goes): each current is
        held for a while only, but a new one always gets its RAMP_UP."""
        since = time.monotonic() - RAMP_UP
        noted = self._given.get(coordinator.entry.entry_id)
        if not noted or self._no_car(coordinator):
            return [0.0, 0.0, 0.0], None
        had = before = [0.0, 0.0, 0.0]
        for at, given, known in noted:
            # the first one is what it had when the RAMP_UP began, or its first current
            had = given if at <= since else [min(g, max(h, k) if g > b else h) for g, h, k, b in zip(given, had, known, before)]
            before = given
        undrawn = [min(d, h) + g - h - d for d, h, g in zip(draw, had, before)]
        undrawn = [value if value > SHOWN_DEADBAND else 0.0 for value in undrawn]
        return undrawn, min(at + RAMP_UP for at, _given, _known in noted if at > since) if any(undrawn) else None

    def _no_car(self, coordinator: CJPCoordinator) -> bool:
        """The charger's status reported within STALE_SECONDS and says that no car is plugged in (NO_CAR_STATUS)."""
        state = self.hass.states.get(coordinator.config["charger"]["entity_ids"].get("status_entity_id") or "")
        return state is not None and coordinator.canonical_status(state.state) in NO_CAR_STATUS and self._fresh(state)

    # Without phase sensors the chargers' power sensors are the measurement

    def _power_entity(self, coordinator: CJPCoordinator) -> str:
        return coordinator.config["charger"]["entity_ids"].get("charger_power_entity_id") or ""

    def _watt(self, entity_id: str) -> float | None:
        """A charger power reading in W; None without a number, without a unit or with a unit that is not a power unit (never
        guessed: the car then counts with its request). An energy unit (Wh, kWh) is no reading either: it may be a meter picked
        as the power sensor, and load balancing protects the fuse."""
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or (value := float_or_none(state.state)) is None or not math.isfinite(value):
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit not in POWER_UNITS:
            return None
        return abs(value) * power_factor_to_w(unit)

    def _signed_watt(self, entity_id: str) -> float | None:
        """The reading of a power sensor in W with its sign (_watt is the magnitude)."""
        magnitude = self._watt(entity_id)
        if magnitude is None:
            return None
        state = self.hass.states.get(entity_id)
        raw = float_or_none(state.state) if state is not None else None
        return -magnitude if raw is not None and raw < 0 else magnitude

    def _worst_case(self, members: list[CJPCoordinator], watt: float, careful: bool = True) -> list[float]:
        """The most the cars on one power sensor can draw per grid phase with this power.

        Not more on a phase than they were given there while the charger keeps to that, but all of the power may be
        on one phase: a car can charge on fewer phases than it was given. Power clearly above all they were given is
        spread over the phases their chargers can use (an overdraw on fewer phases than given is not seen this way). A car drawing without having been given
        current (charging without a rule, which the plan stops) counts with all of it on each of its phases when
        careful (the budget of the cars behind it), else spread over its phases (the overload check, which would
        otherwise limit another car for a draw that is not there).
        """
        request = [0.0, 0.0, 0.0]
        for coordinator in members:
            request = [a + b for a, b in zip(request, self.requests.get(coordinator.entry.entry_id) or [0.0, 0.0, 0.0])]
        amps = watt / (float(members[0].config["charger"]["power_voltage"]) or 230.0)
        total = sum(request)
        if total > 0:
            measured = amps - total * OVERDRAW_SHARE  # up to this share more is the real voltage above the configured one
            if measured <= total:
                return [min(given, amps) if given > 0 else 0.0 for given in request]
            # a charger that takes clearly more than it was given in all (one that did not follow a limit yet): the power is
            # spread over the phases its charger can use (also those it was given nothing on: a charger that did not switch
            # to one phase), never less than it was given on a phase
            phases_of = set()
            for coordinator in members:
                phases = max(int(coordinator.config["charger"]["charging_phases"]), 1)
                phases_of.update(grid_phase for i, grid_phase in enumerate(self._order(coordinator)) if i < phases)
            phases_of.update(i for i, given in enumerate(request) if given > 0)
            spread = measured / len(phases_of)
            return [max(given, spread) if i in phases_of else given for i, given in enumerate(request)]
        grid = [0.0, 0.0, 0.0]
        for coordinator in members:
            phases = max(int(coordinator.config["charger"]["charging_phases"]), 1)
            for i, grid_phase in enumerate(self._order(coordinator)):
                if i < phases:
                    grid[grid_phase] = max(grid[grid_phase], amps if careful else amps / phases)
        return grid

    def _settled(self, coordinator: CJPCoordinator) -> bool:
        """The car's measured power may free its current: past the ramp-up after a raise (the charger needs a moment
        to start), and a charger status that surely is not charging (SETTLED_STATUS). A power sensor that hangs at
        0 W while the car charges must not give its current away, so a status that may also mean charging (on,
        connected, ready …), an unknown one or none counts as charging. A plugged-in status that does not say why (Zaptec
        connected_finished, OCPP Preparing ...: CHARGER_PLUGGED_UNKNOWN_STATUS) frees it only while the measured power is below
        UNKNOWN_IDLE_W. Both the status and the power sensor must have reported within STALE_SECONDS (a lost cloud push leaves
        the last values)."""
        if time.monotonic() - self._raised_at.get(coordinator.entry.entry_id, float("-inf")) < RAMP_UP:
            return False
        status_id = coordinator.config["charger"]["entity_ids"].get("status_entity_id") or ""
        state = self.hass.states.get(status_id) if status_id else None
        if state is None or not self._fresh(state):
            return False
        status = coordinator.canonical_status(state.state)
        # the power sensor too: a stale 0 W is no proof that the car doesn't draw
        power = self.hass.states.get(self._power_entity(coordinator)) if self._power_entity(coordinator) else None
        if power is None or not self._fresh(power):
            return False
        if status in SETTLED_STATUS:
            return True
        # plugged in, and the charger does not say whether the car charges (Zaptec connected_finished, OCPP Preparing ...): the
        # measured power decides; a reading that is not a power is no proof either
        watt = self._watt(self._power_entity(coordinator))
        # Preparing is no proof of a stop: OCPP 2.0.1 shows it while the car charges, so it never frees the current
        return (
            status in CHARGER_PLUGGED_UNKNOWN_STATUS and str(status).strip().lower() != "preparing"
            and watt is not None and abs(watt) < UNKNOWN_IDLE_W
        )

    def _status_says_not_charging(self, coordinator: CJPCoordinator) -> bool:
        """The charger's status reported within STALE_SECONDS and surely means not charging (SETTLED_STATUS)."""
        status_id = coordinator.config["charger"]["entity_ids"].get("status_entity_id") or ""
        state = self.hass.states.get(status_id) if status_id else None
        return state is not None and coordinator.canonical_status(state.state) in SETTLED_STATUS and self._fresh(state)

    @staticmethod
    def _fresh(state) -> bool:
        """The sensor reported (also an unchanged value) within STALE_SECONDS."""
        reported = getattr(state, "last_reported", None) or state.last_updated
        return (dt_util.utcnow() - reported).total_seconds() <= STALE_SECONDS

    def _ahead_draw(self, coordinator: CJPCoordinator) -> list[float]:
        """What a car ahead takes from the budget per grid phase, without phase sensors.

        Its charger power sensor shows what it really draws, so current it was given but doesn't use (a car that
        doesn't start, a full battery) goes to the cars behind. It counts with what it was given without a reading,
        on a power sensor it shares with another car (that shows the other car too, e.g. the asking car), or while not
        :meth:`_settled`.
        """
        request = list(self.requests.get(coordinator.entry.entry_id) or [0.0, 0.0, 0.0])
        entity_id = self._power_entity(coordinator)
        shared = any(self._power_entity(other) == entity_id for other in self._counted_members() if other is not coordinator)
        if not entity_id or shared or (watt := self._watt(entity_id)) is None:
            return request
        # the other cars' phases only while it is not known which of them draws
        members = self._group_members(coordinator) if self._unknown_phases(coordinator) else [coordinator]
        worst = self._worst_case(members, watt)
        if not self._settled(coordinator):
            return [max(a, b) for a, b in zip(worst, request)]
        return worst

    def _cars_draw(self, members: list[CJPCoordinator] | None = None) -> list[float]:
        """The cars' draw per grid phase from their power sensors (each sensor once), for the overload check.

        Like the budget: a sensor without a reading, or with a car on it that is not :meth:`_settled`, counts with at
        least what its cars were given. So a car whose current went to the car behind and that starts after all (its
        status says charging, or it got more current) is an overload at once, also when its power sensor is slow.

        members: only these cars (the ones outside the phase meter); all of them by default."""
        total = [0.0, 0.0, 0.0]

        def key(coordinator: CJPCoordinator) -> str:
            # cars without a power sensor share nothing: each is its own group (not one group "")
            return self._power_entity(coordinator) or f"entry:{coordinator.entry.entry_id}"

        # of a shared charger the active car; all its cars while it is not known which of them draws, as their phases count
        counted = {coordinator.entry.entry_id for coordinator in self._counted_members()}
        by_entity: dict[str, list[CJPCoordinator]] = {}
        for coordinator in self.members.values():
            if coordinator.entry.entry_id in counted or self._unknown_phases(coordinator):
                by_entity.setdefault(key(coordinator), []).append(coordinator)
        wanted = {key(coordinator) for coordinator in members} if members is not None else None
        for group, sharing in by_entity.items():
            # a sensor shared with a car that is not asked for still counts all its cars (it shows them together): too
            # much, never too little
            if wanted is not None and group not in wanted:
                continue
            entity_id = self._power_entity(sharing[0])
            request = [0.0, 0.0, 0.0]
            for coordinator in sharing:
                request = [a + b for a, b in zip(request, self.requests.get(coordinator.entry.entry_id) or [0.0, 0.0, 0.0])]
            watt = self._watt(entity_id) if entity_id else None
            if watt is None:
                draw = request
            else:
                draw = self._worst_case(sharing, watt, careful=False)
                if not all(self._settled(coordinator) for coordinator in sharing):
                    draw = [max(a, b) for a, b in zip(draw, request)]
            total = [a + b for a, b in zip(total, draw)]
        return total

    def _metered(self) -> bool:
        """The phase sensors measure now. Configured but without a number, the chargers' power sensors are the measurement,
        as without phase sensors, and the house counts with its last measured value or the forecast (_house)."""
        return self.has_phase_sensors and self._measured() is not None

    def _voltage(self) -> float:
        return float(self.config.get("voltage") or 230.0)
