"""Finds the car that is plugged in from what the cars report, the trial charge and the plug-in log."""
from __future__ import annotations

import datetime
import logging

from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from homeassistant.util import dt as dt_util

from ..car_detection import CONTRADICTION_AFTER
from ..const import (
    CHARGER_HELD_STATUS,
    CHARGER_READY_STATUS,
    CONF_ACTIVE_CAR,
    CONF_ACTIVE_CAR_AUTO,
    CONF_ACTIVE_CAR_METHOD,
    CONF_CHARGER_LIMITS,
    CONF_GUEST,
    CONF_NO_CAR,
    CONF_SITE,
    DOMAIN,
    METHOD_EXCLUDED,
    METHOD_ONLY_CANDIDATE,
    METHOD_HISTORY,
    METHOD_TRIAL_CHARGE,
    METHOD_PLUG_SENSOR,
    SIGNAL_CHARGER_LINKS,
    default_options,
)
from .common import PLUGGED_STATUS, active_car_id, candidate_cars, current_charger_id, _surely_unplugged
from .guest import find_car_auto, guest_substitute, _store_active_car
from .state import charger_action_state

_LOGGER = logging.getLogger(__name__)

GUESS_MIN_SAMPLES = 3  # decided plug-ins of the same weekday and time of day that the guess needs
GUESS_MIN_SHARE = 0.7  # of them, the likeliest car's share at least
GUESS_MIN_RATIO = 2  # and at least this many times the second car's count
# the trial charge: before the user is asked, the charger is let to charge at the lowest current, so that a sleeping car wakes
# and reports its plug-in. Once per plug-in, never longer than TRIAL_MAX (about 0.3 kWh at three phases), always ended by a stop
TRIAL_AMPS = 6
TRIAL_MIN = datetime.timedelta(minutes=2)
TRIAL_MAX = datetime.timedelta(minutes=4)  # under the blueprint's shortest "Restart after" (5 minutes)


