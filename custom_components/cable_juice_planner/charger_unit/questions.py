"""Asks the user which car is plugged in: the stop while it is not known, the notification and its buttons."""
from __future__ import annotations

import datetime
import logging
import secrets

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from homeassistant.util import dt as dt_util

from ..const import (
    CHARGER_CHARGING_STATUS,
    CONF_CHARGER_NUMBER,
    CONF_LAST_CAR,
    CONF_NO_CAR,
    NOTIFY_BUTTONS,
    SIGNAL_CHARGER_LINKS,
    SIGNAL_CHARGER_QUESTION,
)
from .common import candidate_cars, car_label, sharing_cars
from .guest import async_set_active_car, async_set_guest, find_car_auto, guest_car_id

_LOGGER = logging.getLogger(__name__)

# a car's position that was reported this long ago and says away is old: the car may be asleep (the buttons put it first)
STALE_AWAY_AFTER = datetime.timedelta(hours=1)
# the question was not answered for this long: the car that is almost always the one at this time of the week is assumed
GUESS_AFTER = datetime.timedelta(hours=1)


class ChargerQuestions:
    """Asks which car is plugged in, and takes the answer."""

    def asks_about(self, car_id: str) -> bool:
        """The user has been asked which car is plugged in here and has not answered, and this car can be the one: not one that
        is plugged in on another charger (its dashboard says to choose the car, the dashboards of the cars on a charger do not)."""
        if self._question is None or (self.entry.data.get(CONF_NO_CAR) and not self._confirm_none):
            return False  # no question, or the user answered "none" (the question stays open for the buttons of the phone)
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
