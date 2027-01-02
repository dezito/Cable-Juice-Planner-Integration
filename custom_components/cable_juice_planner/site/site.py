"""The site itself: its start and stop, the cars that join and leave, the limit now and what its entities show."""
from __future__ import annotations

import asyncio
import datetime
import logging
import math
import time
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)

from ..const import CONF_CIRCUITS, DOMAIN, SIGNAL_SITE_UPDATE, SITE_DEFAULTS
from ..engine.energy.grid_power_watch import GridPowerWatch
from ..engine.energy.phase_meter_watch import PhaseMeterWatch
from ..utils.battmind import BATTMIND_DOMAIN, battmind_site, battmind_site_entry
from .allocation import SiteAllocation, charger_devices, _charger_entities
from .common import SHOWN_DEADBAND, SITE_RELEASE_SECONDS, STALE_CHECK_SECONDS
from .forecast import SiteForecast
from .issues import SiteIssues
from .measurements import SiteMeasurements
from .overload import SiteOverload
from .phase_meter import SitePhaseMeter

if TYPE_CHECKING:
    from ..coordinator import CJPCoordinator

_LOGGER = logging.getLogger(__name__)

SITE_GRID_OFF = "site_grid_off"  # hass.data[DOMAIN]: (grid sensor, it said off, monotonic time) for the site after a reload
SITE_HANDOVER = "site_handover"  # hass.data[DOMAIN]: entry id -> (request, reservation, urgent, raised at, wish, notes)


def _device_by_identifier(registry: dr.DeviceRegistry, identifier: tuple[str, str], entry_id: str) -> dr.DeviceEntry | None:
    """The device of a config entry by its identifier. Newer Home Assistant looks it up per config entry
    (async_get_device_by_identifier) and warns about async_get_device; an older one has only the old lookup."""
    if (lookup := getattr(registry, "async_get_device_by_identifier", None)) is not None:
        return lookup(identifier, entry_id)
    return registry.async_get_device(identifiers={identifier})


