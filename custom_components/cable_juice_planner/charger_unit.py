"""Charger entries: a charger of its own, which cars are linked to.

A car entry keeps its charger options (the engine reads them). The charger entry is made from
them and shows the structure: grid connection - charger - cars. A car stores the entry ids of
its chargers and which of them is its default one.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import datetime
import logging
import secrets
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval

from homeassistant.util import dt as dt_util

from .car_detection import CONTRADICTION_AFTER, CarDetector
from .plug_log import PlugLog
from .site import charger_devices, circuit_of, update_circuits
from .upgrade_notice import async_note_linked_car
from .utils.helpers import float_or_none
from .utils.power import power_factor_to_w
from .const import (
    CHARGER_CHARGING_STATUS,
    CHARGER_HELD_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGER_FACING_ATTRIBUTES,
    CHARGER_KEY_FIELDS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_PLUGGED_UNKNOWN_STATUS,
    CHARGER_READY_STATUS,
    CHARGER_LIMIT_KEYS,
    CHARGER_SHARED_KEYS,
    CIRCUIT_ENTITY_KEYS,
    CONF_ACTIVE_CAR,
    CONF_ACTIVE_CAR_AUTO,
    CONF_ACTIVE_CAR_METHOD,
    CONF_CAR_NAME,
    CONF_CHOSEN_AT,
    CONF_CIRCUITS,
    CONF_CHARGER_ENTITIES,
    CONF_CHARGER_LIMITS,
    CONF_CHARGER_NUMBER,
    CONF_CHARGER_SETTINGS,
    CONF_CHARGER_UNIT,
    CONF_CHARGERS,
    CONF_CURRENT_CHARGER,
    CONF_DEFAULT_CHARGER,
    CONF_FIND_CAR_AUTO,
    CONF_GUEST,
    CONF_GUEST_MOVED,
    CONF_LAST_CAR,
    CONF_NEEDS_CHARGER,
    CONF_NO_CAR,
    CONF_SITE,
    DOMAIN,
    MANUFACTURER,
    METHOD_GUEST,
    METHOD_MANUAL,
    METHOD_EXCLUDED,
    METHOD_ONLY_CANDIDATE,
    METHOD_HISTORY,
    METHOD_TRIAL_CHARGE,
    NOTIFY_BUTTONS,
    METHOD_PLUG_SENSOR,
    SIGNAL_CHARGER_LINKS,
    SIGNAL_CHARGER_QUESTION,
    SITE_TITLE,
    TITLE,
    default_options,
    is_car_entry,
    is_charger_entry,
    normalize_state,
)

_LOGGER = logging.getLogger(__name__)

_LOCK_KEY = "charger_link_lock"
_MOVING_KEY = "moving_cars"
SHARED_CHARGER_ISSUE = "shared_charger"
PLUGGED_STATUS = CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS
# with no car chosen: how often a charger that still draws is asked to stop again, and what counts as drawing
HELD_CHECK_MINUTES = 5
HELD_DRAW_WATT = 500
# a car the user chose while nothing was plugged in counts for the next plug-in only this long
CHOSEN_LAPSES_AFTER = datetime.timedelta(minutes=10)
# an unplug shorter than this is the same plug-in (a charger that restarts, a cable that is pushed in again)
SAME_PLUG_IN = datetime.timedelta(seconds=120)
# a car's position that was reported this long ago and says away is old: the car may be asleep (the buttons put it first)
STALE_AWAY_AFTER = datetime.timedelta(hours=1)
# the question was not answered for this long: the car that is almost always the one at this time of the week is assumed
GUESS_AFTER = datetime.timedelta(hours=1)
# the guest's charge a car handed over is moved to the car that ends it: first when the guest has been unplugged for a while (the
# last car has closed its session), then again when that car's session was still open
GUEST_MOVE_DELAY = 20.0
GUEST_MOVE_RETRY = 120.0
GUEST_MOVE_ATTEMPTS = 5
GUESS_MIN_SAMPLES = 3  # decided plug-ins of the same weekday and time of day that the guess needs
GUESS_MIN_SHARE = 0.7  # of them, the likeliest car's share at least
GUESS_MIN_RATIO = 2  # and at least this many times the second car's count
# the trial charge: before the user is asked, the charger is let to charge at the lowest current, so that a sleeping car wakes
# and reports its plug-in. Once per plug-in, never longer than TRIAL_MAX (about 0.3 kWh at three phases), always ended by a stop
TRIAL_AMPS = 6
TRIAL_MIN = datetime.timedelta(minutes=2)
TRIAL_MAX = datetime.timedelta(minutes=4)  # under the blueprint's shortest "Restart after" (5 minutes)


class ChargerUnit:
    """Runtime data of a charger entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.loaded = reload_key(entry)
        self.stop_requests = 0  # counted up while no car is chosen: the automations send stop again
        self._asked = False  # which car it is has been asked for, for what is plugged in now
        self._plugged: bool | None = None  # the last status that surely said so: unavailable in between is no new plug-in
        # no more finding the car until the unplug: the user chose, or what the cars reported contradicted a choice
        self._no_auto = False
        # a "none" that was stored before this start: the plug may have changed while Home Assistant was down, so the user is asked
        # once more (the charger stays stopped meanwhile); the user's own answer or the unplug ends it
        self._confirm_none = bool(entry.data.get(CONF_NO_CAR))
        self._detector = CarDetector(hass, self._evaluate_cars, self._chosen_car_unplugged)
        self.log = PlugLog(hass, entry.entry_id)
        self._detector.on_interval = self.log.set_interval
        self._remembered: dict[str, Any] | None = None  # the choice that was made while plugged in, for a short unplug
        self._unplugged_at: datetime.datetime | None = None
        # a choice that came back after a short unplug: given up, and the user asked, when another car reports a plug-in or the
        # chosen car's cable goes out (what the cars reported after the replug was not known when it came back)
        self._provisional = False
        self._question: str | None = None  # the nonce of the question that is open: only its buttons answer it
        self._restoring = False  # the choice comes back as soon as the cars have seen the plug-in
        self._cancel_ask: Callable[[], None] | None = None
        self._cancel_guess: Callable[[], None] | None = None  # the question has been open for an hour: the likeliest car is assumed
        self._trial: dict[str, Any] | None = None  # the trial charge that is running: when it started, its amps, whether it drew
        self._cancel_trial: Callable[[], None] | None = None
        self._trial_done = False  # a trial charge has been made for what is plugged in now
        self._guest_suspected = False  # the trial made the charger draw power, and no car of the house reported: a guest's car?
        self._cancel_contradiction: Callable[[], None] | None = None
        self._cancel_move: Callable[[], None] | None = None  # the guest's charge is moved to the car that ended the guest

    async def async_load_log(self) -> None:
        """The plug-in log, and how often the cars' sensors report that it has learned."""
        await self.log.async_load()
        self._detector.intervals.update(self.log.intervals)

    # ------------------------------------------------------------------ #
    # No car chosen: the cars see nothing plugged in (they are away), so the charger itself is watched
    # ------------------------------------------------------------------ #

    @callback
    def async_start_watching(self) -> list[Callable[[], None]]:
        entities = self.entry.data.get(CONF_CHARGER_ENTITIES) or {}
        unsubs = [
            async_dispatcher_connect(self.hass, SIGNAL_CHARGER_LINKS, self._links_changed),
            async_track_time_interval(self.hass, self._check_drawing, datetime.timedelta(minutes=HELD_CHECK_MINUTES)),
        ]
        if status_id := entities.get("status_entity_id"):
            unsubs.append(async_track_state_change_event(self.hass, [status_id], self._status_changed))
        self._detector.async_watch(candidate_cars(self.hass, self.entry.entry_id))
        unsubs.append(self.hass.bus.async_listen("mobile_app_notification_action", self._notification_action))
        unsubs.append(self._stop_detecting)
        if any(record.get("to") for record in self.entry.data.get(CONF_GUEST_MOVED) or []):
            self.schedule_guest_move(GUEST_MOVE_RETRY)  # a restart between the guest and the move of its charge
        return unsubs

    @callback
    def _stop_detecting(self) -> None:
        self._detector.async_stop()
        self._cancel_timers()
        if self._question is not None or self._asked:  # unloaded (disabled, removed): the dashboards of the cars stop asking
            self._question, self._asked = None, False
            persistent_notification.async_dismiss(self.hass, f"cjp_charger_{self.entry.data.get(CONF_CHARGER_NUMBER)}_choose_car")
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_QUESTION)

    @callback
    def _cancel_timers(self) -> None:
        for cancel in (self._cancel_ask, self._cancel_guess, self._cancel_contradiction, self._cancel_trial, self._cancel_move):
            if cancel:
                cancel()
        # a trial charge that is running is not kept: the charger stops charging with the published state of an unloaded unit
        self._cancel_ask = self._cancel_guess = self._cancel_contradiction = self._cancel_trial = self._cancel_move = None
        self._trial = None

    @callback
    def schedule_guest_move(self, delay: float = GUEST_MOVE_DELAY, attempt: int = 0) -> None:
        """Move the guest's charge that cars handed over to the car that ended the guest, after ``delay`` seconds."""
        if self._cancel_move:
            self._cancel_move()

        @callback
        def _run(_now) -> None:
            self._cancel_move = None
            self.entry.async_create_background_task(
                self.hass, async_move_guest_history(self.hass, self.entry.entry_id, attempt), "cjp_move_guest_history"
            )

        self._cancel_move = async_call_later(self.hass, delay, _run)

    def _held(self) -> bool:
        """Which car is on the charger cannot be told: several can use it, or its one car is on another, and none is chosen."""
        return bool(candidate_cars(self.hass, self.entry.entry_id)) and active_car_id(self.hass, self.entry.entry_id) is None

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

    def _coordinator(self):
        """A set up car of the charger (its texts are loaded): it knows the charger's states and how the user is notified."""
        cars = candidate_cars(self.hass, self.entry.entry_id)
        return next((car.runtime_data for car in cars if getattr(getattr(car, "runtime_data", None), "texts", None)), None)

    def _status(self, state) -> str | None:
        coordinator = self._coordinator()
        if state is None or coordinator is None:
            return None
        # the unit's own status entity: its integration's states and the blueprint lists of this charger (not the first car's)
        return normalize_state(coordinator.canonical_status_for(getattr(state, "entity_id", None), state.state))

    def _current_status(self) -> str | None:
        status_id = (self.entry.data.get(CONF_CHARGER_ENTITIES) or {}).get("status_entity_id")
        return self._status(self.hass.states.get(status_id)) if status_id else None

    def waits_for_car(self) -> bool:
        """Something is plugged in here and it is not known which car it is (nor said that it is none of them: an answer from
        before a restart is asked for again)."""
        if (self.entry.data.get(CONF_NO_CAR) and not self._confirm_none) or not self._held():
            return False
        return self.last_plugged() is True

    def last_plugged(self) -> bool | None:
        """Whether something is plugged in: a status that says neither (unavailable) keeps what was last surely seen."""
        status = self._current_status()
        if status in PLUGGED_STATUS:
            return True
        return False if status in CHARGER_NOT_READY_STATUS else self._plugged

    @callback
    def _see_charger(self, status: str | None) -> None:
        """Keep what the status surely says. A change between the two is a plug-in or an unplug seen as it happens."""
        if status in CHARGER_NOT_READY_STATUS:
            if self._plugged:
                self._detector.charger_unplugged()
                self._unplugged_at = dt_util.utcnow()
            self._plugged, self._no_auto, self._provisional = False, False, False
        elif status in PLUGGED_STATUS:
            plugged_in, self._plugged = self._plugged is False, True
            if plugged_in:
                if self._unplugged_at is None or dt_util.utcnow() - self._unplugged_at >= SAME_PLUG_IN:
                    self._trial_done = self._guest_suspected = False  # another plug-in; a short unplug is the same one
                self._detector.charger_plugged_in()
                if not self._restore_choice():
                    self.log.open(dt_util.utcnow())
                if find_car_auto(self.entry) and len(candidate_cars(self.hass, self.entry.entry_id)) > 1 and self._detector.wants_reread():
                    self.entry.async_create_background_task(self.hass, self._reread_cars(), name="cjp_reread_cars")

    @callback
    def _status_changed(self, event: Event) -> None:
        new, old = self._status(event.data.get("new_state")), self._status(event.data.get("old_state"))
        if self._plugged is None:
            self._see_charger(old)
        was = self._plugged
        self._see_charger(new)
        if new in CHARGER_NOT_READY_STATUS:
            self._forget_no_car()
            self.hass.loop.call_soon(async_place_cars, self.hass)  # a car that was here may go back to its default one
            self._forget_question()
            persistent_notification.async_dismiss(self.hass, f"cjp_charger_{self.entry.data.get(CONF_CHARGER_NUMBER)}_assumed_car")
            # a chosen car that is still starting does not see this unplug (a started one drops the choice itself)
            chosen = self.entry.data.get(CONF_ACTIVE_CAR)
            entry = self.hass.config_entries.async_get_entry(chosen) if chosen else None
            # nor one that is not moved here yet
            if was and chosen and (not self._ready(chosen) or entry is None or current_charger_id(entry) != self.entry.entry_id):
                _store_active_car(self.hass, self.entry, None, keep_memory=True)
                async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)
        elif new in PLUGGED_STATUS:
            if was is False and new != old:
                self._lapse_old_choice()
            # plugged in (a charger such as Easee may start by itself then), it started charging, or the car was lost
            # while the status said nothing and nobody has been asked
            if self._held() and self._free_car() is None and not self._restoring and new != old and (was is not True or not self._asked or new in CHARGER_CHARGING_STATUS):
                self._ask_stop()
            if new != old:
                # after the cars' own listeners have seen this status: choosing a car now is a plug-in of its own for it
                self.hass.loop.call_soon(self._evaluate_cars)
        if self._plugged is not was:
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_QUESTION)  # the cars' charger select puts the likeliest charger first

    # ------------------------------------------------------------------ #
    # Finding the plugged-in car (car_detection.py)
    # ------------------------------------------------------------------ #

    @callback
    def note_choice(self, car_id: str | None, auto: bool, none: bool, method: str | None, chosen_at, keep: bool) -> None:
        """What was chosen while plugged in is kept, for an unplug that is over in two minutes. A choice dropped while the
        charger shows something plugged in is gone for good; one dropped by the unplug itself (keep) is not."""
        if car_id is not None:
            self._remembered = None if chosen_at is not None else {"car": car_id, "auto": auto, "method": method}
        elif none:
            self._remembered = {"car": None, "auto": False, "method": METHOD_MANUAL}
        elif not keep:
            self._remembered = None

    @callback
    def _restore_choice(self) -> bool:
        """A replug within two minutes of an unplug is the same plug-in: the choice that was made comes back, unless the
        chosen car shows its cable out or is away, or another car's cable went on in between. Only the choice comes back:
        everything the cars do at an unplug has been done."""
        remembered, unplugged_at = self._remembered, self._unplugged_at
        self._remembered = self._unplugged_at = None
        if remembered is None or unplugged_at is None or dt_util.utcnow() - unplugged_at > SAME_PLUG_IN:
            return False
        if self.entry.data.get(CONF_ACTIVE_CAR) or self.entry.data.get(CONF_NO_CAR):
            return False
        car_id = remembered["car"]
        if remembered["method"] == METHOD_EXCLUDED:
            return False  # what the other cars said then is not what they say now: ruled out again, with the new reports
        if any(other != car_id for other in self._detector.reported()):
            return False  # another car's cable went on: this is not what was there (also the end of a "none")
        if remembered["auto"] and not find_car_auto(self.entry):
            return False  # nothing is chosen from the cars' reports with the finding turned off
        if car_id is not None:
            cars = {car.entry_id for car in candidate_cars(self.hass, self.entry.entry_id)}
            # the car of a guest's charge is not here: its own cable and place say nothing about the guest
            own = remembered["method"] != METHOD_GUEST
            if (
                car_id not in cars or not self._ready(car_id) or self._plugged_elsewhere(car_id)
                or (own and (self._detector.went_out_since(car_id, unplugged_at) or self._detector.location_of(car_id) not in (None, "home")))
                # a car found from its cable shows that cable now: not what was found (a choice of the user's is not checked
                # against a sensor that may be behind)
                or (own and remembered["auto"] and self._detector.is_unplugged(car_id))
            ):
                return False
        # after the cars' own listeners have seen this status, as for a car found: else a car that gets the charger back
        # here and in its own listener would process the one plug-in twice
        self._restoring = True
        self.hass.loop.call_soon(self._apply_restore, remembered)
        return True

    @callback
    def _apply_restore(self, remembered: dict[str, Any]) -> None:
        self._restoring = False
        car_id = remembered["car"]
        if (
            not self._plugged or self.entry.data.get(CONF_ACTIVE_CAR) or self.entry.data.get(CONF_NO_CAR)
            or (car_id is not None and car_id not in {car.entry_id for car in candidate_cars(self.hass, self.entry.entry_id)})
        ):
            if self._plugged:
                self.log.open(dt_util.utcnow())  # it is a plug-in of its own after all
                if self._held() and self._free_car() is None:
                    self._ask_stop()  # the choice does not come back: asked as for any plug-in
            return
        _LOGGER.info("%s: unplugged for less than two minutes, the choice of the car is kept for now", self.entry.title)
        self._provisional = True
        _store_active_car(
            self.hass, self.entry, car_id, auto=remembered["auto"], none=car_id is None, method=remembered["method"],
            guest=remembered["method"] == METHOD_GUEST,
        )
        async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)

    @callback
    def _lapse_old_choice(self) -> None:
        """A car the user chose while nothing was plugged in is the answer for the plug-in that follows soon. Later it is
        what was chosen once, and the car is found or asked for as if nothing had been chosen."""
        chosen_at = self.entry.data.get(CONF_CHOSEN_AT)
        if not chosen_at or not self.entry.data.get(CONF_ACTIVE_CAR):
            return
        at = dt_util.parse_datetime(chosen_at)
        if at is None or dt_util.utcnow() - at > CHOSEN_LAPSES_AFTER:
            _store_active_car(self.hass, self.entry, None)
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)

    async def _reread_cars(self) -> None:
        """The cars that want it are asked to read their cable and location again, then the cars are looked at again."""
        if await self._detector.async_reread():
            self._evaluate_cars()

    def asks_about(self, car_id: str) -> bool:
        """The user has been asked which car is plugged in here and has not answered, and this car can be the one: not one that
        is plugged in on another charger (its dashboard says to choose the car, the dashboards of the cars on a charger do not)."""
        if self._question is None or (self.entry.data.get(CONF_NO_CAR) and not self._confirm_none):
            return False  # no question, or the user answered "none" (the question stays open for the buttons of the phone)
        return not self._plugged_elsewhere(car_id)

    def finds_car(self, car_id: str) -> bool:
        """The car is being looked for: something is plugged in, nobody has chosen the car, and the user has not been asked yet
        (the wait for the cars to report, the trial charge, the cars reading their sensors again). The dashboards say so, so the
        silence before the question or the assumption is not taken for nothing happening."""
        if self._question is not None or not self._asked or not self._held():
            return False
        if not find_car_auto(self.entry) or self._no_auto or self.entry.data.get(CONF_NO_CAR):
            return False
        return not self._plugged_elsewhere(car_id)

    async def _ask_after_reread(self) -> None:
        """Before the user is asked: what the cars say now may tell which car it is."""
        await self._reread_cars()
        if self._asked and self._held() and (coordinator := self._coordinator()) is not None:
            self._ask_or_trial(coordinator)

    @callback
    def _ask_user(self, coordinator) -> None:
        """Ask which car it is, after the cars that want it have read their sensors again."""
        if find_car_auto(self.entry) and not self._no_auto and self._detector.wants_reread() and len(candidate_cars(self.hass, self.entry.entry_id)) > 1:
            self.entry.async_create_background_task(self.hass, self._ask_after_reread(), name="cjp_ask_car")
        else:
            self._ask_or_trial(coordinator)

    @callback
    def _ask_or_trial(self, coordinator) -> None:
        """Before the user is asked: the car the others are away from, else a trial charge, when it can be made."""
        if self._assume_by_exclusion():
            return
        if not self._start_trial():
            self._notify(coordinator)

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

    def _on_another_charger(self, car_id: str) -> bool:
        """The car is plugged in on another charger, and that is surely so: the charger is loaded, its status says something is plugged
        in (not only that it is not surely unplugged), and the car is there because the user said so, its cable sensor found it, or it
        is the one car that charger has on its default charger (not a car assumed from the log or by ruling out the others, not an
        only candidate on a further charger, which may be a guest, and not a guest's charge): a car is in one place, so it is not the
        one plugged in here."""
        car = self.hass.config_entries.async_get_entry(car_id)
        other = self.hass.config_entries.async_get_entry(current_charger_id(car) or "") if car is not None else None
        unit = getattr(other, "runtime_data", None)
        if (
            car is None or other is None or other.entry_id == self.entry.entry_id or not isinstance(unit, ChargerUnit)
            or not unit._plugged or unit._current_status() not in PLUGGED_STATUS or other.data.get(CONF_GUEST)
            or not self._plugged_elsewhere(car_id) or active_car_id(self.hass, other.entry_id) != car_id
        ):
            return False
        if other.data.get(CONF_ACTIVE_CAR) == car_id:
            return other.data.get(CONF_ACTIVE_CAR_METHOD) in (METHOD_MANUAL, METHOD_PLUG_SENSOR, METHOD_TRIAL_CHARGE)
        return not may_be_a_guest(car, other.entry_id)

    def _exclusion(self) -> tuple[str, list[str]] | None:
        """(the car, the other cars) when the car could be assumed by ruling out the others at this plug-in: the one car that tells
        nothing of itself (no cable sensor and no location), started and not on another charger, with nothing chosen, the finding
        on, a plug-in seen by this unit and no suspicion of a guest."""
        cars = candidate_cars(self.hass, self.entry.entry_id)
        if (
            len(cars) < 2 or not find_car_auto(self.entry) or self._no_auto or self.entry.data.get(CONF_NO_CAR)
            or not self._held() or not self._plugged or self._detector.plugged_at is None or self._guest_suspected
            or self._trial is not None or self._current_status() not in PLUGGED_STATUS
        ):
            return None
        silent = [car.entry_id for car in cars if self._detector.tells_nothing(car.entry_id)]
        if len(silent) != 1 or not self._ready(silent[0]) or self._plugged_elsewhere(silent[0]):
            return None
        # another charger of that car that something is plugged in on and nobody has chosen the car for (it could be that one), or
        # that has the car chosen already but has not moved it yet (a car is on one charger: that one has it)
        car = self.hass.config_entries.async_get_entry(silent[0])
        for other in chargers_of(self.hass, car) if car is not None else []:
            unit = getattr(other, "runtime_data", None)
            if (
                other.entry_id != self.entry.entry_id and isinstance(unit, ChargerUnit) and unit._plugged
                and (unit._held() or other.data.get(CONF_ACTIVE_CAR) == silent[0])
            ):
                return None
        return silent[0], [car.entry_id for car in cars if car.entry_id != silent[0]]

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

    @callback
    def _links_changed(self) -> None:
        """The cars or the choice changed: with something plugged in and no car chosen, charging stops now."""
        async_place_cars(self.hass)
        self._detector.async_watch(candidate_cars(self.hass, self.entry.entry_id))
        status = self._current_status()
        self._see_charger(status)
        if status in CHARGER_NOT_READY_STATUS:
            self._forget_no_car()  # unplugged while Home Assistant was down
        self._evaluate_cars()  # e.g. the car that reported its plug-in has started now
        self._recheck_found_car(status)
        if self._trial is not None and (not find_car_auto(self.entry) or self._no_auto or self.entry.data.get(CONF_NO_CAR)):
            self._end_trial()  # the user chose "none" or a car, or turned the finding off: the charger stops again at once
            if not find_car_auto(self.entry) and not self._no_auto and not self.entry.data.get(CONF_NO_CAR):
                self._ask_later(None)  # the finding was turned off: nothing more is waited for, ask now
        if not find_car_auto(self.entry) and self._cancel_ask:
            # the finding was turned off while the user was not asked yet: ask now
            self._cancel_ask()
            self._ask_later(None)
        if not self._held():
            self._forget_question()
        elif self.entry.data.get(CONF_NO_CAR) and self._asked and not self._confirm_none:
            persistent_notification.async_dismiss(self.hass, f"cjp_charger_{self.entry.data.get(CONF_CHARGER_NUMBER)}_choose_car")
        elif not self._asked and not self._restoring and status in PLUGGED_STATUS and self._free_car() is None:
            self._ask_stop()

    @callback
    def _check_drawing(self, _now) -> None:
        """No car chosen and still charging: ask for the stop again."""
        if not self._held() or self._trial is not None:
            return
        if self._draws_now():
            self._ask_stop()

    def _draws_now(self) -> bool:
        entities = self.entry.data.get(CONF_CHARGER_ENTITIES) or {}
        state = self.hass.states.get(entities.get("charger_power_entity_id") or "")
        value = float_or_none(state.state) if state is not None else None
        factor = power_factor_to_w(state.attributes.get("unit_of_measurement")) if value is not None else None
        return self._current_status() in CHARGER_CHARGING_STATUS or bool(value is not None and factor and abs(value) * factor > HELD_DRAW_WATT)

    @callback
    def _ask_stop(self) -> None:
        if self._trial is not None:
            # the trial charge asks the charger to charge: that it does is what it is for (the stop comes when the trial is over)
            self._trial["drew"] = self._trial["drew"] or self._current_status() in CHARGER_CHARGING_STATUS
            return
        coordinator = self._coordinator()
        if coordinator is None:
            return
        # above every car's own count: the blueprint sends stop when the number rises, also when it was a car's before
        counts = [
            (car.runtime_data.attributes.get("charger_action") or {}).get("stop_request") or 0
            for car in sharing_cars(self.hass, self.entry.entry_id) if getattr(car, "runtime_data", None) is not None
        ]
        self.stop_requests = max([self.stop_requests, *counts]) + 1
        first, self._asked = not self._asked, True
        _LOGGER.info("%s: no car chosen, asking for stop (request %s)", self.entry.title, self.stop_requests)
        if first:
            wait = self._detector.time_left()
            if not wait and (awaited := self._awaited()):
                wait = self._detector.away_wait(awaited)  # the cars that are away may report once more
            elif not wait:
                wait = self._detector.arrival_wait(self._arriving())  # one of them may have just come home
            if not find_car_auto(self.entry) or self._no_auto or not wait:
                self._ask_user(coordinator)
            else:
                self._cancel_ask = async_call_later(self.hass, wait.total_seconds(), self._ask_later)
        async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)

    @callback
    def _ask_later(self, _now) -> None:
        """No car was found in time."""
        self._cancel_ask = None
        if not self._asked or not self._held():
            return
        if (coordinator := self._coordinator()) is None:
            self._asked = False  # nobody to ask now: again at the next status
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_QUESTION)  # the dashboards stop saying that the car is being found
            return
        if find_car_auto(self.entry) and not self._no_auto and (left := self._detector.time_left()):
            # a car that said it was away at the plug-in has come home meanwhile: it gets the time of a car at home
            self._cancel_ask = async_call_later(self.hass, left.total_seconds(), self._ask_later)
            return
        self._ask_user(coordinator)

    def _position_rank(self, car_id: str) -> int:
        """0: the car says it is away, but that was long ago (the car sleeps: its cable never reported, so it may well be the
        one), 1: home or not known, 2: away a moment ago. Never chosen from: only the order of the buttons."""
        location = self._detector.location_of(car_id)
        if location in (None, "home"):
            return 1
        age = self._detector.location_age(car_id)
        return 0 if age is not None and age >= STALE_AWAY_AFTER else 2

    @callback
    def _ranked_cars(self) -> list[ConfigEntry]:
        """The cars that can be here, the likeliest first: a car whose old position says away first (it may be asleep), then
        the cars at home, then those that are away; within them by how often they were the car at this time of the week, then
        the car chosen last. Every car is offered; what a sensor says is never what chooses the car here."""
        cars = candidate_cars(self.hass, self.entry.entry_id)
        seen: dict[str, int] = {}
        for item in self.log.same_weekday(dt_util.utcnow(), weeks=12, window_minutes=180):
            seen[item["car"]] = seen.get(item["car"], 0) + 1
        last = self.entry.data.get(CONF_LAST_CAR)
        return sorted(
            cars,
            key=lambda car: (
                self._position_rank(car.entry_id),
                -seen.get(car.entry_id, 0),
                car.entry_id != last,
            ),
        )

    @callback
    def _question_actions(self, coordinator, nonce: str) -> list[dict[str, str]]:
        """The buttons of the question: the cars (a guest's car after the two likeliest), and "Choose car" for the rest when
        they do not all fit. The companion app on Android shows three at most."""
        number = self.entry.data.get(CONF_CHARGER_NUMBER)
        prefix = f"CJP{number}_{nonce}_"
        options = [{"action": f"{prefix}{car.entry_id}", "title": car_label(car)} for car in self._ranked_cars()]
        if guest_car_id(self.hass, self.entry) is not None:
            # first when the trial charge drew power and no car said it is theirs
            options.insert(0 if self._guest_suspected else 2, {"action": f"{prefix}guest", "title": coordinator.t("ui.charger_choice.guest")})
        if len(options) > NOTIFY_BUTTONS:  # the Android companion app shows three actions at most
            options = options[: NOTIFY_BUTTONS - 1]
            options.append({"action": "URI", "title": coordinator.t("ui.charger_choice.action"), "uri": f"entityId:select.cjp_charger_{number}_active_car"})
        return options

    @callback
    def _notify(self, coordinator) -> None:
        if self.entry.data.get(CONF_NO_CAR) and not self._confirm_none:
            return  # the user has answered
        number = self.entry.data.get(CONF_CHARGER_NUMBER)
        title = coordinator.t("ui.charger_choice.title", charger=self.entry.title)
        message = coordinator.t("ui.charger_choice.message_guest" if self._guest_suspected else "ui.charger_choice.message", charger=self.entry.title)
        # the way to the select is always in the persistent notification, also for a notify service that shows no buttons
        link = f"[{coordinator.t('ui.charger_choice.action')}](/config/entities?search=cjp_charger_{number}_active_car)"
        persistent_notification.async_create(self.hass, f"{message}\n\n{link}", title=title, notification_id=f"cjp_charger_{number}_choose_car")
        self._question = nonce = secrets.token_hex(4)
        if self._cancel_guess is None:  # counted from the first question of this plug-in, not restarted by a repeated one
            self._cancel_guess = async_call_later(self.hass, GUESS_AFTER.total_seconds(), self._guess_car)
        actions = self._question_actions(coordinator, nonce)
        # the same tag every time: what the user answers replaces the question on the phone, and a repeated question does not ring
        data = {"actions": actions, "tag": f"cjp_charger_{number}_choose_car"}
        self.entry.async_create_task(
            self.hass, coordinator._async_notify({"message": message, "title": title, "data": data}), name="cjp_choose_car"
        )
        # last: the dashboards of the cars show it (a signal of its own: the links did not change)
        async_dispatcher_send(self.hass, SIGNAL_CHARGER_QUESTION)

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

    @callback
    def _announce_assumed(self, car_id: str, text: str) -> None:
        """Say which car was assumed and why (a text of ui.charger_choice): the question on the phone is replaced silently, and the
        message stays in Home Assistant to read (the choice closes the question there)."""
        coordinator, car = self._coordinator(), self.hass.config_entries.async_get_entry(car_id)
        if coordinator is None or car is None:
            return
        number = self.entry.data.get(CONF_CHARGER_NUMBER)
        data = {"actions": [], "tag": f"cjp_charger_{number}_choose_car", "alert_once": True}
        message = coordinator.t(text, charger=self.entry.title, car=car_label(car))
        title = coordinator.t("ui.charger_choice.title", charger=self.entry.title)
        persistent_notification.async_create(self.hass, message, title=title, notification_id=f"cjp_charger_{number}_assumed_car")
        self.entry.async_create_task(
            self.hass, coordinator._async_notify({"message": message, "title": title, "data": data}), name="cjp_choose_car_assumed"
        )

    @callback
    def notify_guest_moved(self, leaving: ConfigEntry | None, substitute: ConfigEntry, found_on: ConfigEntry) -> None:
        """Tell the user that the guest is charged with another car's switches now: the car it stood in for is back."""
        coordinator = self._coordinator()
        if coordinator is None or leaving is None:
            return
        message = coordinator.t(
            "ui.charger_choice.guest_moved", car=car_label(leaving), found=found_on.title, charger=self.entry.title, substitute=car_label(substitute)
        )
        title = coordinator.t("ui.charger_choice.title", charger=self.entry.title)
        self.entry.async_create_task(
            self.hass, coordinator._async_notify({"message": message, "title": title, "data": {"tag": f"cjp_charger_{self.entry.data.get(CONF_CHARGER_NUMBER)}_guest_moved"}}),
            name="cjp_guest_moved",
        )

    @callback
    def _notification_action(self, event: Event) -> None:
        """A button of the question was pressed (the companion app). The first answer wins; later ones, from another phone or an
        old notification, change nothing."""
        number = self.entry.data.get(CONF_CHARGER_NUMBER)
        action = str(event.data.get("action") or "")
        prefix = f"CJP{number}_{self._question}_"
        if self._question is None or not action.startswith(prefix):
            return
        choice = action[len(prefix):]
        nonce, self._question = self._question, None
        coordinator = self._coordinator()
        cars = {car.entry_id: car for car in candidate_cars(self.hass, self.entry.entry_id)}
        if choice == "guest":
            car = self.hass.config_entries.async_get_entry(guest_car_id(self.hass, self.entry) or "")
            if car is None or not async_set_guest(self.hass, self.entry):
                self._question = nonce  # not possible now: the question stays open
                return
            text = ("ui.charger_choice.selected_guest", {"charger": self.entry.title, "car": car_label(car)})
        elif choice in cars:
            async_set_active_car(self.hass, self.entry, choice)
            text = ("ui.charger_choice.selected", {"charger": self.entry.title, "car": car_label(cars[choice])})
        else:
            self._question = nonce
            return
        if coordinator is not None:
            title = coordinator.t("ui.charger_choice.title", charger=self.entry.title)
            data = {"actions": [], "tag": f"cjp_charger_{number}_choose_car", "alert_once": True}
            self.entry.async_create_task(
                self.hass, coordinator._async_notify({"message": coordinator.t(text[0], **text[1]), "title": title, "data": data}),
                name="cjp_choose_car_answered",
            )

    @callback
    def _clear_phone(self) -> None:
        """The question is no longer open and nothing is said in its place (the car was found from its sensors, chosen in the
        select, or unplugged): it is taken off the phones too (the companion app only, another service would show the command)."""
        if (coordinator := self._coordinator()) is None:
            return
        data = {"tag": f"cjp_charger_{self.entry.data.get(CONF_CHARGER_NUMBER)}_choose_car"}
        self.entry.async_create_task(
            self.hass, coordinator._async_live_update({"message": "clear_notification", "data": data}), name="cjp_choose_car_cleared"
        )

    @callback
    def _forget_question(self) -> None:
        # the dashboards ask, or say that the car is being found: both stop
        was_open = self._question is not None or self._asked
        if self._question is not None:
            self._clear_phone()
        self._question = None
        if self._cancel_ask:
            self._cancel_ask()
            self._cancel_ask = None
        if self._cancel_guess:
            self._cancel_guess()
            self._cancel_guess = None
        self._end_trial()
        if self._asked:
            self._asked = False
            persistent_notification.async_dismiss(self.hass, f"cjp_charger_{self.entry.data.get(CONF_CHARGER_NUMBER)}_choose_car")
        if was_open:
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_QUESTION)  # last: the dashboards of the cars stop asking

    @callback
    def async_check_shared_issue(self) -> None:
        """A repair while several cars use the charger: choose the car, and update the charger automations."""
        issue_id = shared_issue_id(self.entry.entry_id)
        cars = candidate_cars(self.hass, self.entry.entry_id)
        if len(cars) < 2:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key=SHARED_CHARGER_ISSUE,
            translation_placeholders={"charger": self.entry.title, "cars": ", ".join(car_label(car) for car in cars)},
        )

    @callback
    def async_check_active_car(self) -> None:
        """Drop a choice that no longer holds: the car left the charger, or only one car uses it now.

        Else a car that comes back later would be taken for the plugged-in one without being chosen.
        """
        chosen = self.entry.data.get(CONF_ACTIVE_CAR)
        if chosen is None:
            return
        cars = {car.entry_id: car for car in candidate_cars(self.hass, self.entry.entry_id)}
        # a car with one charger that is alone on it needs no choice; one with several keeps it until the unplug
        if chosen not in cars or (len(cars) < 2 and not _several_chargers(cars[chosen])):
            _store_active_car(self.hass, self.entry, None)


