"""Which car was plugged in on a charger several cars use.

Only on a plug-in seen from the car itself: its cable sensor goes from unplugged to plugged near the charger's own
plug-in, and its location says it is home. A state alone says nothing (the car may be plugged in somewhere else, or its
integration is asleep), a sensor back from unavailable says nothing either, and a car is never found by ruling out the
others. Nothing is kept over a restart.
"""
from __future__ import annotations

from collections.abc import Callable
import datetime

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import ENTITY_UNAVAILABLE_STATES, EV_PLUGGED_STATES, EV_UNPLUGGED_STATES, normalize_state

# how far a car's report may lie from the charger's plug-in, before or after it: car integrations can be slow
DETECT_WINDOW = datetime.timedelta(minutes=15)
# how long the user is not asked, while a car may still report. Charging is stopped all along
ASK_AFTER = datetime.timedelta(minutes=5)
# how long the chosen car must show its cable out, with the charger still plugged in, before the choice is dropped
CONTRADICTION_AFTER = datetime.timedelta(minutes=2)

CABLE_KEY = "charge_cable_entity_id"
LOCATION_KEY = "location_entity_id"


def _plugged(state: State | None) -> bool | None:
    """What a cable sensor surely says. None: unavailable, unknown or a state that says neither."""
    if state is None:
        return None
    if state.state in EV_PLUGGED_STATES:
        return True
    return False if state.state in EV_UNPLUGGED_STATES else None


class CarDetector:
    """The plug-ins the cars of one charger report."""

    def __init__(self, hass: HomeAssistant, changed: Callable[[], None], car_unplugged: Callable[[str], None]) -> None:
        self.hass = hass
        self._changed = changed
        self._car_unplugged = car_unplugged
        self.plugged_at: datetime.datetime | None = None  # the charger's plug-in, when it was seen to happen
        self._cars: dict[str, tuple[str, str]] = {}  # car entry id -> its cable and location entity
        self._cable: dict[str, bool] = {}
        self._seen: dict[str, datetime.datetime] = {}  # when the car's cable was seen to be plugged in
        self._unsub: Callable[[], None] | None = None

    @callback
    def async_watch(self, cars: list[ConfigEntry]) -> None:
        """Follow the sensors of these cars (again when the cars or their sensors change). A car without a location is
        followed too: it is never found, but its report keeps another car from being found."""
        watched = {car.entry_id: (car.options.get(CABLE_KEY) or "", car.options.get(LOCATION_KEY) or "") for car in cars}
        if watched == self._cars:
            return
        for car_id in set(self._cars) | set(watched):
            old, new = self._cars.get(car_id), watched.get(car_id)
            if old is not None and new is not None and old[0] == new[0]:
                continue
            self._seen.pop(car_id, None)
            self._cable.pop(car_id, None)
            if new and (value := _plugged(self.hass.states.get(new[0]) if new[0] else None)) is not None:
                self._cable[car_id] = value
        self._cars = watched
        self.async_stop()
        if entities := sorted({entity for pair in watched.values() if pair[0] for entity in pair if entity}):
            self._unsub = async_track_state_change_event(self.hass, entities, self._state_changed)

    @callback
    def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    @callback
    def charger_plugged_in(self) -> None:
        self.plugged_at = dt_util.utcnow()

    @callback
    def charger_unplugged(self) -> None:
        """What the cars reported belongs to the connection that ended."""
        self.plugged_at = None
        self._seen.clear()

    @callback
    def _state_changed(self, event: Event) -> None:
        entity_id = event.data["entity_id"]
        for car_id, (cable, location) in self._cars.items():
            if entity_id == cable:
                self._cable_seen(car_id, _plugged(event.data.get("old_state")), _plugged(event.data.get("new_state")))
            elif entity_id != location:
                continue
            self._changed()

    @callback
    def _cable_seen(self, car_id: str, old: bool | None, value: bool | None) -> None:
        if value is None:
            # what happens while the sensor says nothing is not seen: what it says next is no plug-in
            self._cable.pop(car_id, None)
            return
        was = self._cable.get(car_id, old)
        self._cable[car_id] = value
        if value and was is False:
            self._seen[car_id] = dt_util.utcnow()
        elif not value:
            self._seen.pop(car_id, None)
            if was:
                self._car_unplugged(car_id)

    def _location(self, car_id: str) -> str | None:
        """Where the car surely is, None when that cannot be told."""
        location = self._cars[car_id][1]
        state = self.hass.states.get(location) if location else None
        if state is None or state.state in ENTITY_UNAVAILABLE_STATES:
            return None
        return normalize_state(state.state)

    def is_home(self, car_id: str) -> bool:
        return self._location(car_id) == "home"

    def reported(self) -> list[str]:
        """The cars that may be the one: their own plug-in was seen near the charger's, and they are not surely elsewhere.
        Only one of them can be found, and only when it is surely home."""
        if self.plugged_at is None:
            return []
        return [
            car_id for car_id, seen in self._seen.items()
            if abs(seen - self.plugged_at) <= DETECT_WINDOW and self._location(car_id) in (None, "home")
        ]

    def is_unplugged(self, car_id: str) -> bool:
        return self._cable.get(car_id) is False

    def may_still_report(self) -> bool:
        """A plug-in was just seen and a car can be found: the user need not be asked yet."""
        return (
            self.plugged_at is not None
            and dt_util.utcnow() - self.plugged_at < ASK_AFTER
            and any(cable and location for cable, location in self._cars.values())
        )
