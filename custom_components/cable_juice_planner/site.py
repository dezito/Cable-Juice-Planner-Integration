"""Site: the grid connection shared by several Cable Juice Planner instances.

The site config entry holds the main fuse per phase, an optional current (or power)
sensor per phase and how soon a trip makes a car urgent. Every car instance registers
here and asks for its capacity before each job (event loop, no I/O):

* order: urgent cars first (battery under the daily minimum or a trip soon), then the
  fixed priority of the instance, then the prefix
* planned capacity per hour = fuse - margin - forecast house current (hour of day mean
  of the last week, without the cars) - reservations of the cars ahead
* live capacity = fuse - margin - house current now - what the cars ahead draw now (without phase
  sensors from their charger power sensors; without a reading, or just after a raise, what they were given)

Phases are grid phases here; every car maps its charger L1/L2/L3 onto them with its
phase order. When a car ahead changes its plan, the cars behind it are recalculated.
An overloaded phase immediately limits the last charging car: measured by the phase sensors, or
without them the sum of the chargers' power sensors.

Circuits: chargers sharing one circuit limit (e.g. Easee chargers behind a master) are
lists of HA devices in the site options. A car belongs to a circuit through the devices
of its charger entities. Every car of a circuit publishes the circuit limit as the sum of
what the circuit's cars charge with per grid phase, and the first charging car decides
1 or 3 phases for the cars behind it (the circuit limit switches the phases of all).
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import math
import time
from collections.abc import Callable
from decimal import ROUND_CEILING, Decimal
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import Event, HassJob, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .const import (
    CHARGER_COMPLETED_STATUS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_PLUGGED_UNKNOWN_STATUS,
    CIRCUIT_ENTITY_KEYS,
    CONF_CIRCUITS,
    DEFAULT_HOME_BATTERY_PRIORITY,
    DOMAIN,
    ENTITY_UNAVAILABLE_STATES,
    HOME_BATTERY_PRIORITIES,
    PHASE_ORDERS,
    SIGNAL_SITE_UPDATE,
    SITE_DEFAULTS,
    SITE_HOURS_AHEAD,
    StateSet,
)
from .engine.energy.grid_power_watch import GridPowerWatch
from .engine.energy.phase_meter_watch import EVAL_AFTER_S, NOT_SEEN, SEEN, PhaseMeterWatch
from .management.value_checks import number_text
from .utils.battmind import BATTMIND_DOMAIN, battmind_site, battmind_site_entry
from .utils.helpers import float_or_none
from .utils.power import POWER_UNITS, apparent_va_factor, power_factor_to_w, reactive_unit, statistic_power_factor_to_w

if TYPE_CHECKING:
    from .coordinator import CJPCoordinator

_LOGGER = logging.getLogger(__name__)

RECALCULATE_DELAY = 15  # s, the cars behind a changed plan are recalculated after this
# A reload (a changed site option) unloads the site and sets it up again at once. What the cars were given is handed over to the
# new site, and they are only calculated without a site (full current) when none has come back after SITE_RELEASE_SECONDS.
SITE_RELEASE_SECONDS = 30
SITE_GRID_OFF = "site_grid_off"  # hass.data[DOMAIN]: (grid sensor, it said off, monotonic time) for the site after a reload
SITE_HANDOVER = "site_handover"  # hass.data[DOMAIN]: entry id -> (request, reservation, urgent, raised at, wish, notes)
OVERLOAD_THROTTLE = 20  # s between two overload reactions for the same car
SHARE_DEADBAND = 0.5  # A: current kept free for a car below this is a charger's tolerance, not a reservation (home_battery_share)
RAMP_UP = 120  # s after a car ahead got more current, before what it doesn't draw goes to the cars behind; also what home_battery_share keeps free for a car behind the battery
# the chargers' power sensors and the phase sensors report at different times. A phase reading taken this long after a car's draw
# changed surely shows it; until then the change does not count as part of what the phase sensors show (_unshown)
SHOWN_SECONDS = 20
SHOWN_DEADBAND = 0.5  # A: a draw that varies by this much is standby use and noise, not a car that starts
HELD_CHECK_SECONDS = 10  # how often it is looked at whether a raise that was held back can be given
# a car ahead that is given new values again and again and takes no more: a raise to a current it was first given this long ago no longer
# counts as used by it for the cars behind (_just_given)
JUST_GIVEN_MOST = 300
OVERDRAW_SHARE = 0.1  # charger power up to this share above what it was given is the voltage, not an overdraw
# a charger status or power sensor that has not reported for this long frees no current (a lost cloud push keeps the
# last value: a car that starts would not be seen)
STALE_SECONDS = 300
# the house forecast asks the statistics in these. Not energy (unlike STATISTICS_POWER_UNITS): load balancing reads no energy
# unit as a power, and a phase sensor in an energy unit or a reactive power is no measurement (ISSUE_PHASE_UNITS, the
# reactive units are skipped by their recorded unit, so they need no entry). An apparent power (mVA,
# VA, kVA) comes in VA
FORECAST_UNITS = {"power": "W", "electric_current": "A", "apparent_power": "VA"}
# the repair for phase sensors in an energy unit (Wh, kWh ...) or a reactive power (var, kvar ...): an energy is no current,
# a reactive power only part of it, neither can be read (the key and the issue id keep their name: existing repairs)
ISSUE_PHASE_UNITS = "site_phase_units"
# the repair for a main fuse that the house and the cars exceed for hours (the house forecast's hourly means, fuse_over_lines).
# A warning only: the overload check protects the fuse, the repair points at its setting or at the phase sensors
ISSUE_FUSE_EXCEEDED = "site_fuse_exceeded"
# the phase sensors show clearly less than the sensor of the total grid power (_check_grid_power)
ISSUE_GRID_POWER = "site_phases_below_grid_power"
FUSE_OVER_FACTOR = 1.25  # an hourly mean above this times the raw main fuse counts as over it
FUSE_OVER_HOURS = 3  # this many such hours in the forecast's days raise the repair
FUSE_MIN_HOURS = 24  # hours of data per phase before a positive answer (the repair goes)
STALE_CHECK_SECONDS = 30  # how often the overload check runs without a sensor event (a sensor that went stale)
# the charger's measured power below this counts as not drawing for a plugged-in status that does not say why (the charger's own
# HELD_DRAW_WATT, charger_unit.py)
UNKNOWN_IDLE_W = 500.0
# charger statuses that surely mean "not charging": only then does a car's measured power free current (no phase sensors)
SETTLED_STATUS = StateSet(*CHARGER_COMPLETED_STATUS, *CHARGER_NOT_READY_STATUS, "ready_to_charge", "awaiting_start", "awaiting_authorization")
# the statuses of a charger without a car: it surely does not start on the current it was just given. Not "completed" (it starts again when
# the car's charge limit is raised) and not "off" (a charger that the car's automation turns on)
NO_CAR_STATUS = StateSet(*(status for status in CHARGER_NOT_READY_STATUS if status != "off"))
FORECAST_DAYS = 7


# information, not a fault: BattMind protects the main fuse, and the site uses its fuses, margin, voltage and phase sensors
ISSUE_USES_BATTMIND = "site_uses_battmind"


def _device_by_identifier(registry: dr.DeviceRegistry, identifier: tuple[str, str], entry_id: str) -> dr.DeviceEntry | None:
    """The device of a config entry by its identifier. Newer Home Assistant looks it up per config entry
    (async_get_device_by_identifier) and warns about async_get_device; an older one has only the old lookup."""
    if (lookup := getattr(registry, "async_get_device_by_identifier", None)) is not None:
        return lookup(identifier, entry_id)
    return registry.async_get_device(identifiers={identifier})


def phase_units_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_PHASE_UNITS}"


def battmind_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_USES_BATTMIND}"


def fuse_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_FUSE_EXCEEDED}"


# the car's repairs from the phase meter check (engine/energy/phase_meter_watch.py), one per car's charger. Information only:
# the option is never changed. MISSING: the option says the phase sensors include the charger, but they do not show its steps
# (the house is counted too low). EXTRA: the option says they do not, but they show its steps (the house is counted too high)
ISSUE_PHASE_METER_MISSING = "phase_meter_charger_missing"
ISSUE_PHASE_METER_EXTRA = "phase_meter_charger_extra"


def grid_power_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_GRID_POWER}"


def phase_meter_issue_id(entry_id: str, issue: str) -> str:
    return f"{entry_id}_{issue}"


def _reported(state: Any) -> datetime.datetime | None:
    """When the sensor last reported (also an unchanged value); None without a state."""
    if state is None:
        return None
    return getattr(state, "last_reported", None) or state.last_updated


def _decimal_mark(text: str, language: str | None) -> str:
    """A number's text with a decimal comma unless the language is English (the same rule as value_checks.number_text)."""
    return text if (language or "en").lower().startswith("en") else text.replace(".", ",")