def car_automation_issue_id(car_id: str) -> str:
    return f"car_automation_commands_charger_{car_id}"


def old_blueprint_issue_id(car_id: str) -> str:
    return f"old_blueprint_in_use_{car_id}"


def shared_issue_id(charger_id: str) -> str:
    return f"{SHARED_CHARGER_ISSUE}_{charger_id}"


def reload_key(entry: ConfigEntry) -> tuple:
    """What the charger's entities are made from: the chosen car and the kept settings change without a reload."""
    kept = (CONF_ACTIVE_CAR, CONF_ACTIVE_CAR_AUTO, CONF_ACTIVE_CAR_METHOD, CONF_CHOSEN_AT, CONF_FIND_CAR_AUTO, CONF_GUEST, CONF_GUEST_MOVED, CONF_LAST_CAR, CONF_CHARGER_SETTINGS, CONF_NO_CAR)
    return entry.title, {key: value for key, value in entry.data.items() if key not in kept}, dict(entry.options)


@callback
def current_charger_id(car: ConfigEntry) -> str | None:
    """The charger whose sensors and limits the car has now: its default one, unless it has been moved to another.

    It can be one the car may no longer use, until the car has been moved from it (async_move_car).
    """
    return car.data.get(CONF_CURRENT_CHARGER) or car.data.get(CONF_DEFAULT_CHARGER)