class CJPSite(SiteMeasurements, SiteAllocation, SiteOverload, SitePhaseMeter, SiteForecast, SiteIssues):
    """Shared capacity of one grid connection."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        # while BattMind protects the main fuse, its fuses, margin, voltage and phase sensors (everything reads them from here:
        # a change of BattMind's main fuse reloads the site, see __init__._async_setup_site)
        self.battmind: dict[str, Any] | None = battmind_site(hass)
        self.config: dict[str, Any] = {**SITE_DEFAULTS, **entry.options, **(self.battmind or {})}
        self.members: dict[str, CJPCoordinator] = {}
        self.reservations: dict[str, dict[datetime.datetime, list[float]]] = {}  # grid phases
        self.requests: dict[str, list[float]] = {}  # grid phases
        self.wishes: dict[str, list[float]] = {}  # grid phases: what each car's plan asks for before the site's limit
        self.urgent: dict[str, bool] = {}
        self.house_forecast: dict[int, list[float]] = {}  # hour of day -> grid phases
        self.house_now: list[float] = [0.0, 0.0, 0.0]
        self._last_house: list[float] = [0.0, 0.0, 0.0]  # the last house current measured by the phase sensors
        # what a phase showed last while another phase's sensor gave nothing: counts if its own sensor then goes too
        self._last_partly: list[float] = [0.0, 0.0, 0.0]
        self._house_measured = False  # whether _last_house is a measurement (not the start value)
        self._house_sure = False  # and no car's draw that the phase sensors may not show yet is in question in it any more
        self._was_metered = False  # the phase sensors measured at the last phase event
        self.available_now: dict[str, list[float]] = {}
        self.circuits: list[list[str]] = [list(group) for group in entry.options.get(CONF_CIRCUITS) or [] if isinstance(group, list)]
        self.devices: dict[str, set[str]] = {}  # entry id -> charger devices
        self._unsubs: list = []
        self._tick_unsub = None  # the timed update of the status and the load (a silent phase sensor sends no event)
        self._pending: dict[str, Any] = {}
        self._last_overload: dict[str, float] = {}
        self._apart_failed: set[str] = set()  # the steps of update_from_result that failed the last time they ran
        self._raised_at: dict[str, float] = {}  # entry id -> monotonic time its requested current was last raised
        # what each car drew lately by its charger's power sensor: entry id -> (monotonic time, A per grid phase), noted when it changes
        self._draws: dict[str, list[tuple[float, list[float]]]] = {}
        self._lowered_at: dict[str, float] = {}  # entry id -> monotonic time its requested current was last lowered
        # what each car was given lately: entry id -> (monotonic time, A per grid phase, and how much of it is no new raise), and the
        # highest it was given since it last drew more: (monotonic time, A per grid phase) (_note_given)
        self._given: dict[str, list[tuple[float, list[float], list[float]]]] = {}
        self._offered: dict[str, list[tuple[float, list[float]]]] = {}
        # the cars whose last calculation had less room: because of a draw that may not show yet, and until when for current a car ahead
        # was just given (None: not for that)
        self._kept_back: dict[str, tuple[bool, float | None]] = {}
        self._held: dict[str, tuple[bool, float | None]] = {}  # of those, the ones that want more: calculated again when it is over
        self._held_timer = None
        self._held_due = 0.0  # the monotonic time of the timer
        self._power_unsub = None
        # the phase meter check: samples of the chargers, the phase sensors and the other loads, and the step judgements
        self._meter_watch = PhaseMeterWatch()
        self._grid_power = GridPowerWatch()
        self._meter_unsub = None
        self._meter_timer = None
        self._meter_issues: dict[str, str | None] = {}  # car entry id -> the repair raised for it (None: none)
        self._overload_recheck = None
        self._startup_ready = asyncio.Event()
        # (entity id, energy unit) of the phase sensors in the repair; None: not judged yet
        self._phase_units_wrong: tuple[tuple[str, str], ...] | None = None
        # the lines of the main fuse repair (fuse_over_lines): empty = none over, None = not judged yet
        self._fuse_verdict: tuple[str, ...] | None = None
        self._forecast_energy_warned: set[str] = set()  # phase statistics in an unreadable unit already warned about
        self._handover: dict = hass.data.get(DOMAIN, {}).pop(SITE_HANDOVER, None) or {}  # from the site before a reload
        # the grid-available sensor said off (explicitly) the last time it said on or off. Unknown and unavailable change nothing
        # (an inverter integration often goes unavailable during the very outage the limit is for); no explicit state yet: False.
        # A reload keeps it (the sensor may be unavailable just then): handed over for SITE_RELEASE_SECONDS, for the same sensor
        grid_entity = self.config.get("grid_available_entity_id") or ""
        given = hass.data.get(DOMAIN, {}).pop(SITE_GRID_OFF, None)
        self._grid_off = bool(
            given and grid_entity and self.offgrid_limit > 0 and given[0] == grid_entity and given[1]
            and time.monotonic() - given[2] <= SITE_RELEASE_SECONDS
        )

    # ------------------------------------------------------------------ #
    # Setup
    # ------------------------------------------------------------------ #

    @property
    def phase_entities(self) -> list[str]:
        return [self.config.get(f"phase_l{i}_entity_id") or "" for i in (1, 2, 3)]

    @property
    def phase_units_wrong(self) -> tuple[tuple[str, str], ...]:
        """(entity id, unit) of the phase sensors the repair ISSUE_PHASE_UNITS names."""
        return self._phase_units_wrong or ()

    @property
    def has_phase_sensors(self) -> bool:
        return all(self.phase_entities)

    @property
    def offgrid_limit(self) -> float:
        """The current per phase the system can give without the grid (A), 0 when none is set."""
        try:
            value = float(self.config.get("offgrid_limit") or 0.0)
        except (TypeError, ValueError):
            return 0.0
        return value if math.isfinite(value) and value > 0 else 0.0

    def islanded(self) -> bool:
        """The grid-available sensor says off (explicitly) and an island limit is set: what the cars draw now is limited by it."""
        return self._grid_off and self.offgrid_limit > 0

    def island_binds(self) -> bool:
        """Islanded with a limit that is below the main fuse of a phase (a limit at or above it changes nothing)."""
        return self.islanded() and any(self.offgrid_limit < float(self.config.get(f"fuse_l{i}") or 0.0) for i in (1, 2, 3))

    def _limit(self, raw: float) -> float:
        """A phase's limit now: the main fuse, or the island limit when that is lower."""
        return min(raw, self.offgrid_limit) if self.islanded() else raw

    def raw_fuses(self) -> list[float]:
        """The limit per phase without the margin (the main fuse; the island limit while islanded)."""
        return [self._limit(float(self.config.get(f"fuse_l{i}") or 0.0)) for i in (1, 2, 3)]

    def plan_fuse(self) -> list[float]:
        """The main fuse less the margin, for the plan: never the island limit (an outage has no known length, so the plan
        stays as it is and only what is drawn now is limited)."""
        margin = float(self.config.get("margin") or 0.0)
        return [max(float(self.config.get(f"fuse_l{i}") or 0.0) - margin, 0.0) for i in (1, 2, 3)]

    def fuse(self) -> list[float]:
        """The limit now less the margin: the main fuse, or the island limit while islanded (what the cars may draw now)."""
        margin = float(self.config.get("margin") or 0.0)
        return [max(limit - margin, 0.0) for limit in self.raw_fuses()]

    def _read_grid(self) -> None:
        entity_id = self.config.get("grid_available_entity_id") or ""
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return
        if state.state == STATE_OFF:
            self._grid_off = True
        elif state.state == STATE_ON:
            self._grid_off = False

    async def async_start(self) -> None:
        try:
            if self.config.get("grid_available_entity_id") and self.offgrid_limit > 0:
                self._read_grid()
                self._unsubs.append(async_track_state_change_event(self.hass, [self.config["grid_available_entity_id"]], self._grid_changed))
            # a phase sensor that goes silent sends no event: the status and the load (they need a fresh reading) follow it here
            if self._tick_unsub is None:
                self._tick_unsub = async_track_time_interval(self.hass, self._tick, datetime.timedelta(seconds=STALE_CHECK_SECONDS))
            if self.has_phase_sensors:
                self._unsubs.append(async_track_state_change_event(self.hass, self.phase_entities, self._phase_changed))
                self._unsubs.append(async_track_time_change(self.hass, self._refresh_forecast, minute=7, second=0))
                await self._async_refresh_forecast()
            self.recalculate_all()
            async_dispatcher_send(self.hass, SIGNAL_SITE_UPDATE)  # the status and the island sensor now know the grid sensor
            # last: the repair is only information and must never hold the forecast or the calculation up
            if self.has_phase_sensors:
                self._check_phase_units()
            else:
                # no phase sensors (any more): nothing to judge, a positive answer
                self._set_phase_units_issue(())
                self._set_fuse_issue(())
            self._clear_old_grid_power_issue()
            self.link_battmind_device()  # also information; after the start of Home Assistant BattMind's device exists
        finally:
            # Cars starting on the same homeassistant_started event must not
            # calculate against a half-initialized site forecast.
            self._startup_ready.set()

    async def async_wait_started(self) -> None:
        """Wait until the site's initial load-balancing data is ready."""
        await self._startup_ready.wait()

    async def async_stop(self) -> None:
        for unsub in (*self._unsubs, *self._pending.values()):
            unsub()
        self._unsubs.clear()
        self._pending.clear()
        if self._tick_unsub is not None:
            self._tick_unsub()
            self._tick_unsub = None
        if self._power_unsub is not None:
            self._power_unsub()
            self._power_unsub = None
        if self._overload_recheck is not None:
            self._overload_recheck()
            self._overload_recheck = None
        if self._held_timer is not None:
            self._held_timer()
            self._held_timer = None
        if self._meter_unsub is not None:
            self._meter_unsub()
            self._meter_unsub = None
        if self._meter_timer is not None:
            self._meter_timer()
            self._meter_timer = None
        if self._grid_off:
            self.hass.data.setdefault(DOMAIN, {})[SITE_GRID_OFF] = (self.config.get("grid_available_entity_id") or "", True, time.monotonic())
        members = list(self.members.values())
        handover = {
            entry_id: (
                self.requests[entry_id], self.reservations.get(entry_id), self.urgent.get(entry_id, False), self._raised_at.get(entry_id),
                self.wishes.get(entry_id),
                (time.monotonic(), {name: notes[entry_id] for name, notes in self._notes().items() if entry_id in notes}),
            )
            for entry_id in self.members if entry_id in self.requests
        }
        self.members.clear()
        if not members:
            return
        self.hass.data.setdefault(DOMAIN, {})[SITE_HANDOVER] = handover

        @callback
        def _release(_now) -> None:
            domain = self.hass.data.get(DOMAIN, {})
            if domain.get("site") is not None:
                return  # reloaded: the new site has them
            domain.pop(SITE_HANDOVER, None)
            domain.pop(SITE_GRID_OFF, None)
            for coordinator in members:
                coordinator.async_site_recalculate()

        async_call_later(self.hass, SITE_RELEASE_SECONDS, HassJob(_release, cancel_on_shutdown=True))

    def register(self, coordinator: CJPCoordinator) -> None:
        if given := self._handover.pop(coordinator.entry.entry_id, None):
            # what the car was given before the reload counts for the cars behind until it is calculated again
            request, reservation, urgent, raised_at, wish, noted = (*given, None, None)[:6]
            entry_id = coordinator.entry.entry_id
            self.requests[entry_id], self.urgent[entry_id] = request, urgent
            if wish is not None:
                self.wishes[entry_id] = wish
            if reservation is not None:
                self.reservations[entry_id] = reservation
            if raised_at is not None:
                self._raised_at[entry_id] = raised_at
            if noted and time.monotonic() - noted[0] <= SITE_RELEASE_SECONDS:  # an old one says nothing (a car that was disabled)
                for name, notes in self._notes().items():
                    if name in noted[1]:
                        notes[entry_id] = noted[1][name]
        self.members[coordinator.entry.entry_id] = coordinator
        self.devices[coordinator.entry.entry_id] = charger_devices(self.hass, _charger_entities(coordinator))
        self._clear_other_phase_meter_issue(coordinator)
        self._track_car_power()
        _LOGGER.info("Site: %s joined (priority %s, phase order %s)", coordinator.prefix, coordinator.site_priority, coordinator.site_phase_order)
        if self.has_phase_sensors:
            # a car joining (also one reloaded after its charger_in_phase_meter changed) changes what the house forecast
            # takes off the phases: not first at the next hour
            self._refresh_forecast(None)

    def unregister(self, entry_id: str) -> None:
        self.members.pop(entry_id, None)
        self.devices.pop(entry_id, None)
        self.reservations.pop(entry_id, None)
        self.requests.pop(entry_id, None)
        self.wishes.pop(entry_id, None)
        self.urgent.pop(entry_id, None)
        self._raised_at.pop(entry_id, None)
        for notes in (*self._notes().values(), self._kept_back, self._held):
            notes.pop(entry_id, None)
        self._track_car_power()
        self.recalculate_all()

    # ------------------------------------------------------------------ #
    # What the site's entities show (sensor.py, binary_sensor.py): read only, no I/O
    # ------------------------------------------------------------------ #

    def status(self) -> str:
        """One of SITE_STATUSES. Islanded comes first (the phase sensors are not read then, _measured); without phase sensors
        the chargers' power sensors are the measurement; a phase carrying more than its raw main fuse is overloaded (the margin
        is for the protection, not for the verdict)."""
        if self.islanded():
            return "islanded"
        if not self.has_phase_sensors:
            return "no_sensors"
        measured = self._measured()
        if measured is None:
            return "no_measurement"
        fuses = [float(self.config.get(f"fuse_l{i}") or 0.0) for i in (1, 2, 3)]
        if any(fuse > 0 and reading > fuse for reading, fuse in zip(measured, fuses)):
            return "overloaded"
        return "active"

    def load(self) -> float | None:
        """How much of the main fuse the busiest phase uses (%, above 100 when it is over): by the phase sensors, so None
        without them, without a fresh reading on every phase, while islanded, and with a main fuse of 0 on a phase (the busiest
        phase can't be told then: never a made-up number)."""
        measured = self._measured() if self.has_phase_sensors else None
        fuses = [float(self.config.get(f"fuse_l{i}") or 0.0) for i in (1, 2, 3)]
        if measured is None or any(fuse <= 0 for fuse in fuses):
            return None
        return round(max(reading / fuse for reading, fuse in zip(measured, fuses)) * 100, 1)

    def grid_now(self) -> list[float] | None:
        """The current at the main meter per phase (A): the phase sensors as they are, the house and the cars together. None
        without phase sensors, without a fresh reading on every phase and while islanded: never 0 and never the fuse."""
        return self._measured() if self.has_phase_sensors else None

    def batteries_allocated_watt(self) -> int | None:
        """What BattMind's batteries that charge from the grid may take now (W), read from BattMind's main fuse (its
        site_allocated); None without it, with an older BattMind or while one of them has no limit yet."""
        entry = battmind_site_entry(self.hass)
        values = getattr(getattr(entry, "runtime_data", None), "values", None) if entry is not None else None
        allocated = getattr(values, "allocated", None)
        return allocated if isinstance(allocated, int) and not isinstance(allocated, bool) else None

    def house_current(self) -> list[float] | None:
        """The house's current per grid phase (A): what the phase sensors show less what the cars draw (a home battery is still
        in it). None while the phase sensors don't measure (never the forecast or the last number). BattMind's main fuse shows
        its own house current from this; the site's own site_house sensors are the same with a forecast as a fallback."""
        measured = self._measured() if self.has_phase_sensors else None
        return None if measured is None else self._meter_less_cars(measured)

    def cars_draw(self) -> dict[str, list[float]] | None:
        """entry id -> the current per grid phase (A) the car draws now by its charger's own power sensor, for the cars inside the phase
        meter: BattMind compares it with its phase readings (they may be from before a car began to draw). Per car, so a car
        that stops never hides one that begins. A car whose draw is not known is not in it: no fresh number while it may be
        charging, or its phases are not sure. Never raises: None when it can not be told at all."""
        try:
            return {entry_id: list(draw) for entry_id, draw in self._known_draws().items() if draw is not None}
        except Exception:  # noqa: BLE001 - BattMind calls it in its own calculation
            _LOGGER.debug("What the cars draw could not be told", exc_info=True)
            return None

    def _known_draws(self) -> dict[str, list[float] | None]:
        """entry id -> what the car draws now per grid phase; None: not known. The cars inside the phase meter, one per charger."""
        members = [coordinator for coordinator in self._counted_members() if self._in_meter(coordinator)]
        counted = {coordinator.entry.entry_id for coordinator in self._counted_members()}
        draws: dict[str, list[float] | None] = {}
        for coordinator in members:
            entry_id, entity_id = coordinator.entry.entry_id, self._power_entity(coordinator)
            watt = self._watt(entity_id)
            if watt is None or not self._fresh(self.hass.states.get(entity_id)):
                draws[entry_id] = [0.0, 0.0, 0.0] if self._status_says_not_charging(coordinator) else None
                continue
            draw = self._fresh_draw(coordinator, counted)
            standby = watt <= SHOWN_DEADBAND * self._voltage()
            draws[entry_id] = draw if any(draw) or standby else None  # a draw whose phases or car are not sure is none
        return draws

    def allocated_watt(self) -> int:
        """What the cars are given now (W): their requests (A on every grid phase) on the voltage."""
        voltage = float(self.config.get("voltage") or 230.0)
        return int(round(sum(sum(request) for request in self.requests.values()) * voltage))

    @callback
    def link_battmind_device(self) -> None:
        """While the site uses BattMind's main fuse (self.battmind), its device is connected via BattMind's main fuse device
        (Home Assistant shows "connected via"); else the link is removed. Only when both devices exist: a link to a device
        that is not there yet is no link. It runs when the site starts (also when it is reloaded because BattMind's main fuse
        changed), so a BattMind device created after that is linked at the next reload. Cosmetic: a failure is logged and
        never stops the start."""
        try:
            registry = dr.async_get(self.hass)
            own = _device_by_identifier(registry, (DOMAIN, self.entry.entry_id), self.entry.entry_id)
            if own is None:
                return
            via = None
            battmind = battmind_site_entry(self.hass) if self.battmind is not None else None
            if battmind is not None and (device := _device_by_identifier(registry, (BATTMIND_DOMAIN, battmind.entry_id), battmind.entry_id)):
                via = device.id
            if own.via_device_id != via:
                registry.async_update_device(own.id, via_device_id=via)
        except HomeAssistantError as err:
            _LOGGER.warning("Could not link the site's device to BattMind's main fuse device: %s", err)