def _amps(value: float, language: str | None) -> str:
    """A limit or a fuse in amps with up to two decimals, so 31.25 stays 31.25 (number_text keeps three significant digits)."""
    return _decimal_mark(f"{value:.2f}".rstrip("0").rstrip("."), language)


def _highest_mean(value: float, language: str | None) -> str:
    """The highest hourly mean with one decimal, rounded up: the shown maximum is never below the real one, so it can't look equal
    to a limit it is above (20.01 shows 20.1, not 20.0)."""
    return _decimal_mark(str(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_CEILING)), language)


def fuse_over_lines(phases: list[dict[float, float]], fuses: list[float], language: str | None = None) -> tuple[str, ...] | None:
    """The repair's lines for the grid phases whose hourly mean current was above their raw main fuse times FUSE_OVER_FACTOR for
    FUSE_OVER_HOURS hours or more. Empty: none is, and every phase has FUSE_MIN_HOURS hours of data (a positive answer). None:
    can't tell (a phase with no fuse, 0, is not judged, nor is one with too few hours; nothing over is then not a fix).

    phases: per grid phase the hourly mean current in amps (hour timestamp -> amps), the house and the cars both. A line reads
    "- L1: 25 A → 32.0 A (3 h > 31.25 A)": the main fuse, the highest hourly mean, and the hours above the limit (the fuse times
    FUSE_OVER_FACTOR) with that limit. language: the decimal mark of the numbers."""
    lines: list[str] = []
    complete = True
    for index, (series, fuse) in enumerate(zip(phases, fuses)):
        if fuse <= 0:
            complete = False
            continue
        means = list(series.values())
        if len(means) < FUSE_MIN_HOURS:
            complete = False
        limit = fuse * FUSE_OVER_FACTOR
        above = sum(1 for mean in means if mean > limit)
        if above >= FUSE_OVER_HOURS:
            lines.append(
                f"- L{index + 1}: {_amps(fuse, language)} A → {_highest_mean(max(means), language)} A "
                f"({above} h > {_amps(limit, language)} A)"
            )
    if lines:
        return tuple(lines)
    return () if complete else None


def _energy_unit(unit) -> bool:
    """Whether Home Assistant keeps statistics in this unit as energy (Wh, kWh, GJ ...): load balancing never reads them as a
    power."""
    from homeassistant.util.unit_conversion import EnergyConverter  # noqa: PLC0415

    return isinstance(unit, str) and unit in EnergyConverter.VALID_UNITS


def _unreadable_phase_unit(unit) -> bool:
    """Whether a phase sensor in this unit is no measurement: an energy (Wh, kWh ...) is no current, a reactive power or
    energy (var, kvar, kvarh ...) only part of it (read as amps, kvar was too low). The repair ISSUE_PHASE_UNITS names it."""
    return _energy_unit(unit) or reactive_unit(unit)


def charger_devices(hass: HomeAssistant, entity_ids) -> set[str]:
    """The HA devices of a car's charger entities."""
    ent_reg = er.async_get(hass)
    devices = set()
    for entity_id in entity_ids:
        if entity_id and (entry := ent_reg.async_get(entity_id)) is not None and entry.device_id:
            devices.add(entry.device_id)
    return devices


def circuit_of(circuits, own: set[str]) -> list[str]:
    """The circuit (device ids) with one of the car's own charger devices, else []."""
    for group in circuits or []:
        if own & set(group):
            return list(group)
    return []


def update_circuits(circuits, own: set[str], selected) -> list[list[str]]:
    """The circuits after a car chose ``selected`` as the chargers of its circuit.

    The car's previous circuit is replaced, so a change made from one car applies to all
    cars of the circuit. A device is in one circuit only; a circuit needs two devices.
    """
    selected = list(dict.fromkeys(device for device in selected or [] if device))
    result = []
    for group in circuits or []:
        if own & set(group):
            continue
        group = [device for device in group if device not in selected]
        if len(group) > 1:
            result.append(group)
    if len(selected) > 1:
        result.append(selected)
    return result


def _charger_entities(coordinator: CJPCoordinator) -> list[str]:
    config = getattr(coordinator, "config", None)
    if not config:
        return []
    entity_ids = config["charger"]["entity_ids"]
    return [entity_ids.get(key) or "" for key in CIRCUIT_ENTITY_KEYS]