def _with_links(data, chargers: list[str], default: str | None, current: str | None) -> dict[str, Any]:
    """A car's data with these charger links; the current one is only stored when it is not the default one."""
    result = {key: value for key, value in data.items() if key != CONF_CURRENT_CHARGER}
    result.update({CONF_CHARGERS: chargers, CONF_DEFAULT_CHARGER: default})
    if current and current != default:
        result[CONF_CURRENT_CHARGER] = current
    return result


@callback
def sharing_cars(hass: HomeAssistant, charger_id: str) -> list[ConfigEntry]:
    """The cars that use this charger now: it is their current one and they are not disabled."""
    return [car for car in car_entries(hass) if current_charger_id(car) == charger_id and not car.disabled_by]


@callback
def candidate_cars(hass: HomeAssistant, charger_id: str) -> list[ConfigEntry]:
    """The cars that can be on this charger: those that can use it and those on it now, but not disabled ones."""
    return [
        car for car in car_entries(hass)
        if not car.disabled_by and (charger_id in (car.data.get(CONF_CHARGERS) or []) or current_charger_id(car) == charger_id)
    ]


def _several_chargers(car: ConfigEntry) -> bool:
    return len(car.data.get(CONF_CHARGERS) or []) > 1


@callback
def duplicated_charger_sensor(hass: HomeAssistant, car: ConfigEntry) -> str:
    """The action sensor of the car's charger, when a car with several chargers can use it too: it has an automation of
    its own then, which another one of this car's sensor would repeat. "" when not, or for such a car itself.
    """
    charger_id = current_charger_id(car)
    charger = hass.config_entries.async_get_entry(charger_id) if charger_id else None
    if charger is None or _several_chargers(car) or not any(_several_chargers(other) for other in candidate_cars(hass, charger_id)):
        return ""
    return f"sensor.cjp_charger_{charger.data.get(CONF_CHARGER_NUMBER)}_charger_action"


