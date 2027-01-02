"""The charger entry's runtime data: it watches the charger's status and keeps which car was chosen."""
from __future__ import annotations

from collections.abc import Callable
import datetime
import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval

from homeassistant.util import dt as dt_util

from ..car_detection import CarDetector
from ..plug_log import PlugLog
from ..utils.helpers import float_or_none
from ..utils.power import power_factor_to_w
from ..const import (
    CHARGER_CHARGING_STATUS,
    CHARGER_NOT_READY_STATUS,
    CONF_ACTIVE_CAR,
    CONF_ACTIVE_CAR_METHOD,
    CONF_CHOSEN_AT,
    CONF_CHARGER_ENTITIES,
    CONF_CHARGER_NUMBER,
    CONF_DEFAULT_CHARGER,
    CONF_GUEST,
    CONF_GUEST_MOVED,
    CONF_NO_CAR,
    DOMAIN,
    METHOD_GUEST,
    METHOD_MANUAL,
    METHOD_EXCLUDED,
    METHOD_TRIAL_CHARGE,
    METHOD_PLUG_SENSOR,
    SIGNAL_CHARGER_LINKS,
    SIGNAL_CHARGER_QUESTION,
    normalize_state,
)
from .common import (
    PLUGGED_STATUS,
    SHARED_CHARGER_ISSUE,
    active_car_id,
    candidate_cars,
    car_label,
    chargers_of,
    current_charger_id,
    may_be_a_guest,
    reload_key,
    shared_issue_id,
    _several_chargers,
)
from .detection import ChargerDetection
from .guest import GUEST_MOVE_RETRY, ChargerGuest, find_car_auto, _store_active_car
from .links import async_place_cars
from .questions import ChargerQuestions

_LOGGER = logging.getLogger(__name__)

# with no car chosen: how often a charger that still draws is asked to stop again, and what counts as drawing
HELD_CHECK_MINUTES = 5
HELD_DRAW_WATT = 500
# a car the user chose while nothing was plugged in counts for the next plug-in only this long
CHOSEN_LAPSES_AFTER = datetime.timedelta(minutes=10)
# an unplug shorter than this is the same plug-in (a charger that restarts, a cable that is pushed in again)
SAME_PLUG_IN = datetime.timedelta(seconds=120)


class ChargerUnit(ChargerDetection, ChargerQuestions, ChargerGuest):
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

    def _held(self) -> bool:
        """Which car is on the charger cannot be told: several can use it, or its one car is on another, and none is chosen."""
        return bool(candidate_cars(self.hass, self.entry.entry_id)) and active_car_id(self.hass, self.entry.entry_id) is None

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
