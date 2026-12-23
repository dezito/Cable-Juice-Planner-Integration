"""Which car was plugged in on a charger several cars use.

Only on a plug-in seen from the car itself: its cable sensor goes from unplugged to plugged near the charger's own
plug-in, and its location says it is home. A state alone says nothing (the car may be plugged in somewhere else, or its
integration is asleep), a sensor back from unavailable says nothing either (but for a gap of a few minutes, `SHORT_GAP`: what the
sensor said before it still holds), and a car is never found by ruling out the others, with one exception
(`CarDetector.away_since_plug_in`, used by the charger unit): the one car that tells nothing of itself (no cable sensor and no location, a virtual car) is assumed when every other car's location (a device tracker) was seen
to change to "away", or the car's last-update sensor to change, after the charger's plug-in. A state written again says nothing
(cloud integrations rewrite what they have), nor does one back from unavailable. What the cars reported is not kept over a restart (the car found is, in the charger entry).

How long the user is not asked follows how often the cars' own sensors report (learned from the gaps between their
reports, kept in the plug-in log), and is 15 minutes while that is not known.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import datetime
import logging
import statistics
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event, async_track_state_report_event
from homeassistant.util import dt as dt_util

from .const import ENTITY_UNAVAILABLE_STATES, EV_PLUGGED_STATES, EV_UNPLUGGED_STATES, normalize_state

# how far a car's report may lie from the charger's plug-in, before or after it, at least: car integrations can be slow
DETECT_WINDOW = datetime.timedelta(minutes=15)
# how long the user is not asked while a car may still report, when how often the cars report is not known (and the most
# a learned time can be)
ASK_AFTER = datetime.timedelta(minutes=15)
ASK_AFTER_MIN = datetime.timedelta(minutes=3)
ASK_AFTER_MAX = datetime.timedelta(minutes=30)
# how long the chosen car must show its cable out, with the charger still plugged in, before the choice is dropped
CONTRADICTION_AFTER = datetime.timedelta(minutes=2)
# a cable sensor that says nothing for at most this long (its integration reloads or loses the cloud for a moment): out before and
# in after it is a plug-in that happened in between. A longer gap tells nothing: the car slept, and may have been plugged in anywhere
SHORT_GAP = datetime.timedelta(minutes=5)

CABLE_KEY = "charge_cable_entity_id"
LOCATION_KEY = "location_entity_id"
LAST_UPDATE_KEY = "last_update_entity_id"  # the car's own timestamp of its last report
REREAD_KEY = "reread_at_plugin"  # the car's option: ask its integration to read the cable and location again
# a car is read again at most this often, and this long is waited for the answer
REREAD_MIN_GAP = 60.0
REREAD_WAIT = 15.0

_LOGGER = logging.getLogger(__name__)

# the gaps between reports that count towards the interval: shorter ones are the same report, longer ones a car that slept
_MIN_GAP = 20.0
_MAX_GAP = 6 * 3600.0
_GAPS_KEPT = 9
_GAPS_NEEDED = 3


def _plugged(state: State | None) -> bool | None:
    """What a cable sensor surely says. None: unavailable, unknown or a state that says neither."""
    if state is None:
        return None
    if state.state in EV_PLUGGED_STATES:
        return True
    return False if state.state in EV_UNPLUGGED_STATES else None


def wait_for_interval(seconds: float | None) -> datetime.timedelta:
    """How long the user is not asked, for a car that reports every so many seconds (None: not known)."""
    if seconds is None:
        return ASK_AFTER
    return min(max(datetime.timedelta(seconds=seconds * 1.5 + 30), ASK_AFTER_MIN), ASK_AFTER_MAX)


class CarDetector:
    """The plug-ins the cars of one charger report."""

    def __init__(self, hass: HomeAssistant, changed: Callable[[], None], car_unplugged: Callable[[str], None]) -> None:
        self.hass = hass
        self._changed = changed
        self._car_unplugged = car_unplugged
        self.plugged_at: datetime.datetime | None = None  # the charger's plug-in, when it was seen to happen
        self._cars: dict[str, tuple[str, str]] = {}  # car entry id -> its cable and location entity
        self._cable: dict[str, bool] = {}
        self._lost: dict[str, tuple[bool, datetime.datetime]] = {}  # what the cable said last, and when it stopped saying anything
        self._seen: dict[str, datetime.datetime] = {}  # when the car's cable was seen to be plugged in
        self._went_out: dict[str, datetime.datetime] = {}  # when the car's cable was last seen to go out
        self._unsub: list[Callable[[], None]] = []
        self._reports: dict[str, list[float]] = {}  # car entry id -> when its cable sensor reported (monotonic seconds)
        self.intervals: dict[str, float] = {}  # car entry id -> seconds between those reports (learned, kept by the owner)
        self.on_interval: Callable[[str, float], None] | None = None
        self._clock: Callable[[], float] = time.monotonic
        self._last_update: dict[str, str] = {}  # car entry id -> the entity of the car's own last-update time
        self._away_at: dict[str, datetime.datetime] = {}  # when the car's location was seen to change to away
        self._alive_at: dict[str, datetime.datetime] = {}  # when the car's last-update time was seen to change
        self._reread: set[str] = set()  # the cars that want their sensors read again at a plug-in
        self._reread_at: dict[str, float] = {}

    @callback
    def async_watch(self, cars: list[ConfigEntry]) -> None:
        """Follow the sensors of these cars (again when the cars or their sensors change). A car without a location is
        followed too: it is never found, but its report keeps another car from being found."""
        watched = {car.entry_id: (car.options.get(CABLE_KEY) or "", car.options.get(LOCATION_KEY) or "") for car in cars}
        self._reread = {car.entry_id for car in cars if car.options.get(REREAD_KEY) and watched[car.entry_id][0]}
        updates = {car.entry_id: car.options.get(LAST_UPDATE_KEY) or "" for car in cars}
        if watched == self._cars and updates == self._last_update:
            return
        for car_id in set(self._cars) | set(watched):
            if (self._cars.get(car_id) or ("", ""))[1] != (watched.get(car_id) or ("", ""))[1] or self._last_update.get(car_id) != updates.get(car_id):
                self._away_at.pop(car_id, None)  # another sensor reports in its own way
                self._alive_at.pop(car_id, None)
        self._last_update = updates
        for car_id in set(self._cars) | set(watched):
            old, new = self._cars.get(car_id), watched.get(car_id)
            if old is not None and new is not None and old[0] == new[0]:
                continue
            self._seen.pop(car_id, None)
            self._cable.pop(car_id, None)
            self._lost.pop(car_id, None)
            self._went_out.pop(car_id, None)
            self._reports.pop(car_id, None)
            if old is not None and new is not None:
                self.intervals.pop(car_id, None)  # another sensor reports in its own way
            if new and (value := _plugged(self.hass.states.get(new[0]) if new[0] else None)) is not None:
                self._cable[car_id] = value
        self._cars = watched
        self.async_stop()
        # a car with a location only is followed too, and its last-update time: that it changed is what rules it out (away_since_plug_in)
        followed = {entity for pair in watched.values() for entity in pair if entity} | {entity for entity in updates.values() if entity}
        if entities := sorted(followed):
            self._unsub = [
                async_track_state_change_event(self.hass, entities, self._state_changed),
                async_track_state_report_event(self.hass, entities, self._state_reported),
            ]

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsub:
            unsub()
        self._unsub = []

    def wants_reread(self) -> bool:
        return bool(self._reread)

    async def async_reread(self) -> bool:
        """Ask the integrations of the cars that want it to read their cable and location again, and wait (at most 15
        seconds) for them. A car is not read again within a minute. True when something was asked for."""
        now = self._clock()
        cars = [car_id for car_id in sorted(self._reread) if now - self._reread_at.get(car_id, -REREAD_MIN_GAP) >= REREAD_MIN_GAP]
        entities = sorted({entity for car_id in cars for entity in self._cars.get(car_id, ()) if entity})
        if not entities:
            return False
        for car_id in cars:
            self._reread_at[car_id] = now
        try:
            async with asyncio.timeout(REREAD_WAIT):
                await self.hass.services.async_call("homeassistant", "update_entity", {"entity_id": entities}, blocking=True)
        except (TimeoutError, HomeAssistantError) as err:
            _LOGGER.debug("The cars' sensors were not read again: %s", err)
        except Exception:  # noqa: BLE001 - a car integration may raise anything: the user is asked all the same
            _LOGGER.warning("The cars' sensors could not be read again", exc_info=True)
        return True

    @callback
    def charger_plugged_in(self) -> None:
        self.plugged_at = dt_util.utcnow()

    @callback
    def charger_unplugged(self) -> None:
        """What the cars reported belongs to the connection that ended."""
        self.plugged_at = None
        self._seen.clear()

    @callback
    def _state_reported(self, event: Event) -> None:
        """A sensor wrote the same state again: that is how often a car's integration reports."""
        self._reported(event.data["entity_id"])

    @callback
    def _state_changed(self, event: Event) -> None:
        entity_id = event.data["entity_id"]
        self._reported(entity_id)
        self._note_alive(entity_id, event.data.get("old_state"), event.data.get("new_state"))
        for car_id, (cable, location) in self._cars.items():
            if entity_id == cable:
                self._cable_seen(car_id, _plugged(event.data.get("old_state")), _plugged(event.data.get("new_state")))
            elif entity_id != location:
                continue
            self._changed()

    @callback
    def _note_alive(self, entity_id: str, old: State | None, new: State | None) -> None:
        """A value or an attribute of a car's location changed to away, or its last-update time changed: the car itself reported
        (a state written again, or one back from unavailable, is no report of the car). What is seen is kept until the next one."""
        if old is None or new is None or old.state in ENTITY_UNAVAILABLE_STATES or new.state in ENTITY_UNAVAILABLE_STATES:
            return
        now = dt_util.utcnow()
        for car_id, (_cable, location) in self._cars.items():
            if entity_id == location and normalize_state(new.state) != "home":
                self._away_at[car_id] = now
            if entity_id == self._last_update.get(car_id) and old.state != new.state:
                self._alive_at[car_id] = now
                self._changed()

    @callback
    def _reported(self, entity_id: str) -> None:
        for car_id, (cable, _location) in self._cars.items():
            if entity_id != cable:
                continue
            reports = self._reports.setdefault(car_id, [])
            reports.append(self._clock())
            del reports[:-(_GAPS_KEPT + 1)]
            gaps = [b - a for a, b in zip(reports, reports[1:]) if _MIN_GAP <= b - a <= _MAX_GAP]
            if len(gaps) >= _GAPS_NEEDED:
                interval = round(statistics.median(gaps), 1)
                if self.intervals.get(car_id) != interval:
                    self.intervals[car_id] = interval
                    if self.on_interval is not None:
                        self.on_interval(car_id, interval)

    @callback
    def _cable_seen(self, car_id: str, old: bool | None, value: bool | None) -> None:
        if value is None:
            # what happens while the sensor says nothing is not seen: what it says next is no plug-in, but after a short gap
            if (said := self._cable.pop(car_id, None)) is not None:
                self._lost[car_id] = (said, dt_util.utcnow())
            return
        was = self._cable.get(car_id, old)
        lost = self._lost.pop(car_id, None)
        if was is None and lost is not None and dt_util.utcnow() - lost[1] <= SHORT_GAP:
            was = lost[0]
        self._cable[car_id] = value
        if value and was is False:
            self._seen[car_id] = dt_util.utcnow()
        elif not value:
            self._seen.pop(car_id, None)
            if was is not False:
                self._went_out[car_id] = dt_util.utcnow()
            if was:
                self._car_unplugged(car_id)

    def _location(self, car_id: str) -> str | None:
        """Where the car surely is, None when that cannot be told."""
        location = self._cars[car_id][1]
        state = self.hass.states.get(location) if location else None
        if state is None or state.state in ENTITY_UNAVAILABLE_STATES:
            return None
        return normalize_state(state.state)

    def location_of(self, car_id: str) -> str | None:
        return self._location(car_id) if car_id in self._cars else None

    def location_age(self, car_id: str) -> datetime.timedelta | None:
        """How long ago the car's location sensor last reported (None: no such sensor or state)."""
        entity = self._cars.get(car_id, ("", ""))[1]
        state = self.hass.states.get(entity) if entity else None
        if state is None:
            return None
        return dt_util.utcnow() - max(state.last_reported, state.last_updated)

    def is_home(self, car_id: str) -> bool:
        return self._location(car_id) == "home"

    def tells_nothing(self, car_id: str) -> bool:
        """The car has neither a cable sensor nor a location: it can neither report a plug-in nor say where it is."""
        return car_id in self._cars and not any(self._cars[car_id])

    def is_away(self, car_id: str) -> bool:
        """The location of the car, a device tracker, says it is not at home (a state that says nothing, no location, or a person's
        place, which is where the person is and not the car, is not away)."""
        return car_id in self._cars and self._cars[car_id][1].startswith("device_tracker.") and self._location(car_id) not in (None, "home")

    def away_since_plug_in(self, car_id: str) -> bool:
        """The car says it is away now, and was seen to report after the charger's plug-in, by a changed location or a changed
        last-update time: a car that has just come home and been plugged in still shows an old "away" from before, and a state that
        is only written again is no report of the car. False without a plug-in seen (a restart)."""
        if self.plugged_at is None or not self.is_away(car_id):
            return False
        seen = max(filter(None, (self._away_at.get(car_id), self._alive_at.get(car_id))), default=None)
        return seen is not None and seen > self.plugged_at

    def seen_near_plug_in(self) -> bool:
        """Some car's own cable went to plugged near the charger's plug-in, wherever the car says it is."""
        if self.plugged_at is None:
            return False
        window = self.window()
        return any(abs(seen - self.plugged_at) <= window for seen in self._seen.values())

    def away_wait(self, car_ids: list[str]) -> datetime.timedelta:
        """How long the cars that say they are away are given to report once more after the plug-in: their learned pace, the
        shortest wait when it is not known (a car that is away far from home reports often)."""
        paces = [self.intervals[car_id] for car_id in car_ids if car_id in self.intervals]
        return wait_for_interval(max(paces)) if paces else ASK_AFTER_MIN

    def may_have_come_home(self, car_id: str) -> bool:
        """The car can be found (a cable sensor and a location) and says it is away: its position may be from just before it came home
        and was plugged in here. Not a car whose cable is in since long before the charger's plug-in: it is plugged in elsewhere."""
        if car_id not in self._cars or not all(self._cars[car_id]) or self._location(car_id) in (None, "home"):
            return False
        seen = self._seen.get(car_id)
        near = seen is not None and self.plugged_at is not None and abs(seen - self.plugged_at) <= self.window()
        return near or self._cable.get(car_id) is not True

    def arrival_wait(self, car_ids: list[str]) -> datetime.timedelta:
        """How much longer the cars that may have just come home are given to say so (`away_wait`, counted from the plug-in). Zero
        without such a car or without a plug-in seen."""
        if self.plugged_at is None or not car_ids:
            return datetime.timedelta()
        return max(self.away_wait(car_ids) - (dt_util.utcnow() - self.plugged_at), datetime.timedelta())

    def wait_for(self) -> datetime.timedelta:
        """How long the user is not asked while a car may still report: the slowest of the cars that can be found (a cable
        sensor and a location, not surely away) reports, 15 minutes for one whose pace is not known. Zero when no car can be."""
        waits = [
            wait_for_interval(self.intervals.get(car_id))
            for car_id, (cable, location) in self._cars.items()
            if cable and location and self._location(car_id) in (None, "home")
        ]
        return max(waits, default=datetime.timedelta())

    def window(self) -> datetime.timedelta:
        """How far a car's plug-in may lie from the charger's: never less than 15 minutes, and a car that reports after the
        user was asked is still found (10 minutes after the time the user is not asked)."""
        return max(DETECT_WINDOW, self.wait_for() + datetime.timedelta(minutes=10))

    def reported(self, any_time: bool = False) -> list[str]:
        """The cars that may be the one: their own plug-in was seen near the charger's, and they are not surely elsewhere.
        Only one of them can be found, and only when it is surely home. With `any_time`, one seen later counts too (it is
        plugged in while the charger is: the car that was only assumed is contradicted by it)."""
        if self.plugged_at is None:
            return []
        window = self.window()
        return [
            car_id for car_id, seen in self._seen.items()
            if ((any_time and seen >= self.plugged_at - window) or abs(seen - self.plugged_at) <= window)
            and self._location(car_id) in (None, "home")
        ]

    def says_unplugged(self, car_id: str) -> bool:
        """The car's cable says out, and said so after the charger's plug-in (it was not just left from before it, when the car
        did not know yet). Without a seen plug-in (Home Assistant started meanwhile) any "out" counts."""
        cable = self._cars.get(car_id, ("", ""))[0]
        state = self.hass.states.get(cable) if cable else None
        if state is None or _plugged(state) is not False:
            return False
        return self.plugged_at is None or max(state.last_reported, state.last_updated) > self.plugged_at

    def went_out_since(self, car_id: str, at: datetime.datetime) -> bool:
        """The car's cable was seen to go out after this time."""
        return (out := self._went_out.get(car_id)) is not None and out >= at

    def is_unplugged(self, car_id: str) -> bool:
        return self._cable.get(car_id) is False

    def time_left(self) -> datetime.timedelta:
        """How much longer the user is not asked: zero when no plug-in was just seen or no car can be found."""
        if self.plugged_at is None:
            return datetime.timedelta()
        return max(self.wait_for() - (dt_util.utcnow() - self.plugged_at), datetime.timedelta())

    def may_still_report(self) -> bool:
        """A plug-in was just seen and a car can be found: the user need not be asked yet."""
        return self.time_left() > datetime.timedelta()