def may_be_a_guest(car: ConfigEntry, charger_id: str) -> bool:
    """What is plugged in on this charger may not be the car, also when no other car can use it: a further charger of
    the car. On its default charger the car is taken to be what is plugged in, as on a car's only charger.
    """
    return _several_chargers(car) and car.data.get(CONF_DEFAULT_CHARGER) != charger_id


def charger_history_mixed(hass: HomeAssistant, car: ConfigEntry) -> bool:
    """Which charger and which car a past hour of the recorder belongs to cannot be told for this car."""
    return _several_chargers(car) or charger_is_shared(hass, car)


@callback
def active_car_id(hass: HomeAssistant, charger_id: str) -> str | None:
    """The car on this charger: its only one, else the one the user chose. None when it cannot be told."""
    cars = candidate_cars(hass, charger_id)
    charger = hass.config_entries.async_get_entry(charger_id)
    said_none = charger is not None and charger.data.get(CONF_NO_CAR) is True
    if len(cars) == 1 and current_charger_id(cars[0]) == charger_id and not (said_none and may_be_a_guest(cars[0], charger_id)):
        return cars[0].entry_id
    chosen = charger.data.get(CONF_ACTIVE_CAR) if charger is not None else None
    return chosen if any(car.entry_id == chosen for car in cars) else None


@callback
def charger_source(hass: HomeAssistant, car: ConfigEntry) -> tuple[str, bool]:
    """Whose decision about the charger this car publishes, and whether the charger is held stopped.

    A car alone on its charger (or without one) publishes its own. On a charger several cars use, all publish the active
    car's, so that their automations never work against each other. With no active car they all publish the same stop,
    based on one of them.
    """
    charger_id = current_charger_id(car)
    cars = sharing_cars(hass, charger_id) if charger_id else []
    ids = [other.entry_id for other in cars]
    if car.entry_id not in ids or len(candidate_cars(hass, charger_id)) < 2:
        return car.entry_id, False
    # a car chosen here that is still to be moved here has its decision for another charger: stop until then
    if (active := active_car_id(hass, charger_id)) in ids:
        return active, False
    loaded = [other.entry_id for other in cars if getattr(other, "runtime_data", None) is not None]
    return (loaded or ids)[0], True


@callback
def charger_link_attributes(hass: HomeAssistant, car: ConfigEntry) -> dict[str, Any]:
    """The charger the car is on now, and the charger's status and power entities: attributes of the car's action sensor, so the
    car's automation (or anything else) need not name them, and they follow the car to another charger. Not part of the
    decision: a move runs the automation through the car becoming active, not through these."""
    charger = hass.config_entries.async_get_entry(current_charger_id(car) or "")
    if charger is None:
        return {}
    entities = charger.data.get(CONF_CHARGER_ENTITIES) or {}
    return {
        "charger": charger.title,
        "charger_number": charger.data.get(CONF_CHARGER_NUMBER),
        "charger_status_entity": entities.get("status_entity_id") or None,
        "charger_power_entity": entities.get("charger_power_entity_id") or None,
    }