class CJPSite:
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
    # Order and phase mapping
    # ------------------------------------------------------------------ #

    def order(self) -> list[str]:
        return sorted(
            self.members,
            key=lambda entry_id: (not self.urgent.get(entry_id, False), self.members[entry_id].site_priority, self.members[entry_id].prefix),
        )

    def ahead(self, entry_id: str) -> list[str]:
        order = self.order()
        return order[: order.index(entry_id)] if entry_id in order else order

    def behind(self, entry_id: str) -> list[str]:
        order = self.order()
        return order[order.index(entry_id) + 1:] if entry_id in order else []

    @staticmethod
    def _order(coordinator: CJPCoordinator) -> tuple[int, int, int]:
        return PHASE_ORDERS.get(coordinator.site_phase_order, PHASE_ORDERS["L1-L2-L3"])

    def to_grid(self, coordinator: CJPCoordinator, charger: list) -> list[float]:
        grid = [0.0, 0.0, 0.0]
        for i, grid_phase in enumerate(self._order(coordinator)):
            grid[grid_phase] += float(charger[i]) if i < len(charger) else 0.0
        return grid

    def to_charger(self, coordinator: CJPCoordinator, grid: list) -> list[float]:
        return [round(float(grid[grid_phase]), 1) for grid_phase in self._order(coordinator)]

    # ------------------------------------------------------------------ #
    # Circuits (chargers sharing one circuit limit)
    # ------------------------------------------------------------------ #

    def circuit_members(self, entry_id: str) -> list[str]:
        """The cars on the circuit of this car (incl. itself), [] without a shared circuit."""
        group = set(circuit_of(self.circuits, self.devices.get(entry_id) or set()))
        if not group:
            return []
        members = [other for other in self.order() if self.devices.get(other, set()) & group]
        return members if len(members) > 1 else []

    def circuit_amps(self, members: list[str]) -> list[int]:
        """Circuit limit per grid phase: the sum of what the circuit's cars charge with, at most the fuse.

        The sum can be above the fuse when a car behind got the current a car ahead doesn't draw: the circuit then
        keeps both within the fuse if the car ahead starts after all.
        """
        total = [0.0, 0.0, 0.0]
        for entry_id in members:
            total = [a + b for a, b in zip(total, self.requests.get(entry_id) or [0.0, 0.0, 0.0])]
        return [min(int(round(value)), int(math.floor(fuse))) for value, fuse in zip(total, self.fuse())]

    def circuit_phases(self, entry_id: str) -> int | None:
        """Phases the circuit allows this car: those of the first charging car ahead on it.

        The circuit limit decides 1 or 3 phases for every charger on it, so a car behind
        cannot charge on other phases than the car ahead. Cars that only charge on one phase
        anyway do not decide it.
        """
        members = self.circuit_members(entry_id)
        for other in self.ahead(entry_id):
            if other not in members or int(self.members[other].config["charger"]["charging_phases"]) <= 1:
                continue
            if phases := sum(1 for value in self.requests.get(other) or [] if value > 0):
                return phases
        return None

    def circuit_patch(self, coordinator: CJPCoordinator) -> bool:
        """Put the circuit's sum on the car's charger action; True when it changed."""
        members = self.circuit_members(coordinator.entry.entry_id)
        if not members:
            return False
        values: dict[str, Any] = {f"circuit_phase_{i}_amps": amps for i, amps in enumerate(self.circuit_amps(members), start=1)}
        values["circuit_chargers"] = [self.members[entry_id].prefix for entry_id in members]
        attributes = coordinator.attributes.setdefault("charger_action", {})
        changed = any(attributes.get(key) != value for key, value in values.items())
        attributes.update(values)
        return changed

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

    @staticmethod
    def _in_meter(coordinator: CJPCoordinator) -> bool:
        """The site's phase sensors measure this car's charger (its option charger_in_phase_meter, default True)."""
        return getattr(coordinator, "site_in_phase_meter", True) is not False

    def _outside_members(self) -> list[CJPCoordinator]:
        """The cars whose chargers are on their own meter: the phase sensors do not include them."""
        return [coordinator for coordinator in self._counted_members() if not self._in_meter(coordinator)]

    # a charger several cars use is one charger: only one of them stands for what it draws (charger_unit.py)

    def _charger_group(self, coordinator: CJPCoordinator) -> str:
        """The shared charger of a car, else the car itself."""
        from .charger_unit import charger_is_shared, current_charger_id  # noqa: PLC0415 - charger_unit imports this module

        entry = coordinator.entry
        if getattr(entry, "data", None) and charger_is_shared(self.hass, entry):
            return current_charger_id(entry)
        return entry.entry_id

    def _group_members(self, coordinator: CJPCoordinator) -> list[CJPCoordinator]:
        group = self._charger_group(coordinator)
        return [other for other in self.members.values() if self._charger_group(other) == group] or [coordinator]

    def _mixed_phases(self, coordinator: CJPCoordinator) -> bool:
        """The cars of this car's shared charger charge on other phases than each other."""
        return len({(int(car.config["charger"]["charging_phases"]), self._order(car)) for car in self._group_members(coordinator)}) > 1

    def _unknown_phases(self, coordinator: CJPCoordinator) -> bool:
        """Mixed cars and none chosen: which phases the charger would draw on is not known."""
        from .charger_unit import charger_source  # noqa: PLC0415 - charger_unit imports this module

        return self._mixed_phases(coordinator) and charger_source(self.hass, coordinator.entry)[1]

    def _candidates_mixed(self, coordinator: CJPCoordinator) -> bool:
        """Cars that can be on this car's charger charge on different numbers of phases, also a car on another charger now
        (it may be the one plugged in here). Its options are read (as the trial charge does): one that can't be read is not
        sure either."""
        from .charger_unit import candidate_cars, current_charger_id  # noqa: PLC0415 - charger_unit imports this module
        from .const import default_options  # noqa: PLC0415

        entry = coordinator.entry
        charger_id = current_charger_id(entry) if getattr(entry, "data", None) is not None else None
        if not charger_id:
            return False
        default = default_options().get("charging_phases")
        try:
            phases = {int(float(car.options.get("charging_phases", default))) for car in candidate_cars(self.hass, charger_id)}
        except (TypeError, ValueError):
            return True
        return len(phases) > 1

    def _counted_members(self) -> list[CJPCoordinator]:
        """One car per charger: on a shared one the active car, else the car the others publish the stop of."""
        from .charger_unit import charger_source  # noqa: PLC0415 - charger_unit imports this module

        groups: dict[str, list[CJPCoordinator]] = {}
        for coordinator in self.members.values():
            groups.setdefault(self._charger_group(coordinator), []).append(coordinator)
        counted = []
        for cars in groups.values():
            if len(cars) == 1:
                counted.append(cars[0])
                continue
            source = charger_source(self.hass, cars[0].entry)[0]
            counted.append(next((car for car in cars if car.entry.entry_id == source), cars[0]))
        return counted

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

    # ------------------------------------------------------------------ #
    # The home battery (BattMind's main fuse protection)
    # ------------------------------------------------------------------ #

    def _fresh_draw(self, coordinator: CJPCoordinator, counted: set[str] | None = None) -> list[float]:
        """What the car draws now per grid phase by a fresh reading of its own charger power sensor, else nothing: a car whose
        draw is not known (no fresh reading, or a sensor it shares with another car, which shows both) gives the home battery
        no current, and frees none of a car ahead's wish. The cars of one shared charger share its sensor, and it shows the
        car on it: that car counts with it (the car that stands for the charger), the others with nothing. Only where the
        phases are sure: not while a guest's car charges as this car, nor on a charger whose cars charge on different phases
        (the car chosen may not be the one plugged in; also a car that can use it and is on another charger now) or do not
        agree whether the phase sensors measure it.

        counted: the ids of _counted_members() (the caller's, so they are found once)."""
        from .charger_unit import charger_guest  # noqa: PLC0415 - charger_unit imports this module

        entity_id = self._power_entity(coordinator)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or self._watt(entity_id) is None or not self._fresh(state):
            return [0.0, 0.0, 0.0]
        entry = coordinator.entry
        if getattr(entry, "data", None) is not None and charger_guest(self.hass, entry):
            return [0.0, 0.0, 0.0]  # a guest's car: its phases are not known
        group = self._charger_group(coordinator)
        if any(
            other is not coordinator and self._power_entity(other) == entity_id and self._charger_group(other) != group
            for other in self.members.values()
        ):
            return [0.0, 0.0, 0.0]  # a sensor shared with a car of another charger shows both
        if group != entry.entry_id:
            if counted is None:
                counted = {car.entry.entry_id for car in self._counted_members()}
            if (
                entry.entry_id not in counted
                or self._mixed_phases(coordinator)
                or self._candidates_mixed(coordinator)
                or len({self._in_meter(car) for car in self._group_members(coordinator)}) > 1
            ):
                return [0.0, 0.0, 0.0]  # not the car on the shared charger, or its phases are not sure
        return self._car_draw(coordinator)

    def home_battery_share(self, priority: str = DEFAULT_HOME_BATTERY_PRIORITY) -> list[float] | None:
        """Amps per grid phase BattMind may add to what the phase sensors leave for the home battery's grid charging.

        priority: BattMind's main fuse's home battery priority (HOME_BATTERY_PRIORITIES; another value: the default). A car
        behind the battery adds what it draws now, at most what it was given per phase: the
        battery may take that, and the overload check then limits the car (it can't limit a draw above what the car was
        given, e.g. charging without a rule). While the car was just given (more) current (RAMP_UP), the part of it that it
        does not draw yet is kept free as well, so the battery does not start on current the car is about to draw. A car
        ahead takes off what its plan asks for and doesn't draw yet, so the battery leaves room for it to start. A car outside the phase meter is not in what the sensors show, so BattMind's
        room already holds its current: a car ahead takes off all it wants or draws, a car behind what it draws above what
        it was given. Per phase: minus what is kept free when any is, else what the cars give: a reservation is never offset
        by what another car draws (BattMind's start only sees a phase below 0). None while the phase sensors don't
        measure: BattMind then has no measurement either. Called from the event loop, no I/O."""
        if not self._metered():
            return None
        if priority not in HOME_BATTERY_PRIORITIES:
            priority = DEFAULT_HOME_BATTERY_PRIORITY
        counted = {coordinator.entry.entry_id for coordinator in self._counted_members()}
        keep = [0.0, 0.0, 0.0]  # current kept free per phase (positive): a reservation is never offset by another car's draw
        give = [0.0, 0.0, 0.0]  # what the cars behind the battery draw, up to what they were given
        for entry_id, coordinator in list(self.members.items()):
            request = self.requests.get(entry_id) or [0.0, 0.0, 0.0]
            # a car not calculated since a reload counts with what it was given
            wish = self.wishes[entry_id] if entry_id in self.wishes else request
            ahead = priority == "cars_first" or (priority == "urgent_cars_first" and self.urgent.get(entry_id, False))
            if not self._in_meter(coordinator):
                if entry_id not in counted:
                    continue  # another car of its shared charger stands for what the charger draws (_cars_draw): once
                draw = self._cars_draw([coordinator])  # counted carefully: what it was given without a reading
                if ahead:
                    keep = [k + max(w, d) for k, w, d in zip(keep, wish, draw)]
                else:
                    keep = [k + max(d - r, 0.0) for k, d, r in zip(keep, draw, request)]
                continue
            draw = self._fresh_draw(coordinator, counted)
            if ahead:
                keep = [k + max(w - d, 0.0) for k, w, d in zip(keep, wish, draw)]
                continue
            give = [g + min(d, r) for g, d, r in zip(give, draw, request)]
            if time.monotonic() - self._raised_at.get(entry_id, float("-inf")) < RAMP_UP:
                # a car behind the battery that was just given (more) current has not ramped up yet: the battery takes what it
                # draws now (up to what it was given) but not the rest of what it was given, or the battery starts on current
                # the car then draws and the phase goes above the fuse less the margin. Only for the ramp-up: a car that
                # draws less than it was given for good (a charger that tapers, a full battery) holds nothing back
                keep = [k + max(r - d, 0.0) for k, d, r in zip(keep, draw, request)]
        # BattMind's start only sees a phase below 0, its raise and cut use the whole number: where more than the dead band
        # is kept free that is all the battery gets (what the cars draw would cancel it, and a start would take the room), else
        # what the cars give less what is kept (a charger draws a little under its setpoint: that must not hide the draw)
        return [-k if k > SHARE_DEADBAND else g - k for k, g in zip(keep, give)]

    # ------------------------------------------------------------------ #
    # Capacity for one car (called by the coordinator before each job)
    # ------------------------------------------------------------------ #

    def snapshot_for(self, coordinator: CJPCoordinator, now: datetime.datetime) -> dict:
        entry_id = coordinator.entry.entry_id
        fuse = self.fuse()
        plan_fuse = self.plan_fuse()
        ahead = [self.members[e] for e in self.ahead(entry_id) if e in self.members]
        self._note_draws()
        house = self._house()
        metered = self._metered()
        self.house_now = list(self._last_house) if metered else house
        live = list(fuse)
        just_given, given_until = [0.0, 0.0, 0.0], None  # by the cars ahead: what they don't draw yet of it
        own_group = self._charger_group(coordinator)
        counted = {other.entry.entry_id for other in self._counted_members()}
        for other in ahead:
            if other.entry.entry_id not in counted or self._charger_group(other) == own_group:
                continue  # the same charger as this car, or one already counted through another of its cars
            # with phase sensors the real draw counts (they measure it), else the charger power sensor (_ahead_draw)
            # a car outside the phase meter is not in what the sensors show, so it counts as without phase sensors: with
            # what it was given until it is settled (a fresh 0 W right after a raise frees nothing), like the overload check
            if metered and self._in_meter(other):
                unknown = self._unknown_phases(other)  # not taken off the house (_house), so already counted there
                draw = [0.0, 0.0, 0.0] if unknown else self._car_draw(other, self.requests.get(other.entry.entry_id) or [0.0, 0.0, 0.0])
                undrawn, until = self._just_given(other, draw)
                just_given = [a + b for a, b in zip(just_given, undrawn)]
                given_until = min((at for at in (given_until, until) if at is not None), default=None)
            else:
                draw = self._ahead_draw(other)
            live = [a - b for a, b in zip(live, draw)]
        budget = live
        live = [max(a - h, 0.0) for a, h in zip(budget, house)]
        self._kept_back.pop(entry_id, None)
        # what the car has already (a car not calculated since the start has what it draws)
        has = self.requests.get(entry_id) or (self._draws[entry_id][-1][1] if entry_id in self._draws else [0.0, 0.0, 0.0])
        if metered and (measured := self._measured()) is not None:
            # a start or a raise gets no more than there is room for whichever sensor is ahead of the other: what a car began to draw
            # and the phase sensors may not show yet is not taken off them. Nor what a car ahead was just given and doesn't draw
            # yet. What the car has already is not cut by either, only by what the phase sensors show and the cars ahead draw
            most = [a - h for a, h in zip(budget, self._meter_less_cars(measured, careful=True))]
            shown = [min(a, max(b, given, 0.0)) for a, b, given in zip(live, most, has)]
            careful = [min(a, max(b - held, given, 0.0)) for a, b, held, given in zip(live, most, just_given, has)]
            unshown = any(math.floor(a) > math.floor(b) for a, b in zip(live, shown))
            if not any(math.floor(a) > math.floor(b) for a, b in zip(shown, careful)):
                given_until = None
            if unshown or given_until is not None:
                self._kept_back[entry_id] = (unshown, given_until)
            live = careful
        elif (readings := self._phase_readings()) != [None, None, None]:
            # one phase sensor gives nothing: on the others a raise still waits until they show what the cars began to draw (the cars
            # ahead count with at least what they were given here, _ahead_draw)
            house_most = self._meter_less_cars([value or 0.0 for value in readings], careful=True)
            live = [
                room if value is None else min(room, max(total - house_now, given, 0.0))
                for value, room, total, house_now, given in zip(readings, live, budget, house_most, has)
            ]
        self.available_now[entry_id] = live
        hour_capacity = {}
        start = now.replace(minute=0, second=0, microsecond=0)
        for offset in range(SITE_HOURS_AHEAD):
            hour = start + datetime.timedelta(hours=offset)
            capacity = [a - h for a, h in zip(plan_fuse, self._planned_house(hour.hour))]
            # the cars of one charger never charge at the same time: the most one of them has reserved, none for this car's own
            by_charger: dict[str, list[float]] = {}
            for other in ahead:
                group = self._charger_group(other)
                reserved = self.reservations.get(other.entry.entry_id, {}).get(hour)
                if reserved and group != own_group:
                    by_charger[group] = [max(a, b) for a, b in zip(by_charger.get(group, [0.0, 0.0, 0.0]), reserved)]
            for reserved in by_charger.values():
                capacity = [a - b for a, b in zip(capacity, reserved)]
            hour_capacity[hour] = self.to_charger(coordinator, [max(a, 0.0) for a in capacity])
        async_dispatcher_send(self.hass, SIGNAL_SITE_UPDATE)
        return {
            "live": self.to_charger(coordinator, live),
            "hour_capacity": hour_capacity,
            # no measurement (that all the sensors agree on) and no forecast: the plan has no room (_planned_house), which is missing data, not a real shortfall
            "house_unknown": self.has_phase_sensors and not self.house_forecast and not self._house_sure,
            "urgent_hours": float(self.config.get("urgent_trip_hours") or 12),
            "circuit_phases": self.circuit_phases(entry_id),
            # the live limit is the island limit (the plan's hours are not)
            "islanded": self.island_binds(),
        }

    @callback
    def update_from_result(self, coordinator: CJPCoordinator, site_result: dict) -> bool:
        """A car published its plan/request; recalculate the cars behind if it changed. True when the circuit values of the car's
        own charger action changed (the car then publishes the action)."""
        entry_id = coordinator.entry.entry_id
        # everything that can fail on the values themselves first, then all of them are stored: a caller that gets an error knows
        # that none of it counts here (coordinator.py _tell_site)
        reservation = {hour: self.to_grid(coordinator, amps) for hour, amps in (site_result.get("reservation") or {}).items()}
        request = self.to_grid(coordinator, site_result.get("request") or [0, 0, 0])
        wish = self.to_grid(coordinator, site_result.get("wish") or site_result.get("request") or [0, 0, 0])
        urgent = bool(site_result.get("urgent"))
        changed_order = self.urgent.get(entry_id) != urgent
        # the live request counts too: a car ahead that draws more (or less) changes what is left
        changed_plan = self.reservations.get(entry_id) != reservation or self.requests.get(entry_id) != request
        raised = any(new > old for new, old in zip(request, self.requests.get(entry_id) or [0.0, 0.0, 0.0]))
        self._note_given(entry_id, request)
        if raised:
            self._raised_at[entry_id] = time.monotonic()
        # a car not calculated since the start had what it drew
        had = self.requests.get(entry_id) or (self._draws[entry_id][-1][1] if entry_id in self._draws else [0.0, 0.0, 0.0])
        if any(new < old for new, old in zip(request, had)):
            self._lowered_at[entry_id] = time.monotonic()
        self.reservations[entry_id] = reservation
        self.requests[entry_id] = request
        self.wishes[entry_id] = wish
        self.urgent[entry_id] = urgent
        # the car's request counts from here on, so the car must publish it: what follows fails by itself, never the call

        def check_overload() -> None:
            if not self._metered() or not self._in_meter(coordinator):
                self._check_overload()

        def patch_other(other: str) -> None:
            if self.circuit_patch(self.members[other]):
                async_dispatcher_send(self.hass, self.members[other].signal, "charger_action")

        def patch_others() -> None:
            for other in self.circuit_members(entry_id):
                if other != entry_id:
                    self._apart(f"the circuit limit of {self.members[other].prefix}", lambda other=other: patch_other(other))

        def recalculate() -> None:
            if changed_order or self._recalculate_owed:
                # every car incl. this one: its result was calculated with its old place in the order
                self.recalculate_all()
            elif changed_plan:
                for other in self.behind(entry_id):
                    self._schedule_recalculate(other)

        patched: list[bool] = []
        if raised:
            # a car ahead that gets back the current a car behind took over: the car behind is limited at once, not first
            # when the car ahead's power shows it. Also for a car outside the phase meter: the sensors do not show it
            self._apart("the overload check", check_overload)
        self._apart("the cars' draw", self._note_draws)
        self._held.pop(entry_id, None)
        if entry_id in self._kept_back and sum(request) < sum(wish):
            self._held[entry_id] = self._kept_back[entry_id]
            self._schedule_held_check()
        # this car first: a car on the same charger reads these values when it is told below
        self._apart(f"the circuit limit of {coordinator.prefix}", lambda: patched.append(self.circuit_patch(coordinator)))
        # the other cars of the circuit publish the new sum at once (the master may be one of them)
        self._apart("the circuit limit of the other cars", patch_others)
        if changed_order:
            _LOGGER.info("Site: %s is %s", coordinator.prefix, "urgent, charging first" if urgent else "no longer urgent")
        # one that fails is owed: the next car that is told of recalculates them all
        self._recalculate_owed = not self._apart("the calculation of the other cars", recalculate)
        async_dispatcher_send(self.hass, SIGNAL_SITE_UPDATE)
        return any(patched)

    _recalculate_owed = False

    def _apart(self, name: str, step: Callable[[], None]) -> bool:
        """Run a step that must not take what comes after it down; a failure is logged once, until it works again."""
        try:
            step()
        except Exception:  # noqa: BLE001 - whatever it is
            if name not in self._apart_failed:
                _LOGGER.exception("Site: failed: %s (the rest goes on; not logged again until it has worked)", name)
            self._apart_failed.add(name)
            return False
        self._apart_failed.discard(name)
        return True

    def recalculate_all(self) -> None:
        for entry_id in self.members:
            self._schedule_recalculate(entry_id)

    def _schedule_recalculate(self, entry_id: str) -> None:
        if entry_id in self._pending:
            return

        @callback
        def _run(_now) -> None:
            self._pending.pop(entry_id, None)
            if (coordinator := self.members.get(entry_id)) is not None:
                coordinator.async_site_recalculate()

        self._pending[entry_id] = async_call_later(self.hass, RECALCULATE_DELAY, _run)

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
    def _check_grid_power(self) -> None:
        """The phase sensors against the sensor of the total grid power (engine/energy/grid_power_watch.py). Information only."""
        entity_id = self.config.get("grid_power_entity_id") or ""
        if not entity_id or not self.has_phase_sensors or (measured := self._measured()) is None:
            return
        state = self.hass.states.get(entity_id)
        if state is None or not self._fresh(state) or (total := self._signed_watt(entity_id)) is None:
            return
        if not self._grid_power.sample(total, sum(measured) * self._voltage()):
            return
        issue_id = grid_power_issue_id(self.entry.entry_id)
        if not self._grid_power.verdict:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        existing = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        if existing is not None and existing.active:
            return  # it shows already, with the numbers it was raised for
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_GRID_POWER,
            translation_placeholders={
                "entity": entity_id,
                "entities": ", ".join(self.phase_entities),
                "total": str(round(self._grid_power.total)),
                "phases": str(round(self._grid_power.phases)),
            },
        )

    def _clear_old_grid_power_issue(self) -> None:
        """At the start: the repair goes when it is about other sensors than the ones that are set now."""
        issue_id = grid_power_issue_id(self.entry.entry_id)
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        entity_id = self.config.get("grid_power_entity_id") or ""
        if issue is None or (entity_id and self.has_phase_sensors and not issue.active):
            return  # (from before a restart: its sensors are not known, and it is not shown until it is raised again)
        about = issue.translation_placeholders or {}
        if not self.has_phase_sensors or (about.get("entity"), about.get("entities")) != (entity_id, ", ".join(self.phase_entities)):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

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
    def _check_phase_units(self) -> None:
        """The repair for phase sensors in an energy unit or a reactive power (_unreadable_phase_unit). Raised for every such
        sensor; removed only when every phase sensor has a state that is not unavailable and none is in such a unit (an
        unavailable sensor keeps its verdict and the unit it was judged in)."""
        before = dict(self._phase_units_wrong or ())
        wrong: list[tuple[str, str]] = []
        judged = True
        for entity_id in self.phase_entities:
            state = self.hass.states.get(entity_id) if entity_id else None
            if state is None or state.state in ENTITY_UNAVAILABLE_STATES:
                if entity_id in before:
                    wrong.append((entity_id, before[entity_id]))
                judged = False
                continue
            unit = state.attributes.get("unit_of_measurement")
            if _unreadable_phase_unit(unit):
                wrong.append((entity_id, unit))
        if wrong or judged:
            self._set_phase_units_issue(tuple(wrong))

    @callback
    def _set_phase_units_issue(self, wrong: tuple[tuple[str, str], ...]) -> None:
        """wrong: (entity id, unit) of each phase sensor in an energy unit or a reactive power; empty removes the repair."""
        if wrong == self._phase_units_wrong:
            return  # unchanged: a phase sensor reports every few seconds
        self._phase_units_wrong = wrong
        issue_id = phase_units_issue_id(self.entry.entry_id)
        if not wrong:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_PHASE_UNITS,
            translation_placeholders={"entities": "\n".join(f"- {entity_id} ({unit})" for entity_id, unit in wrong)},
        )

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

    @callback
    def set_battmind_issue(self) -> None:
        """The repair that says the site uses BattMind's main fuse (information: its fuses, margin, voltage and phase sensors
        are set there); removed when it does not. A change of BattMind's main fuse reloads the site, which calls this."""
        issue_id = battmind_issue_id(self.entry.entry_id)
        battmind = battmind_site_entry(self.hass)
        if self.battmind is None or battmind is None:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_USES_BATTMIND,
            translation_placeholders={"battmind": battmind.title},
        )

    def _check_fuse(self, phases: list[dict[float, float]]) -> None:
        """Judges the main fuse repair on the hourly means of the phases (see fuse_over_lines). Not judged: nothing changes."""
        fuses = [float(self.config.get(f"fuse_l{i}") or 0.0) for i in (1, 2, 3)]
        verdict = fuse_over_lines(phases, fuses, self.hass.config.language)
        if verdict is not None:
            self._set_fuse_issue(verdict)

    @callback
    def _set_fuse_issue(self, lines: tuple[str, ...]) -> None:
        """lines: the phases over their fuse (the repair names them); empty removes the repair. Only a change touches the registry."""
        if lines == self._fuse_verdict:
            return
        self._fuse_verdict = lines
        issue_id = fuse_issue_id(self.entry.entry_id)
        if not lines:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_FUSE_EXCEEDED,
            translation_placeholders={
                "phases": "\n".join(lines),
                "factor": number_text(FUSE_OVER_FACTOR, self.hass.config.language),
                "hours": str(FUSE_OVER_HOURS),
                "days": str(FORECAST_DAYS),
            },
        )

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

    # ------------------------------------------------------------------ #
    # The phase meter check (engine/energy/phase_meter_watch.py): samples only in the callbacks, the judgement a few
    # seconds after a charger step, never in the load balancing. Information only: the option and the limits stay.
    # ------------------------------------------------------------------ #

    def _member_power_entities(self) -> set[str]:
        return {self._power_entity(coordinator) for coordinator in self.members.values()} - {""}

    def _meter_maskers(self) -> list[str]:
        """Solar and home battery power sensors of the members: their changes can hide a charger step."""
        entities: set[str] = set()
        for coordinator in self.members.values():
            solar = (coordinator.config.get("solar") or {}).get("entity_ids") or {}
            home = (coordinator.config.get("home") or {}).get("entity_ids") or {}
            entities.update(entity for entity in (solar.get("production_entity_id"), home.get("powerwall_watt_flow_entity_id")) if entity)
        return sorted(entities)

    def _track_meter(self) -> None:
        if self._meter_unsub is not None:
            self._meter_unsub()
            self._meter_unsub = None
        if not self.has_phase_sensors or not self._member_power_entities():
            return
        entities = {*self._member_power_entities(), *self._meter_maskers(), *self.phase_entities}
        self._meter_unsub = async_track_state_change_event(self.hass, sorted(entities - {""}), self._meter_sample)

    def _voltage(self) -> float:
        return float(self.config.get("voltage") or 230.0)

    def _phase_amps(self, voltage: float) -> tuple[float, float, float] | None:
        """The three phase currents (A) with their sign: a sensor that reports an export as a negative value keeps it, so a
        current that turns from export into import is a change of its full size. A sensor that never shows a negative value
        reads |current| (the watch then treats it as unsigned)."""
        values: list[float] = []
        for entity_id in self.phase_entities:
            magnitude = self._amps(entity_id, voltage)
            if magnitude is None:
                return None
            state = self.hass.states.get(entity_id)
            raw = float_or_none(state.state) if state is not None else None
            values.append(-magnitude if raw is not None and raw < 0 else magnitude)
        return (values[0], values[1], values[2])

    @callback
    def _meter_sample(self, event: Event) -> None:
        entity_id = event.data.get("entity_id") or ""
        now = dt_util.utcnow()
        if entity_id in self.phase_entities:
            if (amps := self._phase_amps(self._voltage())) is not None:
                self._meter_watch.sample_phases(now, amps)
            else:
                self._meter_watch.forget_phases()  # an unreadable value: the readings before it are no basis for a step
            return
        role = "charger" if entity_id in self._member_power_entities() else "masker"
        # a home battery or solar keeps its sign (charging and discharging are different changes of the house's current); a charger is a load
        watt = self._watt(entity_id) if role == "charger" else self._signed_watt(entity_id)
        if watt is None:
            return
        if self._meter_watch.sample_power(entity_id, now, watt, role):
            self._schedule_meter_evaluation()

    @callback
    def _schedule_meter_evaluation(self, delay: float | None = None) -> None:
        """One timer; it runs when the next step is due (a full period after the first step, or the given delay)."""
        if self._meter_timer is not None:
            return

        @callback
        def _run(_now) -> None:
            self._meter_timer = None
            self._meter_evaluate()

        self._meter_timer = async_call_later(self.hass, EVAL_AFTER_S + 1 if delay is None else delay, _run)

    @callback
    def _meter_evaluate(self) -> None:
        """Judges the charger steps that are due (each one once) and sets or clears the car's repair."""
        now = dt_util.utcnow()
        voltage = self._voltage()
        phases_now = None if self.islanded() else self._phase_amps(voltage)
        phases_reported = tuple(_reported(self.hass.states.get(entity_id)) for entity_id in self.phase_entities)
        maskers = self._meter_maskers()
        masker_watts = [self._signed_watt(entity_id) for entity_id in maskers]
        maskers_readable = all(watt is not None for watt in masker_watts)
        maskers_reported = tuple(_reported(self.hass.states.get(entity_id)) for entity_id in maskers)
        for step in self._meter_watch.due(now):
            self._meter_watch.judge(
                step, now, voltage, phases_now, phases_reported, self._watt(step.entity),
                _reported(self.hass.states.get(step.entity)), maskers_readable=maskers_readable,
                maskers_configured=bool(maskers), maskers_reported=maskers_reported,
                maskers_now=tuple(watt for watt in masker_watts if watt is not None),
            )
            if (coordinator := self._member_by_power(step.entity)) is not None:
                self._set_phase_meter_issue(coordinator, self._meter_watch.verdict(step.entity))
        if self._meter_watch.pending:
            self._schedule_meter_evaluation(self._meter_watch.next_delay(now))

    def _member_by_power(self, entity_id: str) -> CJPCoordinator | None:
        """The car whose charger this sensor is. A sensor that several cars share names none: the step is not theirs alone."""
        found = [coordinator for coordinator in self.members.values() if self._power_entity(coordinator) == entity_id]
        if len(found) == 1:
            return found[0]
        # cars on one charger share its meter: the car that is counted for that charger has the repair (None for other chargers)
        if len(found) > 1 and len({self._charger_group(coordinator) for coordinator in found}) == 1:
            counted = [coordinator for coordinator in self._counted_members() if coordinator in found]
            return counted[0] if len(counted) == 1 else None
        return None

    @callback
    def _clear_other_phase_meter_issue(self, coordinator: CJPCoordinator) -> None:
        """The repair of the option the car no longer has goes (the option was changed, the car reloaded)."""
        entry_id = coordinator.entry.entry_id
        other = ISSUE_PHASE_METER_EXTRA if self._in_meter(coordinator) else ISSUE_PHASE_METER_MISSING
        ir.async_delete_issue(self.hass, DOMAIN, phase_meter_issue_id(entry_id, other))
        self._meter_issues.pop(entry_id, None)  # the cached verdict of the old option is no longer what the repairs show

    @callback
    def _set_phase_meter_issue(self, coordinator: CJPCoordinator, verdict: str | None) -> None:
        """A verdict that agrees with the option clears both repairs; one that does not raises its repair. No conclusion (None)
        leaves the repair as it is. Only a change touches the registry."""
        if verdict is None:
            return
        option_on = self._in_meter(coordinator)
        if verdict == NOT_SEEN and option_on:
            want: str | None = ISSUE_PHASE_METER_MISSING
        elif verdict == SEEN and not option_on:
            want = ISSUE_PHASE_METER_EXTRA
        else:
            want = None
        entry_id = coordinator.entry.entry_id
        if self._meter_issues.get(entry_id, "unknown") == want:
            return
        self._meter_issues[entry_id] = want
        for issue in (ISSUE_PHASE_METER_MISSING, ISSUE_PHASE_METER_EXTRA):
            if issue != want:
                ir.async_delete_issue(self.hass, DOMAIN, phase_meter_issue_id(entry_id, issue))
        if want is None:
            return
        # a repair that shows already (raised before, or ignored by the user) is not raised again. After a restart a non-persistent
        # repair is in the registry as inactive (active=False): it is created again, which keeps an ignore
        existing = ir.async_get(self.hass).async_get_issue(DOMAIN, phase_meter_issue_id(entry_id, want))
        if existing is not None and existing.active:
            return
        evidence = [item for item in self._meter_watch.evidence(self._power_entity(coordinator)) if item.verdict == verdict]
        ratios = [item.ratio for item in evidence] or [0.0]
        watts = [item.watt for item in evidence] or [0.0]
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            phase_meter_issue_id(entry_id, want),
            config_entry_id=entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=want,
            translation_placeholders={
                "prefix": coordinator.prefix,
                "entities": ", ".join(self.phase_entities),
                "steps": str(len(evidence)),
                "watt": str(round(sum(watts) / len(watts))),
                "percent": str(round(100 * sum(ratios) / len(ratios))),
            },
        )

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

    # ------------------------------------------------------------------ #
    # House forecast (hour of day mean of the last week, without the cars)
    # ------------------------------------------------------------------ #

    @callback
    def _refresh_forecast(self, _now) -> None:
        self.entry.async_create_background_task(self.hass, self._async_refresh_forecast(), name="cjp_site_forecast")

    async def _async_refresh_forecast(self) -> None:
        if "recorder" not in self.hass.config.components or not self.has_phase_sensors:
            return
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period  # noqa: PLC0415

        end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        start = end - datetime.timedelta(days=FORECAST_DAYS)
        # the members as they are now: a car that leaves during the statistics query must not stop the forecast. One car per
        # charger: a shared charger's power is taken off the phases once
        members = {coordinator.entry.entry_id: coordinator for coordinator in self._counted_members()}
        chargers = {e: c.config["charger"]["entity_ids"]["charger_power_entity_id"] for e, c in members.items()}
        ids = {*self.phase_entities, *(c for c in chargers.values() if c)}
        try:
            # fixed units: without them HA converts to the state's unit now, which may not be the recorded one (kW read as W
            # would make the forecast, the fallback for a meter that measures nothing, 1000 times too low)
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, ids, "hour", FORECAST_UNITS, {"mean"}
            )
            metadata = await get_instance(self.hass).async_add_executor_job(partial(get_metadata, self.hass, statistic_ids=ids))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Site: could not load statistics: %s", err)
            return
        voltage = float(self.config.get("voltage") or 230.0)
        units = {statistic_id: meta.get("unit_of_measurement") for statistic_id, (_, meta) in metadata.items()}

        def series(entity_id, to_amps):
            result = {}
            for row in stats.get(entity_id, []):
                ts = row.get("start")
                ts = ts.timestamp() if isinstance(ts, datetime.datetime) else ts
                if ts is not None and row.get("mean") is not None:
                    result[ts] = to_amps(float(row["mean"]))
            return result

        def statistic_unit(entity_id):
            # the unit the statistics were recorded in (a power statistic comes in W, a current in A, see FORECAST_UNITS). The
            # state is only the fallback: right after a restart it may not be there yet
            unit = units.get(entity_id)
            if not unit:
                state = self.hass.states.get(entity_id)
                unit = state.attributes.get("unit_of_measurement") if state else None
            return unit

        phases = []
        for entity_id in self.phase_entities:
            unit = statistic_unit(entity_id)
            if not unit and stats.get(entity_id):
                # W read as A would leave no current for the cars: keep the previous forecast
                _LOGGER.debug("Site: unit of %s unknown, house forecast not updated", entity_id)
                return
            if _unreadable_phase_unit(unit):
                # an energy is no current, a reactive power only part of it (the repair ISSUE_PHASE_UNITS): keep the
                # previous forecast. The statistics keep the unit they were recorded in until the recorder's own repair is
                # fixed, also when the sensor now reports a current, so this is logged where the user sees it (once per
                # sensor, the forecast runs hourly)
                if entity_id in self._forecast_energy_warned:
                    _LOGGER.debug("Site: %s is in the unit %s, house forecast not updated", entity_id, unit)
                    return
                self._forecast_energy_warned.add(entity_id)
                _LOGGER.warning(
                    "Site: the statistics of %s are in the unit %s (an energy or a reactive power, not a current), the house "
                    "forecast is not updated. If the sensor now reports a current or a power, fix the recorder's repair for "
                    "its statistics",
                    entity_id,
                    unit,
                )
                return
            # a power statistic comes in W and an apparent power one in VA (FORECAST_UNITS): on the phase's voltage. A
            # current (A, mA) and any other unit are amps as before (the fuse)
            watt = statistic_power_factor_to_w(unit) if unit else None
            if watt is None and apparent_va_factor(unit) is not None:
                watt = 1.0  # already VA
            factor = watt / voltage if watt is not None else 1.0
            phases.append(series(entity_id, lambda v, f=factor: abs(v) * f))
        cars = []
        # a power sensor that a car outside the meter uses shows that car's draw in its statistics too, which the phases never
        # held: it is taken off the phases for no car on it (like _house(); the forecast stays higher, never lower)
        outside_sensors = {chargers[e] for e, c in members.items() if not self._in_meter(c) and chargers[e]}
        for entry_id, entity_id in chargers.items():
            coordinator = members[entry_id]
            unit = statistic_unit(entity_id) if entity_id else None
            # a charger's power in W; no unit, an energy unit (a meter picked as the power sensor?) or another unit is no
            # reading: nothing is subtracted, so the house forecast keeps the car's draw (conservative). Never more than the
            # charger can draw per phase, like _car_draw
            watt = statistic_power_factor_to_w(unit) if unit and not _energy_unit(unit) else None
            car_voltage = float(coordinator.config["charger"]["power_voltage"]) or 230.0
            car_phases = int(coordinator.config["charger"]["charging_phases"])
            max_amp = float_or_none(coordinator.config["charger"].get("charging_max_amp"))
            limit = max_amp * (1 + OVERDRAW_SHARE) if max_amp else math.inf
            draw = series(
                entity_id, lambda v, w=watt, cv=car_voltage, cp=car_phases, lim=limit: min(abs(v) * w / cv / cp, lim)
            ) if watt is not None else {}
            inside = self._in_meter(coordinator)
            # (the history of a shared charger with unlike cars: which phases it drew on is not known, nothing is taken off)
            subtract = inside and entity_id not in outside_sensors and not self._mixed_phases(coordinator)
            cars.append((self._order(coordinator)[:car_phases], draw, inside, subtract))
        # the repair for a main fuse the house and the cars exceed: judged on the phases before the cars are taken off (the fuse
        # carries both). A car outside the phase meter is not in them, so its draw is added (it uses the same fuse).
        # An outside car whose statistics don't cover every hour (no or a wrong unit, missing hours) can't be added right: that
        # would count it as 0 A and could remove the repair on unclear data, so nothing is judged (the repair stays as it is).
        # Information only: an error is logged and never holds the forecast up
        try:
            fuse_phases = [dict(phase) for phase in phases]
            judgeable = True
            for grid_phases, draw, inside, _subtract in cars:
                if not inside:
                    for grid_phase in grid_phases:
                        if any(ts not in draw for ts in fuse_phases[grid_phase]):
                            judgeable = False
                        for ts in fuse_phases[grid_phase]:
                            fuse_phases[grid_phase][ts] += draw.get(ts, 0.0)
            if judgeable:
                self._check_fuse(fuse_phases)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Site: the main fuse check failed")
        sums: dict[int, list[float]] = {}
        counts: dict[int, int] = {}
        for ts in set(phases[0]) & set(phases[1]) & set(phases[2]):
            values = [phases[i][ts] for i in range(3)]
            for grid_phases, draw, _inside, subtract in cars:
                if not subtract:
                    continue  # the phase sensors never measured it (or its sensor also shows an outside car): nothing to take off
                for grid_phase in grid_phases:
                    values[grid_phase] -= draw.get(ts, 0.0)
            hour = dt_util.as_local(datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)).hour
            sums[hour] = [a + max(b, 0.0) for a, b in zip(sums.get(hour, [0.0, 0.0, 0.0]), values)]
            counts[hour] = counts.get(hour, 0) + 1
        self.house_forecast = {hour: [round(v / counts[hour], 2) for v in values] for hour, values in sums.items()}
        _LOGGER.debug("Site: house forecast per hour of day %s", self.house_forecast)