class ChargerDetection:
    """Finds the plugged-in car (car_detection.py), and drops it when the cars' reports say otherwise."""

    def _free_car(self) -> str | None:
        """The one car that can use this charger, when it is on another one and surely not plugged in there."""
        cars = candidate_cars(self.hass, self.entry.entry_id)
        if len(cars) != 1 or self._no_auto or self.entry.data.get(CONF_NO_CAR):
            return None
        current = current_charger_id(cars[0])
        if current == self.entry.entry_id or not self._ready(cars[0].entry_id) or not _surely_unplugged(self.hass, current):
            return None
        return cars[0].entry_id

    def _plugged_elsewhere(self, car_id: str, found: bool = False) -> bool:
        """The car is taken to be the one plugged in on another charger: it is not on this one too. found: the car is found
        here from its own cable sensor, so it may leave a guest it only stands in for (another car takes the guest over)."""
        car = self.hass.config_entries.async_get_entry(car_id)
        current = current_charger_id(car) if car is not None else None
        if not (
            current is not None and current != self.entry.entry_id
            and active_car_id(self.hass, current) == car_id and not _surely_unplugged(self.hass, current)
        ):
            return False
        # the car only stands in for a guest there: it is free to be here when another car can take the guest over
        other = self.hass.config_entries.async_get_entry(current)
        return not (found and other is not None and other.data.get(CONF_GUEST) and guest_substitute(self.hass, other, car_id) is not None)

    async def _reread_cars(self) -> None:
        """The cars that want it are asked to read their cable and location again, then the cars are looked at again."""
        if await self._detector.async_reread():
            self._evaluate_cars()

    def finds_car(self, car_id: str) -> bool:
        """The car is being looked for: something is plugged in, nobody has chosen the car, and the user has not been asked yet
        (the wait for the cars to report, the trial charge, the cars reading their sensors again). The dashboards say so, so the
        silence before the question or the assumption is not taken for nothing happening."""
        if self._question is not None or not self._asked or not self._held():
            return False
        if not find_car_auto(self.entry) or self._no_auto or self.entry.data.get(CONF_NO_CAR):
            return False
        return not self._plugged_elsewhere(car_id)

    def _trial_phase_amps(self) -> dict[int, int] | None:
        """The current of a trial charge per phase, None when none can be made safely: the phases, the charger's maximum and the
        circuit's room are all known and enough for the lowest current."""
        # nothing is on the charger yet: the cars that can be are asked, and the lowest of what they say (and what the charger
        # itself limits) is used, so a car that disagrees can only make the trial smaller
        defaults, limits = default_options(), self.entry.data.get(CONF_CHARGER_LIMITS) or {}
        try:
            cars = candidate_cars(self.hass, self.entry.entry_id)
            phases = int(min(float(car.options.get("charging_phases", defaults.get("charging_phases"))) for car in cars))
            maximum = min(float(car.options.get("charging_max_amp", defaults.get("charging_max_amp"))) for car in cars)
            if limits.get("charging_phases") is not None:
                phases = min(phases, int(float(limits["charging_phases"])))
            if limits.get("charging_max_amp") is not None:
                maximum = min(maximum, float(limits["charging_max_amp"]))
        except (TypeError, ValueError):
            return None
        if phases not in (1, 3) or maximum < TRIAL_AMPS:
            return None
        _state, attributes = charger_action_state(self.hass, self.entry.entry_id, None)
        if attributes.get("site_limited"):
            return None
        amps = {}
        for phase in (1, 2, 3):
            amps[phase] = TRIAL_AMPS if phase <= phases else 0
            room = attributes.get(f"circuit_phase_{phase}_amps")
            if amps[phase] and not (isinstance(room, (int, float)) and not isinstance(room, bool) and room >= TRIAL_AMPS):
                return None  # the circuit's room is not known or is less than the trial needs
        return amps

    def trial_amps(self) -> dict[int, int] | None:
        """The current per phase while a trial charge runs (charger_action_state publishes it), else None."""
        return dict(self._trial["amps"]) if self._trial is not None else None

    @callback
    def _start_trial(self) -> bool:
        """Let the charger charge at the lowest current for a few minutes, so that the car that is plugged in wakes up and reports.

        Only when finding the car is on and nothing is chosen, nothing is charging already (the charge is the cars' report that
        we want), the car cannot be told from what they said, there is more than one car, once per plug-in.
        """
        cars = candidate_cars(self.hass, self.entry.entry_id)
        status = self._current_status()
        if (
            self._trial is not None or self._trial_done or not find_car_auto(self.entry) or self._no_auto
            or self.entry.data.get(CONF_NO_CAR) or len(cars) < 2 or not self._held()
            # the plug-in was seen by this unit (not after a restart), and the charger only waits: not held back by itself
            or self._detector.plugged_at is None or not self._plugged
            or status not in CHARGER_READY_STATUS or status in CHARGER_HELD_STATUS or self._draws_now()
            # a car that can report (a cable sensor and a location) is at home
            or not any(self._detector.is_home(car.entry_id) for car in cars) or self._detector.wait_for() <= datetime.timedelta()
            # no load balancing is there to count the trial: a grid connection is configured
            or any(entry.data.get(CONF_SITE) for entry in self.hass.config_entries.async_entries(DOMAIN))
            # the automation must set the current (else the charger starts on its own, up to its maximum)
            or not any(getattr(getattr(car, "runtime_data", None), "charger_amps_steps", False) for car in cars)
        ):
            return False
        amps = self._trial_phase_amps()
        if amps is None:
            return False
        wait_for = self._detector.wait_for()
        wait = min(max(wait_for, TRIAL_MIN), TRIAL_MAX)
        now = dt_util.utcnow()
        # it may be any of the cars: one that keeps the time free of grid power (quiet hours, a chosen hour) is not tried
        if any(car.runtime_data.grid_charging_blocked(moment) for car in cars if getattr(car, "runtime_data", None) for moment in (now, now + wait)):
            return False
        self._trial_done = True
        # covered: the trial lasts as long as the slowest car may take to report; else no report says nothing about a guest
        self._trial = {"started": now, "amps": amps, "drew": False, "covered": wait >= wait_for}
        self._cancel_trial = async_call_later(self.hass, wait.total_seconds(), self._trial_over)
        _LOGGER.info("%s: trial charge at %s A for %s to wake the cars", self.entry.title, TRIAL_AMPS, wait)
        async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)
        return True

    @callback
    def _end_trial(self) -> None:
        """The trial charge ends without a result (unplugged, a car chosen, the finding turned off): the charger stops again."""
        if self._cancel_trial:
            self._cancel_trial()
            self._cancel_trial = None
        if self._trial is not None:
            self._trial = None
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)

    @callback
    def _trial_over(self, _now) -> None:
        """The trial charge is over: stop, then see which car reported its plug-in in the meantime, else ask."""
        self._cancel_trial = None
        trial, self._trial = self._trial, None
        if trial is None:
            return
        drew = trial["drew"] or self._draws_now()
        if self._coordinator() is None:
            self.stop_requests += 1  # nobody to ask: the charger is stopped all the same
            self._asked = False
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)
            return
        self._ask_stop()  # always: the charger is stopped again whatever came of it
        if not self._held() or (coordinator := self._coordinator()) is None:
            return
        # the charger drew power and none of the cars of the house said it is theirs: a guest's car may be plugged in
        self._guest_suspected = drew and not self._detector.reported() and trial["covered"]
        if self._asked:
            self._notify(coordinator)

    @callback
    def _evaluate_cars(self) -> None:
        """Choose the car whose plug-in was seen, when only one was. Never in place of the user's choice.

        Only while the charger surely shows something plugged in: the car's plug-in is processed from that. Never with the
        charger's switch "Find the car automatically" off. A choice that came back after a short unplug is the exception: it
        is given up when another car reports a plug-in.
        """
        if self._provisional and self._plugged:
            chosen = self.entry.data.get(CONF_ACTIVE_CAR)
            if any(car != chosen for car in self._detector.reported()):
                self._provisional = False
                if chosen:
                    self._drop_found_car("another car reports a plug-in too")
                    return
                self._forget_no_car()  # the end of a "none": a car of the house arrived
        cars = candidate_cars(self.hass, self.entry.entry_id)
        if (
            not find_car_auto(self.entry) or self._no_auto or self.entry.data.get(CONF_NO_CAR)
            or not cars or self._current_status() not in PLUGGED_STATUS
        ):
            return
        chosen = active_car_id(self.hass, self.entry.entry_id)
        if len(cars) == 1:
            # the plug-in itself tells it: no other car can use this charger
            if chosen is None and (free := self._free_car()) is not None:
                _store_active_car(self.hass, self.entry, free, auto=True, method=METHOD_ONLY_CANDIDATE)
                async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)
            return
        # a car that was only assumed from the log is contradicted by any other car that is plugged in meanwhile
        reported = self._detector.reported(
            any_time=chosen is not None and self.entry.data.get(CONF_ACTIVE_CAR_METHOD) in (METHOD_HISTORY, METHOD_TRIAL_CHARGE, METHOD_EXCLUDED)
        )
        if chosen is not None:
            # a car that was assumed because the others are away or elsewhere is not dropped for the cable of a car that is surely
            # plugged in on another charger: that is where it went on (a cable near this plug-in has blocked the rule before)
            excluded = self.entry.data.get(CONF_ACTIVE_CAR_METHOD) == METHOD_EXCLUDED
            if self.entry.data.get(CONF_ACTIVE_CAR_AUTO) and any(
                car != chosen and not (excluded and self._on_another_charger(car)) for car in reported
            ):
                self._drop_found_car("another car reports a plug-in too")
        elif len(reported) > 1:
            # one of them leaving later does not tell that the other one is here
            self._no_auto = True
            if self._cancel_ask:
                self._cancel_ask()
                self._ask_later(None)
        elif reported and self._detector.is_home(reported[0]) and self._ready(reported[0]) and not self._plugged_elsewhere(reported[0], found=True):
            _LOGGER.info("%s: car found from its cable sensor", self.entry.title)
            # a car that reported while the trial charge ran (or because of it) is labelled so: its cable sensor is the evidence
            _store_active_car(self.hass, self.entry, reported[0], auto=True, method=METHOD_TRIAL_CHARGE if self._trial is not None else METHOD_PLUG_SENSOR)
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)
        if active_car_id(self.hass, self.entry.entry_id) is None:
            # a car that has just reported that it is away, or that another charger has got now, may be all that is needed
            self._assume_by_exclusion()

    def _awaited(self) -> list[str]:
        """The cars the rule waits for (to report once more that they are away): every other car says it is away now or is plugged in
        on another charger, and at least one is only away. Empty when the rule cannot apply, or nothing is left to wait for."""
        found = self._exclusion()
        if found is None or not all(self._on_another_charger(car_id) or self._detector.is_away(car_id) for car_id in found[1]):
            return []
        return [car_id for car_id in found[1] if not self._on_another_charger(car_id)]

    def _arriving(self) -> list[str]:
        """The cars that say they are away but may be the one plugged in here: the position is older than the way home."""
        return [
            car.entry_id for car in candidate_cars(self.hass, self.entry.entry_id)
            if self._detector.may_have_come_home(car.entry_id) and not self._plugged_elsewhere(car.entry_id, found=True)
        ]

    @callback
    def _assume_by_exclusion(self) -> bool:
        """The car that tells nothing of itself is the one plugged in: every other car reported after the plug-in that it is away
        from home. Only evidence of being elsewhere counts, never a state that says nothing. A car that reported its plug-in near
        the charger's is the evidence path's, not this one's. A car plugged in on another charger is ruled out at once. True when the
        car was chosen."""
        found = self._exclusion()
        if found is None:
            return False
        # a cable that went on near the plug-in blocks it also for a car on another charger: two plug-ins close together cannot
        # be told apart by one cable report
        if self._detector.seen_near_plug_in() or not all(
            self._on_another_charger(car_id) or self._detector.away_since_plug_in(car_id) for car_id in found[1]
        ):
            return False
        _LOGGER.info("%s: the other cars are away or on another charger, the car that tells nothing of itself is assumed", self.entry.title)
        self._question = None  # a question that is open is replaced on the phone by the message below, not taken away
        _store_active_car(self.hass, self.entry, found[0], auto=True, method=METHOD_EXCLUDED)
        async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)
        self._announce_assumed(found[0], "ui.charger_choice.assumed_away")
        return True

    def _ready(self, car_id: str) -> bool:
        """The car has started: it has a decision to publish and follows its plug-in and unplug."""
        entry = self.hass.config_entries.async_get_entry(car_id)
        return bool(getattr(getattr(entry, "runtime_data", None), "started", False))

    @callback
    def _drop_found_car(self, reason: str) -> None:
        """What was found does not hold: no car, and not another one instead, until the user chooses or unplugs."""
        _LOGGER.warning("%s: the car found from its sensors is no longer certain (%s): choose the car", self.entry.title, reason)
        self._no_auto = True
        _store_active_car(self.hass, self.entry, None)
        async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)

    def _checked_car(self, car_id: str) -> bool:
        """The car is the chosen one, and its cable is held against the choice: found from it, or kept over a short unplug.
        Never a guest's: the car that charges it is not where the guest is."""
        return (
            self.entry.data.get(CONF_ACTIVE_CAR) == car_id and not self.entry.data.get(CONF_GUEST)
            and bool(self.entry.data.get(CONF_ACTIVE_CAR_AUTO) or self._provisional)
        )

    def _cable_out(self, car_id: str) -> bool:
        """The car's cable says out. For a car only assumed from the log, an "out" that is older than the plug-in does not
        count: the car sleeps and has not reported since (that is why it was assumed)."""
        if self.entry.data.get(CONF_ACTIVE_CAR_METHOD) == METHOD_HISTORY:
            return self._detector.says_unplugged(car_id)
        return self._detector.is_unplugged(car_id)

    @callback
    def _chosen_car_unplugged(self, car_id: str) -> None:
        """A found car shows its cable out. The charger often reports a real unplug a little later, so wait for that."""
        if not self._checked_car(car_id):
            return

        @callback
        def _check(_now) -> None:
            self._cancel_contradiction = None
            if (
                self._plugged and self._checked_car(car_id) and self._cable_out(car_id)
            ):
                self._drop_found_car("its cable is out while the charger is plugged in")

        if self._cancel_contradiction:
            self._cancel_contradiction()
        self._cancel_contradiction = async_call_later(self.hass, CONTRADICTION_AFTER, _check)

    @callback
    def _recheck_found_car(self, status: str | None) -> None:
        """After a restart a car found from its cable sensor may already show its cable out: that sensor does not change
        again, so nothing else would ever tell. The same two minutes as for a cable that goes out later."""
        chosen = self.entry.data.get(CONF_ACTIVE_CAR)
        if (
            chosen and self.entry.data.get(CONF_ACTIVE_CAR_AUTO) and not self.entry.data.get(CONF_GUEST) and status in PLUGGED_STATUS
            and self._cancel_contradiction is None and self._cable_out(chosen)
        ):
            self._chosen_car_unplugged(chosen)

    @callback
    def _forget_no_car(self) -> None:
        """The user's "none" holds until the unplug."""
        self._confirm_none = False
        if self.entry.data.get(CONF_NO_CAR):
            self.hass.config_entries.async_update_entry(
                self.entry, data={key: value for key, value in self.entry.data.items() if key != CONF_NO_CAR}
            )
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)

    @callback
    def user_chose(self) -> None:
        """The user's word stands until the unplug, also when it is "no car"."""
        self._provisional = False
        self._confirm_none = False
        if self._plugged is not False:
            self._no_auto = True

    def _guessed_car(self) -> str | None:
        """The car that was almost always the one at this time of the week, when the log is clear and it can be here now."""
        if self._guest_suspected:
            return None  # the charger drew power and no car of the house said it is theirs: a guest's car, not the usual one
        counts: dict[str, int] = {}
        cars = {car.entry_id for car in candidate_cars(self.hass, self.entry.entry_id)}
        # as of the plug-in, not of now: an evening plug-in is compared with evenings, also when the hour is over at midnight
        plugged = self._detector.plugged_at or dt_util.utcnow()
        for item in self.log.same_weekday(plugged, weeks=12, window_minutes=180):
            if item["car"] in cars:
                counts[item["car"]] = counts.get(item["car"], 0) + 1
        total = sum(counts.values())
        if total < GUESS_MIN_SAMPLES:
            return None
        ranked = sorted(counts.items(), key=lambda item: -item[1])
        best, best_count = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0
        if best_count / total < GUESS_MIN_SHARE or best_count < GUESS_MIN_RATIO * second:
            return None
        # what the cars say now must not speak against it: at home (not unknown, not away), started, not on another charger
        if not self._detector.is_home(best) or not self._ready(best) or self._plugged_elsewhere(best):
            return None
        if self._detector.says_unplugged(best):
            return None  # its cable said out after this plug-in: a car that sleeps says nothing, but one that says out is not it
        return best

    @callback
    def _guess_car(self, _now) -> None:
        """Nobody answered for an hour: assume the car from the history, and say so (the question is replaced, silently)."""
        self._cancel_guess = None
        if (
            self._question is None or not self._held() or self._no_auto or not find_car_auto(self.entry)
            or self.entry.data.get(CONF_NO_CAR) or self._current_status() not in PLUGGED_STATUS
        ):
            return
        car_id = self._guessed_car()
        coordinator = self._coordinator()
        car = self.hass.config_entries.async_get_entry(car_id) if car_id else None
        if car is None or coordinator is None:
            return  # no clear car: the question stays open
        _LOGGER.info("%s: no answer for an hour, the car is assumed from the history", self.entry.title)
        self._question = None  # replaced on the phone by the message below, not taken away
        _store_active_car(self.hass, self.entry, car_id, auto=True, method=METHOD_HISTORY)
        async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)
        self._announce_assumed(car_id, "ui.charger_choice.assumed")