def charger_is_shared(hass: HomeAssistant, car: ConfigEntry) -> bool:
    """Other cars use this car's charger too: what the charger shows is not always this car's."""
    charger_id = current_charger_id(car)
    ids = [other.entry_id for other in candidate_cars(hass, charger_id)] if charger_id else []
    return len(ids) > 1 and car.entry_id in ids


@callback
def charger_away(hass: HomeAssistant, car: ConfigEntry) -> bool:
    """Another car is on this car's charger, or which one is cannot be told."""
    source, held = charger_source(hass, car)
    return held or source != car.entry_id


@callback
def async_forget_unplugged_car(hass: HomeAssistant, car: ConfigEntry) -> None:
    """The car's charger was unplugged: which car comes next cannot be told."""
    charger = hass.config_entries.async_get_entry(current_charger_id(car) or "")
    if charger is not None and charger.data.get(CONF_ACTIVE_CAR) == car.entry_id:
        _store_active_car(hass, charger, None, keep_memory=True)
        async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


def published_charger_state(hass: HomeAssistant, coordinator, key: str) -> tuple[Any, dict[str, Any]]:
    """The state and attributes of a charger-facing sensor of a car (CHARGER_FACING_SENSORS).

    Nothing (None) while the car that decides is not ready: a state the automation does not act on.
    """
    own = dict(coordinator.attributes.get(key) or {})
    source_id, held = charger_source(hass, coordinator.entry)
    if source_id == coordinator.entry.entry_id:
        source = coordinator
    else:
        entry = hass.config_entries.async_get_entry(source_id)
        source = getattr(entry, "runtime_data", None)
    # on a shared charger the blueprint sends the car's own commands only to the car that is on it
    shared = key == "charger_action" and charger_is_shared(hass, coordinator.entry)
    if source is coordinator and not held:
        guest = key == "charger_action" and charger_guest(hass, coordinator.entry)
        if (shared or guest) and own:
            # the blueprint sends the car's own commands (limit, wake-up) only when the car is on the charger: not for a guest
            own["car_active"] = not guest
            if guest:
                own.pop("charging_limit", None)
        return coordinator.data.get(key), own
    value = source.data.get(key) if source is not None else None
    attributes: dict[str, Any] = {}
    if key == "charger_action":
        theirs = source.attributes.get(key) or {} if source is not None else {}
        attributes = {name: item for name, item in own.items() if name not in CHARGER_FACING_ATTRIBUTES}
        attributes.update({name: theirs[name] for name in CHARGER_FACING_ATTRIBUTES if name in theirs})
        if shared and theirs:  # not before there is a decision: an attribute of its own would look like one
            attributes["car_active"] = False
    if held and value is not None:
        # no car is chosen: stop, never the error mode (it charges at max), whatever that car's own plan says
        if key == "charger_action":
            value = "stop"
            charger = hass.config_entries.async_get_entry(current_charger_id(coordinator.entry) or "")
            unit = getattr(charger, "runtime_data", None)
            attributes.update(
                charger_enabled=True, mode="normal", stop_request=unit.stop_requests if unit is not None else 0, site_limited=False,
                phase_1_amps=0, phase_2_amps=0, phase_3_amps=0,
            )
            if unit is not None and (trial := unit.trial_amps()) is not None:
                value = "charge"  # the trial charge (charger_unit.py): the lowest current, and none of the car's own commands
                attributes.update(car_active=False, **{f"phase_{phase}_amps": amps for phase, amps in trial.items()})
        else:
            value = 0
            charger = hass.config_entries.async_get_entry(current_charger_id(coordinator.entry) or "")
            unit = getattr(charger, "runtime_data", None)
            if unit is not None and (trial := unit.trial_amps()) is not None:
                # the amps of the trial charge: not 0 next to a "charge" (the voltage is the nominal one: only an indication)
                value = trial.get(int(key[len("charger_phase_")]), 0) if key.startswith("charger_phase_") else sum(trial.values()) * 230
    return value, attributes


def charger_action_state(
    hass: HomeAssistant, charger_id: str, last: dict[str, Any] | None, kept: tuple[str, str, dict[str, Any]] | None = None
) -> tuple[str | None, dict[str, Any]]:
    """What the charger's own action sensor shows: the decision of the car on it, else a stop.

    last: the attributes it showed for a car's decision before. None as state: nothing to say yet (Home Assistant is
    starting, a car alone on the charger has not started, as its own sensor, or the cars that can use it have not started;
    a charger no car can use shows a stop). kept: the
    car, state and attributes of the decision it showed last, None when it showed something else since.
    """
    cars = sharing_cars(hass, charger_id)
    candidates = candidate_cars(hass, charger_id)
    # without a car on it, the cars that can use it give the stop its circuit values
    known = cars or candidates
    ready = {car.entry_id: car.runtime_data for car in known if getattr(getattr(car, "runtime_data", None), "started", False)}
    active = active_car_id(hass, charger_id)
    source = ready.get(active) if any(car.entry_id == active for car in cars) else None
    if source is not None:
        value = source.data.get("charger_action")
        theirs = source.attributes.get("charger_action") or {}
        if value is None or not theirs:
            return None, {}
        return value, {name: theirs[name] for name in CHARGER_FACING_ATTRIBUTES if name in theirs}
    # the car on it is only starting again (e.g. a changed option): its decision stays, with its "updated", so the
    # automation does nothing and the fail-safe still counts from it
    if kept is not None and kept[0] == active and any(car.entry_id == active for car in cars):
        return kept[1], kept[2]
    # one car with one charger, still starting: nothing, as its own sensor
    if len(candidates) == 1 and len(cars) == 1 and not _several_chargers(cars[0]):
        return None, {}
    # the circuit's values are the same for every car of the charger: without them a circuit would be set to 0 A
    fresh = next((item.attributes["charger_action"] for item in ready.values() if item.attributes.get("charger_action")), None)
    # a car on it that is not chosen or not ready: what it showed last, rather than nothing
    base = (last or fresh) if active is not None and cars else (fresh or last)
    if base is None and candidates:
        return None, {}  # a car can use it but has not started: nothing yet (a stop now could end a charge at a restart)
    base = base or {}  # no car can use it: a stop, so its automation stays idle and the fail-safe does not charge it
    charger = hass.config_entries.async_get_entry(charger_id)
    unit = getattr(charger, "runtime_data", None)
    # no "updated": the blueprint must not read an old calculation as a planner that is gone and charge in fail-safe
    attributes = {name: base[name] for name in CHARGER_FACING_ATTRIBUTES if name in base and name != "updated"}
    attributes.update(
        charger_enabled=True, mode="normal", stop_request=unit.stop_requests if unit is not None else 0, site_limited=False,
        phase_1_amps=0, phase_2_amps=0, phase_3_amps=0,
    )
    if not cars:
        circuit = _empty_charger_circuit(hass, charger_id, list(ready.values()))
        if circuit is None:
            return None, {}  # a car of the circuit has not started: its charge must not be cut to 0 A by a start
        attributes.update(circuit)
    if unit is not None and (trial := unit.trial_amps()) is not None:
        attributes.update(car_active=False, **{f"phase_{phase}_amps": amps for phase, amps in trial.items()})
        return "charge", attributes  # the trial charge (charger_unit.py)
    return "stop", attributes


# a car entry in one of these states is not about to start: it must not hold the circuit's values back for ever
CAR_CANNOT_START = (ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY, ConfigEntryState.MIGRATION_ERROR, ConfigEntryState.FAILED_UNLOAD)


def _empty_charger_circuit(hass: HomeAssistant, charger_id: str, ready: list) -> dict[str, int] | None:
    """The circuit limit of a charger no car is on: the values of a car elsewhere are of another charger.

    In a shared circuit it is the circuit's sum, from a car on one of its chargers, else 0 (none of them charges). A
    charger of its own is left open at its maximum, or closed when its cars had it closed on stop. None: a car of the shared
    circuit has not started (not published yet), so the circuit's sum is not known (not 0 A: a charge on it would be cut).
    """
    charger = hass.config_entries.async_get_entry(charger_id)
    site = next((entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get(CONF_SITE)), None)
    group = set(
        circuit_of(site.options.get(CONF_CIRCUITS), charger_devices(hass, (charger.data.get(CONF_CHARGER_ENTITIES) or {}).values()))
    ) if site is not None and charger is not None else set()
    keys = [f"circuit_phase_{phase}_amps" for phase in (1, 2, 3)]
    if group:
        waiting = False
        for car in car_entries(hass):
            if car.disabled_by or car.state in CAR_CANNOT_START or not group & charger_devices(hass, [car.options.get(field) for field in CIRCUIT_ENTITY_KEYS]):
                continue
            coordinator = getattr(car, "runtime_data", None)
            theirs = (coordinator.attributes.get("charger_action") or {}) if getattr(coordinator, "started", False) else {}
            if all(key in theirs for key in keys):
                return {key: theirs[key] for key in keys}
            waiting = True
        return None if waiting else dict.fromkeys(keys, 0)
    if shared_values(hass, charger_id).get("close_circuit_on_stop") is True:
        return dict.fromkeys(keys, 0) if ready else {}
    limit = (charger.data.get(CONF_CHARGER_LIMITS) or {}).get("charging_max_amp") if charger is not None else None
    if not limit and not ready:
        return {}
    amps = int(float(limit or max(item.config["charger"]["charging_max_amp"] for item in ready)))
    return dict.fromkeys(keys, amps)


@callback
def plug_ins_for_debug(hass: HomeAssistant, car: ConfigEntry) -> list[dict[str, Any]]:
    """The last plug-ins on the car's charger for the debug export: the car itself is "this_car", every other one only a
    number ("car_1", ...), so no car id leaves the export. Empty when the charger is not loaded."""
    charger = hass.config_entries.async_get_entry(current_charger_id(car) or "")
    unit = getattr(charger, "runtime_data", None)
    if unit is None:
        return []
    names: dict[str, str] = {car.entry_id: "this_car"}
    result = []
    for item in unit.log.export():
        shown = dict(item)
        if (other := item.get("car")) is not None:
            shown["car"] = names.setdefault(other, f"car_{len(names)}")
        result.append(shown)
    return result


@callback
def find_car_auto(charger: ConfigEntry) -> bool:
    """The charger's switch "Find the car automatically" (on until it is turned off)."""
    return charger.data.get(CONF_FIND_CAR_AUTO) is not False


@callback
def async_set_find_car_auto(hass: HomeAssistant, charger: ConfigEntry, value: bool) -> None:
    """Turn the finding of the car on or off: the car chosen stays as it is, and the question is asked for what is plugged
    in now when it is held."""
    if find_car_auto(charger) == value:
        return
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_FIND_CAR_AUTO: value})
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


