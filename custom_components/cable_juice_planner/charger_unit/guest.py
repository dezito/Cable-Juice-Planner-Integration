"""Who is on a charger: the car that is chosen, or a guest's car that one of the cars stands in for."""
from __future__ import annotations

import datetime
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from homeassistant.util import dt as dt_util

from ..const import (
    CONF_ACTIVE_CAR,
    CONF_ACTIVE_CAR_AUTO,
    CONF_ACTIVE_CAR_METHOD,
    CONF_CHOSEN_AT,
    CONF_CHARGER_NUMBER,
    CONF_FIND_CAR_AUTO,
    CONF_GUEST,
    CONF_GUEST_MOVED,
    CONF_LAST_CAR,
    CONF_NO_CAR,
    METHOD_GUEST,
    METHOD_MANUAL,
    SIGNAL_CHARGER_LINKS,
)
from .common import candidate_cars, car_label, charger_entries, current_charger_id, _surely_unplugged

_LOGGER = logging.getLogger(__name__)

# the guest's charge a car handed over is moved to the car that ends it: first when the guest has been unplugged for a while (the
# last car has closed its session), then again when that car's session was still open
GUEST_MOVE_DELAY = 20.0
GUEST_MOVE_RETRY = 120.0
GUEST_MOVE_ATTEMPTS = 5


class ChargerGuest:
    """Has a guest's charge moved to the car that ended the guest, and tells the user who took a guest over."""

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
def async_forget_unplugged_car(hass: HomeAssistant, car: ConfigEntry) -> None:
    """The car's charger was unplugged: which car comes next cannot be told."""
    charger = hass.config_entries.async_get_entry(current_charger_id(car) or "")
    if charger is not None and charger.data.get(CONF_ACTIVE_CAR) == car.entry_id:
        _store_active_car(hass, charger, None, keep_memory=True)
        async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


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