@callback
def _store_active_car(
    hass: HomeAssistant, charger: ConfigEntry, car_id: str | None, auto: bool = False, none: bool = False,
    method: str | None = None, chosen_at: datetime.datetime | None = None, keep_memory: bool = False, guest: bool = False,
) -> None:
    """Keep which car is on the charger, and how that was found (method), in the entry and in the plug-in log."""
    data = {
        key: value for key, value in charger.data.items()
        if key not in (CONF_ACTIVE_CAR, CONF_ACTIVE_CAR_AUTO, CONF_ACTIVE_CAR_METHOD, CONF_CHOSEN_AT, CONF_NO_CAR, CONF_GUEST)
    }
    # the guest ends here: what cars handed over of it goes to the car that was its stand-in last
    ended = charger.data.get(CONF_GUEST) and not guest and charger.data.get(CONF_ACTIVE_CAR)
    moves = bool(ended and charger.data.get(CONF_GUEST_MOVED))
    if moves:
        data[CONF_GUEST_MOVED] = [{**record, "to": record.get("to") or ended} for record in charger.data[CONF_GUEST_MOVED]]
    if none:
        data[CONF_NO_CAR] = True
    if car_id is not None:
        data[CONF_ACTIVE_CAR] = car_id
        if guest:
            data[CONF_GUEST] = True
        else:
            data[CONF_LAST_CAR] = car_id  # a guest charges as the car that was chosen last
        if auto:
            data[CONF_ACTIVE_CAR_AUTO] = True
        if method:
            data[CONF_ACTIVE_CAR_METHOD] = method
        if chosen_at is not None:
            data[CONF_CHOSEN_AT] = chosen_at.isoformat()
    if data != dict(charger.data):
        hass.config_entries.async_update_entry(charger, data=data)
        if (unit := getattr(charger, "runtime_data", None)) is not None:
            unit.note_choice(car_id, auto, none, method, chosen_at, keep_memory)
            if car_id is None or method:
                unit.log.decide(car_id, method)
            if moves:
                unit.schedule_guest_move()
    if car_id is None:
        return
    for other in charger_entries(hass):
        if other.entry_id != charger.entry_id and other.data.get(CONF_ACTIVE_CAR) == car_id:
            # the car was the stand-in of a guest there: another car of that charger takes the guest over, and charges on
            if other.data.get(CONF_GUEST) and async_hand_over_guest(hass, other, car_id, charger) is not None:
                continue
            _store_active_car(hass, other, None)


@callback
def guest_substitute(hass: HomeAssistant, charger: ConfigEntry, leaving: str) -> ConfigEntry | None:
    """The car whose manual switches can charge the guest on this charger instead of the one that leaves: started, not the
    one that leaves, and not plugged in on another charger (also not as the stand-in of another guest). One that is already
    on this charger first (the charger is not held while it takes over), then the likeliest."""
    unit = getattr(charger, "runtime_data", None)
    if unit is None:
        return None
    free = [
        car for car in unit._ranked_cars()
        if car.entry_id != leaving and getattr(getattr(car, "runtime_data", None), "started", False)
        and not unit._plugged_elsewhere(car.entry_id)
    ]
    free.sort(key=lambda car: current_charger_id(car) != charger.entry_id)  # stable: the likeliest stays first
    return free[0] if free else None


MANUAL_CHARGING_KEYS = ("allow_manual_charging_now", "allow_manual_charging_solar")


@callback
def async_hand_over_guest(hass: HomeAssistant, charger: ConfigEntry, leaving: str, found_on: ConfigEntry) -> ConfigEntry | None:
    """The car whose manual switches charge a guest here has been found on another charger: the guest goes on being charged,
    with the manual switches of another car (they are turned on as the leaving car's were, and the leaving car's turned off),
    and the user is told. None when no other car can take it: the guest then ends as before."""
    old = getattr(hass.config_entries.async_get_entry(leaving), "runtime_data", None)
    if old is None or _surely_unplugged(hass, charger.entry_id):
        return None  # the guest is no longer plugged in here: nothing to hand over
    substitute = guest_substitute(hass, charger, leaving)
    if substitute is None:
        return None
    new = substitute.runtime_data
    on = [key for key in MANUAL_CHARGING_KEYS if old.settings.get(key)]
    old.guest_handed_over = True  # what it closes of the guest's charge (session, last kWh) is booked as the guest's
    # kept on the charger until the guest ends: then its charge is moved to the car that was the stand-in last (not to a car that
    # only passes it on again: a record of every car that handed it over)
    unit = getattr(charger, "runtime_data", None)
    plugged = getattr(getattr(unit, "_detector", None), "plugged_at", None)
    since = dt_util.as_local(plugged) if plugged is not None else dt_util.now() - datetime.timedelta(hours=12)
    until = dt_util.now().replace(tzinfo=None, microsecond=0)  # what the car books after this is not the guest's of this charge
    hass.config_entries.async_update_entry(charger, data={
        **charger.data,
        CONF_GUEST_MOVED: [*(charger.data.get(CONF_GUEST_MOVED) or []), {
            "car": leaving, "since": since.replace(tzinfo=None, microsecond=0).isoformat(), "until": until.isoformat(),
        }],
    })
    _store_active_car(hass, charger, substitute.entry_id, method=METHOD_GUEST, guest=True)
    # source "engine": the switches' states are written to Home Assistant (a reload or restart restores them from there)
    for key in on:
        new.async_set_setting(key, True, source="engine")  # before the old ones go off: the guest is charged all the time
    for key in on:
        old.async_set_setting(key, False, source="engine")
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    if unit is not None:
        unit.notify_guest_moved(hass.config_entries.async_get_entry(leaving), substitute, found_on)
    return substitute


async def async_move_guest_history(hass: HomeAssistant, charger_id: str, attempt: int = 0) -> None:
    """The guest has ended: the guest entries of the cars that handed it over are folded into the guest entry of the car that
    ended it, then removed from theirs (history/guest_move.py). A car that is not started or has a session open is tried again;
    what cannot be moved stays where it is, which is only a guest line on another car."""
    charger = hass.config_entries.async_get_entry(charger_id)
    if charger is None:
        return
    asked = [record for record in charger.data.get(CONF_GUEST_MOVED) or [] if record.get("to")]
    over: list[dict] = []
    waiting: list[dict] = []
    for record in asked:
        try:
            state = await _async_move_guest_record(hass, record)
        except Exception as err:  # noqa: BLE001 - what is not moved stays where it is
            _LOGGER.warning("The guest's charge of %s was not moved to %s: %s %s", record.get("car"), record.get("to"), err, type(err))
            state = "over"
        (waiting if state == "waiting" else over).append(record)
    giving_up = attempt >= GUEST_MOVE_ATTEMPTS
    if waiting and giving_up:
        _LOGGER.warning("The guest's charge of %s was not moved: the cars were busy", [record.get("car") for record in waiting])
    done = asked if (giving_up or not waiting) else over
    charger = hass.config_entries.async_get_entry(charger_id)
    if charger is None:
        return
    current = charger.data.get(CONF_GUEST_MOVED) or []
    remaining = [record for record in current if record not in done]
    if remaining != current:
        data = {key: value for key, value in charger.data.items() if key != CONF_GUEST_MOVED}
        hass.config_entries.async_update_entry(charger, data={**data, **({CONF_GUEST_MOVED: remaining} if remaining else {})})
    if waiting and not giving_up and (unit := getattr(charger, "runtime_data", None)) is not None:
        unit.schedule_guest_move(GUEST_MOVE_RETRY, attempt + 1)


async def _async_move_guest_record(hass: HomeAssistant, record: dict) -> str:
    """Move the guest entries of one car that handed the guest over. "waiting": a car is not ready (not started, session open)."""
    source, target = hass.config_entries.async_get_entry(record["car"]), hass.config_entries.async_get_entry(record["to"])
    if source is None or target is None or source is target:
        return "over"
    sources, targets = getattr(source, "runtime_data", None), getattr(target, "runtime_data", None)
    if sources is None or targets is None or not getattr(sources, "started", False) or not getattr(targets, "started", False):
        return "waiting"  # being set up again, as after it was moved to its charger
    since = datetime.datetime.fromisoformat(record["since"])
    until = datetime.datetime.fromisoformat(record["until"]) if record.get("until") else None
    exported = await sources.async_run_job("export_guest_history", since, until)
    if exported.error is not None or not exported.value:
        return "over"
    if exported.value["state"] == "open":
        return "waiting"
    if not exported.value["entries"]:
        return "over"
    imported = await targets.async_run_job("import_guest_history", since, exported.value["entries"], source.entry_id)
    value = imported.value if imported.error is None else None
    if not value or value["state"] == "nothing":
        return "over"
    if value["state"] == "open":
        return "waiting"
    dropped = await sources.async_run_job("drop_guest_history", value["keys"])
    if dropped.error is None and (dropped.value or {}).get("state") == "open":
        return "waiting"  # imported: the next try finds it taken over, and only removes it
    if dropped.error is not None:
        _LOGGER.warning("The guest's charge was moved to %s, but not removed from %s: %s", target.title, source.title, dropped.error)
    return "over"


@callback
def charger_guest(hass: HomeAssistant, car: ConfigEntry) -> bool:
    """The car is the last chosen car of a charger on which a guest's car is plugged in: it charges that car as its manual
    switches say, and is no car of its own then (nothing is planned, learned or sent to it)."""
    charger = hass.config_entries.async_get_entry(current_charger_id(car) or "")
    return bool(charger is not None and charger.data.get(CONF_GUEST) and charger.data.get(CONF_ACTIVE_CAR) == car.entry_id)


def charger_guest_here(charger: ConfigEntry, car: ConfigEntry) -> bool:
    """A guest's car is plugged in on this charger, and this car is the one that was chosen last there (the car it charges as)."""
    return bool(charger.data.get(CONF_GUEST) and charger.data.get(CONF_ACTIVE_CAR) == car.entry_id)


@callback
def guest_car_id(hass: HomeAssistant, charger: ConfigEntry) -> str | None:
    """The car whose manual switches would charge a guest here: the one chosen last, when it can be put on this charger."""
    last = charger.data.get(CONF_LAST_CAR)
    car = hass.config_entries.async_get_entry(last) if last else None
    unit = getattr(charger, "runtime_data", None)
    if (
        car is None or unit is None or not any(other.entry_id == last for other in candidate_cars(hass, charger.entry_id))
        or not unit._ready(last) or unit._plugged_elsewhere(last) or _surely_unplugged(hass, charger.entry_id)
    ):
        return None
    return last


@callback
def async_set_guest(hass: HomeAssistant, charger: ConfigEntry) -> bool:
    """A guest's car is plugged in: the last chosen car's manual switches charge it. False when that cannot be done now."""
    if (car_id := guest_car_id(hass, charger)) is None:
        return False
    unit = getattr(charger, "runtime_data", None)
    if unit is not None:
        unit.user_chose()
    _store_active_car(hass, charger, car_id, method=METHOD_GUEST, guest=True)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    return True


@callback
def async_set_active_car(hass: HomeAssistant, charger: ConfigEntry, car_id: str | None) -> None:
    """The user's choice of the car plugged in on this charger (None: not chosen)."""
    unit = getattr(charger, "runtime_data", None)
    if unit is not None:
        unit.user_chose()
    # "none" is only kept while something can be plugged in: it holds until that unplug
    unplugged = _surely_unplugged(hass, charger.entry_id)
    none = car_id is None and not unplugged
    # chosen with nothing plugged in: it is the answer for the plug-in that follows soon, not for one much later
    _store_active_car(hass, charger, car_id, none=none, method=METHOD_MANUAL, chosen_at=dt_util.utcnow() if unplugged else None)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


def charger_key(values) -> tuple[str, ...] | None:
    """What identifies a physical charger. None when one of the sensors is not set: empty fields never match."""
    key = tuple(values.get(field) or "" for field in CHARGER_KEY_FIELDS)
    return key if all(key) else None


@callback
def car_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    return [entry for entry in hass.config_entries.async_entries(DOMAIN) if is_car_entry(entry)]


@callback
def charger_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    entries = [entry for entry in hass.config_entries.async_entries(DOMAIN) if is_charger_entry(entry)]
    return sorted(entries, key=lambda entry: entry.data.get(CONF_CHARGER_NUMBER, 0))


def car_label(entry: ConfigEntry) -> str:
    return entry.data.get(CONF_CAR_NAME) or entry.title


@callback
def cars_of(hass: HomeAssistant, charger_id: str) -> list[ConfigEntry]:
    return [entry for entry in car_entries(hass) if charger_id in (entry.data.get(CONF_CHARGERS) or [])]


@callback
def chargers_of(hass: HomeAssistant, car: ConfigEntry) -> list[ConfigEntry]:
    linked = car.data.get(CONF_CHARGERS) or []
    return [entry for entry in charger_entries(hass) if entry.entry_id in linked]


@callback
def _update_car(hass: HomeAssistant, car: ConfigEntry, data: dict[str, Any]) -> None:
    """Write the links of a car without reloading it: the engine does not read them."""
    if data == dict(car.data):
        return
    coordinator = getattr(car, "runtime_data", None)
    if coordinator is not None and car.update_listeners:
        coordinator.ignore_next_update = True
    hass.config_entries.async_update_entry(car, data=data)


def with_charger_limits(options, charger: ConfigEntry | None) -> dict[str, Any]:
    """A car's options with the copy of this charger's limits (none for no charger)."""
    limits = (charger.data.get(CONF_CHARGER_LIMITS) or {}) if charger is not None else {}
    result = {key: value for key, value in options.items() if key not in CHARGER_LIMIT_KEYS.values()}
    return {**result, **{CHARGER_LIMIT_KEYS[key]: value for key, value in limits.items() if key in CHARGER_LIMIT_KEYS}}


@callback
def shared_values(hass: HomeAssistant, charger_id: str) -> dict[str, Any]:
    """The charger settings that all cars using it agree on (CHARGER_SHARED_KEYS).

    The cars keep these in their own options (the engine and BattMind read them there), so there is nothing to store on
    the charger: a setting the cars disagree on has no value, and none is picked for them.
    """
    cars = [car for car in car_entries(hass) if current_charger_id(car) == charger_id]
    if not cars:
        # no car on it: what the last one had, so a car that is moved to it gets the charger's settings
        charger = hass.config_entries.async_get_entry(charger_id)
        return dict((charger.data.get(CONF_CHARGER_SETTINGS) or {}) if charger is not None else {})
    result = {}
    defaults = default_options()
    for key in CHARGER_SHARED_KEYS:
        values = {car.options.get(key, defaults.get(key)) for car in cars}
        if len(values) == 1:
            result[key] = values.pop()
    return result


@callback
def _keep_settings(hass: HomeAssistant, charger: ConfigEntry, values: dict[str, Any]) -> None:
    """Keep these settings of the charger (CHARGER_SHARED_KEYS) on it: with no car on it nothing else holds them."""
    stored = charger.data.get(CONF_CHARGER_SETTINGS) or {}
    settings = {**stored, **{key: value for key, value in values.items() if key in CHARGER_SHARED_KEYS}}
    if settings != stored:
        hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_SETTINGS: settings})


@callback
def _copy_limits(hass: HomeAssistant, car: ConfigEntry, charger: ConfigEntry | None) -> None:
    """Write the charger's limits to the car; only a change writes, and the car then reloads with it."""
    options = with_charger_limits(car.options, charger)
    if options != dict(car.options):
        hass.config_entries.async_update_entry(car, options=options)


def _charger_title(hass: HomeAssistant, entities: dict[str, str], number: int) -> str:
    """The name of the charger's device, else its number."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    name = None
    for field in CHARGER_KEY_FIELDS:
        entity = ent_reg.async_get(entities.get(field) or "")
        device = dev_reg.async_get(entity.device_id) if entity and entity.device_id else None
        if device and (name := device.name_by_user or device.name):
            break
    title = f"{TITLE} – {name or f'Charger {number}'}"
    if any(entry.title == title for entry in charger_entries(hass)):
        title = f"{title} ({number})"
    return title


@callback
def new_charger_data(hass: HomeAssistant, entities: dict[str, str]) -> dict[str, Any]:
    """The title and data of a new charger entry (made from a car, or added by the user)."""
    number = max((entry.data.get(CONF_CHARGER_NUMBER, 0) for entry in charger_entries(hass)), default=0) + 1
    return {
        "title": _charger_title(hass, entities, number),
        "data": {CONF_CHARGER_UNIT: True, CONF_CHARGER_NUMBER: number, CONF_CHARGER_ENTITIES: entities},
    }


async def _async_create_charger(hass: HomeAssistant, entities: dict[str, str]) -> str | None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_IMPORT}, data=new_charger_data(hass, entities))
    if result["type"] is not FlowResultType.CREATE_ENTRY:
        _LOGGER.warning("Could not create a charger entry: %s", result.get("reason"))
        return None
    return result["result"].entry_id


async def async_link_car(hass: HomeAssistant, car_id: str) -> None:
    """Give a car that waits for one its charger, and follow a changed charger selection.

    Serialized, so cars that start at the same time and use the same charger get one entry.
    A car is only given a charger while it is marked: a charger the user removes does not come back.
    """
    lock = hass.data.setdefault(DOMAIN, {}).setdefault(_LOCK_KEY, asyncio.Lock())
    async with lock:
        car = hass.config_entries.async_get_entry(car_id)
        if car is None or not is_car_entry(car):
            return
        # a charger entry that was deleted while this setup ran an older version (1.x, which does not tidy the links of 2.0): the
        # same as when it is removed here, the car has no charger and none is made for it
        known = {entry.entry_id for entry in charger_entries(hass)}
        stale = {
            entry_id
            for entry_id in (*(car.data.get(CONF_CHARGERS) or []), car.data.get(CONF_DEFAULT_CHARGER), car.data.get(CONF_CURRENT_CHARGER))
            if entry_id and entry_id not in known
        }
        for entry_id in sorted(stale):
            async_unlink_charger(hass, entry_id)
        if stale:
            car = hass.config_entries.async_get_entry(car_id)
            if car is None:
                return
        key = charger_key(car.options)
        if key is None:
            # no complete charger sensors: a marked car stays marked until it has them
            return
        linked = [entry.entry_id for entry in chargers_of(hass, car)]
        default, current = car.data.get(CONF_DEFAULT_CHARGER), current_charger_id(car)
        # also a charger the car is still to be moved from (async_move_car): its sensors are not new ones
        old = hass.config_entries.async_get_entry(current) if current and (current in linked or CONF_CURRENT_CHARGER in car.data) else None
        if not car.data.get(CONF_NEEDS_CHARGER):
            if old is None or charger_key(old.data.get(CONF_CHARGER_ENTITIES) or {}) == key:
                if old is not None and key is not None and [entry.entry_id for entry in cars_of(hass, old.entry_id)] == [car.entry_id]:
                    # alone on it: an optional sensor chosen on the car's page is the charger's as well
                    entities = {field: car.options.get(field) or "" for field in CIRCUIT_ENTITY_KEYS}
                    if entities != old.data.get(CONF_CHARGER_ENTITIES):
                        hass.config_entries.async_update_entry(old, data={**old.data, CONF_CHARGER_ENTITIES: entities})
                # e.g. restored options that hold the limits of another charger
                _copy_limits(hass, car, old)
                return
        entities = {field: car.options.get(field) or "" for field in CIRCUIT_ENTITY_KEYS}
        charger_id = next(
            (entry.entry_id for entry in charger_entries(hass) if charger_key(entry.data.get(CONF_CHARGER_ENTITIES) or {}) == key), None
        )
        if charger_id is None and old is not None and [entry.entry_id for entry in cars_of(hass, old.entry_id)] == [car.entry_id]:
            # only this car uses it: the charger follows the car's new sensors
            hass.config_entries.async_update_entry(old, data={**old.data, CONF_CHARGER_ENTITIES: entities})
            charger_id = old.entry_id
        if charger_id is None:
            charger_id = await _async_create_charger(hass, entities)
        car = hass.config_entries.async_get_entry(car_id)
        if charger_id is None or car is None:
            return
        if charger_id in linked and not car.data.get(CONF_NEEDS_CHARGER):
            # the sensors of another of its own chargers: the car is on that one, nothing is taken from it
            data = _with_links(car.data, linked, default if default in linked else charger_id, charger_id)
        else:
            # new for the car: it takes the place of the one it had
            chargers = [entry_id for entry_id in linked if entry_id != current]
            if charger_id not in chargers:
                chargers.insert(0, charger_id)
            data = _with_links(car.data, chargers, default if default != current and default in chargers else charger_id, charger_id)
        data.pop(CONF_NEEDS_CHARGER, None)
        _update_car(hass, car, data)
        _copy_limits(hass, car, hass.config_entries.async_get_entry(charger_id))
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    if (charger := hass.config_entries.async_get_entry(charger_id)) is not None:
        await async_note_linked_car(hass, car_id, charger.title)  # a car of an upgraded setup: the notice names its charger


@callback
def async_set_charger(
    hass: HomeAssistant, charger: ConfigEntry, values: dict[str, str], limits: dict[str, float], shared: dict[str, Any] | None = None
) -> None:
    """The user changed the charger's sensors or limits: store them, then copy them to the cars it is the default charger of.

    One way only (charger -> car), and the charger first: a car reloaded by its new options then finds its
    charger already matching, so nothing is written back. Only the sensors the user changed are copied: a car may
    have an optional sensor the charger's own copy does not know, which setting a limit must not take away.
    """
    old = charger.data.get(CONF_CHARGER_ENTITIES) or {}
    entities = {field: values.get(field) or "" for field in CIRCUIT_ENTITY_KEYS}
    changed = {field: value for field, value in entities.items() if value != (old.get(field) or "")}
    data = {**charger.data, CONF_CHARGER_ENTITIES: entities}
    if limits or CONF_CHARGER_LIMITS in data:
        data[CONF_CHARGER_LIMITS] = limits
    if changed:
        _move_circuit(hass, charger.entry_id, old, entities)
    hass.config_entries.async_update_entry(charger, data=data)
    if shared:
        _keep_settings(hass, hass.config_entries.async_get_entry(charger.entry_id), shared)
    for car in car_entries(hass):
        if current_charger_id(car) != charger.entry_id:
            continue
        options = with_charger_limits({**car.options, **changed, **(shared or {})}, charger)
        if options != dict(car.options):
            hass.config_entries.async_update_entry(car, options=options)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


@callback
def _move_circuit(hass: HomeAssistant, charger_id: str, old: dict[str, str], new: dict[str, str]) -> None:
    """A charger on a shared circuit that is replaced by another device keeps its place in the circuit.

    The circuits are lists of device ids in the grid connection. Only the clear case is changed: a device of the
    circuit that no car reads any more, replaced by devices that are in no circuit. Everything else leaves the circuits
    as the user chose them on the load balancing page: a wrong sensor must not break up another circuit.
    """
    site = next((entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get(CONF_SITE)), None)
    if site is None:
        return
    old_devices = charger_devices(hass, old.values())
    new_devices = charger_devices(hass, new.values())
    # a device that another car still reads stays where it is
    used_elsewhere = set()
    for car in car_entries(hass):
        if current_charger_id(car) != charger_id:
            used_elsewhere |= charger_devices(hass, [car.options.get(field) for field in CIRCUIT_ENTITY_KEYS])
    circuits = site.options.get(CONF_CIRCUITS) or []
    group = next((group for group in circuits if old_devices & set(group)), None)
    if group is None:
        return
    gone = (old_devices & set(group)) - new_devices - used_elsewhere
    added = new_devices - old_devices
    if not gone:
        return
    if not added or any(added & set(other) for other in circuits):
        _LOGGER.warning("The charger's new sensors do not fit its shared circuit: check the chargers on the load balancing page")
        return
    # by the rules of the load balancing page (update_circuits)
    moved = update_circuits(circuits, set(group), [*(device for device in group if device not in gone), *sorted(added)])
    if moved != circuits:
        hass.config_entries.async_update_entry(site, options={**site.options, CONF_CIRCUITS: moved})

@callback
def async_set_car_chargers(
    hass: HomeAssistant, car: ConfigEntry, default: str, others: list[str], current: str, *, after_the_flow: bool = False
) -> None:
    """The user chose the car's chargers: the default one, the further ones it can use and the one whose sensors it has.

    The options flow calls it before Home Assistant saves the options the flow returns. The signal starts the move of a car
    (async_place_cars), which writes the new charger's sensors to the car's options: one that is done before that save
    would have them written over by the flow's older options, so with after_the_flow the signal goes out after it.
    """
    data = _with_links(car.data, [default, *others], default, current)
    data.pop(CONF_NEEDS_CHARGER, None)
    _update_car(hass, car, data)
    if after_the_flow:
        hass.loop.call_soon(async_dispatcher_send, hass, SIGNAL_CHARGER_LINKS)
    else:
        async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


@callback
def async_unlink_charger(hass: HomeAssistant, charger_id: str) -> None:
    """A removed charger leaves no link behind."""
    for car in car_entries(hass):
        linked = car.data.get(CONF_CHARGERS) or []
        default, current = car.data.get(CONF_DEFAULT_CHARGER), current_charger_id(car)
        if charger_id not in linked and current != charger_id:
            continue
        chargers = [entry_id for entry_id in linked if entry_id != charger_id]
        if default == charger_id:
            default = current if current != charger_id else (chargers[0] if chargers else None)
        if not chargers:
            # without any charger the car keeps its sensors, as before, but not the charger's limits
            _update_car(hass, car, _with_links(car.data, chargers, None, None))
            _copy_limits(hass, car, None)
            continue
        # a car on the removed one keeps it as current until it has been moved (async_place_cars)
        _update_car(hass, car, _with_links(car.data, chargers, default, current))
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


# ---------------------------------------------------------------------- #
# A car with several chargers: it has the sensors of one of them at a time
# ---------------------------------------------------------------------- #


@callback
def _surely_unplugged(hass: HomeAssistant, charger_id: str) -> bool:
    charger = hass.config_entries.async_get_entry(charger_id)
    unit = getattr(charger, "runtime_data", None)
    return unit is not None and unit._current_status() in CHARGER_NOT_READY_STATUS


@callback
def likeliest_charger_id(hass: HomeAssistant, car: ConfigEntry, chargers: list[str], on: str | None) -> str | None:
    """The charger to offer first for this car (``chargers`` in the order they are offered, ``on``: the one it is on).

    Only an order, nothing is chosen from it: the charger the car is on, unless nothing is plugged in there and nobody said it
    is; then one that has something plugged in and no known car (its default one first); then its default one, unless another
    car or a guest is there. None when nothing speaks for one of them.
    """
    entry = hass.config_entries.async_get_entry(on) if on else None
    if entry is not None:
        unit = getattr(entry, "runtime_data", None)
        empty = isinstance(unit, ChargerUnit) and unit.last_plugged() is False
        if not empty or entry.data.get(CONF_ACTIVE_CAR) == car.entry_id:
            return on
    default = car.data.get(CONF_DEFAULT_CHARGER)
    waiting = []
    for charger_id in chargers:
        unit = getattr(hass.config_entries.async_get_entry(charger_id), "runtime_data", None)
        if isinstance(unit, ChargerUnit) and unit.waits_for_car():
            waiting.append(charger_id)
    if waiting:
        return default if default in waiting else waiting[0]
    if on:
        return on
    home = hass.config_entries.async_get_entry(default) if default in chargers else None
    if home is None or home.data.get(CONF_NO_CAR) or active_car_id(hass, home.entry_id) is not None:
        return None
    return default


@callback
def _wanted_charger(hass: HomeAssistant, car: ConfigEntry) -> str | None:
    """Where the car belongs now: the charger it is chosen on, else its default one once its current one is left."""
    linked = car.data.get(CONF_CHARGERS) or []
    for charger_id in linked:
        charger = hass.config_entries.async_get_entry(charger_id)
        if charger is not None and charger.data.get(CONF_ACTIVE_CAR) == car.entry_id:
            return charger_id
    default, current = car.data.get(CONF_DEFAULT_CHARGER), current_charger_id(car)
    here = hass.config_entries.async_get_entry(current or "")
    said_none = here is not None and here.data.get(CONF_NO_CAR) is True
    if current != default and (current not in linked or said_none or _surely_unplugged(hass, current)):
        return default
    return current


@callback
def async_place_cars(hass: HomeAssistant) -> None:
    """Move each started car to the charger it belongs on."""
    moving: set[str] = hass.data.setdefault(DOMAIN, {}).setdefault(_MOVING_KEY, set())
    for car in car_entries(hass):
        coordinator = getattr(car, "runtime_data", None)
        if car.disabled_by or car.entry_id in moving or not getattr(coordinator, "started", False):
            continue
        target = _wanted_charger(hass, car)
        if target and target != current_charger_id(car):
            moving.add(car.entry_id)
            # not a background task of the car entry: the move itself reloads the car (its charger settings change), which would end it
            hass.async_create_task(async_move_car(hass, car.entry_id, target), name="cjp_move_car")


async def async_move_car(hass: HomeAssistant, car_id: str, charger_id: str) -> None:
    """Move a car to another of its chargers.

    What it charged on the former one is booked first, as for a car that loses a shared charger. Then it gets the new
    one's sensors, limits and settings and is set up again with them; that start processes what is plugged in there.
    """
    moving: set[str] = hass.data.setdefault(DOMAIN, {}).setdefault(_MOVING_KEY, set())
    try:
        car = hass.config_entries.async_get_entry(car_id)
        charger = hass.config_entries.async_get_entry(charger_id)
        coordinator = getattr(car, "runtime_data", None)
        if charger is None or not getattr(coordinator, "started", False) or current_charger_id(car) == charger_id:
            return
        entities = charger.data.get(CONF_CHARGER_ENTITIES) or {}
        if not charger_key(entities):
            _LOGGER.warning("%s is not moved to %s: the charger's sensors are not complete", car.title, charger.title)
            return
        coordinator.leaving_charger = True
        moved = False
        try:
            await coordinator.async_run_job("recalculate", include_forecast=True)
            car = hass.config_entries.async_get_entry(car_id)
            moved = car is not None and coordinator.engine.charger_was_away
        except RuntimeError:
            if not coordinator.unloaded:
                raise
            _LOGGER.debug("The move of %s was cut short by its reload: its next start places it", car_id)
            return
        finally:
            if not moved:  # also when the job failed after booking: its next run takes the charger back
                coordinator.leaving_charger = False
        if not moved:
            _LOGGER.error("%s is not moved to %s: what it charged on its former charger could not be closed", coordinator.entry.title, charger.title)
            return
        former = hass.config_entries.async_get_entry(current_charger_id(car) or "")
        if former is not None:
            defaults = default_options()
            _keep_settings(hass, former, {key: car.options.get(key, defaults.get(key)) for key in CHARGER_SHARED_KEYS})
        sensors = {field: entities.get(field) or "" for field in CIRCUIT_ENTITY_KEYS}
        # what the new charger has not been given is the default, never the former charger's
        fallback = {key: value for key, value in default_options().items() if key in CHARGER_SHARED_KEYS}
        options = with_charger_limits({**car.options, **sensors, **fallback, **shared_values(hass, charger_id)}, charger)
        data = _with_links(car.data, car.data.get(CONF_CHARGERS) or [], car.data.get(CONF_DEFAULT_CHARGER), charger_id)
        _LOGGER.info("%s is moved to %s", car.title, charger.title)
        # one write: the update listener sets the car up again with the new charger
        hass.config_entries.async_update_entry(car, data=data, options=options)
        async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    finally:
        moving.discard(car_id)


@callback
def async_refresh_devices(hass: HomeAssistant) -> None:
    """The charger devices are connected via the grid connection, when there is one."""
    dev_reg = dr.async_get(hass)
    site = next((entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get(CONF_SITE)), None)
    site_device_id = None
    if site is not None:
        # made here when the grid connection is not set up yet: a charger must not point at a missing device
        site_device_id = dev_reg.async_get_or_create(
            config_entry_id=site.entry_id,
            identifiers={(DOMAIN, site.entry_id)},
            name=SITE_TITLE,
            manufacturer=MANUFACTURER,
            model=SITE_TITLE,
            entry_type=dr.DeviceEntryType.SERVICE,
        ).id
    for charger in charger_entries(hass):
        # by config entry: a charger entry has one device (async_get_device is deprecated in new releases)
        for device in dr.async_entries_for_config_entry(dev_reg, charger.entry_id):
            if device.via_device_id != site_device_id:
                dev_reg.async_update_device(device.id, via_device_id=site_device_id)
